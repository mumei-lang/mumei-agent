"""Contract tests for audit SARIF rendering and process exit classification."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from agent.audit import build_parser, main
from agent.audit_models import AuditDirectoryResult, AuditResult
from agent.audit_reporting import _finalize_audit_result
from agent.audit_sarif import audit_exit_code, sarif_document, sarif_json


def _file_result(**overrides) -> AuditResult:
    values = {
        "success": True,
        "source_file": "src/payment.py",
        "language": "python",
        "spec_extracted": True,
        "verification_status": "verified",
    }
    values.update(overrides)
    return AuditResult(**values)


def test_exit_code_is_zero_when_only_spec_diagnostics_exist() -> None:
    result = _file_result(
        spec_health_issues=["vacuous: withdraw"],
        cross_validation_gaps=["missing constraint"],
        verification_status="unverifiable",
    )

    assert audit_exit_code(result) == 0


def test_exit_code_is_one_for_code_findings() -> None:
    result = _file_result(
        success=False,
        verification_status="refuted",
        verification_violations=["balance can go negative"],
    )

    assert audit_exit_code(result) == 1


def test_exit_code_is_two_for_operational_or_extraction_errors() -> None:
    operational = _file_result(success=False, errors=["extractor failed"], spec_extracted=False)
    malformed = _file_result(
        success=False,
        spec_health_issues=["malformed-extraction: withdraw ensures: garbled comparison operators"],
    )

    assert audit_exit_code(operational) == 2
    assert audit_exit_code(malformed) == 2


def test_high_confidence_policy_catches_hardcoded_credentials() -> None:
    result = _finalize_audit_result(
        _file_result(
            success=False,
            verification_status="unverifiable",
            verification_violations=[
                "Python hardcoded credential constant `ADMIN_TOKEN` is stored directly in source"
            ],
        )
    )

    assert audit_exit_code(result, fail_on="high-confidence") == 1
    assert audit_exit_code(result, fail_on="never") == 0


def test_directory_exit_code_uses_worst_file_result() -> None:
    result = AuditDirectoryResult(
        success=False,
        source_dir="src",
        language="python",
        file_results=[
            _file_result(source_file="src/clean.py"),
            _file_result(
                source_file="src/refuted.py",
                success=False,
                verification_status="refuted",
                verification_violations=["refuted"],
            ),
        ],
    )

    assert audit_exit_code(result) == 1

    result.file_results.append(
        _file_result(source_file="src/error.py", success=False, errors=["timeout"])
    )
    assert audit_exit_code(result) == 2


def test_sarif_document_uses_stable_rules_locations_and_fingerprints() -> None:
    result = _file_result(
        success=False,
        verification_status="refuted",
        verification_violations=["balance can go negative"],
        spec_health_issues=["vacuous: withdraw"],
        cross_validation_gaps=["missing overflow constraint"],
        trusted_atoms=[{"atom": "withdraw", "line": 7}],
    )

    document = sarif_document(result)
    run = document["runs"][0]
    rules = {rule["id"]: rule for rule in run["tool"]["driver"]["rules"]}
    rows = run["results"]

    assert document["version"] == "2.1.0"
    assert set(rules) == {
        "mumei.audit/verification-violation",
        "mumei.audit/spec-health",
        "mumei.audit/cross-validation-gap",
        "mumei.audit/trusted-atom",
        "mumei.audit/audit-error",
    }
    assert [row["ruleId"] for row in rows] == [
        "mumei.audit/verification-violation",
        "mumei.audit/spec-health",
        "mumei.audit/cross-validation-gap",
        "mumei.audit/trusted-atom",
    ]
    assert rows[0]["level"] == "error"
    first_location = rows[0]["locations"][0]["physicalLocation"]
    assert first_location["artifactLocation"]["uri"] == "src/payment.py"
    assert "region" not in first_location
    assert rows[3]["locations"][0]["physicalLocation"]["region"]["startLine"] == 7
    assert all("mumeiAuditFinding/v1" in row["partialFingerprints"] for row in rows)
    assert document == json.loads(sarif_json(result))


def test_directory_sarif_uses_per_file_results_without_flattened_duplicates() -> None:
    directory = AuditDirectoryResult(
        success=False,
        source_dir="src",
        language="python",
        file_results=[
            _file_result(
                source_file="src/a.py",
                success=False,
                verification_violations=["a violation"],
            ),
            _file_result(
                source_file="src/b.py",
                success=False,
                verification_violations=["b violation"],
            ),
        ],
        verification_violations=["src/a.py: a violation", "src/b.py: b violation"],
        errors=["directory-level error"],
    )

    rows = sarif_document(directory)["runs"][0]["results"]

    assert [row["message"]["text"] for row in rows] == [
        "a violation",
        "b violation",
        "directory-level error",
    ]
    assert rows[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "src/a.py"
    assert rows[1]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "src/b.py"


def test_cli_writes_sarif_independently_of_primary_output(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    sarif_path = tmp_path / "reports" / "audit.sarif"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    result = _finalize_audit_result(
        _file_result(
            source_file=str(source),
            success=False,
            verification_status="refuted",
            verification_violations=["balance can go negative"],
        )
    )

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        args = build_parser().parse_args(
            [
                "--code-file", str(source),
                "--language", "python",
                "--format", "json",
                "--sarif-output", str(sarif_path),
            ]
        )
        returned = main(args)

    assert returned is result
    document = json.loads(sarif_path.read_text(encoding="utf-8"))
    rows = document["runs"][0]["results"]
    assert rows[0]["ruleId"] == "mumei.audit/verification-violation"
    assert rows[0]["message"]["text"] == "balance can go negative"


def test_cli_rejects_sarif_output_conflicts(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")

    hardlink = tmp_path / "payment-hardlink.py"
    try:
        os.link(source, hardlink)
        conflicts = (str(source), str(tmp_path / "report.json"), str(hardlink))
    except OSError:
        conflicts = (str(source), str(tmp_path / "report.json"))

    for conflict in conflicts:
        args = build_parser().parse_args(
            [
                "--code-file", str(source),
                "--language", "python",
                "--output", str(tmp_path / "report.json"),
                "--sarif-output", conflict,
            ]
        )
        try:
            main(args)
        except SystemExit as exc:
            assert exc.code == 2
        else:  # pragma: no cover - guards a silent overwrite regression
            raise AssertionError("conflicting SARIF output was accepted")


def test_python_module_dispatch_exits_with_audit_classification(monkeypatch) -> None:
    result = _finalize_audit_result(
        _file_result(
            success=False,
            verification_status="refuted",
            verification_violations=["balance can go negative"],
        )
    )

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        monkeypatch.setattr(
            sys,
            "argv",
            ["agent", "audit", "--code-file", "payment.py", "--language", "python"],
        )
        import agent.__main__ as agent_main

        try:
            agent_main.main()
        except SystemExit as exc:
            assert exc.code == 1
        else:  # pragma: no cover - guards a silent contract regression
            raise AssertionError("audit dispatch did not exit")


def test_python_module_dispatch_classifies_pre_result_operational_errors(monkeypatch, capsys) -> None:
    with patch("agent.audit.AuditPipeline", side_effect=FileNotFoundError("mumei")):
        monkeypatch.setattr(
            sys,
            "argv",
            ["agent", "audit", "--code-file", "payment.py", "--language", "python"],
        )
        import agent.__main__ as agent_main

        try:
            agent_main.main()
        except SystemExit as exc:
            assert exc.code == 2
        else:  # pragma: no cover - guards a silent contract regression
            raise AssertionError("audit dispatch did not exit")

    stderr = capsys.readouterr().err
    assert "operational error (FileNotFoundError)" in stderr
    assert "payment.py" not in stderr


def test_missing_mumei_binary_dispatch_prints_actionable_message(monkeypatch, capsys) -> None:
    """The missing-binary case is the one operational error whose detail is
    safe and necessary to print: without it the consumer cannot tell an
    environment problem from per-file extraction breakage."""
    from agent.mumei_client import MumeiBinaryNotFoundError

    with patch(
        "agent.audit.AuditPipeline",
        side_effect=MumeiBinaryNotFoundError(
            "mumei executable 'mumei' not found: install mumei or point MUMEI_BIN at the binary"
        ),
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            ["agent", "audit", "--code-file", "payment.py", "--language", "python"],
        )
        import agent.__main__ as agent_main

        try:
            agent_main.main()
        except SystemExit as exc:
            assert exc.code == 2
        else:  # pragma: no cover - guards a silent contract regression
            raise AssertionError("audit dispatch did not exit")

    stderr = capsys.readouterr().err
    assert "MUMEI_BIN" in stderr
    assert "install mumei" in stderr


def test_sarif_redacts_machine_local_absolute_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "src" / "missing.py"
    source.parent.mkdir()
    absolute = str(source)
    result = _file_result(
        source_file=absolute,
        success=False,
        errors=[f"code_file does not exist: {absolute}; verifier cwd /tmp/private/run"],
    )

    row = sarif_document(result)["runs"][0]["results"][0]

    assert absolute not in row["message"]["text"]
    assert "/tmp/private/run" not in row["message"]["text"]
    assert "src/missing.py" in row["message"]["text"]
    assert "<path>" in row["message"]["text"]


def test_directory_sarif_redacts_directory_error_and_includes_trusted_atoms(tmp_path: Path, monkeypatch) -> None:
    directory = AuditDirectoryResult(
        success=False,
        source_dir=str(tmp_path),
        language="mixed",
        errors=[f"no supported source-code files found in directory: {tmp_path}"],
        trusted_atoms=[{"file": "specs/payment.mm", "atom": "withdraw", "line": 3}],
    )

    rows = sarif_document(directory)["runs"][0]["results"]

    assert rows[0]["ruleId"] == "mumei.audit/trusted-atom"
    assert rows[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"].startswith("external/")
    assert rows[1]["ruleId"] == "mumei.audit/audit-error"
    assert str(tmp_path) not in rows[1]["message"]["text"]


def test_directory_trusted_atom_uri_is_relative_to_audit_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    directory = AuditDirectoryResult(
        success=True,
        source_dir="audited",
        language="mixed",
        trusted_atoms=[{"file": "specs/payment.mm", "atom": "withdraw", "line": 3}],
    )

    row = sarif_document(directory)["runs"][0]["results"][0]

    assert row["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "audited/specs/payment.mm"


def test_malformed_extraction_is_sarif_audit_error() -> None:
    result = _file_result(
        success=False,
        spec_health_issues=["malformed-extraction: withdraw ensures: garbled comparison operators"],
    )

    row = sarif_document(result)["runs"][0]["results"][0]

    assert row["ruleId"] == "mumei.audit/audit-error"
    assert row["level"] == "error"


def test_verifier_crash_is_operational_not_code_finding() -> None:
    foreign_result = {
        "success": False,
        "errors": ["mumei verify failed"],
        "verification": {"success": False, "report": {}, "stderr": "panic"},
    }
    from agent.audit_reporting import _verification_issue_strings, _verification_status_from_foreign_result

    assert _verification_issue_strings(foreign_result) == []
    assert _verification_status_from_foreign_result(foreign_result) == "unverifiable"


def test_cli_rejects_sarif_output_inside_directory_audit_inputs(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    target = source_dir / "payment.py"
    target.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    args = build_parser().parse_args(
        [
            "--code-file", str(source_dir),
            "--language", "python",
            "--sarif-output", str(target),
        ]
    )

    try:
        main(args)
    except SystemExit as exc:
        assert exc.code == 2
    else:  # pragma: no cover
        raise AssertionError("directory input overwrite was accepted")
    assert target.read_text(encoding="utf-8") == "def withdraw():\n    pass\n"

def test_independent_counterexample_does_not_hide_verifier_crash() -> None:
    foreign_result = {
        "success": False,
        "counterexample": {"x": 0},
        "errors": ["mumei verify failed"],
        "verification": {"success": False, "report": {}, "stderr": "panic"},
    }
    from agent.audit_reporting import _verification_tool_failure_without_evidence

    assert _verification_tool_failure_without_evidence(foreign_result) is True


# --- evidence tier separation ----------------------------------------------


def _tiered_result(llm: bool):
    from agent.audit_models import AuditResult

    result = AuditResult(
        success=False,
        source_file="src/x.py",
        language="python",
        spec_extracted=True,
        verification_violations=[
            "counterexample {'x': 1}",
            "native-replay: transfer violates contract",
        ],
        spec_health_issues=[
            "encoding-gap: unsupported clause",
            "malformed-extraction: bad json",
            "ensures weaker than docstring",
        ],
        cross_validation_gaps=["spec claims logging"],
        errors=["timeout expired"],
        trusted_atoms=[{"atom": "a", "line": 2}],
        spec_extraction_llm=llm,
    )
    return result


def test_sarif_results_carry_per_result_evidence_tier() -> None:
    from agent.audit_sarif import sarif_document

    doc = sarif_document(_tiered_result(llm=False))
    tiers = [
        (r["ruleId"], r.get("properties", {}).get("mumei:evidence_tier"))
        for r in doc["runs"][0]["results"]
    ]
    assert all(tier is not None for _, tier in tiers)


def test_sarif_llm_lane_solver_rows_never_show_as_verified() -> None:
    """The SARIF negative control: a consumer filtering on verified defect
    evidence must never see an LLM-lane solver row."""
    from agent.audit_sarif import sarif_document

    doc = sarif_document(_tiered_result(llm=True))
    violation_rows = [
        r for r in doc["runs"][0]["results"]
        if r["ruleId"] == "mumei.audit/verification-violation"
    ]
    tiers = {r["properties"]["mumei:evidence_tier"] for r in violation_rows}
    assert "llm_hypothesis" in tiers
    # native-replay executes the real code, so it stays verified even here —
    # but the solver row must not join it.
    assert tiers == {"llm_hypothesis", "verified_defect_evidence"}
    solver_row = next(r for r in violation_rows if "counterexample" in r["message"]["text"])
    assert solver_row["properties"]["mumei:evidence_tier"] == "llm_hypothesis"


def test_sarif_channel_tier_mapping_matches_findings_projection() -> None:
    from agent.audit_sarif import sarif_document

    doc = sarif_document(_tiered_result(llm=False))
    by_rule = {}
    for r in doc["runs"][0]["results"]:
        by_rule.setdefault(r["ruleId"], set()).add(
            r["properties"]["mumei:evidence_tier"]
        )
    assert by_rule["mumei.audit/cross-validation-gap"] == {"spec_quality"}
    assert by_rule["mumei.audit/trusted-atom"] == {"spec_quality"}
    assert by_rule["mumei.audit/audit-error"] == {"environment"}
    assert by_rule["mumei.audit/spec-health"] == {"spec_quality", "unsupported_extraction"}


def test_sarif_run_properties_aggregate_tier_counts() -> None:
    from agent.audit_sarif import sarif_document

    doc = sarif_document(_tiered_result(llm=True))
    counts = doc["runs"][0]["properties"]["mumei:evidence_tier_counts"]
    assert counts["llm_hypothesis"] == 1
    assert counts["verified_defect_evidence"] == 1
    assert counts["environment"] == 2  # malformed-extraction + timeout
    assert counts["unsupported_extraction"] == 1
    assert counts["spec_quality"] == 3  # weak spec + gap + trusted atom
    assert sum(counts.values()) == len(doc["runs"][0]["results"])


def test_sarif_tier_does_not_alter_fingerprints_or_levels() -> None:
    """Tier metadata is additive: the same message in either lane must keep
    identical partialFingerprints and levels so baseline/dedup semantics
    are undisturbed."""
    from agent.audit_sarif import sarif_document

    det = sarif_document(_tiered_result(llm=False))["runs"][0]["results"]
    llm = sarif_document(_tiered_result(llm=True))["runs"][0]["results"]
    key = lambda r: (r["ruleId"], r["message"]["text"])
    det_map = {key(r): r for r in det}
    llm_map = {key(r): r for r in llm}
    assert det_map.keys() == llm_map.keys()
    for k in det_map:
        assert (
            det_map[k]["partialFingerprints"] == llm_map[k]["partialFingerprints"]
        )
        assert det_map[k]["level"] == llm_map[k]["level"]


def test_sarif_verification_violation_rule_documents_tier_span() -> None:
    from agent.audit_sarif import sarif_document

    doc = sarif_document(_tiered_result(llm=False))
    rules = {r["id"]: r for r in doc["runs"][0]["tool"]["driver"]["rules"]}
    assert "mumei:tier_note" in rules["mumei.audit/verification-violation"]["properties"]


def test_sarif_directory_results_keep_per_file_llm_provenance() -> None:
    """In a directory audit each file's extraction provenance decides its
    own solver-row tiers — aggregation must not flatten lane provenance."""
    from agent.audit_models import AuditDirectoryResult, AuditResult
    from agent.audit_sarif import sarif_document

    llm_file = _tiered_result(llm=True)
    det_file = AuditResult(
        success=False,
        source_file="src/y.py",
        language="python",
        spec_extracted=True,
        verification_violations=["counterexample {'y': 2}"],
        spec_extraction_llm=False,
    )
    directory = AuditDirectoryResult(
        success=False,
        source_dir="src",
        language="python",
        file_results=[llm_file, det_file],
    )

    doc = sarif_document(directory)
    rows = [
        r for r in doc["runs"][0]["results"]
        if r["ruleId"] == "mumei.audit/verification-violation"
    ]
    y_row = next(r for r in rows if "'y': 2" in r["message"]["text"])
    x_row = next(r for r in rows if "'x': 1" in r["message"]["text"])
    assert y_row["properties"]["mumei:evidence_tier"] == "verified_defect_evidence"
    assert x_row["properties"]["mumei:evidence_tier"] == "llm_hypothesis"

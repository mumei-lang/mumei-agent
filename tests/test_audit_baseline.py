"""Contract tests for audit baselines and fail-on policy."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.audit import build_parser, main
from agent.audit_baseline import apply_baseline, load_baseline, write_baseline
from agent.audit_models import AuditDirectoryResult, AuditResult
from agent.audit_reporting import _aggregate_directory_fixed_keys, _finalize_audit_result
from agent.audit_sarif import audit_exit_code, sarif_document


def _init_git_repo(path: Path, message: str) -> None:
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", message],
        cwd=path,
        check=True,
        capture_output=True,
    )


def _result(**overrides):
    values = {
        "success": False,
        "source_file": "src/example.py",
        "language": "python",
        "spec_extracted": True,
        "verification_status": "refuted",
        "verification_violations": ["body-port: counterexample x=0"],
    }
    values.update(overrides)
    return _finalize_audit_result(AuditResult(**values))


def test_write_and_load_baseline_roundtrip_is_deterministic(tmp_path: Path) -> None:
    result = _result()
    first = tmp_path / "baseline.json"
    second = tmp_path / "baseline-again.json"

    write_baseline(result, first)
    write_baseline(result, second)

    assert first.read_text(encoding="utf-8") == second.read_text(encoding="utf-8")
    payload = json.loads(first.read_text(encoding="utf-8"))
    assert payload["version"] == "mumei.audit-baseline/v1"
    assert payload["fingerprints"] == [result.findings[0]["fingerprint"]]
    assert load_baseline(first) == {result.findings[0]["fingerprint"]}


def test_invalid_baseline_schema_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    path.write_text('{"version":"wrong","fingerprints":[]}', encoding="utf-8")

    with pytest.raises(ValueError, match="unsupported schema"):
        load_baseline(path)


def test_baseline_suppresses_matching_finding_for_default_refuted_policy() -> None:
    result = _result()
    fingerprint = result.findings[0]["fingerprint"]

    assert audit_exit_code(result) == 1
    apply_baseline(result, {fingerprint})

    assert result.findings[0]["baseline"] == "suppressed"
    assert audit_exit_code(result) == 0


@pytest.mark.parametrize(
    ("message", "legacy_basis"),
    [
        ("mumei verify failed", "deterministic-static-analysis"),
        ("mumei verify failed: status=unknown, failed=1", "deterministic-static-analysis"),
        ("  MuMeI\tverify failed : status=unknown, failed=1", "deterministic-static-analysis"),
        ("mumei verify failed: status=refuted, failed=1", "z3"),
    ],
)
@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_baseline_from_before_solver_notice_reclassification_still_suppresses(
    message: str, legacy_basis: str, directory: bool, tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    source_dir = tmp_path / "src"
    source_file = source_dir / "payment.py"
    file_result = _result(source_file=str(source_file), verification_violations=[message])
    result = file_result
    if directory:
        result = AuditDirectoryResult(
            success=False, source_dir=str(source_dir), language="python", file_results=[file_result],
        )
        _aggregate_directory_fixed_keys(result)
    legacy_source_key = source_file.name if directory else "src/payment.py"
    legacy_fingerprint = hashlib.sha256(
        f"code\0{legacy_basis}\0{message}\0{legacy_source_key}\0None".encode()
    ).hexdigest()

    assert result.findings[0]["verification_basis"] == "z3"
    assert audit_exit_code(result) == 1
    assert apply_baseline(result, {legacy_fingerprint}) == 1
    assert audit_exit_code(result) == 0
    sarif_row = sarif_document(result)["runs"][0]["results"][0]
    assert sarif_row["baselineState"] == "unchanged"


def test_fail_on_high_confidence_ignores_medium_body_port_but_not_native_replay() -> None:
    medium = _result()
    high = _result(
        verification_violations=["native-replay: withdraw violates contract"],
    )

    assert medium.findings[0]["confidence"] == "medium"
    assert audit_exit_code(medium, fail_on="high-confidence") == 0
    assert high.findings[0]["confidence"] == "high"
    assert audit_exit_code(high, fail_on="high-confidence") == 1


def test_fail_on_never_does_not_hide_operational_errors() -> None:
    result = _result(errors=["mumei verify did not produce a verification report"])

    assert audit_exit_code(result, fail_on="never") == 2


def test_fail_on_error_includes_error_level_findings() -> None:
    result = _result()

    assert audit_exit_code(result, fail_on="error") == 1


def test_cli_writes_baseline_then_suppresses_matching_finding(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    baseline = tmp_path / "audit-baseline.json"
    result = _result(source_file=str(source))
    args = build_parser().parse_args([
        "--code-file", str(source),
        "--language", "python",
        "--format", "json",
        "--write-baseline", str(baseline),
    ])

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        main(args)

    assert baseline.exists()
    capsys.readouterr()
    args = build_parser().parse_args([
        "--code-file", str(source),
        "--language", "python",
        "--format", "json",
        "--baseline", str(baseline),
    ])
    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        main(args)

    output = json.loads(capsys.readouterr().out)
    assert output["findings"][0]["baseline"] == "suppressed"


def test_cli_rejects_write_baseline_over_audit_input(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    args = build_parser().parse_args([
        "--code-file", str(source),
        "--language", "python",
        "--write-baseline", str(source),
    ])

    with pytest.raises(SystemExit) as excinfo:
        main(args)

    assert excinfo.value.code == 2
    assert source.read_text(encoding="utf-8") == "def withdraw():\n    pass\n"


def test_cli_rejects_invalid_baseline_before_running_pipeline(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    baseline = tmp_path / "bad.json"
    baseline.write_text("not-json", encoding="utf-8")
    args = build_parser().parse_args([
        "--code-file", str(source),
        "--language", "python",
        "--baseline", str(baseline),
    ])

    with patch("agent.audit.AuditPipeline") as pipeline_cls, pytest.raises(SystemExit) as excinfo:
        main(args)

    assert excinfo.value.code == 2
    pipeline_cls.return_value.audit_file.assert_not_called()

def test_sarif_marks_suppressed_and_new_findings_with_baseline_state() -> None:
    from agent.audit_sarif import sarif_document

    result = _result()
    suppressed = result.findings[0]["fingerprint"]
    apply_baseline(result, {suppressed})
    rows = sarif_document(result)["runs"][0]["results"]
    assert rows[0]["baselineState"] == "unchanged"
    # baselineState alone does not suppress the alert in code scanning; the
    # SARIF suppressions array carries the machine-readable record.
    assert rows[0]["suppressions"] == [
        {
            "kind": "external",
            "status": "accepted",
            "justification": (
                "Pre-existing finding adopted into the audit baseline "
                "at baseline creation; not a new regression."
            ),
        }
    ]

    apply_baseline(result, set())
    rows = sarif_document(result)["runs"][0]["results"]
    assert rows[0]["baselineState"] == "new"
    # Non-suppressed rows are unaffected: no suppressions key at all.
    assert "suppressions" not in rows[0]

def test_python_module_dispatch_uses_fail_on_policy(monkeypatch) -> None:
    result = _result()

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "agent",
                "audit",
                "--code-file", "payment.py",
                "--language", "python",
                "--fail-on", "high-confidence",
            ],
        )
        import agent.__main__ as agent_main

        with pytest.raises(SystemExit) as excinfo:
            agent_main.main()

    assert excinfo.value.code == 0

def test_sarif_baseline_state_distinguishes_same_message_in_different_files() -> None:
    from agent.audit_reporting import _aggregate_directory_fixed_keys
    from agent.audit_sarif import sarif_document
    from agent.audit_models import AuditDirectoryResult

    directory = AuditDirectoryResult(
        success=True,
        source_dir="src",
        language="mixed",
        trusted_atoms=[
            {"file": "a/spec.mm", "atom": "withdraw", "line": 3},
            {"file": "b/spec.mm", "atom": "withdraw", "line": 3},
        ],
    )
    _aggregate_directory_fixed_keys(directory)
    first, second = directory.findings
    apply_baseline(directory, {first["fingerprint"]})

    rows = sarif_document(directory)["runs"][0]["results"]

    assert rows[0]["baselineState"] == "unchanged"
    assert rows[1]["baselineState"] == "new"


def test_cli_rejects_write_baseline_over_uppercase_source_in_directory(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source = source_dir / "Calc.PY"
    source.write_text("def calc():\n    pass\n", encoding="utf-8")
    args = build_parser().parse_args([
        "--code-file", str(source_dir),
        "--language", "python",
        "--write-baseline", str(source),
    ])

    with pytest.raises(SystemExit) as excinfo:
        main(args)

    assert excinfo.value.code == 2
    assert source.read_text(encoding="utf-8") == "def calc():\n    pass\n"


def test_cli_rejects_baseline_input_overwritten_by_report_outputs(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"version":"mumei.audit-baseline/v1","fingerprints":[]}', encoding="utf-8")
    for output_flag in ("--output", "--sarif-output"):
        args = build_parser().parse_args([
            "--code-file", str(source),
            "--language", "python",
            "--baseline", str(baseline),
            output_flag, str(baseline),
        ])

        with pytest.raises(SystemExit) as excinfo:
            main(args)

        assert excinfo.value.code == 2
        assert baseline.read_text(encoding="utf-8").startswith('{"version"')


def test_cli_rejects_write_baseline_over_summary_inputs(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    for flag in ("--summaries-manifest-map", "--summary-plan-histories"):
        input_path = tmp_path / f"{flag[2:]}.json"
        input_path.write_text("{}", encoding="utf-8")
        args = build_parser().parse_args([
            "--code-file", str(source),
            "--language", "python",
            "--enable-summaries",
            "--enable-summary-plan",
            flag, str(input_path),
            "--write-baseline", str(input_path),
        ])

        with pytest.raises(SystemExit) as excinfo:
            main(args)

        assert excinfo.value.code == 2
        assert input_path.read_text(encoding="utf-8") == "{}"


def test_directory_fingerprints_distinguish_independent_nested_checkouts(tmp_path: Path) -> None:
    from agent.audit_models import AuditDirectoryResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    root = tmp_path / "scan-root"
    files = []
    for repo in ("repo-one", "repo-two"):
        checkout = root / repo
        (checkout / ".git").mkdir(parents=True)
        target = checkout / "src" / "payment.py"
        target.parent.mkdir()
        target.write_text("def withdraw():\n    pass\n", encoding="utf-8")
        files.append(
            _result(
                source_file=str(target),
                verification_violations=["body-port: counterexample x=0"],
            )
        )
    directory = AuditDirectoryResult(
        success=False,
        source_dir=str(root),
        language="python",
        file_results=files,
    )

    _aggregate_directory_fixed_keys(directory)

    assert directory.findings[0]["fingerprint"] != directory.findings[1]["fingerprint"]


def test_exit_code_preserves_raw_refuted_signal_before_findings_exist() -> None:
    result = AuditResult(
        success=False,
        source_file="src/example.py",
        language="python",
        spec_extracted=True,
        verification_status="unverifiable",
        verification_violations=["body-port: counterexample x=0"],
    )

    assert not result.findings
    assert audit_exit_code(result) == 1


def test_cli_skips_baseline_write_when_audit_has_operational_errors(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    baseline = tmp_path / "audit-baseline.json"
    result = _result(source_file=str(source), errors=["mumei verify did not produce a verification report"])
    args = build_parser().parse_args([
        "--code-file", str(source),
        "--language", "python",
        "--write-baseline", str(baseline),
    ])

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        main(args)

    assert not baseline.exists()
    assert "baseline output skipped" in capsys.readouterr().err


def test_directory_trusted_atom_fingerprints_distinguish_independent_checkouts(tmp_path: Path) -> None:
    from agent.audit_models import AuditDirectoryResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    root = tmp_path / "scan-root"
    for repo in ("repo-one", "repo-two"):
        (root / repo / ".git").mkdir(parents=True)
    directory = AuditDirectoryResult(
        success=True,
        source_dir=str(root),
        language="mixed",
        trusted_atoms=[
            {"file": "repo-one/specs/payment.mm", "atom": "withdraw", "line": 3},
            {"file": "repo-two/specs/payment.mm", "atom": "withdraw", "line": 3},
        ],
    )

    _aggregate_directory_fixed_keys(directory)

    assert len(directory.findings) == 2
    assert directory.findings[0]["fingerprint"] != directory.findings[1]["fingerprint"]


def test_directory_fingerprints_change_when_audit_root_changes(tmp_path: Path, monkeypatch) -> None:
    from agent.audit_models import AuditDirectoryResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    results = []
    for root_name in ("src", "other"):
        root = tmp_path / root_name
        root.mkdir(parents=True)
        target = root / "payment.py"
        target.write_text("def withdraw():\n    pass\n", encoding="utf-8")
        directory = AuditDirectoryResult(
            success=False,
            source_dir=str(root),
            language="python",
            file_results=[_result(source_file=str(target))],
        )
        _aggregate_directory_fixed_keys(directory)
        results.append(directory.findings[0]["fingerprint"])

    assert results[0] != results[1]


def test_directory_fingerprint_stable_when_invoked_from_checkout_subdirectory(tmp_path: Path, monkeypatch) -> None:
    from agent.audit_models import AuditDirectoryResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    checkout = tmp_path / "checkout"
    target = checkout / "src" / "payment.py"
    target.parent.mkdir(parents=True)
    (checkout / ".git").mkdir()
    target.write_text("def withdraw():\n    pass\n", encoding="utf-8")

    fingerprints = []
    for cwd, audit_root in ((checkout, "src"), (checkout / "src", ".")):
        monkeypatch.chdir(cwd)
        directory = AuditDirectoryResult(
            success=False,
            source_dir=audit_root,
            language="python",
            file_results=[_result(source_file=str(target))],
        )
        _aggregate_directory_fixed_keys(directory)
        fingerprints.append(directory.findings[0]["fingerprint"])

    assert fingerprints[0] == fingerprints[1]

def test_directory_fingerprint_stable_when_checkout_directory_is_renamed(tmp_path: Path) -> None:
    from agent.audit_models import AuditDirectoryResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    first = tmp_path / "checkout-one"
    first.mkdir()
    _init_git_repo(first, "same-repository")
    second = tmp_path / "renamed-checkout"
    shutil.copytree(first, second)

    fingerprints = []
    for checkout in (first, second):
        target = checkout / "src" / "payment.py"
        target.parent.mkdir(exist_ok=True)
        target.write_text("def withdraw():\n    pass\n", encoding="utf-8")
        directory = AuditDirectoryResult(
            success=False,
            source_dir=str(checkout),
            language="python",
            file_results=[_result(source_file=str(target))],
        )
        _aggregate_directory_fixed_keys(directory)
        fingerprints.append(directory.findings[0]["fingerprint"])

    assert fingerprints[0] == fingerprints[1]


def test_directory_fingerprint_uses_symlink_input_path_not_external_target(tmp_path: Path) -> None:
    from agent.audit_models import AuditDirectoryResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    checkout = tmp_path / "checkout"
    external = tmp_path / "external-checkout"
    for root in (checkout, external):
        (root / ".git").mkdir(parents=True)
        target = root / "src" / "payment.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def withdraw():\n    pass\n", encoding="utf-8")
    link = checkout / "linked-payment.py"
    link.symlink_to(external / "src" / "payment.py")

    directory = AuditDirectoryResult(
        success=False,
        source_dir=str(checkout),
        language="python",
        file_results=[
            _result(source_file=str(checkout / "src" / "payment.py")),
            _result(source_file=str(link)),
        ],
    )
    _aggregate_directory_fixed_keys(directory)

    assert directory.findings[0]["fingerprint"] != directory.findings[1]["fingerprint"]


def test_high_confidence_policy_catches_unchecked_calls() -> None:
    result = _result(
        verification_status="unverifiable",
        verification_violations=[
            "Solidity function `payFee` discards the success flag of a low-level value call"
        ],
    )

    assert audit_exit_code(result, fail_on="high-confidence") == 1
    assert audit_exit_code(result, fail_on="never") == 0


def test_high_confidence_policy_catches_strong_insecure_randomness_only() -> None:
    high = _result(
        verification_status="unverifiable",
        verification_violations=[
            "Python function `make_share_token` generates credential material with direct weak randomness at line 25"
        ],
    )
    medium = _result(
        verification_status="unverifiable",
        verification_violations=[
            "TypeScript function `generateCode` generates a lookup capability with direct weak randomness at line 36"
        ],
    )

    assert audit_exit_code(high, fail_on="high-confidence") == 1
    assert audit_exit_code(medium, fail_on="high-confidence") == 0

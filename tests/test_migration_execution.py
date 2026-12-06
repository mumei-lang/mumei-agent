from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import jsonschema

from agent.audit import AuditPipeline, build_parser, main
from agent.audit_models import AuditResult
from agent.audit_reporting import _finalize_audit_result
from agent.migration_execution import SCHEMA, _is_credential_name, build_migration_execution, migration_output_key


class FakeVerifyClient:
    def __init__(self, *, success: bool = True, write_proof: bool = True) -> None:
        self.success = success
        self.write_proof = write_proof
        self.calls = []

    def verify(self, source_path, report_dir=None, extra_args=None, spec_code_mapping=None, collect_decidable_metrics=False):
        self.calls.append({"source_path": source_path, "report_dir": report_dir, "extra_args": extra_args})
        if self.write_proof and "--output" in (extra_args or []):
            Path(extra_args[extra_args.index("--output") + 1]).write_text('{"proof":"fake"}\n', encoding="utf-8")
        if report_dir:
            (Path(report_dir) / "report.sarif").write_text('{"version":"2.1.0","runs":[]}\n', encoding="utf-8")
        return {
            "success": self.success,
            "report": {"status": "success" if self.success else "refuted", "message": "fake verifier"},
            "stdout": "{}",
            "stderr": "",
        }


def _result(source: Path, hints: list[dict], **overrides) -> AuditResult:
    values = {
        "success": False,
        "source_file": str(source),
        "language": "python",
        "spec_extracted": True,
        "verification_status": "unverifiable",
        "migration_hints": hints,
        "finding_counts": {"code": 1, "spec": 0, "errors": 0},
    }
    values.update(overrides)
    return AuditResult(**values)


def _hint(name: str, skeleton: str | None = None) -> dict:
    return {
        "function_name": name,
        "priority": "high",
        "reason": f"{name} violates the extracted contract",
        "skeleton": skeleton
        if skeleton is not None
        else f"atom {name}(x: i64) -> i64 {{\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {{\n        x\n    }}\n}}",
        "next_step": "review generated migration",
    }


def test_migration_execution_records_acceptance_evidence_and_boundary(tmp_path: Path) -> None:
    source = tmp_path / "ledger.py"
    source.write_text("def divide(total: int, count: int) -> int:\n    return total // count\n", encoding="utf-8")
    result = _result(
        source,
        [_hint("divide")],
        native_replays=[{"function": "divide", "input": {"total": 1, "count": 0}, "verdict": "violates", "reason": "division by zero"}],
    )
    output = tmp_path / "execution.json"
    client = FakeVerifyClient()

    report = build_migration_execution(result, output_path=output, mumei_client=client)

    assert report["schema"] == SCHEMA
    schema = json.loads((Path(__file__).parents[1] / "schema" / "migration-execution.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(report, schema)
    assert output.exists()
    assert json.loads(output.read_text(encoding="utf-8"))["schema"] == SCHEMA
    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "ready_for_human_review"
    assert candidate["review_required"] is True
    assert candidate["source_provenance"]["sha256"]
    assert candidate["generated_mm"]["sha256"]
    assert candidate["extracted_contract"]["requires"] == ["x >= 0"]
    assert candidate["extracted_contract"]["ensures"] == ["result >= 0"]
    verification = candidate["verification"]
    assert verification["status"] == "success"
    assert verification["contract_proved"] is True
    assert verification["proof_certificate"]["written"] is True
    assert verification["proof_certificate"]["sha256"]
    assert verification["sarif"]["written"] is True
    assert verification["sarif"]["sha256"]
    assert client.calls[0]["source_path"].endswith(".mm")
    assert candidate["unbound_audit_diagnostics"]["status"] == "available"
    assert candidate["unbound_audit_diagnostics"]["entries"][0]["outcome"] == "violates"
    assert candidate["unbound_audit_diagnostics"]["binding"]["status"] == "not_bound_to_generated_mm"
    assert candidate["unbound_audit_diagnostics"]["binding"]["generated_mm_sha256"] is None
    provenance = candidate["contract_provenance"]
    assert provenance["original_skeleton_sha256"] == provenance["final_sha256"]
    assert provenance["content_changed"] is False
    assert provenance["contract_clauses_changed"] is False
    assert provenance["final_sha256"] == candidate["generated_mm"]["sha256"]
    boundary = "\n".join(report["evidence_boundary"])
    assert "not proof that host-language code implements the same behavior" in boundary
    assert "diagnostic evidence only" in candidate["unbound_audit_diagnostics"]["semantics"]
    assert report["summary"]["ready_for_human_review"] == 1


def test_migration_execution_keeps_weak_contracts_and_missing_proof_as_blockers(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    weak = "atom withdraw() -> i64 {\n    requires: true;\n    ensures: true;\n    body: { 0 }\n}"
    report = build_migration_execution(
        _result(source, [_hint("withdraw", weak)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(write_proof=False),
    )

    candidate = report["candidates"][0]
    assert candidate["verification"]["status"] == "success"
    assert candidate["verification"]["contract_proved"] is True
    assert candidate["execution_state"] == "blocked"
    assert "generated skeleton has weak true/true contracts" in candidate["evidence_blockers"]
    assert "proof certificate was not written" in candidate["evidence_blockers"]
    assert candidate["operational_errors"] == []


def test_migration_execution_distinguishes_operational_verifier_failure(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")

    class BrokenClient:
        def verify(self, *args, **kwargs):
            raise RuntimeError("verifier transport failed")

    report = build_migration_execution(
        _result(source, [_hint("withdraw")]),
        output_path=tmp_path / "execution.json",
        mumei_client=BrokenClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "operational_error"
    assert candidate["verification"]["status"] == "operational_error"
    assert candidate["operational_errors"] == ["RuntimeError"]
    assert not any("verification status" in str(item) for item in candidate["evidence_blockers"])


def test_migration_execution_explicit_selection_and_healed_content(tmp_path: Path) -> None:
    source = tmp_path / "ledger.py"
    source.write_text("def divide() -> int:\n    pass\n\ndef other() -> int:\n    pass\n", encoding="utf-8")
    healed = tmp_path / "divide.mm"
    healed_text = "atom divide(x: i64) -> i64 {\n    requires: x > 0;\n    ensures: result >= 0;\n    body: { x }\n}"
    healed.write_text(healed_text + "\n", encoding="utf-8")
    result = _result(source, [_hint("divide"), _hint("other")], healed_files=[str(healed)])

    report = build_migration_execution(
        result,
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
        selected_functions=["divide", "missing"],
    )

    assert [item["function_name"] for item in report["candidates"]] == ["divide"]
    assert report["selection"]["missing_requested_functions"] == ["missing"]
    candidate = report["candidates"][0]
    assert candidate["generated_mm"]["origin"] == "healed_file"
    assert candidate["generated_mm"]["healed_source_path"] == str(healed)
    written = Path(candidate["generated_mm"]["path"]).read_text(encoding="utf-8")
    assert written == healed_text + "\n"
    assert candidate["heal"]["attempted"] is True
    assert len(result.migration_hints) == 2


def test_cli_requires_auto_migrate_for_migration_execution(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    args = build_parser().parse_args(
        [
            "--code-file", str(source),
            "--language", "python",
            "--migration-execution-output", str(tmp_path / "execution.json"),
        ]
    )

    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2


def test_cli_execution_output_enables_existing_heal_flow_and_adds_next_step(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    output = tmp_path / "execution.json"
    result = _finalize_audit_result(_result(source, [_hint("withdraw")]))
    execution_report = {"summary": {"ready_for_human_review": 0, "blocked": 1, "operational_error": 0}}

    with patch("agent.audit.AuditPipeline") as pipeline_cls, patch("agent.audit.build_migration_execution", return_value=execution_report) as build:
        pipeline_cls.return_value.audit_file.return_value = result
        args = build_parser().parse_args(
            [
                "--code-file", str(source),
                "--language", "python",
                "--format", "json",
                "--auto-migrate",
                "--migration-function", "withdraw",
                "--migration-execution-output", str(output),
            ]
        )
        returned = main(args)

    assert returned is result
    assert pipeline_cls.return_value.audit_file.call_args.kwargs["auto_heal"] is True
    assert pipeline_cls.return_value.audit_file.call_args.kwargs["migration_heal_functions"] == ["withdraw"]
    build.assert_called_once()
    assert build.call_args.kwargs["output_path"] == output
    assert build.call_args.kwargs["selected_functions"] == ["withdraw"]
    assert build.call_args.kwargs["heal_attempted"] is True
    assert result.next_steps[-1]["migration_execution_report"] == str(output)
    assert "migration_hints" in result.report or result.report == ""


def test_cli_rejects_migration_execution_output_conflicts(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    for conflict in (str(source), str(tmp_path / "audit.json"), str(tmp_path / "audit.sarif")):
        args = build_parser().parse_args(
            [
                "--code-file", str(source),
                "--language", "python",
                "--auto-migrate",
                "--output", str(tmp_path / "audit.json"),
                "--sarif-output", str(tmp_path / "audit.sarif"),
                "--migration-execution-output", conflict,
            ]
        )
        with pytest.raises(SystemExit) as exc:
            main(args)
        assert exc.value.code == 2
        assert "--migration-execution-output must not overwrite" in capsys.readouterr().err


def test_cli_rejects_migration_function_without_execution_output(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    args = build_parser().parse_args(
        [
            "--code-file", str(source),
            "--language", "python",
            "--auto-migrate",
            "--migration-function", "withdraw",
        ]
    )

    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2


def test_commented_trusted_atom_text_is_not_a_contract_blocker(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    skeleton = (
        "atom withdraw() -> i64 {\n"
        "    requires: true;\n"
        "    ensures: result == 0;\n"
        "    // trusted atom documented_only() -> i64\n"
        "    body: { 0 }\n"
        "}"
    )

    report = build_migration_execution(
        _result(source, [_hint("withdraw", skeleton)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["extracted_contract"]["trusted_atom_declarations"] == []
    assert not any("trusted atoms" in str(item) for item in candidate["evidence_blockers"])


def test_directory_candidates_keep_per_file_provenance(tmp_path: Path) -> None:
    from agent.audit_models import AuditDirectoryResult

    first = tmp_path / "src" / "first.py"
    second = tmp_path / "src" / "second.py"
    first.parent.mkdir()
    first.write_text("def same():\n    return 1\n", encoding="utf-8")
    second.write_text("def same():\n    return 2\n", encoding="utf-8")
    first_hint = _hint("same")
    second_hint = _hint("same")
    first_result = _result(first, [first_hint])
    second_result = _result(second, [second_hint])
    directory = AuditDirectoryResult(
        success=False,
        source_dir=str(first.parent),
        language="python",
        file_results=[first_result, second_result],
        verification_status="unverifiable",
        migration_hints=[first_hint, second_hint],
    )

    report = build_migration_execution(
        directory,
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    provenance = [item["source_provenance"] for item in report["candidates"]]
    assert [item["path"] for item in provenance] == [str(first), str(second)]
    assert len({item["sha256"] for item in provenance}) == 2


def test_healed_contract_replaces_weak_skeleton_blocker(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    weak = "atom withdraw() -> i64 {\n    requires: true;\n    ensures: true;\n    body: { 0 }\n}"
    strong = "atom withdraw(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: { x }\n}"
    healed = tmp_path / "withdraw.mm"
    healed.write_text(strong, encoding="utf-8")

    report = build_migration_execution(
        _result(source, [_hint("withdraw", weak)], healed_files=[str(healed)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["extracted_contract"]["weak_true_contract"] is False
    assert not any("weak true/true" in str(item) for item in candidate["evidence_blockers"])
    provenance = candidate["contract_provenance"]
    assert provenance["original_requires"] == ["true"]
    assert provenance["final_requires"] == ["x >= 0"]
    assert provenance["content_changed"] is True
    assert provenance["contract_clauses_changed"] is True


def test_empty_verifier_report_is_operational_even_with_zero_exit(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")

    class EmptyReportClient(FakeVerifyClient):
        def verify(self, *args, **kwargs):
            super().verify(*args, **kwargs)
            return {"success": True, "report": {}, "stdout": "", "stderr": ""}

    report = build_migration_execution(
        _result(source, [_hint("withdraw")]),
        output_path=tmp_path / "execution.json",
        mumei_client=EmptyReportClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "operational_error"
    assert candidate["verification"]["operational_error"] == "VerifierOutputUnavailable"
    assert candidate["verification"]["contract_proved"] is not True


def test_heal_migration_hints_respects_selected_functions(tmp_path: Path) -> None:
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    pipeline._run_heal_loop = lambda target: None
    hints = [_hint("withdraw"), _hint("deposit")]

    healed, errors = pipeline._heal_migration_hints(hints, tmp_path / "source.py", selected_functions=["withdraw"])

    assert errors == []
    assert len(healed) == 1
    assert Path(healed[0]).parent == tmp_path
    assert Path(healed[0]).name.startswith("withdraw-")
    assert Path(healed[0]).suffix == ".mm"
    assert not list(tmp_path.glob("deposit*.mm"))



def test_string_literals_in_contracts_are_redacted_and_not_reparsed(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    secret = "requires: injected; hello;world"
    original = f'atom withdraw() -> i64 {{\n    requires: password == "{secret}";\n    ensures: result >= 0;\n    body: {{ 0 }}\n}}'

    report = build_migration_execution(
        _result(source, [_hint("withdraw", original)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    provenance = candidate["contract_provenance"]
    assert provenance["original_requires"] == ['password == "<redacted>"']
    assert len(provenance["original_requires"]) == 1
    assert candidate["extracted_contract"]["string_literals_redacted"] is True
    assert candidate["execution_state"] == "blocked"
    assert secret not in json.dumps(report)


def test_migration_output_never_overwrites_existing_mm(tmp_path: Path) -> None:
    existing = tmp_path / "withdraw.mm"
    existing.write_text("atom existing() -> i64 { body: { 1 } }\n", encoding="utf-8")
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    pipeline._run_heal_loop = lambda target: None

    healed, errors = pipeline._heal_migration_hints([_hint("withdraw")], tmp_path / "source.py")

    assert errors == []
    assert len(healed) == 1
    assert Path(healed[0]).name.startswith("withdraw-")
    assert Path(healed[0]).name != "withdraw.mm"
    assert existing.read_text(encoding="utf-8") == "atom existing() -> i64 { body: { 1 } }\n"

    keyed_before = sorted(path.name for path in tmp_path.glob("withdraw-*.mm"))
    healed_again, errors_again = pipeline._heal_migration_hints([_hint("withdraw")], tmp_path / "source.py")
    assert errors_again == []
    assert len(healed_again) == 1
    assert healed_again[0] == healed[0]
    assert sorted(path.name for path in tmp_path.glob("withdraw-*.mm")) == keyed_before

    report = build_migration_execution(
        _result(tmp_path / "source.py", [_hint("withdraw")], healed_files=healed_again),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )
    assert report["candidates"][0]["heal"]["healed_file"] == healed[0]


def test_credential_shaped_skeleton_is_not_written_or_copied(tmp_path: Path) -> None:
    secret = "ghp_" + "a" * 30
    skeleton = f'atom withdraw() -> i64 {{\n    requires: token == "{secret}";\n    ensures: result >= 0;\n    body: {{ 0 }}\n}}'
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path / "heal"
    pipeline._run_heal_loop = lambda target: None

    healed, errors = pipeline._heal_migration_hints([_hint("withdraw", skeleton)], tmp_path / "source.py")

    assert healed == []
    assert errors == ["withdraw: migration skeleton contains sensitive credential-like data"]
    assert not (tmp_path / "heal" / "withdraw.mm").exists()

    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    report = build_migration_execution(
        _result(
            source,
            [_hint("withdraw", skeleton)],
            native_replays=[{"function": "withdraw", "input": {}, "verdict": "violates"}],
        ),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )
    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "blocked"
    assert candidate["generated_mm"]["path"] is None
    assert secret not in json.dumps(report)
    assert candidate["unbound_audit_diagnostics"]["status"] == "available"
    assert not list(Path(report["artifact_paths"]["generated_artifacts"]).glob("*.mm"))


def test_heal_errors_are_attributed_per_file_and_paths_are_redacted(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    absolute_error = f"{tmp_path}/withdraw.mm: proof failed"
    report = build_migration_execution(
        _result(source, [_hint("withdraw")], heal_errors=[absolute_error]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "blocked"
    assert "heal completed with errors" in candidate["evidence_blockers"]
    assert candidate["heal"]["errors"] == ["<path>: proof failed"]
    assert str(tmp_path) not in json.dumps(candidate["heal"])


def test_ambiguous_same_named_healed_files_are_not_bound(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def same() -> int:\n    pass\n", encoding="utf-8")
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    first = first_dir / "same.mm"
    second = second_dir / "same.mm"
    first.write_text("atom same() -> i64 { body: { 1 } }\n", encoding="utf-8")
    second.write_text("atom same() -> i64 { body: { 2 } }\n", encoding="utf-8")

    report = build_migration_execution(
        _result(source, [_hint("same")], healed_files=[str(first), str(second)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["heal"]["healed_file"] is None
    assert candidate["generated_mm"]["origin"] == "generated_skeleton"


def test_unqualified_diagnostic_does_not_match_qualified_candidate(tmp_path: Path) -> None:
    source = tmp_path / "service.py"
    source.write_text("class Service:\n    def check(self) -> int:\n        pass\n", encoding="utf-8")
    result = _result(
        source,
        [_hint("Service.check"), _hint("check")],
        native_replays=[
            {"function": "check", "input": {}, "verdict": "violates"},
            {"function": "Service.check", "input": {}, "verdict": "consistent"},
        ],
    )

    report = build_migration_execution(result, output_path=tmp_path / "execution.json", mumei_client=FakeVerifyClient())

    entries = report["candidates"][0]["unbound_audit_diagnostics"]["entries"]
    assert [entry["outcome"] for entry in entries] == ["consistent"]


def test_output_stem_collision_still_writes_report(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    output = tmp_path / "review.migration-execution"

    report = build_migration_execution(
        _result(source, [_hint("withdraw")]),
        output_path=output,
        mumei_client=FakeVerifyClient(),
    )

    assert output.is_file()
    assert Path(report["artifact_paths"]["generated_artifacts"]).is_dir()
    assert report["artifact_paths"]["generated_artifacts"] != str(output)


@pytest.mark.integration
def test_real_mumei_verify_writes_proof_and_sarif(tmp_path: Path) -> None:
    binary = os.environ.get("MUMEI_BIN", "")
    if not binary or not Path(binary).is_absolute() or not Path(binary).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    from agent.mumei_client import create_mumei_client

    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    report = build_migration_execution(
        _result(source, [_hint("withdraw")]),
        output_path=tmp_path / "execution.json",
        mumei_client=create_mumei_client(binary),
    )

    verification = report["candidates"][0]["verification"]
    assert verification["contract_proved"] is True
    assert verification["proof_certificate"]["written"] is True
    assert verification["proof_certificate"]["sha256"]
    assert verification["sarif"]["written"] is True
    assert verification["sarif"]["sha256"]


def test_directory_heal_errors_stay_attached_to_file_candidate(tmp_path: Path) -> None:
    from agent.audit_models import AuditDirectoryResult

    source = tmp_path / "src" / "payment.py"
    source.parent.mkdir()
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    hint = _hint("withdraw")
    file_result = _result(source, [hint], heal_errors=["withdraw.mm: proof still failing"])
    directory = AuditDirectoryResult(
        success=False,
        source_dir=str(source.parent),
        language="python",
        file_results=[file_result],
        verification_status="unverifiable",
        migration_hints=[hint],
        heal_errors=[f"payment.py: {file_result.heal_errors[0]}"],
    )

    report = build_migration_execution(directory, output_path=tmp_path / "execution.json", mumei_client=FakeVerifyClient())

    candidate = report["candidates"][0]
    assert candidate["heal"]["errors"] == ["withdraw.mm: proof still failing"]
    assert "heal completed with errors" in candidate["evidence_blockers"]
    assert candidate["execution_state"] == "blocked"


def test_unique_unqualified_diagnostic_matches_qualified_method(tmp_path: Path) -> None:
    source = tmp_path / "service.py"
    source.write_text("class Ledger:\n    def debit(self) -> int:\n        pass\n", encoding="utf-8")
    result = _result(
        source,
        [_hint("Ledger.debit")],
        native_replays=[{"function": "debit", "input": {}, "verdict": "consistent"}],
    )

    report = build_migration_execution(result, output_path=tmp_path / "execution.json", mumei_client=FakeVerifyClient())

    entries = report["candidates"][0]["unbound_audit_diagnostics"]["entries"]
    assert [entry["outcome"] for entry in entries] == ["consistent"]


def test_keyed_healed_output_binds_to_generated_mm(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    existing = tmp_path / "withdraw.mm"
    existing.write_text("atom existing() -> i64 { body: { 1 } }\n", encoding="utf-8")
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    pipeline._run_heal_loop = lambda target: None
    hint = _hint("withdraw")
    healed, errors = pipeline._heal_migration_hints([hint], source)

    assert errors == []
    report = build_migration_execution(
        _result(source, [hint], healed_files=healed),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["heal"]["healed_file"] == healed[0]
    assert candidate["generated_mm"]["origin"] == "healed_file"
    assert candidate["generated_mm"]["healed_source_path"] == healed[0]


def test_same_named_directory_candidates_bind_their_own_keyed_healing(tmp_path: Path) -> None:
    from agent.audit_models import AuditDirectoryResult

    source_dir = tmp_path / "src"
    output_dir = tmp_path / "heal"
    source_dir.mkdir()
    first = source_dir / "first.py"
    second = source_dir / "second.py"
    first.write_text("def same():\n    return 1\n", encoding="utf-8")
    second.write_text("def same():\n    return 2\n", encoding="utf-8")
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = output_dir
    pipeline._run_heal_loop = lambda target: None
    hint = _hint("same")
    first_healed, first_errors = pipeline._heal_migration_hints([hint], first)
    second_healed, second_errors = pipeline._heal_migration_hints([hint], second)
    assert first_errors == second_errors == []
    assert first_healed != second_healed

    first_result = _result(first, [hint], healed_files=first_healed)
    second_result = _result(second, [hint], healed_files=second_healed)
    directory = AuditDirectoryResult(
        success=False,
        source_dir=str(source_dir),
        language="python",
        file_results=[first_result, second_result],
        verification_status="unverifiable",
        migration_hints=[hint, hint],
        healed_files=first_healed + second_healed,
    )

    report = build_migration_execution(directory, output_path=tmp_path / "execution.json", mumei_client=FakeVerifyClient())

    assert [candidate["heal"]["healed_file"] for candidate in report["candidates"]] == [first_healed[0], second_healed[0]]
    assert all(candidate["generated_mm"]["origin"] == "healed_file" for candidate in report["candidates"])


@pytest.mark.integration
def test_real_mumei_cli_audit_writes_migration_execution(tmp_path: Path) -> None:
    binary = os.environ.get("MUMEI_BIN", "")
    if not binary or not Path(binary).is_absolute() or not Path(binary).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    source = tmp_path / "payment.py"
    source.write_text("def divide(total: int, count: int) -> int:\n    return total // count\n", encoding="utf-8")
    audit_output = tmp_path / "audit.json"
    execution_output = tmp_path / "execution.json"
    env = os.environ.copy()
    env["LLM_API_KEY"] = ""
    env["OPENAI_API_KEY"] = ""
    env["MUMEI_BIN"] = binary
    repo = str(Path(__file__).parents[1])
    env["PYTHONPATH"] = repo + os.pathsep + env.get("PYTHONPATH", "")

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "audit",
            "--code-file",
            str(source),
            "--language",
            "python",
            "--format",
            "json",
            "--auto-migrate",
            "--migration-function",
            "divide",
            "--migration-execution-output",
            str(execution_output),
            "--output",
            str(audit_output),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    # The audit exits 1 because the source has real evidence against it
    # (division-by-zero) — that is the documented ``audit_exit_code``
    # classification, independent of migration progress.
    assert completed.returncode == 1, completed.stderr
    assert "[Step 3/3] Running self-healing loop" in completed.stderr
    audit = json.loads(audit_output.read_text(encoding="utf-8"))
    assert len(audit["migration_hints"]) == 1
    assert audit["next_steps"][-1]["migration_execution_report"] == str(execution_output)
    report = json.loads(execution_output.read_text(encoding="utf-8"))
    assert report["selection"]["requested_functions"] == ["divide"]
    assert len(report["candidates"]) == 1
    candidate = report["candidates"][0]
    assert candidate["heal"]["attempted"] is True
    # The generated skeleton verifies on the first pass, so the heal loop
    # never needs the LLM and completes without errors even with no API key
    # (client construction is lazy). Execution is ready for review rather
    # than blocked.
    assert candidate["heal"]["errors"] == []
    assert "heal completed with errors" not in candidate["evidence_blockers"]
    assert candidate["execution_state"] == "ready_for_human_review"
    assert candidate["verification"]["contract_proved"] is True
    assert candidate["verification"]["proof_certificate"]["written"] is True
    assert candidate["verification"]["sarif"]["written"] is True
    assert Path(candidate["generated_mm"]["path"]).is_file()


def test_rerun_reuses_identical_output_and_suffixes_healed_divergence(tmp_path: Path) -> None:
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    source = tmp_path / "source.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    hint = _hint("withdraw")
    def mutate(target: Path) -> None:
        marker = "copy" if target.stem.endswith("-1") else "base"
        target.write_text(target.read_text(encoding="utf-8") + f"// {marker}\n", encoding="utf-8")

    pipeline._run_heal_loop = mutate
    first, first_errors = pipeline._heal_migration_hints([hint], source)
    first_content = Path(first[0]).read_text(encoding="utf-8")
    diverged, diverged_errors = pipeline._heal_migration_hints([hint], source)
    assert first_errors == diverged_errors == []
    assert diverged[0] != first[0]
    assert Path(diverged[0]).name.endswith("-1.mm")
    assert Path(first[0]).read_text(encoding="utf-8") == first_content


def test_non_secret_string_literals_are_preserved_and_not_blocked(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    skeleton = 'atom withdraw() -> i64 {\n    requires: mode == "admin";\n    ensures: result >= 0;\n    body: { 0 }\n}'

    report = build_migration_execution(
        _result(source, [_hint("withdraw", skeleton)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "ready_for_human_review"
    assert candidate["extracted_contract"]["requires"] == ['mode == "admin"']
    assert candidate["extracted_contract"]["string_literals_present"] is True
    assert candidate["extracted_contract"]["string_literals_redacted"] is False
    assert Path(candidate["generated_mm"]["path"]).is_file()


def test_keyed_heal_error_is_bound_to_candidate(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    hint = _hint("withdraw")
    key = migration_output_key(source, hint["skeleton"])
    error = f"withdraw-{key}.mm: LLM unavailable"

    report = build_migration_execution(
        _result(source, [hint], heal_errors=[error]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["heal"]["errors"] == [error]
    assert "heal completed with errors" in candidate["evidence_blockers"]
    assert candidate["execution_state"] == "blocked"


def test_non_utf8_existing_output_does_not_break_retry_naming(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    hint = _hint("withdraw")
    key = migration_output_key(source, hint["skeleton"])
    (tmp_path / f"withdraw-{key}.mm").write_bytes(b"\xff\xfe\x00")
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    pipeline._run_heal_loop = lambda target: None

    healed, errors = pipeline._heal_migration_hints([hint], source)

    assert errors == []
    assert len(healed) == 1
    assert Path(healed[0]).name.endswith("-1.mm")



def test_parenthesized_credential_literals_are_redacted_and_blocked(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    secret = "plain-password-value"
    expressions = [
        f'password == ("{secret}")',
        f'(password) == "{secret}"',
        f'("{secret}") == password',
        f'"{secret}" == (password)',
        f'!(password == "{secret}")',
        f'check(password == "{secret}")',
    ]
    for expression in expressions:
        skeleton = f'atom withdraw() -> i64 {{\n    requires: {expression};\n    ensures: result >= 0;\n    body: {{ 0 }}\n}}'
        report = build_migration_execution(
            _result(source, [_hint("withdraw", skeleton)]),
            output_path=tmp_path / "execution.json",
            mumei_client=FakeVerifyClient(),
        )
        candidate = report["candidates"][0]
        assert candidate["execution_state"] == "blocked"
        assert "<redacted>" in candidate["extracted_contract"]["requires"][0]
        assert secret not in json.dumps(report)


def test_failed_heal_does_not_accumulate_duplicate_skeletons(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path

    def fail(target: Path) -> None:
        Path(str(target) + ".bak").write_text("backup", encoding="utf-8")
        raise RuntimeError("LLM unavailable")

    pipeline._run_heal_loop = fail
    for _ in range(2):
        healed, errors = pipeline._heal_migration_hints([_hint("withdraw")], source)
        assert healed == []
        assert len(errors) == 1
    assert not list(tmp_path.glob("withdraw-*.mm"))
    assert not list(tmp_path.glob("*.bak"))



def test_string_content_ending_in_credential_assignment_text_is_not_blocked(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    skeleton = 'atom withdraw() -> i64 {\n    requires: mode == "token=";\n    ensures: message == "hello";\n    body: { 0 }\n}'

    report = build_migration_execution(
        _result(source, [_hint("withdraw", skeleton)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "ready_for_human_review"
    assert candidate["extracted_contract"]["requires"] == ['mode == "token="']
    assert candidate["extracted_contract"]["ensures"] == ['message == "hello"']
    assert candidate["extracted_contract"]["string_literals_redacted"] is False



def test_credential_like_function_argument_is_not_a_direct_comparison(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    skeleton = 'atom withdraw() -> i64 {\n    requires: classify(token_kind) == "public";\n    ensures: result >= 0;\n    body: { 0 }\n}'

    report = build_migration_execution(
        _result(source, [_hint("withdraw", skeleton)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "ready_for_human_review"
    assert candidate["extracted_contract"]["requires"] == ['classify(token_kind) == "public"']
    assert candidate["extracted_contract"]["string_literals_redacted"] is False



def test_credential_namespace_values_are_redacted_conservatively(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    secret = "nested-credential-value"
    skeleton = f'atom withdraw() -> i64 {{\n    requires: credentials.value == "{secret}";\n    ensures: result >= 0;\n    body: {{ 0 }}\n}}'

    report = build_migration_execution(
        _result(source, [_hint("withdraw", skeleton)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "blocked"
    assert "<redacted>" in candidate["extracted_contract"]["requires"][0]
    assert secret not in json.dumps(report)


def test_existing_backup_marks_migration_target_as_occupied(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    hint = _hint("withdraw")
    key = migration_output_key(source, hint["skeleton"])
    backup = tmp_path / f"withdraw-{key}.mm.bak"
    backup.write_text("pre-existing backup", encoding="utf-8")
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    pipeline._run_heal_loop = lambda target: None

    healed, errors = pipeline._heal_migration_hints([hint], source)

    assert errors == []
    assert Path(healed[0]).name.endswith("-1.mm")
    assert backup.read_text(encoding="utf-8") == "pre-existing backup"



def test_long_function_names_keep_backup_probe_within_filename_limits(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("def long_function():\n    pass\n", encoding="utf-8")
    long_name = "withdraw_" + "x" * 240
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    pipeline._run_heal_loop = lambda target: None

    healed, errors = pipeline._heal_migration_hints([_hint(long_name)], source)

    assert errors == []
    assert len(Path(healed[0]).name + ".bak") <= 255
    healed_again, errors_again = pipeline._heal_migration_hints([_hint(long_name)], source)
    assert errors_again == []
    assert healed_again == healed


def test_long_private_function_binds_truncated_healed_output(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("def private():\n    pass\n", encoding="utf-8")
    long_name = "_" + "private" + "x" * 240
    pipeline = object.__new__(AuditPipeline)
    pipeline.heal_output_dir = tmp_path
    pipeline._run_heal_loop = lambda target: None
    healed, errors = pipeline._heal_migration_hints([_hint(long_name)], source)
    assert errors == []

    report = build_migration_execution(
        _result(source, [_hint(long_name)], healed_files=healed),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )
    assert report["candidates"][0]["heal"]["healed_file"] == healed[0]


def test_author_name_public_label_is_not_credential_like(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    skeleton = 'atom withdraw() -> i64 {\n    requires: author.name == "editor" and tokenizer == "gpt2" and secretary.role == "editor";\n    ensures: result >= 0;\n    body: { 0 }\n}'
    report = build_migration_execution(
        _result(source, [_hint("withdraw", skeleton)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )
    candidate = report["candidates"][0]
    assert candidate["execution_state"] == "ready_for_human_review"
    assert candidate["extracted_contract"]["string_literals_redacted"] is False


def test_credential_name_compound_boundaries() -> None:
    positive = ["secretaccesskey", "ACCESSTOKENVALUE", "tokenvalue", "apikey", "private_key", "sessionkey", "signingkey", "dbpassword2", "access_key", "accesstoken2", "token2", "oauth2.signing.key", "webhooktoken", "colortoken2"]
    negative = ["author", "tokenizer", "secretary", "authorization", "monkey", "publickey", "oauth2", "access.key_format"]
    assert all(_is_credential_name(value) for value in positive)
    assert not any(_is_credential_name(value) for value in negative)


def test_uppercase_credential_constants_are_redacted_and_blocked(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    secret = "uppercase-secret"
    for expression in [f'PASSWORD == "{secret}"', f'AUTH_TOKEN == "{secret}"', f'accesstoken == "{secret}"', f'tokenvalue == "{secret}"', f'ACCESSTOKENVALUE == "{secret}"', f'secretaccesskey == "{secret}"']:
        skeleton = f'atom withdraw() -> i64 {{\n    requires: {expression};\n    ensures: result >= 0;\n    body: {{ 0 }}\n}}'
        report = build_migration_execution(_result(source, [_hint("withdraw", skeleton)]), output_path=tmp_path / "execution.json", mumei_client=FakeVerifyClient())
        assert report["candidates"][0]["execution_state"] == "blocked"
        assert secret not in json.dumps(report)
        assert report["candidates"][0]["generated_mm"]["path"] is None
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert secret not in (tmp_path / "execution.json").read_text(encoding="utf-8")


class ErosionResultClient(FakeVerifyClient):
    def __init__(self, erosion_result):
        super().__init__()
        self.erosion_result = erosion_result
        self.erosion_calls = []

    def erosion_check(self, candidate_path, baseline_path):
        self.erosion_calls.append((candidate_path, baseline_path))
        return self.erosion_result


def _healed_variant(tmp_path: Path, text: str) -> Path:
    healed = tmp_path / "withdraw.mm"
    healed.write_text(text, encoding="utf-8")
    return healed


def test_contract_erosion_pass_is_recorded_as_tool_provenance(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    healed = _healed_variant(
        tmp_path,
        "atom withdraw(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: { x + 0 }\n}\n",
    )
    client = ErosionResultClient({
        "returncode": 0,
        "report": {"status": "pass", "atoms": [{"name": "withdraw", "status": "preserved"}]},
        "stderr": "",
    })

    report = build_migration_execution(
        _result(source, [_hint("withdraw")], healed_files=[str(healed)]),
        output_path=tmp_path / "execution.json",
        mumei_client=client,
    )

    erosion = report["candidates"][0]["contract_erosion"]
    assert erosion["status"] == "passed"
    assert erosion["checked"] is True
    assert erosion["summary"] == "contract erosion check passed"
    assert erosion["atoms"] == [{"name": "withdraw", "status": "preserved"}]
    assert len(client.erosion_calls) == 1
    assert report["candidates"][0]["execution_state"] == "ready_for_human_review"


def test_contract_erosion_failure_records_minimal_atoms_without_counterexamples(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    healed = _healed_variant(
        tmp_path,
        "atom withdraw(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: { x + 0 }\n}\n",
    )
    client = ErosionResultClient({
        "returncode": 1,
        "report": {
            "status": "fail",
            "atoms": [{
                "name": "withdraw",
                "status": "post_weakened",
                "detail": "counterexample detail must not be copied",
                "counterexample": {"x": "secret-shaped-input"},
            }],
        },
        "stderr": "detailed compiler output must not be copied",
    })

    report = build_migration_execution(
        _result(source, [_hint("withdraw")], healed_files=[str(healed)]),
        output_path=tmp_path / "execution.json",
        mumei_client=client,
    )

    erosion = report["candidates"][0]["contract_erosion"]
    assert erosion["status"] == "failed"
    assert erosion["eroded_atom_count"] == 1
    assert erosion["atoms"] == [{"name": "withdraw", "status": "post_weakened"}]
    serialized = json.dumps(report)
    assert "counterexample detail must not be copied" not in serialized
    assert "secret-shaped-input" not in serialized
    assert "detailed compiler output must not be copied" not in serialized
    assert report["candidates"][0]["execution_state"] == "ready_for_human_review"


@pytest.mark.parametrize(
    ("erosion_result", "expected"),
    [
        ({"returncode": 2, "report": None, "stderr": "unrecognized subcommand"}, "unavailable"),
        ({"returncode": 0, "report": None, "stderr": ""}, "malformed"),
        ({"returncode": 1, "report": {"status": "fail", "atoms": [{"name": "withdraw", "status": "inconclusive"}]}, "stderr": ""}, "inconclusive"),
    ],
)
def test_contract_erosion_not_checked_or_inconclusive_is_explicit(tmp_path: Path, erosion_result, expected) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    healed = _healed_variant(
        tmp_path,
        "atom withdraw(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: { x + 0 }\n}\n",
    )

    report = build_migration_execution(
        _result(source, [_hint("withdraw")], healed_files=[str(healed)]),
        output_path=tmp_path / "execution.json",
        mumei_client=ErosionResultClient(erosion_result),
    )

    erosion = report["candidates"][0]["contract_erosion"]
    assert erosion["status"] == expected
    assert erosion["checked"] is (expected == "inconclusive")
    assert report["candidates"][0]["execution_state"] == "ready_for_human_review"


def test_contract_erosion_no_change_is_explicit_skip(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")

    report = build_migration_execution(
        _result(source, [_hint("withdraw")]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    erosion = report["candidates"][0]["contract_erosion"]
    assert erosion["status"] == "skipped_no_change"
    assert erosion["checked"] is False
    assert erosion["reason"] == "contract text is unchanged"


def test_contract_clause_delta_is_exact_normalized_conjunct_delta(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    original = (
        "atom withdraw(x: i64) -> i64 {\n"
        "    requires: x >= 0 && x < 10;\n"
        "    ensures: result >= 0 && result <= x;\n"
        "    body: { x }\n}"
    )
    final = (
        "atom withdraw(x: i64) -> i64 {\n"
        "    requires: x >= 0;\n"
        "    ensures: result >= 0;\n"
        "    body: { x }\n}"
    )
    healed = _healed_variant(tmp_path, final)

    report = build_migration_execution(
        _result(source, [_hint("withdraw", original)], healed_files=[str(healed)]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    provenance = report["candidates"][0]["contract_provenance"]
    assert provenance["requires_delta"] == {"added": [], "removed": ["x < 10"]}
    assert provenance["ensures_delta"] == {"added": [], "removed": ["result <= x"]}
    assert "semantically_equivalent" not in json.dumps(provenance)


def test_contract_erosion_key_is_present_in_incremental_partial_writes(tmp_path: Path, monkeypatch) -> None:
    from agent import migration_execution as migration_execution_module

    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    snapshots = []
    real_write = migration_execution_module._write_partial

    def capture_write(path, report):
        snapshots.append(json.loads(json.dumps(report)))
        return real_write(path, report)

    monkeypatch.setattr(migration_execution_module, "_write_partial", capture_write)
    build_migration_execution(
        _result(source, [_hint("withdraw")]),
        output_path=tmp_path / "execution.json",
        mumei_client=FakeVerifyClient(),
    )

    candidate_snapshots = [snapshot["candidates"][0] for snapshot in snapshots if snapshot.get("candidates")]
    assert candidate_snapshots
    assert all("contract_erosion" in candidate for candidate in candidate_snapshots)
    assert candidate_snapshots[0]["contract_erosion"]["status"] == "not_checked"
    assert candidate_snapshots[-1]["contract_erosion"]["status"] == "skipped_no_change"


def test_contract_erosion_provenance_does_not_change_fixed_boundary_or_next_step(tmp_path: Path) -> None:
    from agent.migration_execution import append_execution_next_step

    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    result = _result(source, [_hint("withdraw")])
    output = tmp_path / "execution.json"
    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    assert report["audit"]["verification_status"] == "unverifiable"
    assert len(report["evidence_boundary"]) == 4
    assert not any("proof grade" in item for item in report["evidence_boundary"])
    append_execution_next_step(result, report, output)
    step = result.next_steps[-1]
    assert step["migration_execution_report"] == str(output)
    assert "migration execution evidence" in step["action"]
    assert "contract_erosion" not in step


def test_clause_delta_preserves_string_literal_whitespace_and_mixed_or_boundaries() -> None:
    from agent.migration_execution import _normalized_top_level_conjuncts

    assert _normalized_top_level_conjuncts(['label == "a  b"']) == ['label == "a  b"']
    assert _normalized_top_level_conjuncts(["x >= 0 || y >= 0 && z >= 0"]) == ["x >= 0 || y >= 0 && z >= 0"]
    assert _normalized_top_level_conjuncts(["x >= 0 && z >= 0"]) == ["x >= 0", "z >= 0"]


@pytest.mark.integration
def test_real_mumei_erosion_recheck_is_recorded_for_changed_contract_text(tmp_path: Path) -> None:
    binary = os.environ.get("MUMEI_BIN", "")
    if not binary or not Path(binary).is_absolute() or not Path(binary).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    from agent.mumei_client import create_mumei_client

    source = tmp_path / "payment.py"
    source.write_text("def withdraw() -> int:\n    pass\n", encoding="utf-8")
    healed = tmp_path / "withdraw.mm"
    healed.write_text(
        "atom withdraw(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: { x + 0 }\n}\n",
        encoding="utf-8",
    )

    report = build_migration_execution(
        _result(source, [_hint("withdraw")], healed_files=[str(healed)]),
        output_path=tmp_path / "execution.json",
        mumei_client=create_mumei_client(binary),
    )

    erosion = report["candidates"][0]["contract_erosion"]
    assert erosion["status"] == "passed"
    assert erosion["checked"] is True
    assert erosion["atoms"] == [{"name": "withdraw", "status": "preserved"}]


def test_migration_execution_dedupes_aliases_of_the_same_definition(tmp_path: Path) -> None:
    source = tmp_path / "groups.py"
    source.write_text(
        "class Resolver:\n"
        "    def resolve(self, group: str) -> str:\n"
        "        return group\n",
        encoding="utf-8",
    )
    result = _result(
        source,
        [
            _hint("resolve", "atom resolve(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
            _hint("Resolver.resolve", "atom resolve(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
        ],
    )
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    assert len(report["candidates"]) == 1
    candidate = report["candidates"][0]
    assert candidate["function_name"] == "Resolver.resolve"
    reason = candidate["selection"]["reason"]
    assert "Resolver.resolve violates the extracted contract" in reason
    assert "duplicate hint for `resolve` resolving to the same definition" in reason


def test_migration_execution_keeps_legit_same_leaf_module_function_and_method(tmp_path: Path) -> None:
    source = tmp_path / "both.py"
    source.write_text(
        "def resolve(group: str) -> str:\n"
        "    return group\n"
        "\n"
        "class Resolver:\n"
        "    def resolve(self, group: str) -> str:\n"
        "        return group.upper()\n",
        encoding="utf-8",
    )
    result = _result(
        source,
        [
            _hint("resolve", "atom resolve_a(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
            _hint("Resolver.resolve", "atom resolve_b(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
        ],
    )
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    # The leaf `resolve` is defined twice in the file, so the unqualified hint
    # must not resolve; nothing may be deduplicated on a guess.
    assert len(report["candidates"]) == 2
    assert {c["function_name"] for c in report["candidates"]} == {"resolve", "Resolver.resolve"}


def test_migration_execution_keeps_same_name_methods_in_different_classes(tmp_path: Path) -> None:
    source = tmp_path / "two_classes.py"
    source.write_text(
        "class Alpha:\n"
        "    def run(self) -> int:\n"
        "        return 1\n"
        "\n"
        "class Beta:\n"
        "    def run(self) -> int:\n"
        "        return 2\n",
        encoding="utf-8",
    )
    result = _result(
        source,
        [
            _hint("Alpha.run", "atom run_a(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
            _hint("Beta.run", "atom run_b(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
        ],
    )
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    assert len(report["candidates"]) == 2
    assert {c["function_name"] for c in report["candidates"]} == {"Alpha.run", "Beta.run"}


def test_migration_execution_unresolvable_names_are_never_deduped(tmp_path: Path) -> None:
    source = tmp_path / "simple.py"
    source.write_text("def other(x: int) -> int:\n    return x\n", encoding="utf-8")
    result = _result(
        source,
        [
            _hint("missing_one", "atom m1(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
            _hint("missing_two", "atom m2(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
        ],
    )
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    assert len(report["candidates"]) == 2


def test_migration_execution_keeps_distinct_skeletons_for_the_same_definition(tmp_path: Path) -> None:
    source = tmp_path / "groups.py"
    source.write_text(
        "class Resolver:\n"
        "    def resolve(self, group: str) -> str:\n"
        "        return group\n",
        encoding="utf-8",
    )
    skel_a = "atom resolve(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"
    skel_b = skel_a[:-1]  # one trailing newline removed: distinct skeleton text
    result = _result(
        source,
        [_hint("resolve", skel_a), _hint("Resolver.resolve", skel_b)],
    )
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    # Same definition span, but the skeletons differ by one character: both
    # candidates carry distinct review evidence and must not be merged.
    assert len(report["candidates"]) == 2
    assert {c["function_name"] for c in report["candidates"]} == {"resolve", "Resolver.resolve"}


def test_migration_execution_never_merges_duplicate_qualified_definitions(tmp_path: Path) -> None:
    source = tmp_path / "branched.py"
    source.write_text(
        "cond = True\n"
        "if cond:\n"
        "    class A:\n"
        "        def f(self) -> int:\n"
        "            return 1\n"
        "else:\n"
        "    class A:\n"
        "        def f(self) -> int:\n"
        "            return 2\n",
        encoding="utf-8",
    )
    result = _result(
        source,
        [
            _hint("A.f", "atom af1(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
            _hint("A.f", "atom af1(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"),
        ],
    )
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    # `A.f` is defined twice in the conditional branches, so even identical
    # qualified hints must stay unresolved and unmerged.
    assert len(report["candidates"]) == 2


def test_migration_execution_adds_type_fidelity_blocker_for_unrepresentable_types(tmp_path: Path) -> None:
    source = tmp_path / "env_lookup.py"
    source.write_text(
        "from typing import Mapping\n"
        "def lookup(environment: Mapping[str, str], key: str) -> str:\n"
        "    return environment[key]\n",
        encoding="utf-8",
    )
    result = _result(source, [_hint("lookup")])
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    blockers = report["candidates"][0]["evidence_blockers"]
    fidelity = [b for b in blockers if str(b).startswith("generated skeleton types do not faithfully represent host types:")]
    assert len(fidelity) == 1
    assert "unrepresentable parameter types [environment]" in fidelity[0]
    assert "unannotated" not in fidelity[0]
    assert "unrepresentable return type" not in fidelity[0]


def test_migration_execution_no_type_fidelity_blocker_for_known_types(tmp_path: Path) -> None:
    source = tmp_path / "numeric.py"
    source.write_text(
        "def divide(total: int, count: int) -> float:\n"
        "    return total / count\n",
        encoding="utf-8",
    )
    result = _result(source, [_hint("divide")])
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    blockers = report["candidates"][0]["evidence_blockers"]
    assert not any(str(b).startswith("generated skeleton types") for b in blockers)


def test_migration_execution_distinguishes_unannotated_parameters(tmp_path: Path) -> None:
    source = tmp_path / "mixed.py"
    source.write_text(
        "def f(x, y: list) -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )
    result = _result(source, [_hint("f")])
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    fidelity = [b for b in report["candidates"][0]["evidence_blockers"] if str(b).startswith("generated skeleton types")]
    assert len(fidelity) == 1
    assert "unannotated parameters [x]" in fidelity[0]
    assert "unrepresentable parameter types [y]" in fidelity[0]


def test_migration_execution_no_type_fidelity_blocker_when_unresolvable(tmp_path: Path) -> None:
    source = tmp_path / "other.py"
    source.write_text("def other(x: int) -> int:\n    return x\n", encoding="utf-8")
    result = _result(source, [_hint("missing_func")])
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    blockers = report["candidates"][0]["evidence_blockers"]
    assert not any(str(b).startswith("generated skeleton types") for b in blockers)


def test_migration_execution_type_fidelity_uses_resolved_definition_for_deduped_alias(tmp_path: Path) -> None:
    source = tmp_path / "groups.py"
    source.write_text(
        "class Resolver:\n"
        "    def resolve(self, group: dict) -> str:\n"
        "        return str(group)\n",
        encoding="utf-8",
    )
    skel = "atom resolve(x: i64) -> i64 {\n    requires: x >= 0;\n    ensures: result >= 0;\n    body: {\n        x\n    }\n}"
    result = _result(source, [_hint("resolve", skel), _hint("Resolver.resolve", skel)])
    output = tmp_path / "execution.json"

    report = build_migration_execution(result, output_path=output, mumei_client=FakeVerifyClient())

    assert len(report["candidates"]) == 1
    candidate = report["candidates"][0]
    fidelity = [b for b in candidate["evidence_blockers"] if str(b).startswith("generated skeleton types")]
    assert len(fidelity) == 1
    assert "unrepresentable parameter types [group]" in fidelity[0]
    assert "self" not in fidelity[0]


def test_type_fidelity_list_param_is_representable():
    from agent.migration_execution import _python_definition_type_fidelity

    source = (
        "def average_expense(amounts: list[int]) -> int:\n"
        "    return round(sum(amounts) / len(amounts))\n"
    )
    assert _python_definition_type_fidelity(source, (1, 2)) is None


def test_type_fidelity_unrepresentable_containers_stay_blockers():
    from agent.migration_execution import _python_definition_type_fidelity

    source = (
        "def bad(x: list[dict], y: list, z: list[list[int]]) -> dict:\n"
        "    return {}\n"
    )
    fidelity = _python_definition_type_fidelity(source, (1, 2))
    assert fidelity is not None
    assert fidelity["unrepresentable_params"] == ["x", "y", "z"]
    assert fidelity["return_unrepresentable"] is True


def test_type_fidelity_bytes_param_is_unrepresentable():
    """bytes has no faithful mumei representation (Z3 strings are unicode
    sequences, not byte arrays), so it is a type fidelity blocker."""
    from agent.migration_execution import _python_definition_type_fidelity

    source = "def feed(data: bytes) -> int:\n    return len(data)\n"
    fidelity = _python_definition_type_fidelity(source, (1, 2))
    assert fidelity is not None
    assert fidelity["unrepresentable_params"] == ["data"]


# --- producer-declared edge classification metadata (mumei-agent#1510) ------

from agent.migration_execution import (
    EDGE_CLASS_TAXONOMY_VERSION,
    EDGE_CLASS_VOCABULARY,
    _edge_classification_block,
    validate_edge_classification_metadata,
)


def _build_report(tmp_path: Path, hints: list[dict]) -> dict:
    source = tmp_path / "ledger.py"
    source.write_text("def divide(total: int, count: int) -> int:\n    return total // count\n", encoding="utf-8")
    result = _result(source, hints)
    output = tmp_path / "out.json"
    build_migration_execution(result, output_path=output)
    return json.loads(output.read_text(encoding="utf-8"))


def test_edge_classification_emitted_and_structurally_valid(tmp_path: Path) -> None:
    report = _build_report(tmp_path, [_hint("divide")])
    block = report["edge_classification"]
    assert block["metadata_provenance"] == "producer_declared"
    assert validate_edge_classification_metadata(block) == []
    classes = {edge["class"] for edge in block["edges"]}
    assert classes <= EDGE_CLASS_VOCABULARY
    # honest classes only: nothing claims proof-level or TV strength
    assert "semantic_equality" not in classes
    assert "translation_validation" not in classes
    assert "finite_observation" not in classes
    # the extraction/migration linkage is honest about name-joins
    extraction = next(e for e in block["edges"] if e["edge"] == "extraction_linkage")
    assert extraction["class"] == "assumed_correspondence"


def test_edge_classification_covers_only_described_edges(tmp_path: Path) -> None:
    report = _build_report(tmp_path, [_hint("divide")])
    names = {edge["edge"] for edge in report["edge_classification"]["edges"]}
    assert names == {
        "source_digest_binding",
        "extraction_linkage",
        "migration_output_linkage",
        "skeleton_verification_verdict",
    }


def test_edge_classification_schema_validates_with_and_without_block(tmp_path: Path) -> None:
    report = _build_report(tmp_path, [_hint("divide")])
    schema = json.loads((Path(__file__).parents[1] / "schema" / "migration-execution.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(report, schema)
    # absence remains valid — additive optional field, backward compatible
    del report["edge_classification"]
    jsonschema.validate(report, schema)


def test_schema_version_not_bumped(tmp_path: Path) -> None:
    report = _build_report(tmp_path, [_hint("divide")])
    assert report["schema"] == "mumei.migration-execution/v1"


def test_edge_classification_identical_for_triage_and_defect_candidates(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    defect = _build_report(tmp_path / "a", [_hint("divide")])
    triage_hint = _hint("divide")
    triage_hint["priority"] = "triage"
    triage_hint["reason"] = "suitability-based discovery (recall-oriented migration triage)"
    triage = _build_report(tmp_path / "b", [triage_hint])
    # suitability triage must not weaken or strengthen edge metadata
    assert defect["edge_classification"] == triage["edge_classification"]


def test_edge_classification_unaffected_by_weak_true_true(tmp_path: Path) -> None:
    weak_skeleton = "atom divide(x: i64) -> i64 {\n    requires: true;\n    ensures: true;\n    body: {\n        0\n    }\n}"
    (tmp_path / "s").mkdir()
    (tmp_path / "w").mkdir()
    strong = _build_report(tmp_path / "s", [_hint("divide")])
    weak = _build_report(tmp_path / "w", [_hint("divide", skeleton=weak_skeleton)])
    # weak true/true provenance is never promoted or reclassified by metadata
    assert strong["edge_classification"] == weak["edge_classification"]


def test_validate_rejects_unknown_vocabulary() -> None:
    block = _edge_classification_block()
    block["edges"][0]["class"] = "host_semantic_equivalence"
    problems = validate_edge_classification_metadata(block)
    assert any("outside consumer-pinned vocabulary" in p for p in problems)


def test_validate_rejects_terminal_absence_class_as_positive_claim() -> None:
    block = _edge_classification_block()
    block["edges"][0]["class"] = "not_established"
    problems = validate_edge_classification_metadata(block)
    assert any("terminal absence class" in p for p in problems)


def test_validate_rejects_malformed_metadata() -> None:
    assert validate_edge_classification_metadata("not a dict") != []
    assert validate_edge_classification_metadata({"edges": "notalist"}) != []
    block = _edge_classification_block()
    del block["metadata_provenance"]
    assert validate_edge_classification_metadata(block) != []
    block2 = _edge_classification_block()
    del block2["edges"][0]["basis"]
    assert validate_edge_classification_metadata(block2) != []


def test_taxonomy_version_emitted_and_shape_matches_consumer_pin() -> None:
    # consumer-pilot derives its pin identically from its pinned vocabulary
    # (consumer-taxonomy-sha256 over sorted pipe-joined class strings, first 16 hex)
    import hashlib

    expected = "consumer-taxonomy-sha256:" + hashlib.sha256(
        "|".join(sorted(EDGE_CLASS_VOCABULARY)).encode("utf-8")
    ).hexdigest()[:16]
    assert EDGE_CLASS_TAXONOMY_VERSION == expected
    assert _edge_classification_block()["taxonomy_version"] == expected


def test_taxonomy_version_matches_consumer_pilot_pinned_derivation() -> None:
    # drift pin for the exact 8-class vocabulary both sides share; if the consumer
    # taxonomy changes, this literal breaks and the dependency must be re-tracked
    assert EDGE_CLASS_TAXONOMY_VERSION == "consumer-taxonomy-sha256:3778e500a69f2047"


def test_taxonomy_version_is_content_derived_not_static() -> None:
    # a vocabulary change must change the version — otherwise the pin is decorative
    import hashlib

    widened = sorted(EDGE_CLASS_VOCABULARY | {"hypothetical_new_class"})
    other = "consumer-taxonomy-sha256:" + hashlib.sha256(
        "|".join(widened).encode("utf-8")
    ).hexdigest()[:16]
    assert other != EDGE_CLASS_TAXONOMY_VERSION


def test_validate_rejects_missing_taxonomy_version() -> None:
    block = _edge_classification_block()
    del block["taxonomy_version"]
    problems = validate_edge_classification_metadata(block)
    assert any("taxonomy_version missing" in p for p in problems)


def test_validate_rejects_inconsistent_taxonomy_version() -> None:
    block = _edge_classification_block()
    block["taxonomy_version"] = "consumer-taxonomy-sha256:0000000000000000"
    problems = validate_edge_classification_metadata(block)
    assert any("inconsistent with emitted vocabulary" in p for p in problems)


def test_validate_accepts_real_block_with_version() -> None:
    assert validate_edge_classification_metadata(_edge_classification_block()) == []


def test_vocabulary_matches_consumer_taxonomy_strings() -> None:
    # pinned to mumei-demo/scripts/evidence_edges.py EDGE_CLASSES — drift here
    # means the consumer taxonomy changed and this dependency must be re-tracked
    assert EDGE_CLASS_VOCABULARY == {
        "content_identity",
        "semantic_equality",
        "translation_validation",
        "finite_observation",
        "producer_declared",
        "assumed_correspondence",
        "unsupported",
        "not_established",
    }

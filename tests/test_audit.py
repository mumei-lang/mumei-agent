"""Tests for integrated code audit pipeline."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from tests.evidence_generation_fixtures import synthesize_exact_v1_evidence_certificate
from typing import cast
from unittest.mock import MagicMock, patch

from agent import audit as audit_module
from agent import evidence_check_schedule, mcp_server
from agent.audit import (
    AUDIT_EXTENSION_MAP,
    AUDIT_SCHEMA_KEYS,
    AuditDirectoryResult,
    AuditPipeline,
    AuditResult,
    _build_report,
    _collect_code_files,
    _format_result,
    _load_scheduled_verification,
    build_parser,
    main,
)
from agent.attempt_schedule import MAX_SCHEDULE_ATTEMPTS
from agent.audit_reporting import (
    _finalize_audit_result,
    _finding_counts,
    _finding_counts_text,
    _cross_validation_gap_strings,
    _extract_garbled_operator_clauses,
    _malformed_extraction_issue_strings,
    _spec_health_issue_strings,
    _generate_directory_next_steps,
    _record_underspecified_intent,
    _verification_issue_strings,
    _aggregate_directory_verification_status,
)
from agent.audit_reporting import _verification_status_from_foreign_result
from agent.audit_sarif import audit_exit_code, sarif_document
from agent.code_to_spec import CodeToSpecResult
from agent.config import AgentConfig
from agent.dogfood_triage import triage_directory_result
from agent.mm_migration_advisor import MigrationHint
from agent.report_formatter import format_result_report
from agent.spec_ambiguity import SpecAmbiguity
from agent.strategies.cross_validation_strategy import CrossValidationReport
from agent.strategies.foreign_code_strategy import ForeignCodeVerifier
from agent.strategies.spec_health_strategy import SpecHealthReport
from agent.strategies.spec_health_strategy_helpers import ContradictionInfo

FIXTURES = Path(__file__).parent / "fixtures"
ATTEMPT_PY = shutil.which("python3", path="/usr/bin:/bin") or sys.executable


def _triage_file(
    source_file: str,
    status: str | None,
    *,
    spec_extracted: bool = True,
    errors: list[str] | None = None,
    spec_health_issues: list[str] | None = None,
    skipped_rate_limited: bool = False,
) -> AuditResult:
    return AuditResult(
        success=status == "verified",
        source_file=source_file,
        language="python",
        spec_extracted=spec_extracted,
        verification_status=status,
        errors=errors or [],
        spec_health_issues=spec_health_issues or [],
        skipped_rate_limited=skipped_rate_limited,
    )


def test_cross_validation_gap_strings_keeps_precondition_detail_once() -> None:
    report = CrossValidationReport(
        spec_stronger_than_impl=["adminAuthorized", "other"],
        details=["spec precondition assumed, not enforced, by `adminAuthorized`"],
        _precondition_gap_atoms=["adminAuthorized"],
    )

    assert _cross_validation_gap_strings(report) == [
        "spec stronger than implementation: other",
        "spec precondition assumed, not enforced, by `adminAuthorized`",
    ]
    assert "_precondition_gap_atoms" not in report.to_dict()


def test_cross_validation_gap_strings_does_not_dedupe_lookalike_names() -> None:
    report = CrossValidationReport(
        spec_stronger_than_impl=["normalize", "_normalize"],
        details=["spec precondition assumed, not enforced, by `normalize`"],
        _precondition_gap_atoms=["normalize"],
    )

    assert _cross_validation_gap_strings(report) == [
        "spec stronger than implementation: _normalize",
        "spec precondition assumed, not enforced, by `normalize`",
    ]


def test_dogfood_triage_buckets_verdicts_and_unverifiable_noise() -> None:
    files = [
        _triage_file("refuted.py", "refuted"),
        _triage_file("verified.py", "verified"),
        _triage_file("rate.py", None, errors=["HTTP 429 rate limit"]),
        _triage_file("timeout.py", "unverifiable", errors=["request timed out"]),
        _triage_file(
            "encoding.py",
            None,
            spec_health_issues=["encoding-gap: unsupported expression"],
        ),
        _triage_file(
            "missing.py",
            None,
            spec_extracted=False,
            errors=["No Mumei atoms were extracted"],
        ),
        _triage_file("other.py", "unverifiable", errors=["unexpected failure"]),
    ]

    report = triage_directory_result(
        AuditDirectoryResult(
            success=False,
            source_dir="fixtures",
            language="python",
            file_results=files,
        )
    )

    assert report.human_review == ["refuted.py"]
    assert report.verified == ["verified.py"]
    assert report.unverifiable == {
        "skipped_rate_limited": ["rate.py"],
        "timeout": ["timeout.py"],
        "encoding_gap": ["encoding.py"],
        "no_function_declarations": ["missing.py"],
        "other": ["other.py"],
    }
    assert report.total_files == 7
    assert report.human_review_count == 1
    assert report.verified_count == 1
    assert report.unverifiable_count == 5
    assert report.unverifiable_counts == {
        "skipped_rate_limited": 1,
        "timeout": 1,
        "encoding_gap": 1,
        "no_function_declarations": 1,
        "other": 1,
    }
    assert report.to_dict()["total_files"] == 7


def test_directory_verification_status_keeps_no_runtime_atoms_distinct() -> None:
    result = AuditDirectoryResult(
        success=True,
        source_dir="fixtures",
        language="python",
        file_results=[
            _triage_file("empty.py", "no_runtime_atoms"),
            _triage_file("good.py", "verified"),
        ],
    )

    assert _aggregate_directory_verification_status(result) == "no_runtime_atoms"

    result.file_results.append(_triage_file("unknown.py", "unverifiable"))
    assert _aggregate_directory_verification_status(result) == "unverifiable"


def test_dogfood_triage_rate_limit_has_priority_over_timeout() -> None:
    report = triage_directory_result(
        AuditDirectoryResult(
            success=False,
            source_dir="fixtures",
            language="python",
            file_results=[
                _triage_file(
                    "priority.py",
                    "unverifiable",
                    errors=["429 rate limit; request timed out"],
                )
            ],
            skipped_rate_limited_files=["priority.py"],
        )
    )

    assert report.unverifiable["skipped_rate_limited"] == ["priority.py"]
    assert report.unverifiable["timeout"] == []


def _review_step(action: str, *, priority: str = "medium", command: str = "") -> dict[str, str]:
    return {"priority": priority, "action": action, "command": command}


def _file_result_with_steps(source_file: str, steps: list[dict[str, str]]) -> AuditResult:
    return AuditResult(
        success=True,
        source_file=source_file,
        language="python",
        spec_extracted=True,
        verification_status="verified",
        next_steps=steps,
    )


def test_directory_next_steps_aggregate_only_top_level_underspecified_rows() -> None:
    validate_command = "mumei-agent validate-spec --input <spec> --format human"
    high_step = _review_step(
        "migrate-suggest で .mm スケルトンを生成",
        priority="high",
        command="mumei-agent migrate-suggest --code-file <file> --language <lang> --output generated/mm",
    )
    first_steps = [
        high_step,
        _review_step(
            "underspecified な意図を明文化（推測で補完しない）: alpha.requires, alpha.ensures",
            command=validate_command,
        ),
    ]
    second_steps = [
        high_step.copy(),
        _review_step(
            "underspecified な意図を明文化（推測で補完しない）: beta.requires, beta.ensures, gamma.requires",
            command=validate_command,
        ),
    ]
    files = [
        _file_result_with_steps("a.py", first_steps),
        _file_result_with_steps("b.py", second_steps),
    ]
    before_files = copy.deepcopy(files)

    result = AuditDirectoryResult(success=True, source_dir="src", language="python", file_results=files)
    steps = _generate_directory_next_steps(result)

    aggregate = [step for step in steps if "file_results[].next_steps" in step["action"]]
    assert len(aggregate) == 1
    assert aggregate[0]["priority"] == "medium"
    assert aggregate[0]["command"] == validate_command
    assert aggregate[0]["action"] == (
        "underspecified な意図を明文化（推測で補完しない）: "
        "5件（5グループ） / 2ファイル。完全な対象一覧は file_results[].next_steps を参照"
    )
    assert all("alpha.requires" not in step["action"] and "beta.requires" not in step["action"] for step in steps)
    assert sum(step == high_step for step in steps) == 1
    assert files == before_files


def test_directory_next_steps_no_underspecified_rows_means_no_synthetic_row() -> None:
    files = [
        _file_result_with_steps(
            "a.py",
            [_review_step("validate-spec で仕様の矛盾を修正", command="mumei-agent validate-spec --input <spec> --format human")],
        )
    ]

    steps = _generate_directory_next_steps(
        AuditDirectoryResult(success=True, source_dir="src", language="python", file_results=files)
    )

    assert len(steps) == 1
    assert "file_results[].next_steps" not in steps[0]["action"]
    assert steps[0]["action"] == "validate-spec で仕様の矛盾を修正"


def test_directory_next_steps_missing_requirement_stays_in_cross_validation_gaps() -> None:
    missing = "spec ambiguity (missing_requirement): add.requires — no requirement text mentions this atom. Add it."
    file_result = AuditResult(
        success=True,
        source_file="add.py",
        language="python",
        spec_extracted=True,
        verification_status="unverifiable",
        cross_validation_gaps=[missing],
    )

    steps = _generate_directory_next_steps(
        AuditDirectoryResult(success=True, source_dir="src", language="python", file_results=[file_result])
    )

    assert file_result.cross_validation_gaps == [missing]
    assert file_result.verification_status == "unverifiable"
    assert not any("file_results[].next_steps" in step["action"] for step in steps)
    assert any("欠落要件を追記" in step["action"] for step in steps)
    assert any("validate-spec-to-code" in step["action"] for step in steps)


def test_directory_next_steps_single_file_directory_keeps_file_detail() -> None:
    detail = _review_step(
        "underspecified な意図を明文化（推測で補完しない）: only.requires, only.ensures",
        command="mumei-agent validate-spec --input <spec> --format human",
    )
    file_result = _file_result_with_steps("only.py", [detail])

    steps = _generate_directory_next_steps(
        AuditDirectoryResult(success=True, source_dir="src", language="python", file_results=[file_result])
    )

    assert len(steps) == 1
    assert "2件（2グループ） / 1ファイル" in steps[0]["action"]
    assert "only.requires" not in steps[0]["action"]
    assert file_result.next_steps == [detail]


def test_directory_next_steps_malformed_underspecified_row_stays_visible() -> None:
    malformed = _review_step(
        "underspecified な意図を明文化（推測で補完しない）: ",
        command="mumei-agent validate-spec --input <spec> --format human",
    )
    file_result = _file_result_with_steps("malformed.py", [malformed])

    steps = _generate_directory_next_steps(
        AuditDirectoryResult(success=True, source_dir="src", language="python", file_results=[file_result])
    )

    assert steps == [malformed]
    assert "file_results[].next_steps" not in steps[0]["action"]


def test_record_underspecified_intent_single_file_detail_remains_complete() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)
    ambiguities = [
        SpecAmbiguity(
            classification="underspecified_intent",
            subject="alpha.requires",
            evidence="stated but trivial",
            clarification="state it explicitly",
            affects_contract=True,
        ),
        SpecAmbiguity(
            classification="underspecified_intent",
            subject="alpha.ensures",
            evidence="stated but trivial",
            clarification="state it explicitly",
            affects_contract=True,
        ),
    ]

    _record_underspecified_intent(result, ambiguities)

    assert result.next_steps[-1]["action"].endswith("alpha.requires+ensures")
    assert "file_results[].next_steps" not in result.next_steps[-1]["action"]


def _forge_spec() -> dict[str, object]:
    return {
        "task_id": "audit-payment",
        "target_file": "audit/payment.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "withdraw",
                "inputs": [
                    {"name": "balance", "type": "i64"},
                    {"name": "amount", "type": "i64"},
                ],
                "return_type": "i64",
                "requires": "balance >= amount && amount >= 0",
                "ensures": "result == balance - amount && result >= 0",
            }
        ],
    }


def _healthy_verify(source_path, report_dir=None, extra_args=None, **kwargs):
    if extra_args:
        for index, arg in enumerate(extra_args):
            if arg == "--output" and index + 1 < len(extra_args):
                Path(extra_args[index + 1]).write_text(
                    json.dumps(
                        synthesize_exact_v1_evidence_certificate({
                            "atoms": [
                                {
                                    "name": "withdraw",
                                    "spec_validation_result": {"is_satisfiable": True},
                                    "unused_hypotheses": {
                                        "unused_requires": [],
                                        "unused_invariants": [],
                                        "unused_effect_constraints": [],
                                    },
                                }
                            ]
                        })
                    ),
                    encoding="utf-8",
                )
    return {"success": True, "report": {}, "stdout": "", "stderr": ""}


def _solidity_forge_spec() -> dict[str, object]:
    return {
        "task_id": "audit-add",
        "target_file": "audit/add.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "add",
                "inputs": [
                    {"name": "a", "type": "u64"},
                    {"name": "b", "type": "u64"},
                ],
                "return_type": "u64",
                "requires": "true",
                "ensures": "result == a + b",
            }
        ],
    }


def test_spec_health_lowering_failure_is_an_encoding_gap() -> None:
    report = SpecHealthReport(
        contradictions=[
            ContradictionInfo(
                atom="get_data_and_adjusted_bounds",
                details=(
                    "spec_lowering_failed: failed to lower ensures clause: "
                    "Verification Error: Unknown function: min"
                ),
            )
        ]
    )

    issues = _spec_health_issue_strings(report)

    assert issues == [
        "encoding-gap: get_data_and_adjusted_bounds: "
        "spec_lowering_failed: failed to lower ensures clause: "
        "Verification Error: Unknown function: min"
    ]
    assert not any(issue.startswith("contradiction:") for issue in issues)


def test_spec_health_unsupported_clause_errors_are_encoding_gaps() -> None:
    report = SpecHealthReport(
        contradictions=[
            ContradictionInfo(
                atom="get_data",
                details="spec_lowering_failed: forall() requires exactly 4 arguments",
            ),
            ContradictionInfo(
                atom="check_max_code_size",
                details="spec_lowering_failed: Expected bool for &&",
            ),
            ContradictionInfo(
                atom="opaque",
                details="Skipped unsupported Z3 clause: ensures clause 'opaque()'",
            ),
        ]
    )

    issues = _spec_health_issue_strings(report)

    assert len(issues) == 3
    assert all(issue.startswith("encoding-gap:") for issue in issues)


def test_spec_health_dogfood_string_and_bool_lowering_are_encoding_gaps() -> None:
    """Regression for the develop-audit findings (AUDIT_LOG_2026-06-21).

    The ``directory_path.endsWith('/std/')`` and ``result == true`` clauses that
    older mumei binaries reported as hard lowering failures must be classified as
    ``encoding-gap`` noise, never as genuine spec contradictions.
    """
    report = SpecHealthReport(
        contradictions=[
            ContradictionInfo(
                atom="analyze_metrics",
                details=(
                    "spec_lowering_failed: failed to lower requires clause: "
                    "Verification Error: Unknown function: directory_path.endsWith"
                ),
            ),
            ContradictionInfo(
                atom="generate_markdown_report",
                details="spec_lowering_failed: Expected bool for ==",
            ),
        ]
    )

    issues = _spec_health_issue_strings(report)

    assert len(issues) == 2
    assert all(issue.startswith("encoding-gap:") for issue in issues)
    assert not any(issue.startswith("contradiction:") for issue in issues)


def test_spec_health_genuine_contradiction_remains_a_contradiction() -> None:
    report = SpecHealthReport(
        contradictions=[
            ContradictionInfo(
                atom="impossible_positive",
                details="requires_unsat: x > 0 && x < 0",
            )
        ]
    )

    assert _spec_health_issue_strings(report) == [
        "contradiction: impossible_positive: requires_unsat: x > 0 && x < 0"
    ]


def test_malformed_extraction_detector_flags_dogfood_clause_corruption() -> None:
    spec: dict[str, object] = {
        "atoms": [
            {
                "name": "calc_mem_size_64",
                "requires": "true",
                "ensures": (
                    "overflow == true <= >((offset + length) > "
                    "int(0 xFFFFFFFFFFFFFFFF))"
                ),
            }
        ]
    }

    issues = _malformed_extraction_issue_strings(spec)

    assert len(issues) == 2
    assert all(issue.startswith("malformed-extraction:") for issue in issues)
    assert any("split hexadecimal literal" in issue for issue in issues)
    assert any("garbled comparison operators" in issue for issue in issues)
    assert not any(issue.startswith("contradiction:") for issue in issues)


@pytest.mark.parametrize(
    "clause",
    [
        "balance ==> result >= 0",
        "balance == > result",
        "balance <= > result",
    ],
)
def test_garbled_operator_clause_is_omitted_with_machine_readable_gap(clause: str) -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    original_requires = atoms[0]["requires"]
    atoms[0]["ensures"] = clause

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformed_atoms[0]["requires"] == original_requires
    assert atoms[0]["ensures"] == clause  # input spec is never rewritten in place
    assert len(gaps) == 1
    assert gaps[0]["action"] == "clause_not_extracted"
    assert gaps[0]["clause"] == "ensures"
    assert gaps[0]["operators"]


def test_garbled_operator_helper_preserves_normal_clauses() -> None:
    spec = _forge_spec()

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    assert transformed is spec
    assert gaps == []


def test_garbled_operator_with_split_hex_stays_on_atom_blocking_path() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "x ==> int(0 xFF)"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    assert transformed is spec
    assert gaps == []


def test_malformed_extraction_detector_ignores_valid_clauses() -> None:
    spec: dict[str, object] = {
        "atoms": [
            {
                "name": "valid",
                "requires": "a <= b && p => q",
                "ensures": (
                    "x + y <= 2**64 - 1 && "
                    "result == int(0xFFFFFFFFFFFFFFFF)"
                ),
            }
        ]
    }

    assert _malformed_extraction_issue_strings(spec) == []


def test_malformed_extraction_detector_ignores_bit_shifts() -> None:
    """Bit-shift operators ``<<`` and ``>>`` are valid, not garbled comparisons."""
    from agent.audit_reporting import _malformed_extraction_issue_strings

    spec: dict[str, object] = {
        "atoms": [
            {
                "name": "PowerOf2",
                "requires": "true",
                "ensures": "result == 1 << n",
            }
        ]
    }

    assert _malformed_extraction_issue_strings(spec) == []


def test_audit_malformed_atom_partitioned_emission_verifies_clean_atoms(tmp_path: Path) -> None:
    """Mixed file: the malformed atom is blocked, the clean atom is verified."""
    source = tmp_path / "common.py"
    source.write_text("def calc(offset, length):\n    return 0\n", encoding="utf-8")
    mixed_spec = _forge_spec()
    atoms = cast(list[dict[str, object]], mixed_spec["atoms"])
    second = copy.deepcopy(atoms[0])
    second["name"] = "deposit"
    atoms.append(second)
    atoms[0]["ensures"] = (
        "overflow == true <= >((offset + length) > int(0 xFFFFFFFFFFFFFFFF))"
    )
    bad_name = str(atoms[0].get("name"))
    good_names = {str(atom.get("name")) for atom in atoms[1:]}
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="overflow-safe calculation",
        forge_task_spec=mixed_spec,
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "verification": {
            "success": True,
            "report": {"status": "satisfiable"},
        },
    }
    cross_validator = MagicMock()
    mumei = MagicMock()

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    # Verification lanes run on the clean atoms.
    mumei.verify.assert_called()
    foreign_verifier.verify.assert_called()
    cross_validator.validate_spec_vs_impl.assert_called()

    # Only the malformed atom is blocked; clean atoms are not.
    assert any(
        issue.startswith(f"blocked-function: {bad_name}:")
        for issue in result.spec_health_issues
    )
    assert not any(
        any(issue.startswith(f"blocked-function: {name}:") for name in good_names)
        for issue in result.spec_health_issues
    )

    # Semantics preserved: a file with any unchecked function still cannot
    # pass the audit or be verified.
    assert result.success is False
    assert result.verification_status == "unverifiable"


def test_audit_pipeline_projects_eafp_coverage_row_without_defect_finding(tmp_path: Path) -> None:
    source = tmp_path / "lookup.py"
    source.write_text(
        "def _lookup_environment(environment, key):\n"
        "    try:\n"
        "        return environment[key]\n"
        "    except KeyError:\n"
        "        raise ValueError(key)\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="environment lookup",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(coverage_ratio=1.0)
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert len(result.coverage_limitations) == 3
    assert [row["pattern"] for row in result.coverage_limitations] == [
        "python_eafp_exception_flow",
        "python_mapping_dynamic_keys",
        "python_eafp_exception_flow",
    ]
    assert all(row["classification"] == "coverage_limitation" for row in result.coverage_limitations)
    assert not any("without a bounds contract" in violation for violation in result.verification_violations)

    from agent.audit_findings import build_file_findings

    findings = build_file_findings(result)
    coverage = [finding for finding in findings if finding.get("category") == "coverage"]
    assert len(coverage) == 3
    assert all(row["severity"] == "info" for row in coverage)
    assert all(row["triage_bucket"] == "informational" for row in coverage)


def test_audit_malformed_extraction_is_unverifiable(tmp_path: Path) -> None:
    source = tmp_path / "common.py"
    source.write_text("def calc(offset, length):\n    return 0\n", encoding="utf-8")
    malformed_spec = _forge_spec()
    malformed_atoms = cast(list[dict[str, object]], malformed_spec["atoms"])
    malformed_atoms[0]["ensures"] = (
        "overflow == true <= >((offset + length) > int(0 xFFFFFFFFFFFFFFFF))"
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="overflow-safe calculation",
        forge_task_spec=malformed_spec,
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "verification": {
            "success": True,
            "report": {"status": "satisfiable"},
        },
    }
    cross_validator = MagicMock()
    mumei = MagicMock()

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.success is False
    assert result.verification_status == "unverifiable"
    # Two malformed-extraction diagnostics plus the blocked-function finding
    # for the excluded atom (single-atom file: nothing left to verify).
    assert len(result.spec_health_issues) == 3
    assert sum(
        issue.startswith("malformed-extraction:")
        for issue in result.spec_health_issues
    ) == 2
    assert any(
        issue.startswith("blocked-function: withdraw:")
        for issue in result.spec_health_issues
    )
    assert "malformed-extraction:" in result.report
    assert not any(
        issue.startswith("contradiction:")
        for issue in result.spec_health_issues
    )
    mumei.verify.assert_not_called()
    cross_validator.validate_spec_vs_impl.assert_not_called()


def test_spec_health_non_boolean_lowering_failure_is_an_encoding_gap() -> None:
    report = SpecHealthReport(
        contradictions=[
            ContradictionInfo(
                atom="get_data",
                details=(
                    "spec_not_boolean: ensures clause must lower to boolean "
                    "(unsupported let..in expression)"
                ),
            )
        ]
    )

    issues = _spec_health_issue_strings(report)

    assert issues == [
        "encoding-gap: get_data: "
        "spec_not_boolean: ensures clause must lower to boolean "
        "(unsupported let..in expression)"
    ]
    assert not any(issue.startswith("contradiction:") for issue in issues)


def test_audit_pipeline_reports_solidity_uint256_overflow(tmp_path: Path) -> None:
    source = tmp_path / "Ledger.sol"
    source.write_text(
        "function add(uint256 a, uint256 b) public pure returns (uint256) {\n"
        "    return a + b;\n"
        "}\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="add returns the sum of two uint256 values",
        forge_task_spec=_solidity_forge_spec(),
        detected_language="solidity",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "solidity")

    assert result.language == "solidity"
    assert result.success is False
    assert any(
        "can overflow `a + b`" in violation for violation in result.verification_violations
    )
    assert any(
        "uint256 bounds contract" in violation
        for violation in result.verification_violations
    )
    assert {
        "function_name": "add",
        "counterexample": {"a": 2**256 - 1, "b": 1},
    } in result.counterexample_values


def test_audit_pipeline_reports_solidity_reentrancy(tmp_path: Path) -> None:
    source = tmp_path / "Vulnerable.sol"
    source.write_text(
        (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw and owner management for a vulnerable bank",
        forge_task_spec=_solidity_forge_spec(),
        detected_language="solidity",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "solidity")

    assert result.language == "solidity"
    assert result.success is False
    assert any(
        "may be vulnerable to reentrancy" in violation
        for violation in result.verification_violations
    )
    assert any(
        "Checks-Effects-Interactions" in violation
        for violation in result.verification_violations
    )
    assert any(
        "no access-control guard" in violation
        for violation in result.verification_violations
    )
    assert all("withdrawAll" not in violation for violation in result.verification_violations)
    assert all("getBalance" not in violation for violation in result.verification_violations)
    assert {
        "function_name": "withdraw",
        "counterexample": {
            "reentrancy_trace": [
                "externalCall: msg.sender.call{value: amount}(\"\");",
                "stateWrite: balances[msg.sender]",
            ],
            "guard": "absent",
        },
    } in result.counterexample_values


def test_audit_pipeline_emits_guard_trace_certificate_and_upgrades_via_lean_bridge(
    tmp_path: Path,
) -> None:
    source = tmp_path / "Guarded.sol"
    source.write_text(
        (FIXTURES / "sample_solidity_guarded.sol").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="guarded bank with nonReentrant and manual lock",
        forge_task_spec=_solidity_forge_spec(),
        detected_language="solidity",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "ok"}, "stdout": "{}", "stderr": ""}
    lean_cert = {
        "atoms": [
            {
                "name": "withdraw_guard_trace",
                "z3_check_result": "lean_verified",
                "status": "verified",
            },
            {
                "name": "manualWithdraw_guard_trace",
                "z3_check_result": "lean_verified",
                "status": "verified",
            },
        ]
    }

    with patch("agent.audit.run_lean_bridge_and_merge_proof_cert") as bridge_mock:
        bridge_mock.return_value = (
            {
                "atoms": [
                    {
                        "name": "withdraw_guard_trace",
                        "z3_check_result": "lean_verified",
                        "status": "verified",
                        "translator_ir": {
                            "guard_trace": {
                                "ops": ["lock", "externalCall", "unlock"],
                                "expected_outcome": "safe",
                            }
                        },
                    },
                    {
                        "name": "manualWithdraw_guard_trace",
                        "z3_check_result": "lean_verified",
                        "status": "verified",
                        "translator_ir": {
                            "guard_trace": {
                                "ops": ["lock", "externalCall", "unlock"],
                                "expected_outcome": "safe",
                            }
                        },
                    },
                ]
            },
            {
                "success": True,
                "lean_cert": lean_cert,
                "stdout": "",
                "stderr": "",
            },
        )
        result = AuditPipeline(
            AgentConfig(api_key="test", mumei_lean_repo="/tmp/mumei-lean"),
            code_to_spec_extractor=extractor,
            foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
            cross_validator=cross_validator,
            mumei_client=mumei,
        ).audit_file(source, "solidity", enable_lean_bridge=True)

    bridge_mock.assert_called_once()
    assert result.proof_certificate is not None
    atoms = {atom["name"]: atom for atom in result.proof_certificate["atoms"]}
    assert atoms["withdraw_guard_trace"]["z3_check_result"] == "lean_verified"
    assert atoms["withdraw_guard_trace"]["translator_ir"]["guard_trace"]["ops"] == [
        "lock",
        "externalCall",
        "unlock",
    ]
    assert atoms["manualWithdraw_guard_trace"]["translator_ir"]["guard_trace"]["expected_outcome"] == "safe"
    assert result.lean_bridge is not None
    assert result.lean_bridge["success"] is True


def test_audit_pipeline_emits_access_control_certificate_and_upgrades_via_lean_bridge(
    tmp_path: Path,
) -> None:
    source = tmp_path / "Vulnerable.sol"
    source.write_text(
        (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="vulnerable bank with unguarded setOwner",
        forge_task_spec=_solidity_forge_spec(),
        detected_language="solidity",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    with patch("agent.audit.run_lean_bridge_and_merge_proof_cert") as bridge_mock:
        def _merge(cert, _repo):
            # Assert access-control atoms reached the bridge alongside guard-trace.
            names = {atom["name"] for atom in cert["atoms"]}
            assert "setOwner_access_control" in names
            assert "withdraw_guard_trace" in names
            merged = {
                "atoms": [
                    {
                        "name": atom["name"],
                        "z3_check_result": "lean_verified",
                        "status": "verified",
                        "translator_ir": atom.get("translator_ir", {}),
                    }
                    for atom in cert["atoms"]
                ]
            }
            return merged, {
                "success": True,
                "lean_cert": merged,
                "stdout": "",
                "stderr": "",
            }

        bridge_mock.side_effect = _merge
        result = AuditPipeline(
            AgentConfig(api_key="test", mumei_lean_repo="/tmp/mumei-lean"),
            code_to_spec_extractor=extractor,
            foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
            cross_validator=cross_validator,
            mumei_client=mumei,
        ).audit_file(source, "solidity", enable_lean_bridge=True)

    bridge_mock.assert_called_once()
    assert result.proof_certificate is not None
    atoms = {atom["name"]: atom for atom in result.proof_certificate["atoms"]}
    assert atoms["setOwner_access_control"]["z3_check_result"] == "lean_verified"
    assert atoms["withdrawAll_access_control"]["translator_ir"]["access_control"][
        "expected_outcome"
    ] == "safe"
    assert atoms["withdraw_guard_trace"]["z3_check_result"] == "lean_verified"
    assert result.lean_bridge is not None
    assert result.lean_bridge["success"] is True


def test_audit_pipeline_emits_cei_certificate_and_upgrades_via_lean_bridge(
    tmp_path: Path,
) -> None:
    source = tmp_path / "Vulnerable.sol"
    source.write_text(
        (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="vulnerable bank with CEI-violating withdraw",
        forge_task_spec=_solidity_forge_spec(),
        detected_language="solidity",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    with patch("agent.audit.run_lean_bridge_and_merge_proof_cert") as bridge_mock:
        def _merge(cert, _repo):
            # Assert CEI atoms reached the bridge alongside the other patterns.
            names = {atom["name"] for atom in cert["atoms"]}
            assert "withdraw_cei" in names
            assert "withdraw_guard_trace" in names
            assert "setOwner_access_control" in names
            merged = {
                "atoms": [
                    {
                        "name": atom["name"],
                        "z3_check_result": "lean_verified",
                        "status": "verified",
                        "translator_ir": atom.get("translator_ir", {}),
                    }
                    for atom in cert["atoms"]
                ]
            }
            return merged, {
                "success": True,
                "lean_cert": merged,
                "stdout": "",
                "stderr": "",
            }

        bridge_mock.side_effect = _merge
        result = AuditPipeline(
            AgentConfig(api_key="test", mumei_lean_repo="/tmp/mumei-lean"),
            code_to_spec_extractor=extractor,
            foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
            cross_validator=cross_validator,
            mumei_client=mumei,
        ).audit_file(source, "solidity", enable_lean_bridge=True)

    bridge_mock.assert_called_once()
    assert result.proof_certificate is not None
    atoms = {atom["name"]: atom for atom in result.proof_certificate["atoms"]}
    assert atoms["withdraw_cei"]["z3_check_result"] == "lean_verified"
    assert atoms["withdrawAll_cei"]["translator_ir"]["cei"][
        "expected_outcome"
    ] == "interacted"
    assert atoms["withdraw_guard_trace"]["z3_check_result"] == "lean_verified"
    assert result.lean_bridge is not None
    assert result.lean_bridge["success"] is True


def test_audit_pipeline_reports_python_bug(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount and preserves non-negative balance",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": False,
        "errors": ["balance can go negative (Z3 counterexample: amount=150, balance=100)"],
        "verification": {"success": False, "report": {"status": "failed", "failed": 1}},
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        spec_stronger_than_impl=["withdraw"],
        details=[
            "spec requires balance >= amount, but code allows negative balance"
        ],
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.spec_extracted is True
    assert result.success is False
    assert result.spec_health_issues == []
    assert "balance can go negative" in result.verification_violations[0]
    assert any(
        "spec requires balance >= amount" in gap
        for gap in result.cross_validation_gaps
    )
    assert "verification_violations" in result.report
    assert "next_steps:" in result.report
    assert any(
        step["command"].startswith("mumei-agent migrate-suggest")
        for step in result.next_steps
    )
    assert any(
        step["command"]
        == "mumei-agent validate-spec-to-code --spec <spec> --code <file> --format human"
        for step in result.next_steps
    )


def test_audit_pipeline_marks_verification_status_refuted(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": False,
        "errors": [],
        "verification": {
            "success": False,
            "report": {
                "status": "failed",
                "failed": 1,
                "counterexample": {"balance": 100, "amount": 150},
            },
        },
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.verification_status == "refuted"


def test_audit_verification_status_unverifiable_for_lowering_failure_without_counterexample() -> None:
    result = {
        "success": False,
        "verification": {
            "success": False,
            "report": {
                "status": "trusted",
                "failed": None,
            },
        },
    }

    status = _verification_status_from_foreign_result(
        result,
        counterexample_values=[],
        verification_violations=[
            "mumei verify failed",
            "mumei verify failed: status=trusted, failed=None",
        ],
        spec_health_issues=[
            "contradiction: calc_mem_size_64: spec_lowering_failed: failed to lower ensures clause"
        ],
    )

    assert status == "unverifiable"


def test_verification_issue_strings_omits_trusted_without_failure() -> None:
    """A trusted verify with failed=None is inconclusive, not a violation."""
    result = {
        "success": False,
        "errors": ["mumei verify failed"],
        "verification": {
            "success": False,
            "report": {"status": "trusted", "failed": None, "diagnostics": []},
        },
    }

    assert _verification_issue_strings(result) == []


def test_verification_issue_strings_keeps_real_failure() -> None:
    """A failed atom is a genuine violation and must be reported."""
    result = {
        "success": False,
        "errors": ["mumei verify failed"],
        "verification": {
            "success": False,
            "report": {"status": "refuted", "failed": ["calc_mem_size_64"]},
        },
    }

    issues = _verification_issue_strings(result)
    assert any("status=refuted" in issue for issue in issues)


def test_verification_issue_strings_includes_failed_ensures_clause() -> None:
    result = {
        "success": False,
        "errors": ["mumei verify failed"],
        "verification": {
            "success": False,
            "report": {
                "status": "refuted",
                "failed": ["calc_mem_size_64"],
                "failed_clause": "result > x",
                "failed_clause_label": 'result "must grow"',
            },
        },
    }

    issues = _verification_issue_strings(result)

    failure_index = next(
        index for index, issue in enumerate(issues) if "status=refuted" in issue
    )
    clause_index = next(
        index
        for index, issue in enumerate(issues)
        if issue == 'Violated ensures clause "result \\"must grow\\"": result > x'
    )
    assert clause_index > failure_index


def test_verification_issue_strings_keeps_top_level_counterexample() -> None:
    """A top-level (safety-check) counterexample is a genuine failure even
    when the verify report status is `trusted`, so it must not be suppressed
    as inconclusive."""
    result = {
        "success": False,
        "errors": ["mumei verify failed"],
        "counterexample": {"a": "9223372036854775807", "b": "1"},
        "verification": {
            "success": False,
            "report": {"status": "trusted", "failed": None, "diagnostics": []},
        },
    }

    issues = _verification_issue_strings(result)
    assert issues, "top-level counterexample must not be dropped as inconclusive"
    assert any("mumei verify failed" in issue for issue in issues)


def test_audit_verification_status_refuted_for_counterexample() -> None:
    result = {
        "success": False,
        "verification": {
            "success": False,
            "report": {
                "status": "trusted",
                "failed": None,
            },
        },
    }

    status = _verification_status_from_foreign_result(
        result,
        counterexample_values=[
            {"function_name": "calc_mem_size_64", "counterexample": {"offset": 1}}
        ],
        verification_violations=["mumei verify failed"],
        spec_health_issues=["spec_lowering_failed: failed to lower ensures clause"],
    )

    assert status == "refuted"


def test_audit_verification_status_ignores_counterexample_in_function_name() -> None:
    result = {
        "success": False,
        "verification": {
            "success": True,
            "report": {"status": "verified", "diagnostics": []},
        },
    }

    status = _verification_status_from_foreign_result(
        result,
        counterexample_values=[],
        verification_violations=[
            "Python function `counterexample_helper.token_matches` uses early-exit credential comparison "
            "that may expose a timing side channel"
        ],
    )

    assert status == "verified"


def test_audit_verification_status_preserves_skips_without_verification_failure() -> None:
    result = {
        "success": True,
        "verification": {
            "success": True,
            "report": {
                "status": "satisfiable_with_skips",
                "diagnostics": [
                    "Skipped unsupported Z3 clause: ensures clause 'opaque()'"
                ],
            },
        },
    }

    status = _verification_status_from_foreign_result(
        result,
        counterexample_values=[],
        verification_violations=[],
    )

    assert status == "unverifiable"


def test_audit_verification_status_unverifiable_for_spec_not_boolean() -> None:
    """A spec health issue whose clause could not lower to boolean means the
    atom's spec was not fully encoded — the verdict must not stay ``verified``
    (dogfooding: leanVM xmss hash.rs reported verified with an encoding-gap)."""
    result = {
        "success": True,
        "verification": {
            "success": True,
            "report": {"status": "verified", "diagnostics": []},
        },
    }

    status = _verification_status_from_foreign_result(
        result,
        counterexample_values=[],
        verification_violations=[],
        spec_health_issues=[
            "encoding-gap: tweak_hash: spec_not_boolean: requires clause "
            "'pp is not None' must lower to boolean"
        ],
    )

    assert status == "unverifiable"


def test_audit_verification_status_verified_with_genuine_contradiction_unchanged() -> None:
    """A genuine spec contradiction is not a lowering failure and must not be
    reclassified as inconclusive by the encoding-gap check."""
    result = {
        "success": True,
        "verification": {
            "success": True,
            "report": {"status": "verified", "diagnostics": []},
        },
    }

    status = _verification_status_from_foreign_result(
        result,
        counterexample_values=[],
        verification_violations=[],
        spec_health_issues=["contradiction: withdraw: requires x > 0 and x < 0"],
    )

    assert status == "verified"


def test_audit_verification_status_marker_like_atom_name_stays_verified() -> None:
    """An atom whose *name* equals a lowering marker (e.g. ``spec_not_boolean``)
    with a genuine contradiction must not be misread as an encoding gap —
    only the ``encoding-gap:`` classification prefix counts."""
    result = {
        "success": True,
        "verification": {
            "success": True,
            "report": {"status": "verified", "diagnostics": []},
        },
    }

    status = _verification_status_from_foreign_result(
        result,
        counterexample_values=[],
        verification_violations=[],
        spec_health_issues=[
            "contradiction: spec_not_boolean: requires_unsat: x > 0 && x < 0"
        ],
    )

    assert status == "verified"


def test_audit_pipeline_marks_verification_status_unverifiable_for_skipped_clause(
    tmp_path: Path,
) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": False,
        "errors": ["mumei verify reported a skipped clause"],
        "verification": {
            "success": False,
            "report": {
                "status": "satisfiable_with_skips",
                "diagnostics": [
                    "Skipped unsupported Z3 clause: requires clause 'balance >= amount': Unknown function: is_hex_digit"
                ],
            },
        },
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.verification_status == "unverifiable"


def test_audit_pipeline_marks_verification_status_verified_for_clean_run(
    tmp_path: Path,
) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    if amount > balance:\n"
        "        raise ValueError()\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "errors": [],
        "verification": {
            "success": True,
            "report": {"status": "satisfiable"},
        },
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()

    def verify(source_path, **kwargs):
        if Path(source_path).name == "python_implementation.mm":
            return {"success": True, "report": {"status": "success"}}
        return _healthy_verify(source_path, **kwargs)

    mumei.verify.side_effect = verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.verification_status == "verified"


def test_audit_report_includes_counterexample_values(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": False,
        "errors": [],
        "specs": [{"function_name": "withdraw"}],
        "verification": {
            "success": False,
            "report": {
                "status": "failed",
                "failed": 1,
                "counterexample": {"balance": 100, "amount": 150},
            },
        },
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.counterexample_values == [
        {
            "function_name": "withdraw",
            "counterexample": {"balance": 100, "amount": 150},
        }
    ]
    assert "Z3 Counter-example: balance=100, amount=150" in result.verification_violations
    assert "counterexample_values:" in result.report


@pytest.mark.parametrize(
    ("llm", "tier", "exit_code"),
    [(True, "llm_hypothesis", 0), (False, "verified_defect_evidence", 1)],
    ids=["llm-lane", "deterministic-lane"],
)
@pytest.mark.parametrize("status", ["refuted", "unknown"])
def test_audit_verify_failure_notice_follows_solver_evidence_tier(
    tmp_path: Path, llm: bool, tier: str, exit_code: int, status: str,
) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_mumei = MagicMock()
    foreign_mumei.verify.return_value = {
        "success": False,
        "report": {
            "status": status,
            "failed": 1,
            "counterexample": {"balance": 100, "amount": 150},
        },
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(coverage_ratio=1.0)
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test" if llm else ""),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=ForeignCodeVerifier(mumei_client=foreign_mumei),
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.spec_extraction_llm is llm
    foreign_mumei.verify.assert_called_once()
    assert result.verification_status == "refuted"
    assert not result.errors
    messages = {
        "mumei verify failed",
        f"mumei verify failed: status={status}, failed=1",
        "Z3 Counter-example: balance=100, amount=150",
    }
    assert set(result.verification_violations) == messages

    payload = json.loads(_format_result(result, "json"))
    assert {
        row["message"]: (row["evidence_tier"], row["verification_basis"])
        for row in payload["findings"]
        if row["category"] == "code"
    } == {message: (tier, "z3") for message in messages}
    counts = payload["finding_summary"]["by_tier"]
    assert counts["verified_defect_evidence"] == (0 if llm else len(messages))
    assert counts["llm_hypothesis"] == (len(messages) if llm else 0)

    sarif = sarif_document(result)["runs"][0]
    assert {
        row["message"]["text"]: row["properties"]["mumei:evidence_tier"]
        for row in sarif["results"]
        if row["ruleId"] == "mumei.audit/verification-violation"
    } == dict.fromkeys(messages, tier)

    assert audit_exit_code(result) == exit_code
    assert audit_exit_code(result, fail_on="error") == exit_code
    assert audit_exit_code(result, fail_on="high-confidence") == exit_code
    assert audit_exit_code(result, fail_on="legacy") == 1

    report = format_result_report(result, "human", lang="en")
    lines = report.splitlines()
    for message in messages:
        assert any(line.endswith(f"`{tier}`] {message}") for line in lines)
    if llm:
        assert "`refuted` rests only on LLM hypothesis rows" in report


@pytest.mark.integration
@pytest.mark.parametrize(
    ("body", "status"),
    [
        ("    return balance - amount\n", "refuted"),
        ("    if amount <= balance:\n        raise ValueError()\n    return balance - amount\n", "refuted"),
        ("    if amount > balance:\n        raise ValueError()\n    return balance - amount\n", "verified"),
        ("    return debit(balance, amount)\n", "unverifiable"),
    ],
    ids=["missing-guard", "reversed-guard", "enforced-guard", "unsupported-body"],
)
def test_audit_checks_extracted_postcondition_against_python_body(
    tmp_path: Path, body: str, status: str,
) -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(balance: int, amount: int) -> int:\n" + body, encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="Withdraw amount from balance. Result must be non-negative.",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    result = AuditPipeline(
        AgentConfig(api_key="test", mumei_bin=core),
        code_to_spec_extractor=extractor,
    ).audit_file(source, "python")

    assert result.verification_status == status
    if status == "refuted":
        assert any("withdraw" in issue for issue in result.verification_violations)
        assert result.counterexample_values == [
            {"function_name": "withdraw", "counterexample": {"balance": "0", "amount": "1"}},
        ]
        assert any("migrate-suggest" in step["command"] for step in result.next_steps)
    else:
        assert result.verification_violations == []
        assert result.counterexample_values == []


@pytest.mark.integration
def test_audit_aligns_public_and_private_python_contracts(tmp_path: Path) -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    source = tmp_path / "normalizer.py"
    source.write_text(
        "def normalize(value: int) -> int:\n"
        "    return value\n\n"
        "def _normalize(value: int) -> int:\n"
        "    return -value\n",
        encoding="utf-8",
    )
    spec = {
        "atoms": [
            {
                "name": name,
                "inputs": [{"name": "value", "type": "i64"}],
                "return_type": "i64",
                "requires": "true",
                "ensures": ensures,
            }
            for name, ensures in [
                ("normalize", "result == value"),
                ("_normalize", "result == -value"),
            ]
        ],
    }
    client = MagicMock()
    client.chat.completions.create.return_value.choices[0].message.content = (
        "normalize: requires true; ensures result == value.\n"
        "_normalize: requires true; ensures result == -value."
    )
    config = AgentConfig(api_key="sentinel-test-only", mumei_bin=core, spec_cache_dir="")
    with patch("agent.spec_extractor.extract_spec", return_value=spec):
        result = AuditPipeline(config, client=client).audit_file(source, "python")

    assert result.verification_violations == []
    assert result.verification_status == "verified"
    assert result.cross_validation_gaps == []


@pytest.mark.integration
@pytest.mark.parametrize(
    ("prefix", "other_def", "expected_status"),
    [
        ("", "", "refuted"),
        ("async ", "", "unverifiable"),
        ("", "class Service:\n    def call(self, balance: int, amount: int) -> int:\n        return 0\n", "unverifiable"),
        ("", "if True:\n    def call(balance: int, amount: int) -> int:\n        return 0\n", "unverifiable"),
        ("", "try:\n    def call(balance: int, amount: int) -> int:\n        return 0\nexcept Exception:\n    pass\n", "unverifiable"),
        ("", "def call(balance: int, amount: int) -> int:\n    return 0\n", "unverifiable"),
    ],
    ids=["unambiguous", "async", "method", "if", "try", "duplicate"],
)
def test_audit_matches_reserved_python_function_name(
    tmp_path: Path, prefix: str, other_def: str, expected_status: str,
) -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    source = tmp_path / "payment.py"
    source.write_text(
        f"{prefix}def call(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n\n" + other_def,
        encoding="utf-8",
    )
    spec = _forge_spec()
    spec["atoms"][0]["name"] = "call"
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        detected_language="python",
        natural_language_spec="call: requires amount <= balance and amount >= 0; ensures result >= 0.",
        forge_task_spec=spec,
    )
    config = AgentConfig(api_key="sentinel-test-only", mumei_bin=core, spec_cache_dir="")
    result = AuditPipeline(config, code_to_spec_extractor=extractor).audit_file(source, "python")

    assert result.verification_status == expected_status
    if not other_def:
        assert "spec atom has no matching implementation: call_" not in result.cross_validation_gaps
        assert "spec precondition assumed, not enforced, by `call`" in result.cross_validation_gaps
    if expected_status == "refuted":
        assert any(witness["function_name"] == "call" for witness in result.counterexample_values)
    else:
        assert result.verification_violations == []
        assert result.counterexample_values == []


def test_python_audit_keeps_disambiguated_method_provenance(tmp_path) -> None:
    from agent.audit_reporting import _forge_task_to_mumei_source
    from agent.code_to_spec import CodeToSpecExtractor, CodeToSpecConverter
    from agent.python_implementation_check import check_python_implementations, python_contract_sources

    source = tmp_path / "methods.py"
    code = (
        "def calculate(x): return x + 1\n"
        "def First_calculate(x): return x + 2\n"
        "class First:\n    def calculate(self, x): return x + 3\n"
    )
    source.write_text(code, encoding="utf-8")
    spec = CodeToSpecExtractor(AgentConfig(api_key="")).extract_from_file(source).forge_task_spec
    modules, non_modules, methods = python_contract_sources(code)
    mumei = _forge_task_to_mumei_source(
        spec, python_source_names=modules, python_non_module_names=non_modules, python_method_names=methods,
    )

    assert "trusted atom calculate(x: i64) -> i64 {\n    // python-source-name: calculate" in mumei
    assert "trusted atom First_calculate(x: i64) -> i64 {\n    // python-source-name: First_calculate" in mumei
    assert "trusted atom First_calculate_2(x: i64) -> i64 {\n    // python-method-name: First.calculate" in mumei
    method, = [atom for atom in CodeToSpecConverter().convert_source(code, "python").atoms
               if atom.name == "First_calculate_2"]
    verifier = MagicMock()
    check, = check_python_implementations(code, [method], verifier, source_names=modules)
    assert (check.function, check.status) == ("First_calculate_2", "unverifiable")
    assert not verifier.mock_calls


def test_python_audit_does_not_claim_qualified_methods_in_redefined_classes() -> None:
    from agent.python_implementation_check import python_contract_sources
    from agent.strategies.cross_validation_strategy_helpers import _python_scoped_functions

    code = (
        "class Outer:\n"
        "    class Same:\n        def calculate(self, x): return x + 1\n"
        "    class Same:\n        def other(self, x): return x + 2\n"
    )
    modules, non_modules, methods = python_contract_sources(code)
    assert (modules, non_modules, methods) == (set(), {"calculate", "other"}, {})
    assert _python_scoped_functions(code) == ({}, {})


@pytest.mark.integration
@pytest.mark.parametrize("has_module_collision", [False, True])
@pytest.mark.parametrize("has_guard", [True, False], ids=["guarded", "missing-guard"])
def test_audit_does_not_treat_python_method_as_module_contract(
    tmp_path: Path, has_module_collision: bool, has_guard: bool,
) -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    source = tmp_path / "payment.py"
    code = (
        "class Service:\n"
        "    def call(self, balance: int, amount: int = int(1)) -> int:\n"
    )
    if has_guard:
        code += "        if amount > balance:\n            raise ValueError('amount exceeds balance')\n"
    code += "        return balance - amount\n"
    if has_module_collision:
        code += "\ndef call_(balance: int, amount: int) -> int:\n    return balance - amount\n"
    source.write_text(code, encoding="utf-8")
    spec = _forge_spec()
    spec["atoms"][0]["name"] = "call"
    spec["atoms"][0]["requires"] = "balance >= amount"
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        detected_language="python",
        natural_language_spec="call: requires balance >= amount; ensures result >= 0.",
        forge_task_spec=spec,
    )
    config = AgentConfig(api_key="sentinel-test-only", mumei_bin=core, spec_cache_dir="")
    result = AuditPipeline(config, code_to_spec_extractor=extractor).audit_file(
        source, "python", auto_migrate=True,
    )

    assert result.cross_validation_gaps == (
        [] if has_guard else ["spec precondition assumed, not enforced, by `Service.call`"]
    )
    assert result.verification_status == "unverifiable"
    assert result.counterexample_values == []
    assert [hint["function_name"] for hint in result.migration_hints] == ([] if has_guard else ["Service.call"])


@pytest.mark.integration
def test_auto_migrate_includes_refuted_module_function_and_method_gap(tmp_path: Path) -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    source = tmp_path / "ledger.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n\n"
        "class Ledger:\n"
        "    def debit(self, balance: int, amount: int) -> int:\n"
        "        return balance - amount\n\n"
        "def identity(amount: int) -> int:\n"
        "    return amount\n",
        encoding="utf-8",
    )
    spec = _forge_spec()
    withdraw = spec["atoms"][0]
    withdraw["requires"] = "true"
    spec["atoms"].append({**withdraw, "name": "debit", "requires": "balance >= amount"})
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        detected_language="python",
        natural_language_spec="Both operations return the remaining balance, which must be non-negative.",
        forge_task_spec=spec,
    )
    config = AgentConfig(api_key="sentinel-test-only", mumei_bin=core, spec_cache_dir="")
    result = AuditPipeline(config, code_to_spec_extractor=extractor).audit_file(
        source, "python", auto_migrate=True,
    )

    assert result.verification_status == "refuted"
    assert [entry["function_name"] for entry in result.counterexample_values] == ["withdraw"]
    assert "spec precondition assumed, not enforced, by `Ledger.debit`" in result.cross_validation_gaps
    assert {hint["function_name"] for hint in result.migration_hints} == {"withdraw", "Ledger.debit"}


def test_audit_report_includes_step_guidance() -> None:
    result = AuditResult(
        success=False,
        source_file="/tmp/payment.py",
        language="python",
        spec_extracted=True,
        verification_violations=["withdraw can return a negative balance"],
    )

    report = _build_report(result)

    assert "next_steps:" in report
    assert "priority: high" in report
    assert "mumei-agent migrate-suggest --code-file <file>" in report


def test_audit_pipeline_auto_migrate_adds_migration_hints(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": False,
        "errors": ["withdraw can return a negative balance"],
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        spec_stronger_than_impl=["withdraw"],
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify
    hint = MigrationHint(
        function_name="withdraw",
        priority="high",
        reason="verification issue",
        skeleton=(
            "atom withdraw(balance: i64, amount: i64) -> i64 {\n"
            "    requires: balance >= amount;\n"
            "    ensures: result == balance - amount;\n"
            "}"
        ),
        next_step="save skeleton",
    )

    with patch("agent.mm_migration_advisor.suggest_migration_for_file") as suggest:
        suggest.return_value = [hint]
        result = AuditPipeline(
            AgentConfig(api_key="test"),
            code_to_spec_extractor=extractor,
            foreign_code_verifier=foreign_verifier,
            cross_validator=cross_validator,
            mumei_client=mumei,
        ).audit_file(source, "python", auto_migrate=True)

    assert result.migration_hints == [
        {
            "function_name": "withdraw",
            "priority": "high",
            "reason": "verification issue",
            "skeleton": hint.skeleton,
            "next_step": "save skeleton",
        }
    ]
    suggest.assert_called_once_with(
        str(source.resolve()),
        "python",
        {
            "issues": [
                {
                    "kind": "verification",
                    "severity": "error",
                    "message": "withdraw can return a negative balance",
                },
                {
                    "kind": "alignment",
                    "severity": "warning",
                    "message": "spec stronger than implementation: withdraw",
                },
            ]
        },
    )
    assert "migration_hints:" in result.report
    assert "function_name: withdraw" in result.report
    assert "priority: high" in result.report
    assert "ensures: result == balance - amount;" in result.report
    assert "}" not in result.report
    assert {
        "priority": "medium",
        "action": "heal で .mm スケルトンを自動修正",
        "command": "mumei-agent heal <mm_file>",
    } in result.next_steps


def test_audit_pipeline_auto_heal_records_healed_files(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    output_dir = tmp_path / "healed"
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": False,
        "errors": ["withdraw can return a negative balance"],
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        spec_stronger_than_impl=["withdraw"],
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify
    hint = MigrationHint(
        function_name="withdraw",
        priority="high",
        reason="verification issue",
        skeleton=(
            "atom withdraw(balance: i64, amount: i64) -> i64 {\n"
            "    requires: balance >= amount;\n"
            "    ensures: result == balance - amount;\n"
            "}"
        ),
        next_step="save skeleton",
    )

    with (
        patch("agent.mm_migration_advisor.suggest_migration_for_file") as suggest,
        patch("agent.self_healing.main") as heal_main,
    ):
        suggest.return_value = [hint]
        result = AuditPipeline(
            AgentConfig(api_key="test"),
            code_to_spec_extractor=extractor,
            foreign_code_verifier=foreign_verifier,
            cross_validator=cross_validator,
            mumei_client=mumei,
            heal_output_dir=str(output_dir),
        ).audit_file(source, "python", auto_migrate=True, auto_heal=True)

    assert len(result.healed_files) == 1
    healed_path = Path(result.healed_files[0])
    assert healed_path.parent == output_dir.resolve()
    assert healed_path.name.startswith("withdraw-")
    assert result.heal_errors == []
    assert healed_path.read_text(encoding="utf-8") == hint.skeleton + "\n"
    assert "healed_files:" in result.report
    stderr = capsys.readouterr().err
    assert "[Step 1/3] Extracting spec and verifying contracts..." in stderr
    assert (
        "[Step 2/3] Generating .mm migration skeletons for 1 candidate functions..."
        in stderr
    )
    assert "[Step 3/3] Running self-healing loop on generated skeletons..." in stderr
    heal_main.assert_called_once_with()


def test_auto_heal_keeps_module_and_qualified_method_skeletons(tmp_path: Path) -> None:
    pipeline = AuditPipeline(AgentConfig(api_key="test"), heal_output_dir=str(tmp_path))
    migrations = {
        "Ledger_debit": "atom Ledger_debit() -> i64 { body: { 0 } }",
        "Ledger.debit": "atom debit() -> i64 { body: { 1 } }",
    }
    hints = [
        {"function_name": function_name, "skeleton": skeleton}
        for function_name, skeleton in migrations.items()
    ]

    with patch.object(pipeline, "_run_heal_loop"):
        healed, errors = pipeline._heal_migration_hints(hints, tmp_path / "ledger.py")

    assert errors == []
    assert [Path(path).name.split("-")[0] for path in healed] == ["Ledger_debit", "Ledger.debit"]
    assert [Path(path).read_text(encoding="utf-8") for path in healed] == [
        skeleton + "\n" for skeleton in migrations.values()
    ]


def test_audit_pipeline_auto_migrate_no_hints_for_thin_arithmetic(tmp_path: Path) -> None:
    # #1508: discovery is no longer defect-gated — the advisor is consulted even
    # without violations, but a thin single-operation function stays below the
    # suitability threshold, so no candidate is fabricated.
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw preserves balance",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {"success": True, "report": {}}
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    with patch("agent.mm_migration_advisor.suggest_migration_for_file") as suggest:
        result = AuditPipeline(
            AgentConfig(api_key="test"),
            code_to_spec_extractor=extractor,
            foreign_code_verifier=foreign_verifier,
            cross_validator=cross_validator,
            mumei_client=mumei,
        ).audit_file(source, "python", auto_migrate=True)

    assert result.success is True
    assert result.verification_violations == []
    assert result.cross_validation_gaps == []
    assert result.migration_hints == []
    assert result.next_steps[0]["priority"] == "info"
    assert "移行" in result.next_steps[0]["action"]
    assert result.next_steps[0]["command"] == ""
    suggest.assert_called_once()


def test_audit_pipeline_handles_spec_extraction_failure(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(balance: int, amount: int) -> int:\n    return 0\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=False,
        natural_language_spec="",
        forge_task_spec=None,
        detected_language="python",
        errors=["LLM returned an empty natural language specification"],
    )
    foreign_verifier = MagicMock()
    cross_validator = MagicMock()

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=MagicMock(),
    ).audit_file(source, "python")

    assert result.success is False
    assert result.spec_extracted is False
    assert result.errors == ["LLM returned an empty natural language specification"]
    assert result.skipped_rate_limited is False
    foreign_verifier.verify.assert_not_called()
    cross_validator.validate_spec_vs_impl.assert_not_called()


def test_audit_type_checking_only_module_is_coverage_limitation_not_extraction_failure(tmp_path: Path) -> None:
    source = tmp_path / "_base_connection.py"
    source.write_text(
        "import typing\n"
        "if typing.TYPE_CHECKING:\n"
        "    class BaseHTTPConnection:\n"
        "        def connect(self):\n"
        "            return None\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="typing-only protocol declarations",
        forge_task_spec={"atoms": []},
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "verification": {"success": True, "report": {"status": "verified"}},
        "errors": [],
        "warnings": ["No function signatures were extracted; source contains no function declarations."],
        "coverage_limitations": [],
    }

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_file(source, "python")

    assert result.errors == []
    assert result.verification_status == "no_runtime_atoms"
    assert len(result.coverage_limitations) == 1
    row = result.coverage_limitations[0]
    assert row["pattern"] == "python_type_checking_only_imports"
    assert row["classification"] == "coverage_limitation"
    assert "no runtime function implementations" in row["detail"]
    from agent.audit_findings import _coverage_row_valid, build_file_findings
    from agent.audit_sarif import audit_exit_code

    assert _coverage_row_valid(row)
    assert audit_exit_code(result) == 0
    findings = build_file_findings(result)
    coverage = [finding for finding in findings if finding.get("category") == "coverage"]
    assert len(coverage) == 1
    assert coverage[0]["severity"] == "info"
    assert result.triage["unverifiable"]["no_function_declarations"] == [str(source)]
    assert result.triage["verified"] == []


def test_audit_constants_only_module_is_no_runtime_atoms(tmp_path: Path) -> None:
    source = tmp_path / "constants.py"
    source.write_text("DEFAULT_SIZE = 10\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="constants only",
        forge_task_spec={"atoms": []},
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "verification": {"success": True, "report": {"status": "verified"}},
        "errors": [],
        "warnings": ["No function signatures were extracted; source contains no function declarations."],
        "coverage_limitations": [],
    }

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_file(source, "python")

    assert result.errors == []
    assert result.verification_status == "no_runtime_atoms"
    assert result.coverage_limitations == []
    assert result.success is True
    assert result.triage["unverifiable"]["no_function_declarations"] == [str(source)]


def test_audit_runtime_module_without_atoms_still_extraction_failure(tmp_path: Path) -> None:
    source = tmp_path / "runtime_module.py"
    source.write_text("def runtime():\n    return 1\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="runtime function",
        forge_task_spec={"atoms": []},
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "verification": {"success": True, "report": {"status": "verified"}},
        "errors": [],
        "warnings": [],
        "coverage_limitations": [],
    }

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_file(source, "python")

    assert "No Mumei atoms were generated from the extracted forge task spec." in result.errors
    assert result.coverage_limitations == []
    assert result.verification_status != "no_runtime_atoms"
    assert result.success is False


def test_audit_pipeline_marks_rate_limited_extraction_failure(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(x: int) -> int:\n    return x\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=False,
        natural_language_spec="",
        forge_task_spec=None,
        detected_language="python",
        errors=[
            "Error code: 429 - {'error': {'message': 'Rate limit reached for gpt-4o "
            "on tokens per min (TPM): Limit 30000. Please try again in 884ms.'}}"
        ],
    )

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_file(source, "python")

    assert result.success is False
    assert result.skipped_rate_limited is True


def test_audit_pipeline_handles_directory(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "payment.py").write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    nested = source_dir / "nested"
    nested.mkdir()
    (nested / "transfer.rs").write_text(
        "pub fn transfer(balance: i64, amount: i64) -> i64 { balance - amount }\n",
        encoding="utf-8",
    )
    (source_dir / "covered.go").write_text(
        "package covered\nfunc balance(x int) int { return x }\n",
        encoding="utf-8",
    )

    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw/transfer preserve balances",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.side_effect = [
        {"success": False, "errors": ["withdraw can return a negative balance"]},
        {"success": True, "report": {}},
        {"success": True, "report": {}},
    ]
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.side_effect = [
        CrossValidationReport(spec_stronger_than_impl=["withdraw"], coverage_ratio=1.0),
        CrossValidationReport(coverage_ratio=1.0),
        CrossValidationReport(coverage_ratio=1.0),
    ]
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source_dir)

    assert isinstance(result, AuditDirectoryResult)
    assert result.success is False
    assert result.total_files == 3
    assert result.files_with_issues == 1
    assert sorted(Path(file_result.source_file).name for file_result in result.file_results) == [
        "covered.go",
        "payment.py",
        "transfer.rs",
    ]
    assert foreign_verifier.verify.call_count == 3
    assert [step["priority"] for step in result.next_steps] == ["high", "high"]
    assert result.next_steps[0]["command"].startswith("mumei-agent migrate-suggest")
    assert (
        result.next_steps[1]["command"]
        == "mumei-agent validate-spec-to-code --spec <spec> --code <file> --format human"
    )

    # Directory audits must expose the same fixed keys at the top level as a
    # single-file audit (#284).
    from dataclasses import asdict

    payload = asdict(result)
    for key in AUDIT_SCHEMA_KEYS:
        assert key in payload, key
    # Aggregated lists flatten per-file findings and carry file attribution.
    aggregated_violations = result.verification_violations
    per_file_violations = sum(
        len(file_result.verification_violations) for file_result in result.file_results
    )
    assert len(aggregated_violations) == per_file_violations
    assert all(": " in violation for violation in aggregated_violations)


def _make_test_and_prod_dir(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    (src / "tests").mkdir(parents=True)
    (src / "common.go").write_text("package common\n", encoding="utf-8")
    (src / "common_test.go").write_text("package common\n", encoding="utf-8")
    (src / "buffer.ts").write_text("export const x = 1\n", encoding="utf-8")
    (src / "buffer.test.ts").write_text("test('x', () => {})\n", encoding="utf-8")
    (src / "validators.py").write_text("x = 1\n", encoding="utf-8")
    (src / "test_validators.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    (src / "tests" / "helper.py").write_text("y = 2\n", encoding="utf-8")
    return src


def test_collect_code_files_filters_tests(tmp_path: Path) -> None:
    """_collect_code_files drops test files when include_tests=False (#286)."""
    src = _make_test_and_prod_dir(tmp_path)

    excluded = {
        path.name
        for path in _collect_code_files(
            src, AUDIT_EXTENSION_MAP, None, include_tests=False
        )
    }
    assert excluded == {"common.go", "buffer.ts", "validators.py"}

    included = {
        path.name
        for path in _collect_code_files(
            src, AUDIT_EXTENSION_MAP, None, include_tests=True
        )
    }
    assert {"common_test.go", "buffer.test.ts", "test_validators.py", "helper.py"} <= included


def test_audit_directory_excludes_tests_by_default(tmp_path: Path) -> None:
    """Directory audit skips test files unless include_tests=True (#286)."""
    src = _make_test_and_prod_dir(tmp_path)
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=False,
        natural_language_spec="",
        forge_task_spec=None,
        detected_language="go",
        errors=["stub"],
    )
    pipeline = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    )

    default_result = pipeline.audit_directory(src)
    default_names = {Path(fr.source_file).name for fr in default_result.file_results}
    assert default_names == {"common.go", "buffer.ts", "validators.py"}

    with_tests = pipeline.audit_directory(src, include_tests=True)
    with_tests_names = {Path(fr.source_file).name for fr in with_tests.file_results}
    assert "common_test.go" in with_tests_names
    assert "buffer.test.ts" in with_tests_names


def test_audit_directory_summary_table(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    payment = source_dir / "payment.py"
    transfer = source_dir / "transfer.py"
    payment.write_text("def payment() -> int:\n    return 0\n", encoding="utf-8")
    transfer.write_text("def transfer() -> int:\n    return 0\n", encoding="utf-8")

    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="payment/transfer preserve balances",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.side_effect = [
        {"success": False, "errors": ["payment violation"]},
        {"success": True, "report": {}},
    ]
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.side_effect = [
        CrossValidationReport(spec_stronger_than_impl=["payment"], coverage_ratio=1.0),
        CrossValidationReport(coverage_ratio=1.0),
    ]
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_directory(source_dir, "python")

    assert "Audit directory:" in result.summary
    assert "payment.py: 1 violation, 1 gap" in result.summary
    assert "transfer.py: 0 violations, 0 gaps" in result.summary
    assert "Summary: 2 files, 1 file with issues" in result.summary
    assert "finding_counts: code=1, confirmed=0, spec=1, model_limitations=0, errors=0" in result.summary
    assert "next_steps:" in result.summary
    assert "mumei-agent migrate-suggest --code-file <file>" in result.summary


def test_scan_and_fix_handles_directory(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    file_result = AuditResult(
        success=True,
        source_file=str(source_dir / "payment.py"),
        language="python",
        spec_extracted=True,
        verification_status="verified",
        spec_extraction_llm=True,
    )
    result = AuditDirectoryResult(
        success=True,
        source_dir=str(source_dir),
        language="python",
        file_results=[file_result],
        total_files=1,
        verification_status="verified",
        summary="Audit directory",
    )

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_directory.return_value = result
        payload = mcp_server.scan_and_fix(
            str(source_dir),
            "python",
            auto_heal=True,
            output_format="human",
        )

    assert payload["audit"]["success"] is True
    assert payload["next_steps"] == []
    assert "- Status: **Passed**" in payload["formatted_report"]
    assert f"- Source: `{source_dir}`" in payload["formatted_report"]
    assert "### Audit evidence scope" in payload["formatted_report"]
    assert "extraction lane: `LLM-influenced" in payload["formatted_report"]
    pipeline_cls.return_value.audit_directory.assert_called_once_with(
        str(source_dir),
        "python",
        domain_hint="",
        auto_migrate=True,
        auto_heal=True,
    )
    pipeline_cls.return_value.audit_file.assert_not_called()


def test_scan_and_fix_shares_audit_contract_and_next_steps_review_gate(
    tmp_path: Path,
) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n",
        encoding="utf-8",
    )
    next_steps = [
        {
            "priority": "high",
            "action": "migrate-suggest で.mm スケルトン生成",
            "command": (
                "mumei-agent migrate-suggest --code-file <file> "
                "--language <lang> --output generated/mm"
            ),
        }
    ]
    audit_result = AuditResult(
        success=False,
        source_file=str(source),
        language="python",
        spec_extracted=True,
        spec_health_issues=["requires balance >= amount and amount > balance"],
        verification_violations=["balance can go negative"],
        cross_validation_gaps=["spec requires a guard missing from code"],
        next_steps=next_steps,
        migration_hints=[{"function_name": "withdraw"}],
        healed_files=[str(tmp_path / "withdraw.mm")],
        heal_errors=["withdraw.mm: proof still failing"],
    )

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = audit_result
        payload = mcp_server.scan_and_fix(
            str(source),
            "python",
            auto_heal=True,
            output_format="human",
        )

    for key in AUDIT_SCHEMA_KEYS:
        assert key in payload
        assert payload[key] == getattr(audit_result, key)
        assert payload["audit"][key] == getattr(audit_result, key)
    assert payload["next_steps"] == next_steps
    report = payload["formatted_report"]
    assert "- ステータス: **要レビュー**" in report
    assert f"- コード: `{source}`" in report
    assert report.index("### 次の手順 (V1-E-1)") < report.index("### 検出事項")
    assert "human-review entrypoint" in payload["contract_terms"]["next_steps"]
    assert "recommendations" not in payload
    assert "actions" not in payload
    assert "review_actions" not in payload
    assert "human_review" not in payload
    assert "repair_hints" not in payload


def test_cli_audit_json_output(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(balance: int, amount: int) -> int:\n    return balance - amount\n", encoding="utf-8")
    result = AuditResult(
        success=False,
        source_file=str(source),
        language="python",
        spec_extracted=True,
        verification_violations=["balance can go negative"],
        report="audit report",
    )
    result = _finalize_audit_result(result)

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        args = build_parser().parse_args(
            ["--code-file", str(source), "--language", "python", "--json"]
        )
        returned = main(args)

    payload = json.loads(capsys.readouterr().out)
    assert returned is result
    assert payload["success"] is False
    assert payload["verification_violations"] == ["balance can go negative"]
    assert "next_steps" in payload
    assert payload["next_steps"]
    pipeline_cls.return_value.audit_file.assert_called_once_with(
        str(source),
        "python",
        domain_hint="",
        auto_migrate=False,
        auto_heal=False,
        enable_lean_bridge=False,
        include_tests=False,
        enable_body_port=False,
        enable_native_replay=False,
        enable_summaries=False,
        go_types=None,
        summaries_manifest_map=None,
        enable_summary_attempts=False,
        summary_attempt_timeout_ms=120000,
        enable_summary_plan=False,
        summary_plan_stamp=1,
        summary_plan_tool_version=None,
        summary_plan_histories=None,
        scheduled_verification=None,
    )


def test_cli_audit_markdown_output(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n    return balance - amount\n",
        encoding="utf-8",
    )
    result = AuditResult(
        success=False,
        source_file=str(source),
        language="python",
        spec_extracted=True,
        verification_violations=["balance can go negative"],
        next_steps=[
            {
                "priority": "high",
                "action": "migrate-suggest で .mm スケルトンを生成",
                "command": (
                    "mumei-agent migrate-suggest --code-file <file> "
                    "--language <lang> --output generated/mm"
                ),
            }
        ],
        report="audit report",
    )
    result = _finalize_audit_result(result)

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_file.return_value = result
        args = build_parser().parse_args(
            ["--code-file", str(source), "--language", "python", "--format", "markdown"]
        )
        returned = main(args)

    output = capsys.readouterr().out
    assert returned is result
    assert "## No-.mm" in output
    assert str(source) in output
    assert "verification_violations" in output
    assert "balance can go negative" in output
    assert "V1-E-1" in output
    assert "```bash" in output
    assert "mumei-agent migrate-suggest --code-file <file>" in output


def test_audit_report_generates_spec_health_next_step() -> None:
    result = AuditResult(
        success=False,
        source_file="/tmp/payment.py",
        language="python",
        spec_extracted=True,
        spec_health_issues=["requires/ensures are contradictory"],
    )

    report = _build_report(result)

    assert "validate-spec で仕様の矛盾を修正" in report
    assert "mumei-agent validate-spec --input <spec>" in report


def test_mcp_audit_code_returns_dict() -> None:
    result = AuditResult(
        success=True,
        source_file="<inline:python>",
        language="python",
        spec_extracted=True,
        report="Audit passed",
    )
    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_source.return_value = result
        payload = mcp_server.audit_code(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            "python",
        )

    assert payload["success"] is True
    assert payload["source_file"] == "<inline:python>"
    assert payload["next_steps"] == []
    pipeline_cls.return_value.audit_source.assert_called_once()


def test_audit_result_asdict_includes_next_steps() -> None:
    result = AuditResult(
        success=False,
        source_file="/tmp/payment.py",
        language="python",
        spec_extracted=True,
        next_steps=[
            {
                "priority": "high",
                "action": "migrate-suggest で .mm スケルトンを生成",
                "command": "mumei-agent migrate-suggest --code-file <file>",
            }
        ],
    )

    payload = asdict(result)

    assert payload["next_steps"] == [
        {
            "priority": "high",
            "action": "migrate-suggest で .mm スケルトンを生成",
            "command": "mumei-agent migrate-suggest --code-file <file>",
        }
    ]


def test_cli_json_contract_keeps_scan_and_fix_schema_keys() -> None:
    result = AuditResult(
        success=False,
        source_file="payment.py",
        language="python",
        spec_extracted=True,
        spec_health_issues=["requires and ensures conflict"],
        verification_violations=["balance can go negative"],
        cross_validation_gaps=["spec/code mismatch"],
        migration_hints=[],
        healed_files=[],
        heal_errors=[],
    )
    result.next_steps = [
        {
            "priority": "high",
            "action": "migrate-suggest で.mm skeleton 生",
            "command": "mumei-agent migrate-suggest --code-file <file>",
        }
    ]

    payload = json.loads(_format_result(result, "json"))

    assert [key for key in AUDIT_SCHEMA_KEYS if key in payload] == AUDIT_SCHEMA_KEYS
    assert payload["next_steps"] == result.next_steps
    assert "recommendations" not in payload
    assert "repair_hints" not in payload


def test_audit_pipeline_reports_multilanguage_no_mm_violations(
    tmp_path: Path,
) -> None:
    fixtures = {
        "rust": (
            "calc.rs",
            (
                "pub fn add(a: i64, b: i64) -> i64 { a + b }\n"
                "pub fn nth(values: Vec<i64>, idx: i64) -> i64 { values[idx] }\n"
            ),
            ("can overflow", "bounds contract"),
            {"a", "b"},
        ),
        "typescript": (
            "names.ts",
            "export function len(name?: string): number { return name!.length; }\n",
            ("non-null contract",),
            {"name_is_null"},
        ),
        "go": (
            "lists.go",
            "package lists\nfunc nth(values []int, idx int) int { return values[idx] }\n",
            ("bounds contract",),
            {"idx", "len_values"},
        ),
    }
    forbidden_aliases = {
        "recommendations",
        "actions",
        "audit_issues",
        "verification_gaps",
        "repair_hints",
        "review_actions",
        "human_review",
    }

    for (
        language,
        (
            filename,
            source_text,
            expected_violations,
            expected_counterexample_keys,
        ),
    ) in fixtures.items():
        source = tmp_path / filename
        source.write_text(source_text, encoding="utf-8")
        mumei = MagicMock()
        mumei.verify.side_effect = _healthy_verify

        result = AuditPipeline(
            AgentConfig(api_key=""),
            foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
            mumei_client=mumei,
        ).audit_file(source, language)
        payload = asdict(result)

        assert result.spec_extracted is True
        assert result.success is False
        assert result.language == language
        assert [key for key in AUDIT_SCHEMA_KEYS if key in payload] == AUDIT_SCHEMA_KEYS
        assert forbidden_aliases.isdisjoint(payload)
        assert result.next_steps
        assert all(
            "Z3 counterexample" in issue
            or issue.startswith("Z3 Counter-example")
            for issue in result.verification_violations
        )
        for expected_violation in expected_violations:
            assert any(expected_violation in issue for issue in result.verification_violations)
        assert result.counterexample_values
        counterexample = result.counterexample_values[0]["counterexample"]
        assert expected_counterexample_keys.issubset(counterexample)
        assert set(result.next_steps[0]) == {"priority", "action", "command"}
        assert result.next_steps[0]["command"].startswith("mumei-agent migrate-suggest")


def test_audit_pipeline_reports_go_representative_violations(tmp_path: Path) -> None:
    fixtures = [
        # (filename, source, expected_violation_substring, expected_success)
        (
            "lists.go",
            "package lists\nfunc nth(values []int, idx int) int { return values[idx] }\n",
            "bounds contract",
            False,
        ),
        (
            "users.go",
            "package users\nfunc age(user *User) int { return user.Age }\n",
            None,
            True,
        ),
        (
            "calc.go",
            "package calc\nfunc add(a int, b int) int { return a + b }\n",
            "can overflow",
            False,
        ),
    ]
    forbidden_aliases = {"recommendations", "repair_hints", "review_actions"}

    for filename, source_text, expected_violation, expected_success in fixtures:
        source = tmp_path / filename
        source.write_text(source_text, encoding="utf-8")
        mumei = MagicMock()
        mumei.verify.side_effect = _healthy_verify

        result = AuditPipeline(
            AgentConfig(api_key=""),
            foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
            mumei_client=mumei,
        ).audit_file(source, "go")
        payload = asdict(result)

        assert result.spec_extracted is True
        assert result.success is expected_success
        assert result.language == "go"
        assert [key for key in AUDIT_SCHEMA_KEYS if key in payload] == AUDIT_SCHEMA_KEYS
        assert forbidden_aliases.isdisjoint(payload)
        assert result.next_steps
        if expected_violation:
            assert any(expected_violation in issue for issue in result.verification_violations)
            assert result.counterexample_values
        else:
            assert result.verification_violations == []


def test_foreign_go_verifier_does_not_treat_package_selector_as_nil() -> None:
    code = 'package demo\nimport "math"\nfunc abs(x int) int { return math.Abs(x) }\n'
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = ForeignCodeVerifier(mumei_client=mumei).verify(code, "go")

    assert result["success"] is True
    assert result["errors"] == []
    assert all("math" not in message for message in result["errors"])


def test_forge_atom_to_mumei_coerces_natural_language_clauses() -> None:
    """Issue 2: natural-language requires/ensures are coerced to valid boolean clauses."""
    from agent.audit_reporting import _forge_atom_to_mumei

    atom = {
        "name": "toId",
        "inputs": [{"name": "poolKey", "type": "u64"}],
        "return_type": "u64",
        "requires": "poolKey has at least 32 bytes, poolKey does not contain null",
        "ensures": "! result.layout.allocator",
    }
    source = _forge_atom_to_mumei(atom)
    assert "requires: true;" in source
    assert "ensures: true;" in source
    assert "poolKey has at least 32 bytes" not in source
    assert "! result.layout.allocator" not in source


def test_forge_atom_to_mumei_keeps_boolean_clauses() -> None:
    """Valid boolean expressions are not coerced away."""
    from agent.audit_reporting import _forge_atom_to_mumei

    atom = {
        "name": "add",
        "inputs": [{"name": "a", "type": "i64"}, {"name": "b", "type": "i64"}],
        "return_type": "i64",
        "requires": "a >= 0 && b >= 0",
        "ensures": "result == a + b",
    }
    source = _forge_atom_to_mumei(atom)
    assert "requires: a >= 0 && b >= 0;" in source
    assert "ensures: result == a + b;" in source

def _ambiguity_pipeline(natural_language: str, spec: dict) -> object:
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec=natural_language,
        forge_task_spec=spec,
        detected_language="solidity",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(
        coverage_ratio=1.0,
    )
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify
    return AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
        cross_validator=cross_validator,
        mumei_client=mumei,
    )


def test_audit_reports_a_missing_requirement_instead_of_completing_it(
    tmp_path: Path,
) -> None:
    """An unmentioned subject with a trivial clause blocks a `verified` verdict."""
    source = tmp_path / "Ledger.sol"
    source.write_text(
        "function add(uint256 a, uint256 b) public pure returns (uint256) {\n"
        "    return a + b;\n"
        "}\n",
        encoding="utf-8",
    )
    spec = _solidity_forge_spec()
    spec["atoms"][0]["ensures"] = "true"

    result = _ambiguity_pipeline(
        "The ledger exposes a subtraction endpoint.", spec
    ).audit_file(source, "solidity")

    gaps = [
        gap
        for gap in result.cross_validation_gaps
        if gap.startswith("spec ambiguity (missing_requirement)")
    ]
    assert [gap.split(" — ")[0] for gap in gaps] == [
        "spec ambiguity (missing_requirement): add.requires",
        "spec ambiguity (missing_requirement): add.ensures",
    ]
    assert result.verification_status != "verified"
    # The extracted contract is reported as-is, never completed for the user.
    assert spec["atoms"][0]["ensures"] == "true"
    assert any("欠落要件" in step["action"] for step in result.next_steps)


def test_audit_reports_underspecified_intent_without_downgrading_the_verdict(
    tmp_path: Path,
) -> None:
    """Stated-but-vague intent is a clarification request, not a code finding."""
    source = tmp_path / "Ledger.sol"
    source.write_text(
        "function add(uint256 a, uint256 b) public pure returns (uint256) {\n"
        "    return a + b;\n"
        "}\n",
        encoding="utf-8",
    )

    result = _ambiguity_pipeline(
        "add must apply an appropriate limit to the sum.", _solidity_forge_spec()
    ).audit_file(source, "solidity")

    assert not any(
        gap.startswith("spec ambiguity (") for gap in result.cross_validation_gaps
    )
    assert any("underspecified" in step["action"] for step in result.next_steps)
    # The stored text report is rendered after the step is recorded, so every
    # output format carries the same clarification request.
    assert "underspecified" in result.report


def _financial_forge_spec(requires: str, ensures: str) -> dict[str, object]:
    return {
        "task_id": "audit-payment",
        "target_file": "audit/payment.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "withdraw",
                "inputs": [
                    {"name": "balance", "type": "i64"},
                    {"name": "amount", "type": "i64"},
                ],
                "return_type": "i64",
                "requires": requires,
                "ensures": ensures,
            }
        ],
    }


def test_audit_domain_hint_emits_domain_completeness_issues(
    tmp_path: Path,
) -> None:
    """V1-A-2: `audit --domain-hint financial` flags checklist items the
    extracted spec does not cover, inside spec_health_issues (no new keys)."""
    source = tmp_path / "payment.sol"
    source.write_text(
        "function withdraw(uint256 amount) public returns (uint256) {\n"
        "    return amount;\n"
        "}\n",
        encoding="utf-8",
    )
    spec = _financial_forge_spec(
        requires="amount > 0 && amount >= 0 && balance >= amount",
        ensures="result == balance - amount",
    )

    result = _ambiguity_pipeline(
        "withdraw moves funds between accounts", spec
    ).audit_file(source, "solidity", domain_hint="financial")

    domain_issues = [
        issue
        for issue in result.spec_health_issues
        if issue.startswith("domain-completeness:")
    ]
    assert domain_issues == [
        "domain-completeness: financial spec lacks balance conservation "
        "(残高保存則（送受信合計が不変）; expected in ensures)"
    ]
    # Domain completeness stays a spec-health finding, not a code violation,
    # so it is counted as a spec diagnostic and does not fail the audit.
    assert result.success is True
    assert result.finding_counts["code"] == 0
    assert result.finding_counts["spec"] >= 1
    assert "spec diagnostic" in result.report.splitlines()[0]
    assert not any(
        "domain-completeness" in violation
        for violation in result.verification_violations
    )


def test_audit_domain_hint_quiet_when_checklist_is_covered(
    tmp_path: Path,
) -> None:
    source = tmp_path / "payment.sol"
    source.write_text(
        "function withdraw(uint256 amount) public returns (uint256) {\n"
        "    return amount;\n"
        "}\n",
        encoding="utf-8",
    )
    spec = _financial_forge_spec(
        requires="amount > 0 && amount >= 0 && balance >= amount",
        ensures="old(balance) == result + amount",
    )

    result = _ambiguity_pipeline(
        "withdraw moves funds between accounts", spec
    ).audit_file(source, "solidity", domain_hint="financial")

    assert not any(
        issue.startswith("domain-completeness:")
        for issue in result.spec_health_issues
    )


def test_audit_without_domain_hint_emits_no_domain_issues(
    tmp_path: Path,
) -> None:
    source = tmp_path / "payment.sol"
    source.write_text(
        "function withdraw(uint256 amount) public returns (uint256) {\n"
        "    return amount;\n"
        "}\n",
        encoding="utf-8",
    )
    spec = _financial_forge_spec(
        requires="amount > 0",
        ensures="result == balance - amount",
    )

    result = _ambiguity_pipeline(
        "withdraw moves funds between accounts", spec
    ).audit_file(source, "solidity")

    assert not any(
        issue.startswith("domain-completeness:")
        for issue in result.spec_health_issues
    )


def test_audit_directory_surfaces_trusted_atoms(tmp_path: Path) -> None:
    """``trusted atom`` declarations in .mm sources bypass Z3 verification —
    the audit must surface them as advisory ``trusted_atoms`` findings."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (src / "spec.mm").write_text(
        "atom checked(x: i64) -> i64\n"
        "    ensures: result >= x\n"
        "{\n    x\n}\n\n"
        "trusted atom fast_path(x: i64) -> i64\n"
        "    requires: x > 0\n"
        "    ensures: result > 0\n"
        "{\n    x\n}\n",
        encoding="utf-8",
    )
    generated = src / "readiness.migration-readiness"
    generated.mkdir()
    (generated / ".mumei-generated-artifacts").write_text("generated\n", encoding="utf-8")
    (generated / "skeleton.mm").write_text(
        "trusted atom generated_skeleton(x: i64) -> i64 {\n    x\n}\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    # forge_task_spec=None lands the .py audit on the extraction-failure
    # path; the .mm scan is independent of the per-file audit outcome.
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="add returns the sum",
        forge_task_spec=None,
        detected_language="python",
        errors=[],
    )

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src)

    assert [
        (entry["file"], entry["atom"], entry["line"], entry["severity"])
        for entry in result.trusted_atoms
    ] == [("spec.mm", "fast_path", 7, "warning")]
    assert "trusted atom `fast_path` skips Z3 verification" in result.summary
    assert any(
        "trusted atom" in step["action"] for step in result.next_steps
    )


def test_audit_directory_trusted_atoms_do_not_flip_success(
    tmp_path: Path,
) -> None:
    """Trusted atoms are advisory: a clean audit with trusted atoms keeps
    ``success`` — the findings surface as warnings, not violations."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (src / "lib.mm").write_text(
        "trusted atom fast_path(x: i64) -> i64 {\n    x\n}\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="add returns the sum",
        forge_task_spec=None,
        detected_language="python",
        errors=[],
    )
    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src)

    assert [entry["atom"] for entry in result.trusted_atoms] == ["fast_path"]
    # success may still be False here if the stubbed extraction records an
    # error — what matters is that trusted_atoms alone never add to errors,
    # files_with_issues, or verification_violations.
    assert result.files_with_issues <= len(result.file_results)
    assert not any(
        "trusted" in violation for violation in result.verification_violations
    )


def test_audit_file_surfaces_trusted_atoms_on_mm_source(tmp_path: Path) -> None:
    """A single-file audit of a .mm source still reports trusted atoms even
    though .mm is not an audit language."""
    source = tmp_path / "spec.mm"
    source.write_text(
        "atom checked(x: i64) -> i64 {\n    x\n}\n\n"
        "trusted atom fast_path(x: i64) -> i64 {\n    x\n}\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=False,
        natural_language_spec="",
        forge_task_spec=None,
        detected_language="",
        errors=["unsupported"],
    )
    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_file(source)

    assert [entry["atom"] for entry in result.trusted_atoms] == ["fast_path"]
    assert result.trusted_atoms[0]["severity"] == "warning"
    assert "trusted_atoms:" in result.report


def test_audit_directory_skips_unreadable_mm_source(tmp_path: Path) -> None:
    """A .mm file that is not valid UTF-8 must not abort the directory scan —
    ``read_text`` raises ``UnicodeDecodeError``, not ``OSError``."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (src / "bad.mm").write_bytes(b"\xff\xfe trusted atom nope(x: i64) -> i64")
    (src / "spec.mm").write_text(
        "trusted atom fast_path(x: i64) -> i64 {\n    x\n}\n",
        encoding="utf-8",
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="add returns the sum",
        forge_task_spec=None,
        detected_language="python",
        errors=[],
    )
    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src)

    assert [entry["atom"] for entry in result.trusted_atoms] == ["fast_path"]
    # The skipped file leaves a hole in the trusted-atom scan — it must
    # reach the human-review entrypoint, not vanish silently.
    assert any(
        "unreadable .mm" in step["action"] and "bad.mm" in step["action"]
        for step in result.next_steps
    )
    assert not any(step["priority"] == "info" for step in result.next_steps)


def test_trusted_atoms_in_strings_or_comments_are_not_reported(
    tmp_path: Path,
) -> None:
    """``trusted atom`` text inside a .mm comment or string literal is
    documentation, not a declaration — only real declarations surface."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "spec.mm").write_text(
        "// trusted atom commented(x: i64) -> i64\n"
        'atom docs() -> i64 { return "trusted atom in_string() -> i64"; }\n'
        "atom multi() -> i64 {\n"
        '    let s = "\n'
        "    trusted atom hidden(x: i64) -> i64\n"
        '";\n'
        "}\n"
        "trusted atom real(x: i64) -> i64 {\n    x\n}\n",
        encoding="utf-8",
    )
    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=MagicMock(),
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src)

    assert [entry["atom"] for entry in result.trusted_atoms] == ["real"]


def test_format_result_report_renders_trusted_atom_locations() -> None:
    """The formatted finding list must keep file:line for trusted atoms."""
    from agent.report_formatter_core import _finding_lines

    lines = _finding_lines(
        {
            "trusted_atoms": [
                {
                    "file": "spec.mm",
                    "atom": "fast_path",
                    "line": 7,
                    "severity": "warning",
                    "message": "trusted atom `fast_path` skips Z3 verification",
                }
            ]
        },
        "en",
    )
    assert lines == [
        "- `trusted_atoms`",
        "  - **warning** `spec.mm:7`: trusted atom `fast_path` skips Z3 "
        "verification",
    ]


def _spec_diagnostic_pipeline(
    foreign_results: list[dict[str, object]],
    cross_reports: list[CrossValidationReport],
) -> AuditPipeline:
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw preserves balances",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.side_effect = foreign_results
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.side_effect = cross_reports
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify
    return AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    )


def _write_withdraw(path: Path) -> Path:
    path.write_text(
        "def withdraw(balance: int, amount: int) -> int:\n    return balance - amount\n",
        encoding="utf-8",
    )
    return path


def test_audit_spec_gap_alone_passes_with_spec_diagnostics(tmp_path: Path) -> None:
    source = _write_withdraw(tmp_path / "payment.py")
    result = _spec_diagnostic_pipeline(
        [{"success": True, "report": {}}],
        [CrossValidationReport(spec_stronger_than_impl=["withdraw"], coverage_ratio=1.0)],
    ).audit_file(source, "python")

    assert result.cross_validation_gaps
    assert result.verification_violations == []
    assert result.success is True
    assert result.finding_counts == {
        "code": 0,
        "confirmed": 0,
        "spec": len(result.cross_validation_gaps),
        "model_limitations": 0,
        "errors": 0,
    }
    first_line = result.report.splitlines()[0]
    assert first_line.startswith("Audit passed with ")
    assert "spec diagnostic" in first_line
    assert "finding_counts: code=0" in result.report
    payload = json.loads(_format_result(result, "json"))
    assert payload["finding_counts"]["spec"] >= 1
    assert payload["success"] is True


def test_audit_code_violation_still_fails(tmp_path: Path) -> None:
    source = _write_withdraw(tmp_path / "payment.py")
    result = _spec_diagnostic_pipeline(
        [{"success": False, "errors": ["withdraw can return a negative balance"]}],
        [CrossValidationReport(coverage_ratio=1.0)],
    ).audit_file(source, "python")

    assert result.success is False
    assert result.finding_counts["code"] >= 1
    assert result.finding_counts["spec"] == 0
    assert result.report.splitlines()[0].startswith("Audit found issues: ")


def test_audit_code_violation_and_spec_gap_counts_both(tmp_path: Path) -> None:
    source = _write_withdraw(tmp_path / "payment.py")
    result = _spec_diagnostic_pipeline(
        [{"success": False, "errors": ["withdraw can return a negative balance"]}],
        [CrossValidationReport(spec_stronger_than_impl=["withdraw"], coverage_ratio=1.0)],
    ).audit_file(source, "python")

    assert result.success is False
    assert result.finding_counts["code"] == len(result.verification_violations) >= 1
    assert result.finding_counts["spec"] == len(result.cross_validation_gaps) >= 1


def test_audit_clean_file_has_zero_finding_counts(tmp_path: Path) -> None:
    source = _write_withdraw(tmp_path / "payment.py")
    result = _spec_diagnostic_pipeline(
        [{"success": True, "report": {}}],
        [CrossValidationReport(coverage_ratio=1.0)],
    ).audit_file(source, "python")

    assert result.success is True
    assert result.finding_counts == {"code": 0, "confirmed": 0, "spec": 0, "model_limitations": 0, "errors": 0}
    assert result.report.splitlines()[0].startswith("Audit passed: ")


def test_audit_directory_separates_spec_diagnostic_files(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    for name in ("a_clean.py", "b_spec_gap.py", "c_violation.py"):
        _write_withdraw(source_dir / name)
    result = _spec_diagnostic_pipeline(
        [
            {"success": True, "report": {}},
            {"success": True, "report": {}},
            {"success": False, "errors": ["withdraw can return a negative balance"]},
        ],
        [
            CrossValidationReport(coverage_ratio=1.0),
            CrossValidationReport(spec_stronger_than_impl=["withdraw"], coverage_ratio=1.0),
            CrossValidationReport(coverage_ratio=1.0),
        ],
    ).audit_file(source_dir)

    assert isinstance(result, AuditDirectoryResult)
    by_name = {Path(fr.source_file).name: fr for fr in result.file_results}
    assert by_name["a_clean.py"].success is True
    assert by_name["b_spec_gap.py"].success is True
    assert by_name["c_violation.py"].success is False
    assert result.success is False
    assert result.files_with_issues == 1
    assert result.files_with_spec_diagnostics == 1
    assert result.finding_counts["code"] == len(result.verification_violations) >= 1
    assert result.finding_counts["spec"] == len(result.cross_validation_gaps) >= 1
    markdown = _format_result(result, "markdown")
    assert "- files_with_spec_diagnostics: `1`" in markdown
    assert "- finding_counts: `code=" in markdown


def test_audit_directory_with_only_spec_gaps_succeeds(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    for name in ("a.py", "b.py"):
        _write_withdraw(source_dir / name)
    result = _spec_diagnostic_pipeline(
        [{"success": True, "report": {}}, {"success": True, "report": {}}],
        [
            CrossValidationReport(spec_stronger_than_impl=["withdraw"], coverage_ratio=1.0),
            CrossValidationReport(spec_stronger_than_impl=["withdraw"], coverage_ratio=1.0),
        ],
    ).audit_file(source_dir)

    assert isinstance(result, AuditDirectoryResult)
    assert result.success is True
    assert result.files_with_issues == 0
    assert result.files_with_spec_diagnostics == 2


def test_finding_counts_split_encoding_gaps_from_spec() -> None:
    counts = _finding_counts(
        [
            "contradiction: withdraw: ensures clauses are mutually inconsistent",
            "encoding-gap: withdraw: Skipped unsupported Z3 clause",
            "lib.py: encoding-gap: deposit: unknown function: %",
            "over-constrained: withdraw (amount >= 0)",
        ],
        ["withdraw can return a negative balance"],
        ["spec stronger than impl: withdraw"],
        ["audit failed: boom"],
    )
    assert counts == {"code": 1, "confirmed": 0, "spec": 3, "model_limitations": 2, "errors": 1}


def test_finding_counts_text_report_has_no_braces() -> None:
    assert _finding_counts_text({"code": 1, "spec": 2}) == "code=1, spec=2"
    assert _finding_counts_text({}) == "none"


@pytest.mark.parametrize(
    "issues, expected",
    [
        (
            ["malformed-extraction: calc ensures: garbled comparison operators '<= >'"],
            {"code": 0, "confirmed": 0, "spec": 0, "model_limitations": 0, "errors": 1},
        ),
        (
            [
                "lib.py: malformed-extraction: calc requires: split hexadecimal literal '0 xFF'",
                "contradiction: calc: ensures clauses are mutually inconsistent",
            ],
            {"code": 0, "confirmed": 0, "spec": 1, "model_limitations": 0, "errors": 1},
        ),
        (
            ["over-constrained: calc mentions malformed-extraction: in its text"],
            {"code": 0, "confirmed": 0, "spec": 1, "model_limitations": 0, "errors": 0},
        ),
    ],
)
def test_finding_counts_count_malformed_extraction_as_errors(
    issues: list[str], expected: dict[str, int]
) -> None:
    assert _finding_counts(issues, [], [], []) == expected


def test_audit_garbled_operator_clause_is_partial_extraction_not_operational_error(tmp_path: Path) -> None:
    source = tmp_path / "common.py"
    source.write_text("def calc(offset, length):\n    return 0\n", encoding="utf-8")
    malformed_spec = _forge_spec()
    malformed_atoms = cast(list[dict[str, object]], malformed_spec["atoms"])
    malformed_atoms[0]["ensures"] = "balance ==> result >= 0"
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="overflow-safe calculation",
        forge_task_spec=malformed_spec,
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "specs": [{"function_name": "withdraw"}],
        "verification": {"success": True, "report": {"status": "satisfiable", "diagnostics": []}},
    }
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.success is True
    assert result.verification_status == "unverifiable"
    assert result.finding_counts["errors"] == 0
    assert result.finding_counts["code"] == 0
    assert len(result.spec_extraction_gaps) == 1
    assert result.spec_extraction_gaps[0]["action"] == "clause_not_extracted"
    assert result.extraction_status == "partial"
    assert any(
        issue.startswith("not-extracted: withdraw ensures:")
        for issue in result.spec_health_issues
    )
    assert not any(
        issue.startswith("malformed-extraction:") for issue in result.spec_health_issues
    )


def test_audit_canonical_implication_surface_is_recovered_with_machine_readable_evidence(tmp_path: Path) -> None:
    source = tmp_path / "common.py"
    source.write_text("def calc(offset, length):\n    return 0\n", encoding="utf-8")
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "balance == amount ==> result >= 0"
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="overflow-safe calculation",
        forge_task_spec=spec,
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "specs": [{"function_name": "withdraw"}],
        "verification": {"success": True, "report": {"status": "satisfiable", "diagnostics": []}},
    }
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.spec_extraction_gaps == []
    assert len(result.spec_extraction_transformations) == 1
    transformation = result.spec_extraction_transformations[0]
    assert transformation["kind"] == "canonical_implication_surface"
    assert transformation["action"] == "clause_normalized"
    assert transformation["operators"] == ["==>"]
    assert result.extraction_status == "full"
    assert result.verification_status == "unverifiable"
    assert (result.function_verification or {}).get("withdraw") == "unverifiable"
    assert not any(
        issue.startswith("not-extracted: withdraw ensures:")
        for issue in result.spec_health_issues
    )


def test_audit_implication_transformation_tracks_leading_underscore_function(tmp_path: Path) -> None:
    source = tmp_path / "common.py"
    source.write_text("def _calc(offset, length):\n    return 0\n", encoding="utf-8")
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["name"] = "_calc"
    atoms[0]["requires"] = "balance == amount ==> amount >= 0"
    atoms[0]["ensures"] = "balance == amount ==> result >= 0"
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="underscore helper calculation",
        forge_task_spec=spec,
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "specs": [{"function_name": "_calc"}, {"function_name": "calc"}],
        "verification": {"success": True, "report": {"status": "satisfiable", "diagnostics": []}},
    }
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.spec_extraction_transformations[0]["source_atom"] == "_calc"
    assert (result.function_verification or {}).get("_calc") == "unverifiable"
    assert (result.function_verification or {}).get("calc") == "verified"


def test_audit_implication_gaps_track_leading_underscore_function(tmp_path: Path) -> None:
    source = tmp_path / "common.py"
    source.write_text("def _calc(offset, length):\n    return 0\n", encoding="utf-8")
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["name"] = "_calc"
    atoms[0]["requires"] = "balance ==> amount"
    atoms[0]["ensures"] = "balance ==> result"
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="underscore helper gaps",
        forge_task_spec=spec,
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "specs": [{"function_name": "_calc"}, {"function_name": "calc"}],
        "verification": {"success": True, "report": {"status": "satisfiable", "diagnostics": []}},
    }
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert len(result.spec_extraction_gaps) == 2
    assert {row["source_atom"] for row in result.spec_extraction_gaps} == {"_calc"}
    assert (result.function_verification or {}).get("_calc") == "unverifiable"
    assert (result.function_verification or {}).get("calc") == "verified"


def test_canonical_implication_normalization_requires_boolean_shaped_segments() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "balance == amount ==> result >= 0"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "balance == amount => result >= 0"
    assert gaps == []
    assert len(transformations) == 1


def test_canonical_implication_normalization_rejects_bare_left_operand() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "balance ==> result >= 0"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformations == []
    assert len(gaps) == 1


def test_canonical_implication_normalization_rejects_biconditional_shape() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "overflow == true <=> result >= 0"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformations == []
    assert len(gaps) == 1


def test_canonical_implication_normalization_rejects_connective_only_operand() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "overflow && ready ==> result >= 0"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformations == []
    assert len(gaps) == 1


def test_canonical_implication_normalization_rejects_generic_angle_operand() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "Result<Ledger> ==> result >= 0"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformations == []
    assert len(gaps) == 1


def test_canonical_implication_normalization_rejects_incomplete_right_operand() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "overflow == true ==> result >="

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformations == []
    assert len(gaps) == 1


def test_canonical_implication_normalization_rejects_quoted_operator_text() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = 'mode == "x==>y" ==> result >= 0'

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformations == []
    assert len(gaps) == 1


def test_canonical_implication_normalization_handles_boolean_shaped_chain() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "overflow == true ==> balance >= amount ==> result >= 0"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "overflow == true => balance >= amount => result >= 0"
    assert gaps == []
    assert len(transformations) == 1
    assert transformations[0]["operators"] == ["==>", "==>"]


def _directory_file_result(
    source: Path,
    *,
    extraction_status: str,
    spec_extracted: bool,
    success: bool,
) -> AuditResult:
    return _finalize_audit_result(
        AuditResult(
            success=success,
            source_file=str(source),
            language="python",
            spec_extracted=spec_extracted,
            verification_status="verified" if success else "unverifiable",
            extraction_status=extraction_status,
            errors=[] if spec_extracted else ["LLM extraction failed"],
        )
    )


def test_directory_extraction_summary_marks_mixed_file_failure_partial(tmp_path: Path) -> None:
    good = tmp_path / "good.py"
    bad = tmp_path / "bad.py"
    good.write_text("def good():\n    return 1\n", encoding="utf-8")
    bad.write_text("def bad():\n    return 0\n", encoding="utf-8")
    pipeline = AuditPipeline(AgentConfig(api_key="test"))

    def fake_audit_file(path: Path, *_args, **_kwargs) -> AuditResult:
        if path == bad:
            return _directory_file_result(
                path,
                extraction_status="failed",
                spec_extracted=False,
                success=False,
            )
        return _directory_file_result(
            path,
            extraction_status="full",
            spec_extracted=True,
            success=True,
        )

    with patch.object(pipeline, "audit_file", side_effect=fake_audit_file):
        result = pipeline.audit_directory(tmp_path, "python")

    assert result.extraction_summary is not None
    assert result.extraction_summary["status"] == "partial"
    assert result.extraction_summary["full_count"] == 1
    assert result.extraction_summary["failed_count"] == 1
    assert result.extraction_summary["failed_files"] == [str(bad)]
    payload = json.loads(_format_result(result, "json"))
    assert payload["extraction_summary"]["status"] == "partial"
    file_payloads = {row["source_file"]: row for row in payload["file_results"]}
    assert file_payloads[str(good)]["extraction_status"] == "full"
    assert file_payloads[str(bad)]["extraction_status"] == "failed"

    from agent.audit_sarif import audit_exit_code

    assert audit_exit_code(result) == 2


def test_directory_extraction_summary_full_success(tmp_path: Path) -> None:
    source = tmp_path / "good.py"
    source.write_text("def good():\n    return 1\n", encoding="utf-8")
    pipeline = AuditPipeline(AgentConfig(api_key="test"))
    with patch.object(
        pipeline,
        "audit_file",
        return_value=_directory_file_result(
            source,
            extraction_status="full",
            spec_extracted=True,
            success=True,
        ),
    ):
        result = pipeline.audit_directory(tmp_path, "python")

    assert result.extraction_summary is not None
    assert result.extraction_summary["status"] == "full_success"
    assert result.extraction_summary["failed_count"] == 0


def test_directory_extraction_summary_all_failed_is_failed(tmp_path: Path) -> None:
    source = tmp_path / "bad.py"
    source.write_text("def bad():\n    return 0\n", encoding="utf-8")
    pipeline = AuditPipeline(AgentConfig(api_key="test"))
    with patch.object(
        pipeline,
        "audit_file",
        return_value=_directory_file_result(
            source,
            extraction_status="failed",
            spec_extracted=False,
            success=False,
        ),
    ):
        result = pipeline.audit_directory(tmp_path, "python")

    assert result.extraction_summary is not None
    assert result.extraction_summary["status"] == "failed"
    assert result.extraction_summary["failed_files"] == [str(source)]


def test_directory_extraction_summary_partial_file_without_failed_file_is_partial(tmp_path: Path) -> None:
    full = tmp_path / "full.py"
    partial = tmp_path / "partial.py"
    full.write_text("def full():\n    return 1\n", encoding="utf-8")
    partial.write_text("def partial():\n    return 2\n", encoding="utf-8")
    pipeline = AuditPipeline(AgentConfig(api_key="test"))

    def fake_audit_file(path: Path, *_args, **_kwargs) -> AuditResult:
        return _directory_file_result(
            path,
            extraction_status="partial" if path == partial else "full",
            spec_extracted=True,
            success=True,
        )

    with patch.object(pipeline, "audit_file", side_effect=fake_audit_file):
        result = pipeline.audit_directory(tmp_path, "python")

    assert result.extraction_summary is not None
    assert result.extraction_summary["status"] == "partial"
    assert result.extraction_summary["partial_files"] == [str(partial)]
    assert result.extraction_summary["failed_count"] == 0


@pytest.mark.parametrize(
    "make_path, language, errors",
    [
        (lambda tmp: tmp / "missing", "python", 1),
        (lambda tmp: tmp, "cobol", 1),
        (lambda tmp: tmp / "missing", "cobol", 2),
    ],
)
def test_audit_directory_early_errors_are_counted(
    tmp_path: Path, make_path, language: str, errors: int
) -> None:
    result = AuditPipeline(AgentConfig(api_key="test")).audit_directory(
        make_path(tmp_path), language
    )

    assert result.success is False
    assert len(result.errors) == errors
    assert result.finding_counts == {
        "code": 0,
        "confirmed": 0,
        "spec": 0,
        "model_limitations": 0,
        "errors": errors,
    }
    assert f"errors={errors}" in result.summary


def test_audit_directory_without_supported_files_counts_the_error(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("hello\n", encoding="utf-8")
    result = AuditPipeline(AgentConfig(api_key="test")).audit_directory(tmp_path)

    assert result.success is False
    assert result.finding_counts["errors"] == 1


def test_scan_and_fix_human_report_reads_nested_finding_counts(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    result = AuditDirectoryResult(
        success=True,
        source_dir=str(source_dir),
        language="python",
        total_files=2,
        files_with_spec_diagnostics=1,
        finding_counts={"code": 0, "spec": 2, "model_limitations": 1, "errors": 0},
        summary="Audit directory",
    )

    with patch("agent.audit.AuditPipeline") as pipeline_cls:
        pipeline_cls.return_value.audit_directory.return_value = result
        payload = mcp_server.scan_and_fix(
            str(source_dir), "python", auto_heal=False, output_format="human"
        )

    report = payload["formatted_report"]
    assert "- finding_counts: `code=0, spec=2, model_limitations=1, errors=0`" in report
    assert report.count("- files_with_spec_diagnostics: `1`") == 1


def _fake_completed(
    argv: list[str], rc: int = 0, stdout: str = "", stderr: str = ""
):
    import subprocess

    return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr=stderr)


def _manifest_json(functions: int = 2) -> str:
    return json.dumps(
        {
            "schema_version": "mumei.summaries/v1",
            "context_key": "ck-test",
            "functions": [{"name": f"f{i}"} for i in range(functions)],
        }
    )


def _attempt_report_json(
    *,
    selected: bool = True,
    accepted: bool | None = True,
    check_outcome: str | None = "valid",
    outcome: str = "exited",
    sha256: str = "b" * 64,
) -> str:
    report: dict = {
        "schema_version": "mumei.verify-attempt-report/v1",
        "sequence": {
            "schema_version": "mumei.verifier-attempt-sequence/v1",
            "request_fingerprint": "a" * 64,
            "timeout_ms": 120000,
            "attempts": [],
        },
        "normalized": {
            "schema_version": "mumei.verifier-run-result/v1",
            "request_fingerprint": "a" * 64,
            "attempt_number": 1,
            "timeout_ms": 120000,
            "outcome": outcome,
            "elapsed_ms": 10,
            "stdout": {"sha256": sha256, "size_bytes": 12},
        },
    }
    if selected:
        report["sequence"]["selected_result"] = {
            "attempt_number": 1,
            "output_fingerprint": "c" * 64,
        }
    if check_outcome is not None:
        report["evidence_check"] = {"outcome": check_outcome}
    if accepted is not None:
        report["acceptance"] = {"accepted": accepted}
    return json.dumps(report)


def test_summary_audit_units_groups_go_by_directory(tmp_path: Path) -> None:
    from agent.audit import _summary_audit_units

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    files = []
    for rel in ("pkg/a.go", "pkg/b.go", "main.ts", "lib.rs", "token.sol", "main.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
        files.append(path)

    units = _summary_audit_units(tmp_path, files)

    by_route = {}
    for route, unit, argv in units:
        by_route.setdefault(route, []).append((unit, argv))
    assert sorted(by_route) == [
        "go-summaries",
        "rust-summaries",
        "sol-summaries",
        "ts-summaries",
    ]
    assert len(by_route["go-summaries"]) == 1
    _, go_argv = by_route["go-summaries"][0]
    assert go_argv.count("--source") == 2  # one unit for the whole package dir
    assert all(len(args) == 1 for _, args in by_route["ts-summaries"])
    # python has no declared summary route — it is not a unit
    assert "main.py" not in {
        arg for entries in by_route.values() for _, argv in entries for arg in argv
    }


def test_collect_summary_audits_emitted_and_skipped(tmp_path: Path) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    go = tmp_path / "pkg" / "a.go"
    go.parent.mkdir()
    go.write_text("x", encoding="utf-8")

    calls: list[list[str]] = []

    def runner(argv: list[str]):
        calls.append(argv)
        return _fake_completed(argv, stdout=_manifest_json())

    entries = _collect_summary_audits(tmp_path, [ts, go], None, runner=runner)

    assert entries == [
        {"route": "ts-summaries", "unit": "main.ts", "status": "emitted",
         "context_key": "ck-test", "function_count": 2},
        {"route": "go-summaries", "unit": "pkg", "status": "skipped_no_helper"},
    ]
    # the go unit never spawned — no helper was declared
    assert calls == [["ts-summaries", str(ts)]]


def test_collect_summary_audits_passes_go_types_helper(tmp_path: Path) -> None:
    from agent.audit import _collect_summary_audits

    go = tmp_path / "pkg" / "a.go"
    go.parent.mkdir()
    go.write_text("x", encoding="utf-8")

    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [go],
        "/opt/go-types",
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=_manifest_json(1)),
    )

    assert entries[0]["status"] == "emitted"
    assert calls[0][:3] == ["go-summaries", "--go-types", "/opt/go-types"]


def test_collect_summary_audits_attempt_runs_attempt_route(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        attempt_timeout_ms=90000,
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=_attempt_report_json()),
    )
    assert calls == [
        ["ts-summaries-attempt", str(ts), "--attempt-timeout", "90000"]
    ]
    assert entries == [
        {
            "route": "ts-summaries",
            "unit": "main.ts",
            "status": "emitted",
            "mode": "attempt",
            "selected": True,
            "manifest_sha256": "b" * 64,
            "check_outcome": "valid",
            "accepted": True,
        }
    ]


def test_collect_summary_audits_attempt_records_envelope_absence(
    tmp_path: Path,
) -> None:
    """An attempt report without the acceptance envelope still
    records emitted — the fields are simply absent, never errors."""
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        attempt_timeout_ms=1000,
        runner=lambda argv: _fake_completed(
            argv,
            stdout=_attempt_report_json(
                selected=False, accepted=None, check_outcome=None
            ),
        ),
    )
    assert entries == [
        {
            "route": "ts-summaries",
            "unit": "main.ts",
            "status": "emitted",
            "mode": "attempt",
            "selected": False,
            "manifest_sha256": "b" * 64,
        }
    ]


def test_collect_summary_audits_attempt_passes_go_types_helper(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    go = tmp_path / "pkg" / "a.go"
    go.parent.mkdir()
    go.write_text("x", encoding="utf-8")
    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [go],
        "/opt/go-types",
        attempt_timeout_ms=5000,
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=_attempt_report_json()),
    )
    assert entries[0]["status"] == "emitted"
    assert calls[0][:3] == [
        "go-summaries-attempt",
        "--go-types",
        "/opt/go-types",
    ]
    assert calls[0][-2:] == ["--attempt-timeout", "5000"]


def test_collect_summary_audits_attempt_mapped_unit_runs_reuse_attempt(
    tmp_path: Path,
) -> None:
    """--enable-summary-attempts + --summaries-manifest-map dispatches
    the <route>-reuse-attempt route: the fingerprint binds the
    manifest's bytes too, and the same acceptance envelope is
    recorded with mode reuse-attempt."""
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text(
        json.dumps({"context_key": "k", "functions": []}),
        encoding="utf-8",
    )
    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        manifest_map={"main.ts": str(manifest)},
        attempt_timeout_ms=90000,
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=_attempt_report_json()),
    )
    assert calls == [
        [
            "ts-summaries-reuse-attempt",
            str(ts),
            "--manifest",
            str(manifest),
            "--attempt-timeout",
            "90000",
        ]
    ]
    assert entries == [
        {
            "route": "ts-summaries",
            "unit": "main.ts",
            "status": "emitted",
            "mode": "reuse-attempt",
            "selected": True,
            "manifest_sha256": "b" * 64,
            "check_outcome": "valid",
            "accepted": True,
        }
    ]


def test_collect_summary_audits_attempt_reuse_passes_go_types_helper(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    go = tmp_path / "pkg" / "a.go"
    go.parent.mkdir()
    go.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text(
        json.dumps({"context_key": "k", "functions": []}),
        encoding="utf-8",
    )
    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [go],
        "/opt/go-types",
        manifest_map={"pkg": str(manifest)},
        attempt_timeout_ms=5000,
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=_attempt_report_json()),
    )
    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "reuse-attempt"
    assert calls == [
        [
            "go-summaries-reuse-attempt",
            "--go-types",
            "/opt/go-types",
            "--source",
            str(go),
            "--manifest",
            str(manifest),
            "--attempt-timeout",
            "5000",
        ]
    ]


def test_collect_summary_audits_attempt_stale_manifest_falls_back(
    tmp_path: Path,
) -> None:
    """A mapped unit whose prior manifest is unreadable or malformed
    falls back to the plain -attempt route with
    reuse_status: stale_manifest — a bad manifest can never weaken
    the audit."""
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    missing = tmp_path / "no-such.json"
    malformed = tmp_path / "bad.json"
    malformed.write_text("{not json", encoding="utf-8")
    not_object = tmp_path / "list.json"
    not_object.write_text("[1]", encoding="utf-8")
    too_big = tmp_path / "big.json"
    too_big.write_bytes(b" " * (1024 * 1024 + 1))

    other = tmp_path / "other.ts"
    other.write_text("x", encoding="utf-8")

    calls: list[list[str]] = []

    def runner(argv: list[str]):
        calls.append(argv)
        return _fake_completed(argv, stdout=_attempt_report_json())

    entries = _collect_summary_audits(
        tmp_path,
        [ts, other],
        None,
        manifest_map={
            "main.ts": str(missing),
            "other.ts": str(not_object),
        },
        attempt_timeout_ms=1000,
        runner=runner,
    )

    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "attempt"
    assert entries[0]["reuse_status"] == "stale_manifest"
    assert str(missing) not in entries[0]["reuse_error"]
    assert "<manifest>" in entries[0]["reuse_error"]
    assert entries[1]["status"] == "emitted"
    assert entries[1]["mode"] == "attempt"
    assert entries[1]["reuse_status"] == "stale_manifest"
    assert calls == [
        ["ts-summaries-attempt", str(ts), "--attempt-timeout", "1000"],
        ["ts-summaries-attempt", str(other), "--attempt-timeout", "1000"],
    ]

    for bad in (malformed, too_big):
        calls.clear()
        entries = _collect_summary_audits(
            tmp_path,
            [ts],
            None,
            manifest_map={"main.ts": str(bad)},
            attempt_timeout_ms=1000,
            runner=runner,
        )
        assert entries[0]["mode"] == "attempt"
        assert entries[0]["reuse_status"] == "stale_manifest"
        assert calls == [
            ["ts-summaries-attempt", str(ts), "--attempt-timeout", "1000"]
        ]


def test_collect_summary_audits_attempt_rejected_reuse_falls_back(
    tmp_path: Path,
) -> None:
    """A reuse-attempt lifecycle that reports a rejected manifest
    (the route exits 0 without a selected, accepted result — e.g. a
    schema-invalid JSON object passing the pre-read) falls back to the
    plain -attempt route, mirroring the non-attempt reuse path."""
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text("{}", encoding="utf-8")

    calls: list[list[str]] = []

    def runner(argv: list[str]):
        calls.append(argv)
        rejected = _attempt_report_json(
            selected=False, accepted=False, check_outcome="failed"
        )
        accepted = _attempt_report_json()
        return _fake_completed(
            argv,
            stdout=rejected if "-reuse-attempt" in argv[0] else accepted,
        )

    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        manifest_map={"main.ts": str(manifest)},
        attempt_timeout_ms=1000,
        runner=runner,
    )

    assert calls == [
        [
            "ts-summaries-reuse-attempt",
            str(ts),
            "--manifest",
            str(manifest),
            "--attempt-timeout",
            "1000",
        ],
        ["ts-summaries-attempt", str(ts), "--attempt-timeout", "1000"],
    ]
    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "attempt"
    assert entries[0]["reuse_status"] == "stale_manifest"
    assert str(manifest) not in entries[0]["reuse_error"]
    # the fallback -attempt report's envelope is what lands
    assert entries[0]["accepted"] is True


def test_collect_summary_audits_attempt_schema_invalid_manifest_falls_back_real_route(
    tmp_path: Path,
) -> None:
    """Real route, no mocks: mapping a schema-invalid manifest (``{}``
    passes the JSON-object pre-read but fails the route's strict
    restore) falls back to the plain -attempt route."""
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("export const g = () => 1\n", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text("{}", encoding="utf-8")

    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        manifest_map={"main.ts": str(manifest)},
        attempt_timeout_ms=60000,
    )

    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "attempt"
    assert entries[0]["reuse_status"] == "stale_manifest"
    assert str(manifest) not in entries[0]["reuse_error"]
    # the real -attempt lifecycle selected and accepted a summary
    assert entries[0]["selected"] is True
    assert entries[0]["accepted"] is True


def test_collect_summary_audits_attempt_reuse_timeout_records_as_is(
    tmp_path: Path,
) -> None:
    """A reuse-attempt lifecycle that never evaluated the manifest —
    a timeout or transport failure, not a rejection — records its
    honest reuse-attempt entry: no stale_manifest label and no
    fallback masking it with a fresh acceptance."""
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text(
        json.dumps({"context_key": "k", "functions": []}),
        encoding="utf-8",
    )

    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        manifest_map={"main.ts": str(manifest)},
        attempt_timeout_ms=1000,
        runner=lambda argv: calls.append(argv)
        or _fake_completed(
            argv,
            stdout=_attempt_report_json(
                selected=False,
                accepted=False,
                check_outcome=None,
                outcome="timeout",
            ),
        ),
    )

    assert len(calls) == 1
    assert calls[0][0] == "ts-summaries-reuse-attempt"
    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "reuse-attempt"
    assert entries[0]["selected"] is False
    assert entries[0]["accepted"] is False
    assert "reuse_status" not in entries[0]


def test_collect_summary_audits_attempt_unmapped_unit_stays_attempt(
    tmp_path: Path,
) -> None:
    """With a manifest map declared, units absent from it run the
    plain -attempt route — only mapped units replay a manifest."""
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    rs = tmp_path / "lib.rs"
    rs.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text(
        json.dumps({"context_key": "k", "functions": []}),
        encoding="utf-8",
    )

    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [rs, ts],
        None,
        manifest_map={"lib.rs": str(manifest)},
        attempt_timeout_ms=1000,
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=_attempt_report_json()),
    )

    by_unit = {entry["unit"]: entry for entry in entries}
    assert by_unit["lib.rs"]["mode"] == "reuse-attempt"
    assert "reuse_status" not in by_unit["lib.rs"]
    assert by_unit["main.ts"]["mode"] == "attempt"
    assert "reuse_status" not in by_unit["main.ts"]
    assert calls == [
        [
            "rust-summaries-reuse-attempt",
            str(rs),
            "--manifest",
            str(manifest),
            "--attempt-timeout",
            "1000",
        ],
        ["ts-summaries-attempt", str(ts), "--attempt-timeout", "1000"],
    ]


def test_audit_directory_reuse_attempt_renders_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: --enable-summary-attempts with a manifest map
    dispatches <route>-reuse-attempt and the rendered summary shows
    mode=reuse-attempt rather than the produce-route detail line."""
    src = tmp_path / "src"
    src.mkdir()
    unit = src / "util.ts"
    unit.write_text("export const g = () => 1\n", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text(
        json.dumps({"context_key": "k", "functions": []}),
        encoding="utf-8",
    )
    seen: list[list[str]] = []
    monkeypatch.setattr(
        "agent.audit._run_summary_route",
        lambda argv: seen.append(argv)
        or _fake_completed(argv, stdout=_attempt_report_json()),
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="x",
        forge_task_spec=None,
        detected_language="python",
        errors=[],
    )

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(
        src,
        enable_summaries=True,
        enable_summary_attempts=True,
        summaries_manifest_map={"util.ts": str(manifest)},
    )

    assert seen == [
        [
            "ts-summaries-reuse-attempt",
            str(unit),
            "--manifest",
            str(manifest),
            "--attempt-timeout",
            "120000",
        ]
    ]
    assert result.summary_audits == [
        {
            "route": "ts-summaries",
            "unit": "util.ts",
            "status": "emitted",
            "mode": "reuse-attempt",
            "selected": True,
            "manifest_sha256": "b" * 64,
            "check_outcome": "valid",
            "accepted": True,
        }
    ]
    assert "mode=reuse-attempt" in result.summary


def test_collect_summary_audits_attempt_failures_stay_advisory(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    rs = tmp_path / "lib.rs"
    rs.write_text("x", encoding="utf-8")

    calls: list[list[str]] = []

    def runner(argv: list[str]):
        calls.append(argv)
        if argv[0] == "ts-summaries-attempt":
            return _fake_completed(argv, rc=1, stderr="refused")
        return _fake_completed(argv, stdout="not json")

    entries = _collect_summary_audits(
        tmp_path, [ts, rs], None, attempt_timeout_ms=1000, runner=runner
    )
    assert [entry["status"] for entry in entries] == ["failed", "failed"]
    assert entries[0]["error"] == "Expecting value: line 1 column 1 (char 0)"
    assert entries[1]["error"] == "refused"
    # runner failure is advisory too — never raises
    def exploding(argv: list[str]):
        raise OSError("spawn failed")

    entries = _collect_summary_audits(
        tmp_path, [ts], None, attempt_timeout_ms=1000, runner=exploding
    )
    assert entries[0]["status"] == "failed"
    assert "spawn failed" in entries[0]["error"]


def test_collect_summary_audits_failure_redacts_checkout_path(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    loud = tmp_path / "rs.rs"
    loud.write_text("x", encoding="utf-8")

    big = tmp_path / "big.ts"
    big.write_text("x", encoding="utf-8")

    def runner(argv: list[str]):
        if argv[0] == "ts-summaries" and argv[1] == str(ts):
            return _fake_completed(
                argv, rc=2, stderr=f"boom in {ts} while parsing"
            )
        if argv[0] == "ts-summaries":
            # route refusals land in a stdout {"error": {...}} document
            return _fake_completed(
                argv,
                rc=2,
                stdout=json.dumps(
                    {"error": {"limit_bytes": 65536, "reason": "source_too_large"},
                     "schema_version": "mumei.ts-scalar-parameter-deps/v1"}
                ),
            )
        return _fake_completed(argv, stdout="not json")

    entries = _collect_summary_audits(
        tmp_path, [ts, loud, big], None, runner=runner
    )

    assert entries[0] == {
        "route": "ts-summaries",
        "unit": "big.ts",
        "status": "failed",
        "error": "source_too_large",
    }
    assert entries[1]["status"] == "failed"
    assert str(tmp_path) not in entries[1]["error"]
    assert "main.ts" in entries[1]["error"]
    assert entries[2] == {
        "route": "rust-summaries",
        "unit": "rs.rs",
        "status": "failed",
        "error": "produce route emitted no manifest JSON",
    }


def test_collect_summary_audits_redacts_declared_helper_path(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    go = tmp_path / "pkg" / "a.go"
    go.parent.mkdir()
    go.write_text("x", encoding="utf-8")

    entries = _collect_summary_audits(
        tmp_path,
        [go],
        "/opt/tools/go-types",
        runner=lambda argv: _fake_completed(
            argv, rc=1, stderr=f"helper /opt/tools/go-types failed at {go}"
        ),
    )
    assert entries[0]["status"] == "failed"
    assert "/opt/tools/go-types" not in entries[0]["error"]
    assert str(tmp_path) not in entries[0]["error"]


def test_audit_directory_collects_summary_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (src / "util.ts").write_text("export const g = () => 1\n", encoding="utf-8")
    pkg = src / "pkg"
    pkg.mkdir()
    (pkg / "a.go").write_text("package pkg\n", encoding="utf-8")

    seen: list[list[str]] = []
    monkeypatch.setattr(
        "agent.audit._run_summary_route",
        lambda argv: seen.append(argv)
        or _fake_completed(argv, stdout=_manifest_json()),
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="x",
        forge_task_spec=None,
        detected_language="python",
        errors=[],
    )

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src, enable_summaries=True)

    assert {
        (entry["route"], entry["unit"], entry["status"])
        for entry in result.summary_audits
    } == {
        ("ts-summaries", "util.ts", "emitted"),
        ("go-summaries", "pkg", "skipped_no_helper"),
    }
    assert seen == [["ts-summaries", str(src / "util.ts")]]
    # advisory only — manifest bytes never land in the result
    assert "functions" not in result.summary_audits[0]
    assert asdict(result)["summary_audits"] == result.summary_audits
    assert "summary_audits:" in result.summary


def test_audit_directory_summary_attempts_default_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """enable_summary_attempts=True with no explicit timeout must
    still run the attempt route — the default bound applies."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "util.ts").write_text("export const g = () => 1\n", encoding="utf-8")

    seen: list[list[str]] = []
    monkeypatch.setattr(
        "agent.audit._run_summary_route",
        lambda argv: seen.append(argv)
        or _fake_completed(argv, stdout=_attempt_report_json()),
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="x",
        forge_task_spec=None,
        detected_language="python",
        errors=[],
    )

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src, enable_summaries=True, enable_summary_attempts=True)

    assert seen == [
        [
            "ts-summaries-attempt",
            str(src / "util.ts"),
            "--attempt-timeout",
            "120000",
        ]
    ]
    assert result.summary_audits == [
        {
            "route": "ts-summaries",
            "unit": "util.ts",
            "status": "emitted",
            "mode": "attempt",
            "selected": True,
            "manifest_sha256": "b" * 64,
            "check_outcome": "valid",
            "accepted": True,
        }
    ]


def test_audit_directory_summaries_opt_in(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "util.ts").write_text("export const g = () => 1\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="x",
        forge_task_spec=None,
        detected_language="typescript",
        errors=[],
    )
    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src)
    assert result.summary_audits == []


def test_audit_parser_accepts_summaries_flags() -> None:
    args = build_parser().parse_args(
        [
            "--code-file", "src",
            "--enable-summaries", "--go-types", "/opt/go-types",
        ]
    )
    assert args.enable_summaries is True
    assert args.go_types == "/opt/go-types"


def test_collect_summary_audits_reuse_consumes_declared_manifest(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    prior = {
        "schema_version": "mumei.summaries/v1",
        "context_key": "ck-old",
        "functions": [{"name": "f0", "deps": []}, {"name": "f1", "deps": []}],
    }
    manifest.write_text(json.dumps(prior), encoding="utf-8")

    calls: list[list[str]] = []

    def runner(argv: list[str]):
        calls.append(argv)
        merged = {
            "schema_version": "mumei.summaries/v1",
            "context_key": "ck-fresh",
            "functions": [
                {"name": "f0", "deps": []},
                {"name": "f1", "deps": ["f0"]},  # derived anew
                {"name": "f2", "deps": []},      # brand new
            ],
        }
        return _fake_completed(argv, stdout=json.dumps(merged))

    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        manifest_map={"main.ts": str(manifest)},
        runner=runner,
    )

    assert entries == [
        {
            "route": "ts-summaries",
            "unit": "main.ts",
            "status": "emitted",
            "mode": "reuse",
            "context_key": "ck-fresh",
            "function_count": 3,
            "reused_function_count": 1,
            "derived_function_count": 2,
        }
    ]
    assert calls == [
        ["ts-summaries-reuse", str(ts), "--manifest", str(manifest)]
    ]


def test_collect_summary_audits_reuse_passes_go_types_helper(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    go = tmp_path / "pkg" / "a.go"
    go.parent.mkdir()
    go.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    # go records are keyed by binding_id + key, not name
    prior = {
        "context_key": "k",
        "functions": [
            {"binding_id": "pkg.F", "key": "F"},
            {"binding_id": "pkg.G", "key": "G"},
        ],
    }
    manifest.write_text(json.dumps(prior), encoding="utf-8")

    calls: list[list[str]] = []
    merged = {
        "context_key": "ck-fresh",
        "functions": [
            {"binding_id": "pkg.F", "key": "F"},          # reused
            {"binding_id": "pkg.G", "key": "G", "new": 1},  # derived
            {"binding_id": "pkg.H", "key": "H"},          # new
        ],
    }
    entries = _collect_summary_audits(
        tmp_path,
        [go],
        "/opt/go-types",
        manifest_map={"pkg": str(manifest)},
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=json.dumps(merged)),
    )

    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "reuse"
    assert entries[0]["reused_function_count"] == 1
    assert entries[0]["derived_function_count"] == 2
    assert calls == [
        [
            "go-summaries-reuse",
            "--go-types",
            "/opt/go-types",
            "--source",
            str(go),
            "--manifest",
            str(manifest),
        ]
    ]


def test_collect_summary_audits_stale_manifest_falls_back_to_produce(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    missing = tmp_path / "no-such.json"
    malformed = tmp_path / "bad.json"
    malformed.write_text("{not json", encoding="utf-8")
    not_object = tmp_path / "list.json"
    not_object.write_text("[1]", encoding="utf-8")
    too_big = tmp_path / "big.json"
    too_big.write_bytes(b" " * (1024 * 1024 + 1))

    other = tmp_path / "other.ts"
    other.write_text("x", encoding="utf-8")

    calls: list[list[str]] = []

    def runner(argv: list[str]):
        calls.append(argv)
        return _fake_completed(argv, stdout=_manifest_json())

    entries = _collect_summary_audits(
        tmp_path,
        [ts, other],
        None,
        manifest_map={
            "main.ts": str(missing),
            "other.ts": str(not_object),
        },
        runner=runner,
    )

    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "produce"
    assert entries[0]["reuse_status"] == "stale_manifest"
    assert str(missing) not in entries[0]["reuse_error"]
    assert "<manifest>" in entries[0]["reuse_error"]
    assert entries[1]["status"] == "emitted"
    assert entries[1]["mode"] == "produce"
    assert entries[1]["reuse_status"] == "stale_manifest"
    # produce route ran for both stale units; no reuse argv spawned
    assert calls == [["ts-summaries", str(ts)], ["ts-summaries", str(other)]]

    # malformed JSON and oversized manifests fail the same way
    for bad in (malformed, too_big):
        calls.clear()
        entries = _collect_summary_audits(
            tmp_path,
            [ts],
            None,
            manifest_map={"main.ts": str(bad)},
            runner=runner,
        )
        assert entries[0]["mode"] == "produce"
        assert entries[0]["reuse_status"] == "stale_manifest"
        assert calls == [["ts-summaries", str(ts)]]


def test_collect_summary_audits_rejected_reuse_falls_back_to_produce(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    manifest = tmp_path / "prior.json"
    manifest.write_text(
        json.dumps({"context_key": "k", "functions": []}), encoding="utf-8"
    )

    calls: list[list[str]] = []

    def runner(argv: list[str]):
        calls.append(argv)
        if argv[0] == "ts-summaries-reuse":
            return _fake_completed(
                argv, rc=2, stderr=f"manifest {manifest} context mismatch"
            )
        return _fake_completed(argv, stdout=_manifest_json())

    entries = _collect_summary_audits(
        tmp_path,
        [ts],
        None,
        manifest_map={"main.ts": str(manifest)},
        runner=runner,
    )

    assert entries[0]["status"] == "emitted"
    assert entries[0]["mode"] == "produce"
    assert entries[0]["reuse_status"] == "stale_manifest"
    assert str(manifest) not in entries[0]["reuse_error"]
    assert calls == [
        ["ts-summaries-reuse", str(ts), "--manifest", str(manifest)],
        ["ts-summaries", str(ts)],
    ]


def test_collect_summary_audits_unmapped_unit_stays_produce(
    tmp_path: Path,
) -> None:
    from agent.audit import _collect_summary_audits

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")
    rs = tmp_path / "lib.rs"
    rs.write_text("x", encoding="utf-8")

    calls: list[list[str]] = []
    entries = _collect_summary_audits(
        tmp_path,
        [rs, ts],
        None,
        manifest_map={"lib.rs": str(tmp_path / "prior.json")},
        runner=lambda argv: calls.append(argv)
        or _fake_completed(argv, stdout=_manifest_json()),
    )

    by_unit = {entry["unit"]: entry for entry in entries}
    # the mapped .rs unit hit a missing manifest -> stale + produce
    assert by_unit["lib.rs"]["mode"] == "produce"
    assert by_unit["lib.rs"]["reuse_status"] == "stale_manifest"
    # the unmapped .ts unit reports produce mode (map was declared)
    assert by_unit["main.ts"]["mode"] == "produce"
    assert "reuse_status" not in by_unit["main.ts"]
    assert calls == [
        ["rust-summaries", str(rs)],
        ["ts-summaries", str(ts)],
    ]


def test_read_summary_manifest_map_validation(tmp_path: Path) -> None:
    from agent.audit import _read_summary_manifest_map

    good = tmp_path / "map.json"
    good.write_text('{"a.rs": "prior.json"}', encoding="utf-8")
    assert _read_summary_manifest_map(good) == {"a.rs": "prior.json"}

    for name, payload in (
        ("list.json", "[1]"),
        ("nested.json", '{"a.rs": {"p": "x"}}'),
        ("num.json", '{"a.rs": 3}'),
    ):
        bad = tmp_path / name
        bad.write_text(payload, encoding="utf-8")
        try:
            _read_summary_manifest_map(bad)
            raise AssertionError(f"{name} should be rejected")
        except ValueError:
            pass

    big = tmp_path / "big.json"
    big.write_bytes(b" " * (1024 * 1024 + 1))
    try:
        _read_summary_manifest_map(big)
        raise AssertionError("oversized map should be rejected")
    except ValueError:
        pass


def test_summaries_manifest_map_requires_enable_summaries(
    tmp_path: Path,
) -> None:
    from agent.audit import build_parser, main

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.ts").write_text("x", encoding="utf-8")
    map_path = tmp_path / "map.json"
    map_path.write_text("{}", encoding="utf-8")

    args = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-summaries",
            "--summaries-manifest-map",
            str(map_path),
        ]
    )
    assert args.summaries_manifest_map == str(map_path)

    no_enable = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--summaries-manifest-map",
            str(map_path),
        ]
    )
    with pytest.raises(SystemExit):
        main(no_enable)


def test_summary_attempts_flag_gating(tmp_path: Path) -> None:
    from agent.audit import build_parser, main

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.ts").write_text("x", encoding="utf-8")
    map_path = tmp_path / "map.json"
    map_path.write_text("{}", encoding="utf-8")

    # attempts require --enable-summaries
    no_enable = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-summary-attempts",
        ]
    )
    with pytest.raises(SystemExit):
        main(no_enable)

    # attempts now combine with the manifest map — a mapped unit runs
    # its *-summaries-reuse-attempt route
    combined = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-summaries",
            "--enable-summary-attempts",
            "--summaries-manifest-map",
            str(map_path),
        ]
    )
    assert combined.enable_summary_attempts is True
    assert combined.summaries_manifest_map == str(map_path)

    ok = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-summaries",
            "--enable-summary-attempts",
            "--summary-attempt-timeout",
            "45000",
        ]
    )
    assert ok.enable_summary_attempts is True
    assert ok.summary_attempt_timeout == 45000


def test_collect_summary_plans_records_plan_documents(tmp_path: Path) -> None:
    from agent.audit import _collect_summary_plans

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")

    entries = _collect_summary_plans(
        tmp_path, [ts], stamp=7, tool_version="1.0.0", histories_path=None
    )

    assert len(entries) == 1
    entry = entries[0]
    assert entry["profile"] == "mumei.ts-scalar-parameter-deps/v1"
    assert entry["status"] == "planned"
    doc = entry["plan"]
    assert doc["schema_version"] == "mumei.summaries-plan/v1"
    assert doc["profile"] == "mumei.ts-scalar-parameter-deps/v1"
    assert doc["plan"]["selected"]["adapter_id"] == "agent.ts-summaries"
    assert doc["observations"][0]["availability"] == "available"
    assert doc["histories"][0]["adapter_id"] == "agent.ts-summaries"
    assert doc["evaluations"]


def test_collect_summary_plans_dedupes_profiles(tmp_path: Path) -> None:
    from agent.audit import _collect_summary_plans

    for rel in ("a.ts", "sub/b.ts", "main.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")

    entries = _collect_summary_plans(
        tmp_path,
        [tmp_path / "a.ts", tmp_path / "sub/b.ts", tmp_path / "main.py"],
        stamp=7,
        tool_version="1.0.0",
        histories_path=None,
    )

    # two ts units collapse into one profile entry; python has no route
    assert [entry["profile"] for entry in entries] == [
        "mumei.ts-scalar-parameter-deps/v1"
    ]


def test_collect_summary_plans_failures_stay_advisory(tmp_path: Path) -> None:
    from agent.audit import _collect_summary_plans

    ts = tmp_path / "main.ts"
    ts.write_text("x", encoding="utf-8")

    # missing histories file → declared load failure, recorded per profile
    entries = _collect_summary_plans(
        tmp_path,
        [ts],
        stamp=7,
        tool_version="1.0.0",
        histories_path=str(tmp_path / "missing.json"),
    )
    assert len(entries) == 1
    assert entries[0]["status"] == "failed"
    assert entries[0]["error"]

    # invalid stamp → declared planner failure, recorded per profile
    entries = _collect_summary_plans(
        tmp_path, [ts], stamp=0, tool_version="1.0.0", histories_path=None
    )
    assert len(entries) == 1
    assert entries[0]["status"] == "failed"
    assert entries[0]["error"]


def test_collect_summary_plans_redacts_histories_path(tmp_path: Path) -> None:
    from agent.audit import _collect_summary_plans

    audited = tmp_path / "src"
    audited.mkdir()
    ts = audited / "main.ts"
    ts.write_text("x", encoding="utf-8")
    histories = tmp_path / "elsewhere" / "histories.json"

    entries = _collect_summary_plans(
        audited,
        [ts],
        stamp=7,
        tool_version="1.0.0",
        histories_path=str(histories),
    )

    assert entries[0]["status"] == "failed"
    assert str(histories) not in entries[0]["error"]
    assert "<histories>" in entries[0]["error"]


def test_audit_directory_collects_summary_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (src / "util.ts").write_text("export const g = () => 1\n", encoding="utf-8")

    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="x",
        forge_task_spec=None,
        detected_language="python",
        errors=[],
    )

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(
        src,
        enable_summaries=True,
        enable_summary_plan=True,
        summary_plan_tool_version="1.0.0",
    )

    assert [entry["profile"] for entry in result.summary_plans] == [
        "mumei.ts-scalar-parameter-deps/v1"
    ]
    entry = result.summary_plans[0]
    assert entry["status"] == "planned"
    assert entry["plan"]["schema_version"] == "mumei.summaries-plan/v1"
    assert asdict(result)["summary_plans"] == result.summary_plans
    assert "summary_plans:" in result.summary
    assert "selected=agent.ts-summaries" in result.summary


def test_audit_directory_summary_plans_opt_in(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "util.ts").write_text("export const g = () => 1\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="x",
        forge_task_spec=None,
        detected_language="typescript",
        errors=[],
    )
    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_directory(src, enable_summaries=True)
    assert result.summary_plans == []


def test_summary_plan_flag_gating(tmp_path: Path) -> None:
    from agent.audit import build_parser, main

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.ts").write_text("x", encoding="utf-8")

    # planning requires --enable-summaries
    no_enable = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-summary-plan",
        ]
    )
    with pytest.raises(SystemExit):
        main(no_enable)

    ok = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-summaries",
            "--enable-summary-plan",
            "--summary-plan-stamp",
            "9",
            "--summary-plan-tool-version",
            "2.0.0",
            "--summary-plan-histories",
            str(tmp_path / "histories.json"),
        ]
    )
    assert ok.enable_summary_plan is True
    assert ok.summary_plan_stamp == 9
    assert ok.summary_plan_tool_version == "2.0.0"
    assert ok.summary_plan_histories == str(tmp_path / "histories.json")

    default = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-summaries",
            "--enable-summary-plan",
        ]
    )
    assert default.summary_plan_stamp == 1
    assert default.summary_plan_tool_version is None
    assert default.summary_plan_histories is None


def _scheduled_verification_files(
    tmp_path: Path,
    both_exit: int | None = None,
    beta_stdout: str | None = None,
    argv_map_override: dict | None = None,
    adapter_required_permissions: tuple[str, ...] = (),
    policy_permissions: tuple[str, ...] = ("process.spawn",),
):
    """Declared inputs for the --enable-scheduled-verification lane."""
    def write(name: str, doc: object) -> str:
        path = tmp_path / f"FAKE_PRIVATE_SCHED_{name}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    profile = "mumei.test/v1"
    contract = {
        "profile": profile,
        "method": "deductive_proof",
        "scope": "unbounded",
        "correspondence_relation": "exact_model",
        "correspondence_status": "assumed",
    }

    def manifest(adapter_id: str) -> dict:
        return {
            "schema_version": "mumei.verifier-adapter/v1",
            "adapter_id": adapter_id,
            "adapter_version": "1.0.0",
            "profiles": [profile],
            "methods": ["deductive_proof"],
            "result_contracts": [contract],
            "input_formats": ["mumei.source-text/v1"],
            "required_permissions": list(adapter_required_permissions),
        }

    alpha_exit = both_exit if both_exit is not None else 3
    beta_exit = both_exit if both_exit is not None else 0
    beta_code = f"import sys; sys.exit({beta_exit})"
    if beta_stdout is not None:
        beta_code = (
            f"import sys; sys.stdout.write({beta_stdout!r}); "
            f"sys.exit({beta_exit})"
        )
    return {
        "request": write(
            "request",
            {
                "profile": profile,
                "method": "deductive_proof",
                "result_contract": contract,
                "input_format": "mumei.source-text/v1",
            },
        ),
        "adapters": write("adapters", [manifest("alpha"), manifest("beta")]),
        "argv_map": write(
            "argv",
            argv_map_override
            if argv_map_override is not None
            else {
                "alpha": [ATTEMPT_PY, "-c", f"import sys; sys.exit({alpha_exit})"],
                "beta": [ATTEMPT_PY, "-c", beta_code],
            },
        ),
        "policy": write(
            "policy",
            {"allowed_permissions": list(policy_permissions), "timeout_ms": 10_000},
        ),
        "observations": write(
            "observations",
            [
                {
                    "adapter_id": "alpha",
                    "availability": "available",
                    "tool_version": "1.0.0",
                    "stamp": 1,
                },
                {
                    "adapter_id": "beta",
                    "availability": "available",
                    "tool_version": "1.0.0",
                    "stamp": 2,
                },
            ],
        ),
    }


def _scheduled_verification_ctx(
    tmp_path: Path,
    both_exit: int | None = None,
    core: str | None = None,
    beta_stdout: str | None = None,
    core_requirement: str | None = None,
    core_requirement_list: str | None = None,
    argv_map_override: dict | None = None,
    adapter_required_permissions: tuple[str, ...] = (),
    policy_permissions: tuple[str, ...] = ("process.spawn",),
):
    files = _scheduled_verification_files(
        tmp_path,
        both_exit=both_exit,
        beta_stdout=beta_stdout,
        argv_map_override=argv_map_override,
        adapter_required_permissions=adapter_required_permissions,
        policy_permissions=policy_permissions,
    )
    argv = [
        "--code-file",
        str(tmp_path / "placeholder.py"),
        "--enable-scheduled-verification",
        "--schedule-request",
        files["request"],
        "--schedule-adapters",
        files["adapters"],
        "--schedule-argv-map",
        files["argv_map"],
        "--schedule-policy",
        files["policy"],
        "--schedule-observations",
        files["observations"],
    ]
    if core is not None:
        argv += ["--schedule-core", core]
    if core_requirement is not None:
        argv += ["--schedule-core-requirement", core_requirement]
    if core_requirement_list is not None:
        argv += ["--schedule-core-requirement-list", core_requirement_list]
    args = build_parser().parse_args(argv)
    return _load_scheduled_verification(args)


def _schedule_check_record(
    *,
    outcome: str = "selected",
    attempt_count: int = 2,
) -> dict:
    return {
        "schema_version": "mumei.attempt-schedule/v1",
        "outcome": outcome,
        "selected_adapter_id": "beta" if outcome == "selected" else None,
        "fallback_permitted": True,
        "max_attempts": MAX_SCHEDULE_ATTEMPTS,
        "attempts": [{} for _ in range(attempt_count)],
        "evidence_check": None,
        "evidence_acceptance": None,
    }


def _schedule_check_diagnostic(
    *,
    outcome: str = "selected",
    attempt_count: int = 2,
) -> dict:
    return {
        "schema_version": "mumei.attempt-schedule-check/v1",
        "schedule_schema_version": "mumei.attempt-schedule/v1",
        "representation": "valid",
        "acceptance": "not_evaluated",
        "outcome": outcome,
        "attempt_count": attempt_count,
        "reported_outcome_meaning": "adapter_self_report",
        "checks_performed": ["representation_gate", "schedule_consistency"],
        "checks_not_performed": [
            "adapter_execution",
            "reported_outcome_truth",
            "evidence_acceptance",
            "embedded_acceptance_validation",
            "claim_truth",
            "producer_authenticity",
            "freshness",
            "resource_enforcement",
            "grade_promotion",
        ],
    }


def _schedule_check_core(
    tmp_path: Path,
    schedule: dict,
    *,
    diagnostic: dict | None = None,
    exit_code: int = 0,
    sentinel: Path | None = None,
) -> Path:
    schedule_bytes = (
        json.dumps(schedule, indent=2, sort_keys=True) + "\n"
    ).encode()
    expected_sha256 = hashlib.sha256(schedule_bytes).hexdigest()
    stdout = json.dumps(diagnostic or _schedule_check_diagnostic())
    core = tmp_path / "mumei-schedule-check-stub"
    script = (
        f"#!{sys.executable}\n"
        "import hashlib, sys\n"
        f"if hashlib.sha256(sys.stdin.buffer.read()).hexdigest() != {expected_sha256!r}:\n"
        "    sys.exit(2)\n"
    )
    if sentinel is not None:
        script += (
            "from pathlib import Path\n"
            f"Path({str(sentinel)!r}).write_text('invoked', encoding='utf-8')\n"
        )
    script += (
        f"sys.stdout.write({stdout!r})\n"
        f"sys.exit({exit_code})\n"
    )
    core.write_text(script, encoding="utf-8")
    core.chmod(0o755)
    return core


def _scheduled_audit_pipeline() -> AuditPipeline:
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="overflow-safe calculation",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "verification": {
            "success": True,
            "report": {"status": "satisfiable"},
        },
    }
    return AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    )


def test_audit_scheduled_verification_records_selected(
    tmp_path: Path,
) -> None:
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=_scheduled_verification_ctx(tmp_path),
    )

    schedule = result.scheduled_verification
    assert schedule["schema_version"] == "mumei.attempt-schedule/v1"
    assert schedule["outcome"] == "selected"
    assert schedule["selected_adapter_id"] == "beta"
    assert [a["adapter_id"] for a in schedule["attempts"]] == ["alpha", "beta"]
    assert result.scheduled_verification_check is None
    # Dispatch record only: the audit verdict is untouched.
    assert result.verification_status == "verified"
    assert "scheduled_verification: outcome=selected attempts=2" in result.report
    assert "FAKE_PRIVATE" not in json.dumps(schedule)
    assert "FAKE_PRIVATE" not in result.report


def test_audit_host_argv_object_with_source_stdin_dispatches(
    tmp_path: Path,
) -> None:
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    ctx = _scheduled_verification_ctx(
        tmp_path,
        argv_map_override={
            "alpha": {
                "argv": [
                    ATTEMPT_PY,
                    "-c",
                    "import sys; from pathlib import Path; "
                    "sys.exit(0 if sys.stdin.buffer.read() == "
                    "Path(sys.argv[-1]).read_bytes() else 3)",
                ],
                "stdin": "source",
            }
        },
        adapter_required_permissions=("filesystem.read", "process.spawn"),
        policy_permissions=("filesystem.read", "process.spawn"),
    )

    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=ctx,
    )

    schedule = result.scheduled_verification
    assert schedule["outcome"] == "selected"
    assert schedule["selected_adapter_id"] == "alpha"
    assert schedule["attempts"][0]["terminal_state"] == "exited"
    assert schedule["attempts"][0]["exit_code"] == 0


def test_audit_records_valid_schedule_check_without_changing_verdict(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    schedule = _schedule_check_record()
    original = copy.deepcopy(schedule)
    core = _schedule_check_core(tmp_path, schedule)
    context = _scheduled_verification_ctx(tmp_path, core=str(core))
    monkeypatch.setattr(
        audit_module,
        "_run_scheduled_verification",
        lambda _context, _source_path: schedule,
    )

    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=context,
    )

    assert result.scheduled_verification_check == {
        "status": "valid",
        "representation": "valid",
        "acceptance": "not_evaluated",
        "schedule_outcome": "selected",
        "attempt_count": 2,
        "reported_outcome_meaning": "adapter_self_report",
        "checks_performed": ["representation_gate", "schedule_consistency"],
        "checks_not_performed": _schedule_check_diagnostic()[
            "checks_not_performed"
        ],
    }
    assert schedule == original
    assert json.loads(_format_result(result, "json"))[
        "scheduled_verification_check"
    ] == result.scheduled_verification_check
    assert result.verification_status == "verified"
    assert result.success is True


@pytest.mark.parametrize(
    ("diagnostic", "exit_code", "expected"),
    [
        (
            _schedule_check_diagnostic(outcome="exhausted"),
            0,
            {"status": "mismatch"},
        ),
        (
            _schedule_check_diagnostic(),
            1,
            {"status": "invalid"},
        ),
    ],
)
def test_audit_schedule_check_mismatch_or_nonzero_is_not_valid(
    tmp_path: Path,
    diagnostic: dict,
    exit_code: int,
    expected: dict,
) -> None:
    schedule = _schedule_check_record()
    core = _schedule_check_core(
        tmp_path,
        schedule,
        diagnostic=diagnostic,
        exit_code=exit_code,
    )
    context = _scheduled_verification_ctx(tmp_path, core=str(core))

    assert audit_module._check_scheduled_verification(context, schedule) == expected


def test_audit_schedule_check_skips_oversize_record_without_core(
    tmp_path: Path, monkeypatch
) -> None:
    schedule = _schedule_check_record()
    sentinel = tmp_path / "core-was-invoked"
    core = _schedule_check_core(tmp_path, schedule, sentinel=sentinel)
    context = _scheduled_verification_ctx(tmp_path, core=str(core))
    monkeypatch.setattr(evidence_check_schedule, "MAX_INPUT_BYTES", 1)

    check = audit_module._check_scheduled_verification(context, schedule)

    assert check == {
        "status": "skipped",
        "reason": "schedule record exceeds the Core input bound",
    }
    assert not sentinel.exists()


def test_audit_schedule_check_skips_without_core_or_for_error_record(
    tmp_path: Path,
) -> None:
    schedule = _schedule_check_record()
    context_without_core = _scheduled_verification_ctx(tmp_path)
    assert (
        audit_module._check_scheduled_verification(context_without_core, schedule)
        is None
    )

    sentinel = tmp_path / "core-was-invoked"
    core = _schedule_check_core(tmp_path, schedule, sentinel=sentinel)
    context_with_core = _scheduled_verification_ctx(tmp_path, core=str(core))
    assert (
        audit_module._check_scheduled_verification(
            context_with_core,
            {"status": "error", "error": "dispatch failed"},
        )
        is None
    )
    assert not sentinel.exists()


def test_audit_schedule_check_error_redacts_declared_paths(
    tmp_path: Path, monkeypatch
) -> None:
    schedule = _schedule_check_record()
    core = tmp_path / "FAKE_PRIVATE_mumei"
    core.write_text("stub", encoding="utf-8")
    context = _scheduled_verification_ctx(tmp_path, core=str(core))

    def fail(*_args):
        raise ValueError(f"failed to check {core}")

    monkeypatch.setattr(evidence_check_schedule, "check_schedule_bytes", fail)
    check = audit_module._check_scheduled_verification(context, schedule)

    assert check == {
        "status": "error",
        "error": "failed to check <declared path>",
    }
    assert "FAKE_PRIVATE" not in check["error"]


def test_audit_schedule_check_clamps_long_policy_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    import dataclasses

    schedule = _schedule_check_record()
    core = tmp_path / "core"
    core.write_text("stub", encoding="utf-8")
    context = _scheduled_verification_ctx(tmp_path, core=str(core))
    context = dataclasses.replace(
        context,
        policy=dataclasses.replace(context.policy, timeout_ms=120_000),
    )
    seen: list[int] = []

    def fake(core, schedule_bytes, attempt_timeout_ms, memory_bound_mb):
        seen.append(attempt_timeout_ms)
        diagnostic = _schedule_check_diagnostic()
        return {
            "normalized": {"exit_code": 0},
            "representation": diagnostic["representation"],
            "acceptance": diagnostic["acceptance"],
            "schedule_outcome": diagnostic["outcome"],
            "attempt_count": diagnostic["attempt_count"],
            "reported_outcome_meaning": diagnostic["reported_outcome_meaning"],
            "checks_performed": diagnostic["checks_performed"],
            "checks_not_performed": diagnostic["checks_not_performed"],
        }

    monkeypatch.setattr(evidence_check_schedule, "check_schedule_bytes", fake)
    check = audit_module._check_scheduled_verification(context, schedule)

    assert seen == [evidence_check_schedule.MAX_CHECK_TIMEOUT_MS]
    assert check is not None and check["status"] == "valid"


def test_audit_schedule_check_text_report_shows_status_and_outcome() -> None:
    result = AuditResult(
        success=True,
        source_file="calc.py",
        language="python",
        spec_extracted=True,
        scheduled_verification_check={
            "status": "valid",
            "schedule_outcome": "selected",
        },
    )

    assert (
        "scheduled_verification_check: status=valid outcome=selected"
        in _build_report(result)
    )


def test_audit_error_schedule_record_has_no_schedule_check_field(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    core = tmp_path / "mumei-unused-stub"
    core.write_text("not invoked", encoding="utf-8")
    context = _scheduled_verification_ctx(tmp_path, core=str(core))
    monkeypatch.setattr(
        audit_module,
        "_run_scheduled_verification",
        lambda _context, _source_path: {
            "status": "error",
            "error": "dispatch failed",
        },
    )

    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=context,
    )

    assert result.scheduled_verification_check is None


@pytest.mark.integration
def test_audit_schedule_check_accepts_real_scheduled_verification_record(
    tmp_path: Path,
) -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    source = tmp_path / "source.mm"
    source.write_text("atom audit_schedule_check() -> i64 ensures result == 0\n")
    context = _scheduled_verification_ctx(tmp_path, core=core)

    schedule = audit_module._run_scheduled_verification(context, source)
    assert schedule.get("status") != "error", schedule
    schedule_bytes = (
        json.dumps(schedule, indent=2, sort_keys=True) + "\n"
    ).encode()
    diagnostic = evidence_check_schedule.check_schedule_bytes(
        core,
        schedule_bytes,
        context.policy.timeout_ms,
        context.memory_bound_mb,
    )
    assert diagnostic["normalized"]["exit_code"] == 0, diagnostic

    check = audit_module._check_scheduled_verification(context, schedule)

    assert check is not None
    assert check["status"] == "valid"
    assert check["schedule_outcome"] == schedule["outcome"]
    assert check["attempt_count"] == len(schedule["attempts"])


def test_audit_scheduled_verification_exhausted_keeps_verdict(
    tmp_path: Path,
) -> None:
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=_scheduled_verification_ctx(tmp_path, both_exit=3),
    )

    schedule = result.scheduled_verification
    assert schedule["outcome"] == "exhausted"
    assert schedule["selected_adapter_id"] is None
    assert result.verification_status == "verified"
    assert result.success is True


def test_audit_scheduled_verification_off_by_default(tmp_path: Path) -> None:
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    result = _scheduled_audit_pipeline().audit_file(source, "python")
    assert result.scheduled_verification is None
    assert "scheduled_verification" not in result.report


def test_audit_scheduled_verification_flag_validation(
    tmp_path: Path, capsys
) -> None:
    src = tmp_path / "calc.py"
    src.write_text("def calc():\n    return 0\n", encoding="utf-8")

    bare = build_parser().parse_args(
        ["--code-file", str(src), "--schedule-request", "x.json"]
    )
    with pytest.raises(SystemExit):
        main(bare)
    assert "--enable-scheduled-verification" in capsys.readouterr().err

    missing = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-scheduled-verification",
            "--schedule-request",
            "x.json",
        ]
    )
    with pytest.raises(SystemExit):
        main(missing)
    err = capsys.readouterr().err
    assert "--schedule-adapters" in err
    assert "--schedule-argv-map" in err
    assert "--schedule-policy" in err




def test_audit_scheduled_verification_default_max_attempts_requires_enable(
    tmp_path: Path, capsys
) -> None:
    src = tmp_path / "calc.py"
    src.write_text("def calc():\n    return 0\n", encoding="utf-8")

    args = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--schedule-max-attempts",
            str(MAX_SCHEDULE_ATTEMPTS),
        ]
    )
    with pytest.raises(SystemExit):
        main(args)
    assert "--enable-scheduled-verification" in capsys.readouterr().err


def test_audit_scheduled_verification_output_overwrite_rejected(
    tmp_path: Path, capsys
) -> None:
    files = _scheduled_verification_files(tmp_path)
    src = tmp_path / "calc.py"
    src.write_text("def calc():\n    return 0\n", encoding="utf-8")
    base_args = [
        "--code-file",
        str(src),
        "--enable-scheduled-verification",
        "--schedule-request",
        files["request"],
        "--schedule-adapters",
        files["adapters"],
        "--schedule-argv-map",
        files["argv_map"],
        "--schedule-policy",
        files["policy"],
    ]

    with pytest.raises(SystemExit):
        main(
            build_parser().parse_args(
                base_args + ["--output", files["policy"]]
            )
        )
    assert "must not overwrite" in capsys.readouterr().err

    alias = tmp_path / "policy_alias.json"
    alias.symlink_to(Path(files["policy"]))
    with pytest.raises(SystemExit):
        main(
            build_parser().parse_args(base_args + ["--output", str(alias)])
        )
    assert "must not overwrite" in capsys.readouterr().err

    # A hardlink is a different path onto the same inode.
    hard = tmp_path / "policy_hardlink.json"
    os.link(Path(files["policy"]), hard)
    with pytest.raises(SystemExit):
        main(
            build_parser().parse_args(base_args + ["--output", str(hard)])
        )
    assert "must not overwrite" in capsys.readouterr().err


def test_audit_scheduled_verification_load_error_redacts(
    tmp_path: Path, capsys
) -> None:
    src = tmp_path / "calc.py"
    src.write_text("def calc():\n    return 0\n", encoding="utf-8")
    missing = str(tmp_path / "FAKE_PRIVATE_request.json")
    args = build_parser().parse_args(
        [
            "--code-file",
            str(src),
            "--enable-scheduled-verification",
            "--schedule-request",
            missing,
            "--schedule-adapters",
            "a.json",
            "--schedule-argv-map",
            "b.json",
            "--schedule-policy",
            "c.json",
        ]
    )
    with pytest.raises(SystemExit):
        main(args)
    err = capsys.readouterr().err
    assert "FAKE_PRIVATE" not in err


def test_audit_scheduled_verification_core_records_evidence(
    tmp_path: Path,
) -> None:
    # Stub Core emitting the v1 representation diagnostic.
    diagnostic = {
        "schema_version": "mumei.evidence-representation-check/v1",
        "evidence_schema_version": "mumei.verification-evidence/v1",
        "representation": "valid",
        "acceptance": "not_evaluated",
        "checks_not_performed": [
            "claim_truth", "file_identity", "freshness",
            "producer_authenticity", "semantic_correspondence",
            "artifact_semantics",
        ],
    }
    expected = "BETA_DECLARED_OUTPUT"
    expected_sha = hashlib.sha256(expected.encode()).hexdigest()
    core = tmp_path / "mumei-stub"
    # Accepts only the selected adapter's exact captured bytes; sha via
    # Python — no mktemp/SHA tool dependency across platforms.
    sha_check = (
        '"%s" -c "import hashlib, sys; '
        'd = sys.stdin.buffer.read(); '
        "sys.exit(0 if hashlib.sha256(d).hexdigest() == '"
        + expected_sha
        + "' else 1)"
        '"'
    ) % sys.executable
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "check" ]; then\n'
        "    " + sha_check + " || exit 1\n"
        "    printf %s '" + json.dumps(diagnostic) + "'\n"
        "    exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=_scheduled_verification_ctx(
            tmp_path, core=str(core), beta_stdout=expected
        ),
    )
    schedule = result.scheduled_verification
    assert schedule["evidence_check"]["outcome"] == "valid"
    assert schedule["evidence_acceptance"]["accepted"] is True
    assert "FAKE_PRIVATE" not in json.dumps(schedule)


def _schedule_requirement(tmp_path: Path) -> Path:
    req = tmp_path / "requirement.json"
    req.write_text(
        json.dumps({"schema_version": "mumei.evidence-requirement/v1"}),
        encoding="utf-8",
    )
    return req


def _schedule_accept_core(tmp_path: Path, verdict: str) -> Path:
    # Stub Core `evidence accept`: binds the descriptor's evidence
    # fingerprint to the stdin bytes it was fed and its requirement
    # fingerprint to the declared requirement file, then emits the
    # verdict with its matching exit code.
    code = 0 if verdict == "accepted" else 1 if verdict == "rejected" else 3
    core = tmp_path / f"mumei-stub-accept-{verdict}"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "accept" ]; then\n'
        '    [ "$5" = "--requirement" ] || exit 4\n'
        '    [ -f "$6" ] || exit 5\n'
        "    sum=$(sha256sum | cut -d' ' -f1)\n"
        "    req=$(sha256sum \"$6\" | cut -d' ' -f1)\n"
        '    printf %s "{\\"schema_version\\":\\"mumei.evidence-acceptance/v1\\",'
        '\\"requirement_fingerprint\\":\\"$req\\",'
        '\\"evidence_fingerprint\\":\\"$sum\\",'
        '\\"acceptance\\":\\"evaluated\\",'
        '\\"verdict\\":\\"' + verdict + '\\"}"\n'
        f"    exit {code}\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    return core


@pytest.mark.parametrize("verdict,accepted", [
    ("accepted", True), ("rejected", False), ("inconclusive", False),
])
def test_audit_scheduled_verification_core_requirement_verdict(
    tmp_path: Path, verdict: str, accepted: bool
) -> None:
    req = _schedule_requirement(tmp_path)
    core = _schedule_accept_core(tmp_path, verdict)
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=_scheduled_verification_ctx(
            tmp_path, core=str(core), core_requirement=str(req)
        ),
    )
    schedule = result.scheduled_verification
    assert schedule["evidence_check"]["outcome"] == verdict
    assert schedule["evidence_acceptance"]["accepted"] is accepted
    assert schedule["evidence_acceptance"]["requirement_fingerprint"] == (
        hashlib.sha256(req.read_bytes()).hexdigest()
    )


def _schedule_requirement_list(tmp_path: Path) -> Path:
    doc = tmp_path / "requirement-list.json"
    doc.write_text(
        json.dumps({
            "schema_version": "mumei.evidence-requirement-list/v1",
            "requirements": [{"schema_version": "mumei.evidence-requirement/v1"}],
        }),
        encoding="utf-8",
    )
    return doc


def _schedule_accept_list_core(tmp_path: Path, verdict: str) -> Path:
    # Stub Core `evidence accept --requirement-list`: binds the evidence
    # fingerprint to the stdin bytes and the requirement-list fingerprint
    # to the declared file, then emits the conjunctive descriptor — with
    # the same stderr verdict note real Core prints on non-accepted
    # outcomes.
    code = 0 if verdict == "accepted" else 1 if verdict == "rejected" else 3
    core = tmp_path / f"mumei-stub-accept-list-{verdict}"
    core.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "evidence" ] && [ "$2" = "accept" ]; then\n'
        '    [ "$5" = "--requirement-list" ] || exit 4\n'
        '    [ -f "$6" ] || exit 5\n'
        "    sum=$(sha256sum | cut -d' ' -f1)\n"
        '    req=$(sha256sum "$6" | cut -d\' \' -f1)\n'
        '    printf %s "{\\"schema_version\\":\\"mumei.evidence-requirement-list-acceptance/v1\\",'
        '\\"requirement_schema_version\\":\\"mumei.evidence-requirement-list/v1\\",'
        '\\"evidence_schema_version\\":\\"mumei.verification-evidence/v1\\",'
        '\\"requirement_list_fingerprint\\":\\"$req\\",'
        '\\"evidence_fingerprint\\":\\"$sum\\",'
        '\\"requirements\\":[{\\"index\\":0,\\"verdict\\":\\"' + verdict + '\\"}],'
        '\\"acceptance\\":\\"evaluated\\",'
        '\\"verdict\\":\\"' + verdict + '\\"}"\n'
        '    [ ' + str(code) + ' -eq 0 ] || echo \'verdict note\' >&2\n'
        f"    exit {code}\n"
        "fi\n"
        "exit 2\n"
    )
    core.chmod(0o755)
    return core


@pytest.mark.parametrize("verdict,accepted", [
    ("accepted", True), ("rejected", False), ("inconclusive", False),
])
def test_audit_scheduled_verification_core_requirement_list_verdict(
    tmp_path: Path, verdict: str, accepted: bool
) -> None:
    req = _schedule_requirement_list(tmp_path)
    core = _schedule_accept_list_core(tmp_path, verdict)
    source = tmp_path / "calc.py"
    source.write_text("def calc():\n    return 0\n", encoding="utf-8")
    result = _scheduled_audit_pipeline().audit_file(
        source,
        "python",
        scheduled_verification=_scheduled_verification_ctx(
            tmp_path, core=str(core), core_requirement_list=str(req)
        ),
    )
    schedule = result.scheduled_verification
    assert schedule["evidence_check"]["outcome"] == verdict
    assert schedule["evidence_acceptance"]["accepted"] is accepted
    assert schedule["evidence_acceptance"]["requirement_fingerprint"] == (
        hashlib.sha256(req.read_bytes()).hexdigest()
    )
    assert "FAKE_PRIVATE" not in json.dumps(schedule)


def test_audit_scheduled_verification_core_requirement_list_needs_core(
    tmp_path: Path,
) -> None:
    req = _schedule_requirement_list(tmp_path)
    files = _scheduled_verification_files(tmp_path)
    args = build_parser().parse_args(
        [
            "--code-file",
            str(tmp_path / "placeholder.py"),
            "--enable-scheduled-verification",
            "--schedule-request",
            files["request"],
            "--schedule-adapters",
            files["adapters"],
            "--schedule-argv-map",
            files["argv_map"],
            "--schedule-policy",
            files["policy"],
            "--schedule-core-requirement-list",
            str(req),
        ]
    )
    with pytest.raises(ValueError, match="--schedule-core-requirement-list"):
        _load_scheduled_verification(args)


def test_audit_scheduled_verification_core_requirement_list_absolute_path(
    tmp_path: Path,
) -> None:
    core = _schedule_accept_list_core(tmp_path, "accepted")
    for bad in ("relative/req-list.json", str(tmp_path / "missing.json")):
        with pytest.raises(ValueError, match="--schedule-core-requirement-list"):
            _scheduled_verification_ctx(
                tmp_path, core=str(core), core_requirement_list=bad
            )


def test_audit_scheduled_verification_core_requirement_list_conflicts(
    tmp_path: Path,
) -> None:
    req = _schedule_requirement(tmp_path)
    req_list = _schedule_requirement_list(tmp_path)
    core = _schedule_accept_list_core(tmp_path, "accepted")
    with pytest.raises(ValueError, match="--schedule-core-requirement-list"):
        _scheduled_verification_ctx(
            tmp_path,
            core=str(core),
            core_requirement=str(req),
            core_requirement_list=str(req_list),
        )


def test_audit_scheduled_verification_core_requirement_needs_core(
    tmp_path: Path,
) -> None:
    req = _schedule_requirement(tmp_path)
    files = _scheduled_verification_files(tmp_path)
    args = build_parser().parse_args(
        [
            "--code-file",
            str(tmp_path / "placeholder.py"),
            "--enable-scheduled-verification",
            "--schedule-request",
            files["request"],
            "--schedule-adapters",
            files["adapters"],
            "--schedule-argv-map",
            files["argv_map"],
            "--schedule-policy",
            files["policy"],
            "--schedule-core-requirement",
            str(req),
        ]
    )
    with pytest.raises(ValueError, match="--schedule-core-requirement"):
        _load_scheduled_verification(args)


def test_audit_scheduled_verification_core_requirement_absolute_path(
    tmp_path: Path,
) -> None:
    core = _schedule_accept_core(tmp_path, "accepted")
    for bad in ("relative/req.json", str(tmp_path / "missing.json")):
        with pytest.raises(ValueError, match="--schedule-core-requirement"):
            _scheduled_verification_ctx(
                tmp_path, core=str(core), core_requirement=bad
            )


def test_audit_scheduled_verification_core_requires_absolute_path(
    tmp_path: Path,
) -> None:
    files = _scheduled_verification_files(tmp_path)
    args = build_parser().parse_args(
        [
            "--code-file",
            str(tmp_path / "placeholder.py"),
            "--enable-scheduled-verification",
            "--schedule-request",
            files["request"],
            "--schedule-adapters",
            files["adapters"],
            "--schedule-argv-map",
            files["argv_map"],
            "--schedule-policy",
            files["policy"],
            "--schedule-core",
            "relative/mumei",
        ]
    )
    with pytest.raises(ValueError, match="--schedule-core"):
        _load_scheduled_verification(args)


def test_audit_pipeline_classifies_verifier_crash_as_operational_error(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(balance: int, amount: int) -> int:\n    return balance - amount\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="withdraw requires balance >= amount",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": False,
        "errors": ["mumei verify failed"],
        "verification": {"success": False, "report": {}, "stderr": "panic"},
    }
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(coverage_ratio=1.0)
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.verification_status == "unverifiable"
    assert result.verification_violations == []
    assert result.errors == ["mumei verify did not produce a verification report"]
    assert result.success is False


def _embedded_counterexample_result(**overrides):
    result = {
        "success": False,
        "function_name": "f",
        "counterexample": {"y": 0},
        "errors": [
            "Python function `f` can divide by `y` without an enforced non-zero precondition (Z3 counterexample: y=0)"
        ],
        "verification": {"success": True, "report": {"status": "verified"}},
    }
    result.update(overrides)
    return result


def test_verification_issue_strings_suppresses_exact_embedded_counterexample() -> None:
    issues = _verification_issue_strings(_embedded_counterexample_result())

    assert issues == [
        "Python function `f` can divide by `y` without an enforced non-zero precondition (Z3 counterexample: y=0)"
    ]


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"errors": []}, "top-level-only fallback remains"),
        ({"counterexample": {"y": 1}}, "different assignment remains"),
        (
            {
                "errors": [
                    "Python function `f` can index `xs[y]` without a bounds contract (Z3 counterexample: y=0, len_xs=0)"
                ]
            },
            "assignment prefix remains",
        ),
        ({"function_name": "g"}, "different function remains"),
        ({"function_name": ""}, "unknown function remains"),
        ({"errors": ["body-port: f: status=refuted counterexample {'y': 0}"]}, "body-port row remains"),
        ({"errors": ["native-replay: f: status=refuted counterexample {'y': 0}"]}, "native replay row remains"),
        ({"counterexample": {"y": 0}, "errors": ["Python function `f` can divide by `y` without an enforced non-zero precondition"]}, "partial detailed row remains"),
        ({"function_name": 0}, "malformed function name remains"),
    ],
)
def test_verification_issue_strings_keeps_non_exact_counterexample(override, reason) -> None:
    result = _embedded_counterexample_result(**override)
    issues = _verification_issue_strings(result)

    assert any(issue.startswith("Z3 Counter-example:") for issue in issues), reason


def test_verification_issue_strings_keeps_nested_report_counterexample_row() -> None:
    result = _embedded_counterexample_result(
        verification={
            "success": False,
            "report": {"status": "failed", "failed": ["f"], "counterexample": {"x": 0}},
        }
    )

    issues = _verification_issue_strings(result)

    assert "Z3 Counter-example: y=0" not in issues
    assert "Z3 Counter-example: x=0" in issues


def test_counterexample_projection_and_body_port_rows_are_not_suppressed() -> None:
    result = _embedded_counterexample_result()
    from agent.audit_reporting import _counterexample_value_dicts

    values = _counterexample_value_dicts(result)
    issues = _verification_issue_strings(result)
    body_port_row = "body-port: f: status=refuted counterexample {'y': 0}"
    native_row = "native-replay: f: status=refuted counterexample {'y': 0}"

    assert values == [{"function_name": "f", "counterexample": {"y": 0}}]
    assert body_port_row not in issues and native_row not in issues
    combined = AuditResult(
        success=False,
        source_file="src/probe.py",
        language="python",
        spec_extracted=True,
        verification_status="refuted",
        verification_violations=[*issues, body_port_row, native_row],
        counterexample_values=values,
    )
    from agent.audit_reporting import _finalize_audit_result

    _finalize_audit_result(combined)

    messages = [row["message"] for row in combined.findings]
    assert body_port_row in messages
    assert native_row in messages
    assert not any(message == "Z3 Counter-example: y=0" for message in messages)
    assert sum(row["category"] == "code" for row in combined.findings) == 3


def test_redundant_counterexample_suppression_reduces_projection_cardinality() -> None:
    violations = _verification_issue_strings(_embedded_counterexample_result())
    result = AuditResult(
        success=False,
        source_file="src/probe.py",
        language="python",
        spec_extracted=True,
        verification_status="refuted",
        verification_violations=violations,
        counterexample_values=[{"function_name": "f", "counterexample": {"y": 0}}],
    )
    from agent.audit_reporting import _finalize_audit_result
    from agent.audit_sarif import sarif_document

    _finalize_audit_result(result)
    sarif = sarif_document(result)

    assert len(result.verification_violations) == 1
    assert len([row for row in result.findings if row["category"] == "code"]) == 1
    assert len(result.findings) == 2
    assert len({row["fingerprint"] for row in result.findings}) == 2
    assert [row["evidence_tier"] for row in result.findings].count("spec_refinement_candidate") == 1
    # SARIF remains derived from the fixed audit keys; the additive
    # refinement-candidate projection does not duplicate the SARIF row.
    assert len(sarif["runs"][0]["results"]) == 1


def test_encoding_gap_reattributed_to_clause_owning_atom() -> None:
    from agent.audit_reporting import _reattribute_encoding_gap_issues

    spec = {
        "atoms": [
            {"name": "fee_cents", "ensures": "result == amount_cents * basis_points // 10000"},
            {"name": "post_payment", "ensures": "result == transfer_cents(updated, 'merchant', 'fees', fee)"},
        ]
    }
    issues = [
        "encoding-gap: fee_cents: spec_lowering_failed: failed to lower ensures clause "
        "'result == transfer_cents(updated, ' merchant ', ' fees ', fee)': Verification Error: "
        "Call to 'transfer_cents': expected 4 argument(s), got 8"
    ]
    rewritten = _reattribute_encoding_gap_issues(issues, spec)
    assert rewritten[0].startswith("encoding-gap: post_payment: ")


def test_encoding_gap_correct_attribution_unchanged() -> None:
    from agent.audit_reporting import _reattribute_encoding_gap_issues

    spec = {
        "atoms": [
            {"name": "foo", "ensures": "result == helper(x, y)"},
            {"name": "bar", "ensures": "result == other(z)"},
        ]
    }
    issues = [
        "encoding-gap: foo: spec_lowering_failed: failed to lower ensures clause "
        "'result == helper(x, y)': Verification Error: Unknown function: helper"
    ]
    rewritten = _reattribute_encoding_gap_issues(issues, spec)
    assert rewritten == issues


def test_encoding_gap_unmatched_clause_keeps_original_atom() -> None:
    from agent.audit_reporting import _reattribute_encoding_gap_issues

    spec = {"atoms": [{"name": "foo", "ensures": "result == x + 1"}]}
    issues = [
        "encoding-gap: foo: spec_lowering_failed: failed to lower ensures clause "
        "'result == something_else entirely': Verification Error"
    ]
    rewritten = _reattribute_encoding_gap_issues(issues, spec)
    assert rewritten == issues


def test_encoding_gap_non_gap_issues_untouched() -> None:
    from agent.audit_reporting import _reattribute_encoding_gap_issues

    spec = {"atoms": [{"name": "foo", "ensures": "result == x + 1"}]}
    issues = ["contradiction: foo: some details", "vacuous: bar"]
    assert _reattribute_encoding_gap_issues(issues, spec) == issues


def test_encoding_gap_reattribute_without_spec_is_noop() -> None:
    from agent.audit_reporting import _reattribute_encoding_gap_issues

    issues = ["encoding-gap: foo: spec_lowering_failed: whatever"]
    assert _reattribute_encoding_gap_issues(issues, None) == issues


def test_encoding_gap_ambiguous_clause_not_reattributed() -> None:
    from agent.audit_reporting import _reattribute_encoding_gap_issues

    spec = {
        "atoms": [
            {"name": "foo", "ensures": "result == compute_value(x)"},
            {"name": "bar", "ensures": "result == compute_value(x)"},
        ]
    }
    issues = [
        "encoding-gap: foo: spec_lowering_failed: failed to lower ensures clause "
        "'result == compute_value(x)': Verification Error: Unknown function: compute_value"
    ]
    # Both atoms carry the same clause text, so the owner is ambiguous and the
    # original attribution must be kept rather than overwritten by first match.
    assert _reattribute_encoding_gap_issues(issues, spec) == issues


def test_encoding_gap_distinct_clauses_unique_owner_still_reattributed() -> None:
    from agent.audit_reporting import _reattribute_encoding_gap_issues

    spec = {
        "atoms": [
            {"name": "foo", "ensures": "result == compute_value(x)"},
            {"name": "bar", "ensures": "result == other_value(y)"},
        ]
    }
    issues = [
        "encoding-gap: foo: spec_lowering_failed: failed to lower ensures clause "
        "'result == other_value(y)': Verification Error: Unknown function: other_value"
    ]
    rewritten = _reattribute_encoding_gap_issues(issues, spec)
    assert rewritten[0].startswith("encoding-gap: bar: ")


def test_audit_result_carries_llm_usage_snapshot(monkeypatch):
    """Additive observability: audit output surfaces honest token counts."""
    from agent import telemetry
    from agent.audit_reporting import _finalize_audit_result
    from agent.audit_models import AuditResult

    telemetry._reset_llm_usage()
    try:
        result = AuditResult(
            success=True,
            source_file="x.py",
            language="python",
            spec_extracted=False,
        )
        finalized = _finalize_audit_result(result)
        # No LLM usage in this process yet -> None (consumers can distinguish
        # "no LLM used" from zero).
        assert finalized.llm_usage is None

        telemetry.record_response_usage(
            type("R", (), {"usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}})()
        )
        finalized2 = _finalize_audit_result(result)
        assert finalized2.llm_usage == {
            "calls": 1,
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
        }
    finally:
        telemetry._reset_llm_usage()


def test_function_verification_from_foreign_result_per_atom_statuses() -> None:
    """Direct helper pin: each per-atom evidence class maps to its status."""
    from agent.audit_reporting import _function_verification_from_foreign_result

    result = {
        "success": False,
        "specs": [
            {"function_name": "withdraw"},
            {"function_name": "deposit"},
            {"function_name": "fee_cents"},
            {"function_name": "post_payment"},
        ],
        "verification": {
            "success": False,
            "report": {
                "status": "failed",
                "verified": 1,
                "failed": 1,
                "diagnostics": [
                    {
                        "atom": "deposit",
                        "failure_type": "postcondition_violated",
                        "severity": "error",
                        "message": "Verification Error: Postcondition (ensures) is not satisfied.",
                    },
                    {
                        "atom": "fee_cents",
                        "failure_type": "unknown_type",
                        "severity": "error",
                        "message": "Verification Error: unknown type annotation",
                    },
                ],
                "counterexample": {"amount": 1},
            },
        },
        "counterexample": {"amount": 1},
        "errors": [],
        "warnings": [],
    }
    mapping = _function_verification_from_foreign_result(
        result,
        spec_health_issues=[
            "blocked-function: post_payment: malformed extraction excluded this function from verification",
        ],
    )
    assert mapping == {
        "withdraw": "verified",
        "deposit": "refuted",
        "fee_cents": "unverifiable",
        "post_payment": "blocked",
    }


def test_function_verification_input_error_marks_all_unverifiable() -> None:
    """A parse-breaking file verifies nothing, so no atom may claim verified."""
    from agent.audit_reporting import _function_verification_from_foreign_result

    result = {
        "success": False,
        "specs": [{"function_name": "withdraw"}],
        "verification": {
            "success": False,
            "report": {"status": "input_error", "diagnostics": []},
        },
        "errors": [],
        "warnings": [],
    }
    mapping = _function_verification_from_foreign_result(result)
    assert mapping == {"withdraw": "unverifiable"}


def test_function_verification_absent_without_verification_report() -> None:
    from agent.audit_reporting import _function_verification_from_foreign_result

    assert _function_verification_from_foreign_result(None) is None
    assert _function_verification_from_foreign_result({"verification": None}) is None
    assert (
        _function_verification_from_foreign_result(
            {"verification": {"success": True, "report": {"status": "verified"}}, "specs": []}
        )
        is None
    )


def test_audit_function_verification_mixed_file_pin(tmp_path: Path) -> None:
    """Mixed file pin: clean atom verified, malformed atom blocked in the mapping."""
    source = tmp_path / "common.py"
    source.write_text("def calc(offset, length):\n    return 0\n", encoding="utf-8")
    mixed_spec = _forge_spec()
    atoms = cast(list[dict[str, object]], mixed_spec["atoms"])
    second = copy.deepcopy(atoms[0])
    second["name"] = "deposit"
    atoms.append(second)
    atoms[0]["ensures"] = (
        "overflow == true <= >((offset + length) > int(0 xFFFFFFFFFFFFFFFF))"
    )
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="overflow-safe calculation",
        forge_task_spec=mixed_spec,
        detected_language="python",
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "specs": [
            {"function_name": "withdraw"},
            {"function_name": "deposit"},
        ],
        "verification": {
            "success": True,
            "report": {"status": "satisfiable", "verified": 2, "diagnostics": []},
        },
        "errors": [],
        "warnings": [],
    }
    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
    ).audit_file(source, "python")

    assert result.function_verification == {
        "withdraw": "blocked",
        "deposit": "verified",
    }
    # File-level semantics unchanged: still unverifiable while a function is unchecked.
    assert result.verification_status == "unverifiable"


def test_function_verification_unattributed_failure_never_overclaims() -> None:
    """Negative control: a counterexample with no atom attribution means some
    atom failed but the report cannot say which — no atom may claim verified."""
    from agent.audit_reporting import _function_verification_from_foreign_result

    result = {
        "success": False,
        "specs": [{"function_name": "withdraw"}, {"function_name": "deposit"}],
        "verification": {
            "success": False,
            "report": {
                "status": "failed",
                "verified": 1,
                "failed": 1,
                "diagnostics": [],
                "counterexample": {"amount": 1},
            },
        },
        "counterexample": {"amount": 1},
        "errors": [],
        "warnings": [],
    }
    mapping = _function_verification_from_foreign_result(result)
    assert mapping == {"withdraw": "unverifiable", "deposit": "unverifiable"}


def test_function_verification_blocked_overlay_matches_underscore_names() -> None:
    """Blocked owner names pass through ``_safe_identifier`` (mumei identifier
    space) while verifier spec names are raw source names — the overlay must
    still match underscore-prefixed helpers."""
    from agent.audit_reporting import _function_verification_from_foreign_result

    result = {
        "success": True,
        "specs": [{"function_name": "_posixify"}, {"function_name": "echo"}],
        "verification": {
            "success": True,
            "report": {"status": "passed", "verified": 2, "diagnostics": []},
        },
        "errors": [],
        "warnings": [],
    }
    mapping = _function_verification_from_foreign_result(
        result,
        spec_health_issues=[
            "blocked-function: posixify: malformed extraction excluded this function from verification",
        ],
    )
    assert mapping == {"_posixify": "blocked", "echo": "verified"}


def test_overlay_refuted_function_evidence() -> None:
    """Body-port/cross-check counterexamples and native-replay violates flip
    the named function to refuted; unnamed evidence never guesses."""
    from agent.audit_reporting import _overlay_refuted_function_evidence

    base = {"withdraw": "verified", "deposit": "unverifiable", "fee": "verified"}
    overlaid = _overlay_refuted_function_evidence(
        base,
        counterexample_values=[
            {"function_name": "withdraw", "counterexample": {"amount": 1}},
            {"function_name": "unknown", "counterexample": {"x": 0}},
        ],
        native_replays=[
            {"function": "deposit", "verdict": "violates", "input": [1]},
            {"function": "fee", "verdict": "meets", "input": [1]},
        ],
    )
    assert overlaid == {"withdraw": "refuted", "deposit": "refuted", "fee": "verified"}


def test_overlay_refuted_adds_evidence_for_unmapped_function() -> None:
    """A refuted function absent from the Z3-lane mapping still surfaces —
    positive defect evidence must not be dropped for namespace reasons."""
    from agent.audit_reporting import _overlay_refuted_function_evidence

    overlaid = _overlay_refuted_function_evidence(
        {"withdraw": "verified"},
        counterexample_values=[{"function_name": "ported_only", "counterexample": {"a": 1}}],
    )
    assert overlaid == {"withdraw": "verified", "ported_only": "refuted"}


def test_overlay_no_evidence_returns_mapping_unchanged() -> None:
    from agent.audit_reporting import _overlay_refuted_function_evidence

    base = {"withdraw": "verified"}
    assert _overlay_refuted_function_evidence(base) == {"withdraw": "verified"}
    assert _overlay_refuted_function_evidence(None) is None


def test_directory_aggregate_propagates_function_verification(tmp_path: Path) -> None:
    """Directory aggregate exposes per-file mappings keyed by file label."""
    from agent.audit_models import AuditDirectoryResult, AuditResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    file_result = AuditResult(
        success=True,
        source_file=str(tmp_path / "pkg" / "mod.py"),
        language="python",
        spec_extracted=True,
        verification_status="verified",
        function_verification={"withdraw": "verified"},
    )
    empty_result = AuditResult(
        success=True,
        source_file=str(tmp_path / "pkg" / "empty.py"),
        language="python",
        spec_extracted=True,
        verification_status="verified",
    )
    directory = AuditDirectoryResult(
        success=True,
        source_dir=str(tmp_path / "pkg"),
        language="python",
        file_results=[file_result, empty_result],
    )
    _aggregate_directory_fixed_keys(directory)
    assert directory.function_verification is not None
    assert list(directory.function_verification.values()) == [{"withdraw": "verified"}]
    assert len(directory.function_verification) == 1

    no_mappings = AuditDirectoryResult(
        success=True,
        source_dir=str(tmp_path / "pkg"),
        language="python",
        file_results=[empty_result],
    )
    _aggregate_directory_fixed_keys(no_mappings)
    assert no_mappings.function_verification is None


def _underspecified(subject: str) -> SpecAmbiguity:
    return SpecAmbiguity(
        classification="underspecified_intent",
        subject=subject,
        evidence="stated but trivial",
        clarification="state it explicitly",
        affects_contract=True,
    )


def test_underspecified_pair_grouping_is_presentational_not_suppression() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)

    _record_underspecified_intent(
        result,
        [_underspecified("alpha.requires"), _underspecified("alpha.ensures"), _underspecified("beta.requires")],
    )

    step = result.next_steps[-1]
    assert "alpha.requires+ensures" in step["action"]
    assert "beta.requires" in step["action"]
    assert step["subjects"] == ["alpha.requires", "alpha.ensures", "beta.requires"]
    assert step["subject_count"] == 3
    assert step["subject_group_count"] == 2
    assert step["subject_groups"][0] == {
        "function": "alpha",
        "clauses": ["requires", "ensures"],
        "subjects": ["alpha.requires", "alpha.ensures"],
        "display": "alpha.requires+ensures",
    }


def test_underspecified_pair_grouping_preserves_unpaired_clause_rows() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)

    _record_underspecified_intent(result, [_underspecified("alpha.ensures")])

    step = result.next_steps[-1]
    assert step["subject_groups"][0]["display"] == "alpha.ensures"
    assert step["subjects"] == ["alpha.ensures"]


def test_underspecified_protocol_context_row_is_additive() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)
    subjects = [
        "__enter__.requires",
        "__enter__.ensures",
        "__exit__.requires",
        "__iter__.requires",
        "__next__.ensures",
        "__getitem__.requires",
        "__len__.ensures",
        "ordinary.requires",
    ]

    _record_underspecified_intent(result, [_underspecified(subject) for subject in subjects])

    main = result.next_steps[-2]
    context = result.next_steps[-1]
    assert main["subject_count"] == len(subjects)
    assert main["subjects"] == sorted(subjects, key=lambda subject: subject.startswith("_"))
    assert context["priority"] == "info"
    assert context["protocol_contexts"]["context_manager_protocol"] == [
        "__enter__.requires",
        "__enter__.ensures",
        "__exit__.requires",
    ]
    assert context["protocol_contexts"]["iterator_protocol"] == ["__iter__.requires", "__next__.ensures"]
    assert context["protocol_contexts"]["sequence_protocol"] == ["__getitem__.requires", "__len__.ensures"]
    assert "ordinary.requires" not in str(context["protocol_contexts"])
    assert "never suppresses" in context["never"]


def test_underspecified_non_protocol_dunder_has_no_context_row() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)

    _record_underspecified_intent(result, [_underspecified("__repr__.requires")])

    assert len(result.next_steps) == 1
    assert "protocol_contexts" not in result.next_steps[0]


def test_underspecified_protocol_context_does_not_complete_contracts() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)

    _record_underspecified_intent(result, [_underspecified("__getitem__.requires"), _underspecified("__getitem__.ensures")])

    assert result.next_steps[0]["subjects"] == ["__getitem__.requires", "__getitem__.ensures"]
    assert result.cross_validation_gaps == []
    assert result.spec_health_issues == []
    assert "never completes" in result.next_steps[1]["never"]




def test_underspecified_provenance_density_prioritizes_docstring_subjects_without_suppression() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)
    density = {"alpha": True, "beta": False}

    _record_underspecified_intent(
        result,
        [_underspecified("beta.requires"), _underspecified("alpha.requires"), _underspecified("alpha.ensures")],
        density,
    )

    main = result.next_steps[0]
    info = result.next_steps[1]
    assert main["subjects"] == ["alpha.requires", "alpha.ensures", "beta.requires"]
    assert main["subject_count"] == 3
    assert main["provenance_density"]["docstring_present"] == ["alpha.requires", "alpha.ensures"]
    assert main["provenance_density"]["source_mention_only"] == ["beta.requires"]
    assert info["priority"] == "info"
    assert info["provenance_density"]["counts"] == {
        "docstring_present": 2,
        "source_mention_only": 1,
        "unknown": 0,
    }
    assert "never suppresses" in info["never"]


def test_underspecified_provenance_density_unknown_rows_remain_visible_without_info_row() -> None:
    result = AuditResult(success=True, source_file="one.py", language="python", spec_extracted=True)

    _record_underspecified_intent(result, [_underspecified("alpha.requires")], {})

    assert len(result.next_steps) == 1
    assert result.next_steps[0]["subjects"] == ["alpha.requires"]
    assert result.next_steps[0]["provenance_density"]["counts"]["unknown"] == 1


def test_python_docstring_presence_is_mechanical_and_parse_failure_is_unknown() -> None:
    from agent.audit_reporting import _python_docstring_presence

    presence = _python_docstring_presence(
        "def documented():\n    \"\"\"doc\"\"\"\n    return 1\n"
        "def undocumented():\n    return 2\n"
    )
    assert presence == {"documented": True, "undocumented": False}
    assert _python_docstring_presence("def broken(:\n") == {}


def test_directory_underspecified_aggregate_uses_group_count_without_changing_subject_count() -> None:
    detail = {
        "priority": "medium",
        "action": "underspecified な意図を明文化（推測で補完しない）: alpha.requires+ensures",
        "command": "mumei-agent validate-spec --input <spec> --format human",
        "subjects": ["alpha.requires", "alpha.ensures"],
        "subject_count": 2,
        "subject_group_count": 1,
    }
    file_result = _file_result_with_steps("only.py", [detail])

    steps = _generate_directory_next_steps(
        AuditDirectoryResult(success=True, source_dir="src", language="python", file_results=[file_result])
    )

    assert "2件（1グループ） / 1ファイル" in steps[0]["action"]
    assert file_result.next_steps == [detail]


def test_audit_main_writes_json_after_producer_tier_validation(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "ok.py"
    source.write_text("def f(x: int) -> int:\n    return x\n", encoding="utf-8")
    output = tmp_path / "audit.json"

    def fake_audit(self, *args, **kwargs):
        return _finalize_audit_result(
            AuditResult(success=True, source_file=str(source), language="python", spec_extracted=True)
        )

    monkeypatch.setattr(AuditPipeline, "audit_file", fake_audit)
    args = build_parser().parse_args([
        "--code-file", str(source), "--language", "python", "--json", "--output", str(output), "--fail-on", "never"
    ])

    main(args)

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["finding_summary"]["schema"] == "mumei.audit-finding-summary/v1"


def test_audit_main_fail_closed_tier_validation_does_not_write_json(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "ok.py"
    source.write_text("def f(x: int) -> int:\n    return x\n", encoding="utf-8")
    output = tmp_path / "audit.json"

    def fake_audit(self, *args, **kwargs):
        return _finalize_audit_result(
            AuditResult(success=True, source_file=str(source), language="python", spec_extracted=True)
        )

    monkeypatch.setattr(AuditPipeline, "audit_file", fake_audit)
    monkeypatch.setattr(
        audit_module,
        "validate_audit_payload",
        lambda payload: {"status": "not_established", "problems": ["fixture contradiction"]},
    )
    args = build_parser().parse_args([
        "--code-file", str(source), "--language", "python", "--json", "--output", str(output), "--fail-on", "never"
    ])

    with pytest.raises(SystemExit) as excinfo:
        main(args)

    assert excinfo.value.code == 2
    assert not output.exists()


@pytest.mark.parametrize(
    ("language", "suffix", "corrupted_clause"),
    [
        ("rust", ".rs", "balance ==> result >= 0"),
        ("solidity", ".sol", "balance ==> result >= 0"),
    ],
)
def test_audit_lane_c_style_garbled_operator_partial_extraction(
    tmp_path: Path,
    language: str,
    suffix: str,
    corrupted_clause: str,
) -> None:
    """Synthetic rs-01/sol-03-style operator corruption is a partial extraction."""
    source = tmp_path / f"lane_c{suffix}"
    source.write_text("// synthetic Lane C extraction fixture\n", encoding="utf-8")
    malformed_spec = _forge_spec()
    malformed_atoms = cast(list[dict[str, object]], malformed_spec["atoms"])
    original_requires = malformed_atoms[0]["requires"]
    malformed_atoms[0]["ensures"] = corrupted_clause
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec=f"synthetic {language} Lane C extraction fixture",
        forge_task_spec=malformed_spec,
        detected_language=language,
    )
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "specs": [{"function_name": "withdraw"}],
        "verification": {"success": True, "report": {"status": "satisfiable", "diagnostics": []}},
    }
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=mumei,
    ).audit_file(source, language)

    assert result.success is True
    assert result.extraction_status == "partial"
    assert result.verification_status == "unverifiable"
    assert result.finding_counts["errors"] == 0
    assert len(result.spec_extraction_gaps) == 1
    gap = result.spec_extraction_gaps[0]
    assert gap["atom"] == "withdraw"
    assert gap["clause"] == "ensures"
    assert gap["operators"] == ["==>"]
    assert gap["action"] == "clause_not_extracted"
    assert "normalized" not in str(gap.get("action", "")).lower()
    assert original_requires == "balance >= amount && amount >= 0"


def test_lane_c_style_garbled_clause_transform_preserves_normal_clauses() -> None:
    spec = _forge_spec()
    atoms = cast(list[dict[str, object]], spec["atoms"])
    atoms[0]["ensures"] = "balance ==> result >= 0"

    transformed, gaps, transformations = _extract_garbled_operator_clauses(spec)

    transformed_atoms = cast(list[dict[str, object]], transformed["atoms"])
    assert transformed_atoms[0]["ensures"] == "true"
    assert transformed_atoms[0]["requires"] == "balance >= amount && amount >= 0"
    assert len(gaps) == 1
    assert gaps[0]["operators"] == ["==>"]
    assert gaps[0]["action"] == "clause_not_extracted"


def test_directory_audit_propagates_lane_c_partial_extraction_to_machine_artifact(tmp_path: Path) -> None:
    """Synthetic multi-file Lane C shape reaches directory extraction metadata."""
    good = tmp_path / "good.rs"
    partial = tmp_path / "partial.rs"
    good.write_text("// synthetic good fixture\n", encoding="utf-8")
    partial.write_text("// synthetic garbled fixture\n", encoding="utf-8")

    def extraction_for(path: Path, *_args, **_kwargs) -> CodeToSpecResult:
        spec = copy.deepcopy(_forge_spec())
        if path == partial:
            atoms = cast(list[dict[str, object]], spec["atoms"])
            atoms[0]["ensures"] = "balance ==> result >= 0"
        return CodeToSpecResult(
            success=True,
            natural_language_spec="synthetic Lane C multi-file fixture",
            forge_task_spec=spec,
            detected_language="rust",
        )

    extractor = MagicMock()
    extractor.extract_from_file.side_effect = extraction_for
    foreign_verifier = MagicMock()
    foreign_verifier.verify.return_value = {
        "success": True,
        "specs": [{"function_name": "withdraw"}],
        "verification": {"success": True, "report": {"status": "satisfiable", "diagnostics": []}},
    }
    mumei = MagicMock()
    mumei.verify.side_effect = _healthy_verify
    pipeline = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=mumei,
    )

    result = pipeline.audit_directory(tmp_path, "rust")

    assert result.extraction_summary is not None
    assert result.extraction_summary["status"] == "partial"
    assert result.extraction_summary["full_files"] == [str(good)]
    assert result.extraction_summary["partial_files"] == [str(partial)]
    assert result.extraction_summary["failed_count"] == 0
    file_results = {row.source_file: row for row in result.file_results}
    assert file_results[str(good)].extraction_status == "full"
    assert file_results[str(good)].spec_extraction_gaps == []
    assert file_results[str(partial)].extraction_status == "partial"
    assert len(file_results[str(partial)].spec_extraction_gaps) == 1
    assert file_results[str(partial)].spec_extraction_gaps[0]["operators"] == ["==>"]

    payload = json.loads(_format_result(result, "json"))
    assert payload["extraction_summary"]["status"] == "partial"
    file_payloads = {row["source_file"]: row for row in payload["file_results"]}
    assert file_payloads[str(good)]["extraction_status"] == "full"
    assert file_payloads[str(partial)]["extraction_status"] == "partial"
    assert file_payloads[str(partial)]["spec_extraction_gaps"][0]["action"] == "clause_not_extracted"


def test_audit_pipeline_provider_error_is_fail_closed(tmp_path: Path, capsys) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(x: int) -> int:\n    return x\n", encoding="utf-8")

    class Provider403(Exception):
        status_code = 403

    client = MagicMock()
    client.chat.completions.create.side_effect = Provider403("quota exceeded")
    foreign_verifier = MagicMock()
    cache_dir = tmp_path / "audit-spec-cache"
    pipeline = AuditPipeline(
        AgentConfig(api_key="sentinel-test-only", spec_cache_dir=str(cache_dir)),
        foreign_code_verifier=foreign_verifier,
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
        client=client,
    )

    result = pipeline.audit_file(source, "python")

    assert result.success is False
    assert result.verification_status == "unverifiable"
    assert result.verification_status != "verified"
    assert result.errors == ["LLM provider error (status 403); requested LLM extraction did not run"]
    foreign_verifier.verify.assert_not_called()
    captured = capsys.readouterr()
    assert "sentinel-test-only" not in str(result.errors)
    assert "sentinel-test-only" not in captured.out
    assert "sentinel-test-only" not in captured.err
    assert not cache_dir.exists() or not list(cache_dir.iterdir())


def test_audit_exit_code_provider_error_is_operational_failure(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(x: int) -> int:\n    return x\n", encoding="utf-8")

    class Provider403(Exception):
        status_code = 403

    client = MagicMock()
    client.chat.completions.create.side_effect = Provider403("quota exceeded")
    pipeline = AuditPipeline(
        AgentConfig(api_key="sentinel-test-only"),
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
        client=client,
    )

    result = pipeline.audit_file(source, "python")

    from agent.audit_sarif import audit_exit_code

    assert audit_exit_code(result) == 2


def test_audit_pipeline_provider_429_keeps_rate_limit_classification(tmp_path: Path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def withdraw(x: int) -> int:\n    return x\n", encoding="utf-8")

    class Provider429(Exception):
        status_code = 429

    client = MagicMock()
    client.chat.completions.create.side_effect = Provider429("quota exhausted")
    result = AuditPipeline(
        AgentConfig(api_key="sentinel-test-only"),
        foreign_code_verifier=MagicMock(),
        cross_validator=MagicMock(),
        mumei_client=MagicMock(),
        client=client,
    ).audit_file(source, "python")

    assert result.success is False
    assert result.skipped_rate_limited is True


def test_audit_legacy_spec_health_certificate_is_explicitly_unverifiable(tmp_path: Path) -> None:
    source = tmp_path / "sample.py"
    source.write_text("def ok(x):\n    return x\n", encoding="utf-8")
    extractor = MagicMock()
    extractor.extract_from_file.return_value = CodeToSpecResult(
        success=True,
        natural_language_spec="identity",
        forge_task_spec=_forge_spec(),
        detected_language="python",
    )
    cross_validator = MagicMock()
    cross_validator.validate_spec_vs_impl.return_value = CrossValidationReport(coverage_ratio=1.0)
    mumei = MagicMock()

    def legacy_verify(source_path, report_dir=None, extra_args=None, **kwargs):
        if extra_args:
            for index, arg in enumerate(extra_args):
                if arg == "--output" and index + 1 < len(extra_args):
                    Path(extra_args[index + 1]).write_text(
                        json.dumps({"atoms": [{"name": "withdraw", "z3_check_result": "unsat"}]}),
                        encoding="utf-8",
                    )
        return {"success": True, "report": {}, "stdout": "", "stderr": ""}

    mumei.verify.side_effect = legacy_verify

    result = AuditPipeline(
        AgentConfig(api_key="test"),
        code_to_spec_extractor=extractor,
        foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
        cross_validator=cross_validator,
        mumei_client=mumei,
    ).audit_file(source, "python")

    assert result.success is False
    assert result.verification_status == "unverifiable"
    assert any(
        issue == "evidence-generation-error: unknown_generation_evidence"
        for issue in result.spec_health_issues
    )

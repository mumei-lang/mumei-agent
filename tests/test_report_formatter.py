"""Regression tests for no-.mm audit report vocabulary."""
from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from agent.audit import (
    AUDIT_CONTRACT_TERMS,
    AUDIT_SCHEMA_KEYS,
    AuditResult,
    _build_report,
    _format_result,
)
from agent.prompts.report_formatter import format_actionable_fix_hint
from agent.report_formatter import format_result_report, format_scan_and_fix_report


def test_actionable_fix_hint_formats_labeled_failed_clause_with_escaped_quotes() -> None:
    label = 'result "must grow"'
    clause = "result > x"

    hint = format_actionable_fix_hint(
        {
            "failure_type": "postcondition_violated",
            "counterexample": {"x": 4},
            "failed_clause": clause,
            "failed_clause_label": label,
        }
    )

    assert (
        'Violated ensures clause "result \\"must grow\\"": result > x'
        in hint
    )


def test_actionable_fix_hint_formats_unlabeled_failed_clause() -> None:
    hint = format_actionable_fix_hint(
        {
            "failure_type": "postcondition_violated",
            "failed_clause": "result >= 0",
        }
    )

    assert "Violated ensures clause: result >= 0" in hint


def test_actionable_fix_hint_explains_ensures_outcomes() -> None:
    cases = [
        (
            "always_false",
            "This clause is false for every input that satisfies requires — "
            "the specification or the body is likely wrong.",
        ),
        (
            "fails_on_some_inputs",
            "This clause holds for some inputs but not all — look for a "
            "missing case in the body or a missing requires.",
        ),
    ]
    for outcome, expected_hint in cases:
        hint = format_actionable_fix_hint(
            {
                "failure_type": "postcondition_violated",
                "failed_clause": "result > x",
                "ensures_outcomes": [
                    None,
                    {"clause": "result > x", "outcome": outcome},
                ],
            }
        )
        assert expected_hint in hint


def test_actionable_fix_hint_ignores_malformed_optional_clause_fields() -> None:
    report = {
        "failure_type": "postcondition_violated",
        "counterexample": {"x": 1},
        "failed_clause": 42,
        "failed_clause_label": ["not", "a", "string"],
        "ensures_outcomes": [
            None,
            {"clause": {}, "outcome": "always_false"},
            "not a dictionary",
        ],
    }
    expected = (
        "The `ensures` clause is not satisfied for inputs: x=1. "
        "Fix the body to satisfy `ensures`, or adjust `ensures` to match actual behaviour."
    )

    assert format_actionable_fix_hint(report) == expected


def test_audit_text_report_keeps_fixed_no_mm_keys_when_empty() -> None:
    result = AuditResult(
        success=True,
        source_file="payment.py",
        language="python",
        spec_extracted=True,
    )

    report = _build_report(result)

    for key in AUDIT_SCHEMA_KEYS:
        assert f"{key}:" in report
    assert "recommendations:" not in report
    assert "repair_hints:" not in report


def test_audit_json_report_uses_next_steps_without_aliases() -> None:
    result = AuditResult(
        success=False,
        source_file="payment.py",
        language="python",
        spec_extracted=True,
        verification_violations=["balance can go negative"],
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

    assert list(k for k in AUDIT_SCHEMA_KEYS if k in payload) == AUDIT_SCHEMA_KEYS
    assert payload["next_steps"] == result.next_steps
    assert "recommendations" not in payload
    assert "actions" not in payload
    assert "repair_hints" not in payload


def test_contract_terms_cover_schema_keys() -> None:
    result = AuditResult(
        success=True,
        source_file="payment.py",
        language="python",
        spec_extracted=True,
    )
    payload = asdict(result)

    assert set(AUDIT_SCHEMA_KEYS).issubset(payload)
    assert set(AUDIT_SCHEMA_KEYS).issubset(AUDIT_CONTRACT_TERMS)
    assert AUDIT_CONTRACT_TERMS["next_steps"].startswith("human-review entrypoint")


def test_scan_and_fix_report_keeps_role_split_and_next_steps_contract() -> None:
    payload = {
        "audit": {
            "success": False,
            "source_file": "payment.py",
            "language": "python",
            "spec_health_issues": [],
            "verification_violations": ["balance can go negative"],
            "cross_validation_gaps": [],
            "next_steps": [
                {
                    "priority": "high",
                    "action": "Run migrate-suggest before trusting generated .mm.",
                    "command": "mumei-agent migrate-suggest --code-file payment.py",
                }
            ],
            "migration_hints": [],
            "healed_files": [],
            "heal_errors": [],
        },
        "next_steps": [
            {
                "priority": "high",
                "action": "Run migrate-suggest before trusting generated .mm.",
                "command": "mumei-agent migrate-suggest --code-file payment.py",
            }
        ],
        "spec_alignment": {
            "success": False,
            "cross_validation_gaps": ["Spec postcondition is not implemented."],
            "next_steps": [
                {
                    "priority": "medium",
                    "action": "Review spec-to-code gaps.",
                    "command": "mumei-agent validate-spec-to-code --format human",
                }
            ],
        },
        "conformance_verification": {
            "success": False,
            "unimplemented_conditions": [
                {
                    "condition": "result == balance_after",
                    "evidence": "missing postcondition",
                    "implementation_symbol": "transfer",
                    "status": "missing",
                }
            ],
            "hidden_specifications": [],
            "verification_violations": ["result differs from required balance"],
            "cross_validation_gaps": ["result differs from required balance"],
            "next_steps": [
                {
                    "priority": "high",
                    "action": "Review conformance traceability before merge.",
                    "command": "mumei-agent verify-conformance --format human",
                }
            ],
        },
        "audit_schema": AUDIT_SCHEMA_KEYS,
        "contract_terms": AUDIT_CONTRACT_TERMS,
    }

    report = format_result_report(payload, "human", lang="en")

    assert "### scan_and_fix role split" in report
    assert "`audit`" in report
    assert "`spec_alignment`" in report
    assert "`conformance_verification`" in report
    assert report.index("### next_steps (V1-E-1)") < report.index(
        "### Human review entrypoints"
    )
    assert "mumei-agent migrate-suggest --code-file payment.py" in report
    assert "mumei-agent validate-spec-to-code --format human" in report
    assert "mumei-agent verify-conformance --format human" in report
    assert "`recommendations`" not in report
    assert "`review_actions`" not in report
    assert "`human_review`" not in report


def _lane_finding(tier: str, message: str, fingerprint: str = "0123456789abcdef") -> dict:
    return {
        "schema": "mumei.audit-findings/v1",
        "category": "code",
        "severity": "error",
        "confidence": "high",
        "verification_basis": "native-replay",
        "evidence_tier": tier,
        "message": message,
        "source_file": "payment.py",
        "line": 1,
        "triage_bucket": "code_review",
        "fingerprint": fingerprint,
    }


def test_human_audit_report_separates_verified_and_hypothesis_lanes() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["native-replay: withdraw violates contract"],
        "findings": [
            _lane_finding("verified_defect_evidence", "native-replay: withdraw violates contract"),
            _lane_finding("llm_hypothesis", "solver-backed row about LLM-influenced extraction", "abcdef0123456789"),
            _lane_finding("spec_quality", "spec weak signal", "1111111111111111"),
        ],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "### Evidence lane separation" in report
    assert "**verified defect evidence lane (default CI gate)**: `1`" in report
    assert "**LLM hypothesis lane (report-only)**: `1`" in report
    assert "other review-only evidence: `1`" in report
    assert "hypotheses never become verified" in report
    assert "not a measured false-alarm-zero claim" in report
    assert report.index("### Evidence lane separation") < report.index("### Findings")


def test_human_audit_report_lane_separation_is_presentational_in_japanese() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["反例が見つかりました"],
        "findings": [
            _lane_finding("verified_defect_evidence", "native-replay: 反例が見つかりました"),
            _lane_finding("llm_hypothesis", "LLM影響抽出上のsolver-backed row"),
        ],
    }

    report = format_result_report(payload, "human", lang="ja")

    assert "### 証拠レーン分離" in report
    assert "verified defect evidence lane（既定CIゲート）" in report
    assert "LLM hypothesis lane（report-only）" in report
    assert "false alarm 0の測定主張ではありません" in report


def test_scan_and_fix_nested_audit_findings_feed_lane_separation() -> None:
    payload = {
        "audit": {
            "success": False,
            "source_file": "payment.py",
            "language": "python",
            "verification_status": "refuted",
            "verification_violations": ["native-replay: withdraw violates contract"],
            "findings": [
                _lane_finding("verified_defect_evidence", "native-replay: withdraw violates contract"),
                _lane_finding("llm_hypothesis", "solver-backed row about LLM-influenced extraction"),
            ],
        },
        "next_steps": [],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "### Evidence lane separation" in report
    assert "**verified defect evidence lane (default CI gate)**: `1`" in report
    assert "**LLM hypothesis lane (report-only)**: `1`" in report


def test_default_human_audit_output_contains_lane_counts_from_finalized_result() -> None:
    result = AuditResult(
        success=False,
        source_file="payment.py",
        language="python",
        spec_extracted=True,
        verification_violations=[
            "Python function `split_cents` can divide by `recipients` without a non-zero contract "
            "(Z3 counterexample: recipients=0)"
        ],
    )
    from agent.audit_reporting import _finalize_audit_result

    result = _finalize_audit_result(result)

    report = _format_result(result, "human")
    verified_line = next(line for line in report.splitlines() if "verified defect evidence lane" in line)
    hypothesis_line = next(line for line in report.splitlines() if "LLM hypothesis lane" in line)

    assert verified_line.endswith("`1`")
    assert hypothesis_line.endswith("`0`")
    assert "false alarm" in report
    assert result.findings[0]["fingerprint"][:12] in report


def test_audit_text_report_contains_lane_counts_without_zero_claim() -> None:
    result = AuditResult(
        success=False,
        source_file="payment.py",
        language="python",
        spec_extracted=True,
        verification_violations=["native-replay: withdraw violates contract"],
    )
    from agent.audit_reporting import _finalize_audit_result

    result = _finalize_audit_result(result)

    assert "evidence_lanes:" in result.report
    assert "verified_defect_evidence=1" in result.report
    assert "llm_hypothesis=0" in result.report
    assert "not-a-false-alarm-zero-claim" in result.report


def test_report_without_finding_rows_omits_lane_section() -> None:
    payload = {
        "success": True,
        "source_file": "empty.py",
        "language": "python",
        "verification_violations": [],
        "findings": [],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "### Evidence lane separation" not in report


# --- Per-finding evidence tier labels in human output (#1673) -------------

_VERIFIED_TAG = "[verified defect evidence · `verified_defect_evidence`] "
_HYPOTHESIS_TAG = "[LLM hypothesis, unverified · `llm_hypothesis`] "
_DIVIDE_MESSAGE = (
    "Python function `split_cents` can divide by `recipients` without a non-zero contract "
    "(Z3 counterexample: recipients=0)"
)


def _human(result: object) -> str:
    return format_result_report(result, "human", lang="en")


def _finding_section(report: str) -> str:
    return report[report.index("### Findings"):]


def _entrypoint_section(report: str) -> str:
    start = report.index("### Human review entrypoints")
    return report[start:report.index("###", start + 3)]


def _finalized(*, llm: bool, source_file: str = "payment.py", **fields) -> AuditResult:
    from agent.audit_reporting import _finalize_audit_result

    fields.setdefault("verification_violations", [_DIVIDE_MESSAGE])
    result = AuditResult(
        success=False,
        source_file=source_file,
        language="python",
        spec_extracted=True,
        spec_extraction_llm=llm,
        **fields,
    )
    result.verification_status = "refuted" if result.verification_violations else "unverifiable"
    return _finalize_audit_result(result)


def test_verified_only_finding_is_labelled_verified_in_every_human_section() -> None:
    result = _finalized(llm=False)
    report = _human(result)

    assert f"  - {_VERIFIED_TAG}{_DIVIDE_MESSAGE}" in _finding_section(report)
    assert _VERIFIED_TAG in _entrypoint_section(report)
    assert "llm_hypothesis`]" not in report
    assert "- evidence_tiers: `verified_defect_evidence=1, llm_hypothesis=0" in report
    assert "- `refuted` basis: verified defect evidence `1` / LLM hypothesis `0`" in report
    assert "rests only on LLM hypothesis" not in report


def test_llm_hypothesis_only_finding_is_labelled_hypothesis_and_refuted_is_qualified() -> None:
    result = _finalized(llm=True)
    report = _human(result)

    assert f"  - {_HYPOTHESIS_TAG}{_DIVIDE_MESSAGE}" in _finding_section(report)
    assert _HYPOTHESIS_TAG in _entrypoint_section(report)
    assert "`verified_defect_evidence`]" not in report
    assert "- evidence_tiers: `verified_defect_evidence=0, llm_hypothesis=1" in report
    assert "`refuted` rests only on LLM hypothesis rows (`1`; verified defect evidence 0)" in report
    assert "report-only under the default gate" in report


def test_deterministic_and_llm_lanes_no_longer_render_identical_human_output() -> None:
    """The #1673 observation: same input, byte-identical human output."""
    deterministic = _human(_finalized(llm=False))
    llm = _human(_finalized(llm=True))

    assert deterministic != llm
    det_lines = {line for line in deterministic.splitlines() if _DIVIDE_MESSAGE in line}
    llm_lines = {line for line in llm.splitlines() if _DIVIDE_MESSAGE in line}
    assert all("verified_defect_evidence" in line for line in det_lines if line.startswith("  - ["))
    assert all("llm_hypothesis" in line for line in llm_lines if line.startswith("  - ["))


def test_mixed_tiers_in_one_payload_label_each_entry_with_its_own_row() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["native-replay: withdraw violates contract", "solver row about LLM extraction"],
        "findings": [
            _lane_finding("verified_defect_evidence", "native-replay: withdraw violates contract"),
            _lane_finding("llm_hypothesis", "solver row about LLM extraction", "abcdef0123456789"),
        ],
    }

    report = format_result_report(payload, "human", lang="en")
    findings = _finding_section(report)

    assert f"  - {_VERIFIED_TAG}native-replay: withdraw violates contract" in findings
    assert f"  - {_HYPOTHESIS_TAG}solver row about LLM extraction" in findings
    assert "- `refuted` basis: verified defect evidence `1` / LLM hypothesis `1`" in report
    assert "- evidence_tiers: `verified_defect_evidence=1, llm_hypothesis=1`" in report


def test_other_tiers_are_labelled_and_broken_down_in_lane_section() -> None:
    result = _finalized(
        llm=False,
        verification_violations=[],
        spec_health_issues=["weak requires for split_cents"],
        cross_validation_gaps=["spec says positive, code allows zero"],
        errors=["mumei verify timed out"],
    )
    report = _human(result)
    findings = _finding_section(report)

    assert "  - [spec quality signal · `spec_quality`] weak requires for split_cents" in findings
    assert "  - [spec quality signal · `spec_quality`] spec says positive, code allows zero" in findings
    assert "other review-only evidence: `3` — `environment=1, spec_quality=2`" in report
    assert "- evidence_tiers: `verified_defect_evidence=0, llm_hypothesis=0, environment=1, spec_quality=2`" in report
    assert "- verification_status: `unverifiable`" in report
    assert "`refuted`" not in report


def test_unsupported_extraction_and_environment_tiers_get_their_own_labels() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "unverifiable",
        "spec_health_issues": ["encoding gap: loop not modelled", "malformed extraction: atom"],
        "findings": [
            _lane_finding("unsupported_extraction", "encoding gap: loop not modelled"),
            _lane_finding("environment", "malformed extraction: atom", "2222222222222222"),
            _lane_finding("spec_refinement_candidate", "spec refinement candidate: split_cents", "3333333333333333"),
        ],
    }

    report = format_result_report(payload, "human", lang="en")
    findings = _finding_section(report)

    assert "  - [unsupported extraction · `unsupported_extraction`] encoding gap: loop not modelled" in findings
    assert "  - [environment · `environment`] malformed extraction: atom" in findings
    assert (
        "- evidence_tiers: `verified_defect_evidence=0, llm_hypothesis=0, environment=1, "
        "spec_refinement_candidate=1, unsupported_extraction=1`"
    ) in report
    assert "`refuted`" not in report


def test_unknown_or_missing_tier_fails_closed_and_is_never_shown_as_verified() -> None:
    missing = _lane_finding("verified_defect_evidence", "row without tier")
    missing.pop("evidence_tier")
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["row with future tier", "row without tier"],
        "findings": [_lane_finding("future_tier", "row with future tier"), missing],
    }

    report = format_result_report(payload, "human", lang="en")
    findings = _finding_section(report)

    assert "  - [unknown tier · `future_tier`] row with future tier" in findings
    assert "  - [unknown tier · `unknown`] row without tier" in findings
    assert "verified defect evidence ·" not in report
    assert "no verified defect evidence or LLM hypothesis row backs `refuted`" in report
    assert "future_tier=1" in report and "unknown=1" in report


def test_equal_message_with_two_tiers_shows_both_instead_of_picking_one() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["same message"],
        "findings": [
            _lane_finding("llm_hypothesis", "same message"),
            _lane_finding("verified_defect_evidence", "same message", "abcdef0123456789"),
        ],
    }

    report = format_result_report(payload, "human", lang="en")

    assert (
        "  - [LLM hypothesis, unverified · `llm_hypothesis`"
        " / verified defect evidence · `verified_defect_evidence`] same message"
    ) in _finding_section(report)


def test_entries_without_matching_row_stay_untagged() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["legacy entry without a row"],
        "migration_hints": [{"function_name": "split_cents", "message": "same message"}],
        "findings": [_lane_finding("verified_defect_evidence", "same message")],
    }

    report = format_result_report(payload, "human", lang="en")
    findings = _finding_section(report)

    assert "  - legacy entry without a row" in findings.splitlines()
    assert "verified_defect_evidence`]" not in findings


def test_directory_entries_match_rows_by_file_label() -> None:
    from agent.audit import AuditDirectoryResult
    from agent.audit_reporting import _aggregate_directory_fixed_keys

    result = AuditDirectoryResult(
        success=False,
        source_dir="src",
        language="python",
        file_results=[
            _finalized(llm=True, source_file="src/a.py"),
            _finalized(llm=False, source_file="src/b.py"),
        ],
    )
    _aggregate_directory_fixed_keys(result)
    report = _human(result)
    findings = _finding_section(report)

    assert f"  - {_HYPOTHESIS_TAG}a.py: {_DIVIDE_MESSAGE}" in findings
    assert f"  - {_VERIFIED_TAG}b.py: {_DIVIDE_MESSAGE}" in findings
    assert "- evidence_tiers: `verified_defect_evidence=1, llm_hypothesis=1" in report


def test_absolute_path_entry_matches_redacted_row_message(tmp_path) -> None:
    source = tmp_path / "payment.py"
    source.write_text("def f(x):\n    return 1 // x\n", encoding="utf-8")
    message = f"mumei verify failed for {source}: refuted"
    result = _finalized(llm=True, source_file=str(source), verification_violations=[message])
    assert result.findings[0]["message"] != message

    report = _human(result)

    tier = result.findings[0]["evidence_tier"]
    assert f"· `{tier}`] {message}" in _finding_section(report)


def test_japanese_tier_labels_and_hypothesis_note() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["反例が見つかりました"],
        "findings": [_lane_finding("llm_hypothesis", "反例が見つかりました")],
    }

    report = format_result_report(payload, "human", lang="ja")

    assert "  - [LLM hypothesis（未検証の仮説） · `llm_hypothesis`] 反例が見つかりました" in report
    assert "`refuted` の根拠は LLM hypothesis `1` 件のみです（verified defect evidence 0件）" in report
    payload["findings"] = [_lane_finding("future_tier", "反例が見つかりました")]
    report = format_result_report(payload, "human", lang="ja")
    assert "[未知のtier · `future_tier`]" in report
    assert "`refuted` を裏付ける verified defect evidence / LLM hypothesis の行はありません" in report
    payload["findings"] = [_lane_finding("verified_defect_evidence", "反例が見つかりました")]
    report = format_result_report(payload, "human", lang="ja")
    assert "`refuted` の根拠: verified defect evidence `1` 件 / LLM hypothesis `0` 件" in report


def test_markdown_format_carries_the_same_tier_labels() -> None:
    result = _finalized(llm=True)

    assert _format_result(result, "markdown") == _format_result(result, "human")
    assert "· `llm_hypothesis`] " in _format_result(result, "markdown")
    assert _HYPOTHESIS_TAG in format_result_report(result, "markdown", lang="en")


def test_scan_and_fix_nested_audit_entries_are_tier_labelled() -> None:
    payload = {
        "audit": {
            "success": False,
            "source_file": "payment.py",
            "language": "python",
            "verification_status": "refuted",
            "verification_violations": ["solver row about LLM extraction"],
            "findings": [_lane_finding("llm_hypothesis", "solver row about LLM extraction")],
        },
        "next_steps": [],
    }

    report = format_result_report(payload, "human", lang="en")

    assert f"    - {_HYPOTHESIS_TAG}solver row about LLM extraction" in _finding_section(report)
    assert _HYPOTHESIS_TAG in _entrypoint_section(report)
    assert "- evidence_tiers: `verified_defect_evidence=0, llm_hypothesis=1`" in report
    assert "`refuted` rests only on LLM hypothesis rows" in report


def test_scan_and_fix_top_level_copies_use_nested_audit_rows() -> None:
    audit = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["solver row about LLM extraction"],
        "cross_validation_gaps": ["gap from LLM extraction"],
        "findings": [
            _lane_finding("llm_hypothesis", "solver row about LLM extraction"),
            _lane_finding("spec_quality", "gap from LLM extraction"),
        ],
    }
    payload = {
        "audit": audit,
        "next_steps": [],
        "verification_status": "refuted",
        "verification_violations": list(audit["verification_violations"]),
        "cross_validation_gaps": list(audit["cross_validation_gaps"]),
        "spec_health_issues": [],
    }

    report = format_result_report(payload, "human", lang="en")
    findings = _finding_section(report)
    entrypoint = _entrypoint_section(report)

    assert f"  - {_HYPOTHESIS_TAG}solver row about LLM extraction" in findings.splitlines()
    assert f"    - {_HYPOTHESIS_TAG}solver row about LLM extraction" in findings.splitlines()
    assert "  - solver row about LLM extraction" not in findings.splitlines()
    assert "  - gap from LLM extraction" not in findings.splitlines()
    assert entrypoint.count(_HYPOTHESIS_TAG) == 2
    assert "spec quality signal · `spec_quality`] gap from LLM extraction" in entrypoint


def test_payload_without_finding_rows_keeps_previous_human_output() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["native-replay: withdraw violates contract"],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "evidence_tiers" not in report
    assert "`refuted` basis" not in report
    assert "  - native-replay: withdraw violates contract" in report
    assert '- `verification_violations`: ["native-replay: withdraw violates contract"]' in report


def test_finding_summary_by_tier_drives_status_line_when_present() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "verified",
        "finding_summary": {"by_tier": {"verified_defect_evidence": 0, "llm_hypothesis": 2, "spec_quality": 0}},
        "findings": [],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "- evidence_tiers: `verified_defect_evidence=0, llm_hypothesis=2`" in report
    assert "`refuted`" not in report


def test_human_tier_labels_leave_json_sarif_text_and_gates_unchanged() -> None:
    from agent.audit_sarif import audit_exit_code, sarif_document

    for llm, tier, exit_code in ((False, "verified_defect_evidence", 1), (True, "llm_hypothesis", 0)):
        result = _finalized(llm=llm)
        before_json = _format_result(result, "json")
        before_sarif = json.dumps(sarif_document(result), sort_keys=True)
        before_text = _format_result(result, "text")

        _human(result)
        _format_result(result, "markdown")

        assert _format_result(result, "json") == before_json
        assert json.dumps(sarif_document(result), sort_keys=True) == before_sarif
        assert _format_result(result, "text") == before_text
        payload = json.loads(before_json)
        assert [row["evidence_tier"] for row in payload["findings"] if row["category"] == "code"] == [tier]
        assert payload["finding_summary"]["by_tier"][tier] == 1
        assert result.verification_violations == [_DIVIDE_MESSAGE]
        assert "[" not in "".join(row["message"][:1] for row in payload["findings"])
        sarif_tiers = [
            entry["properties"]["mumei:evidence_tier"]
            for run in sarif_document(result)["runs"]
            for entry in run["results"]
        ]
        assert tier in sarif_tiers
        assert "· `" not in before_sarif and "· `" not in before_json and "· `" not in before_text
        assert audit_exit_code(result) == exit_code
        assert audit_exit_code(result, fail_on="legacy") == 1
        assert audit_exit_code(result, fail_on="never") == 0


def test_entrypoint_tags_only_the_three_rendered_entries_and_large_inputs_stay_fast() -> None:
    import time

    messages = [f"violation {index}" for index in range(2000)]
    payload = {
        "success": False,
        "source_dir": "src",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": [f"f{index}.py: {message}" for index, message in enumerate(messages)],
        "findings": [
            {**_lane_finding("llm_hypothesis", message), "source_file": f"/abs/src/f{index}.py"}
            for index, message in enumerate(messages)
        ],
    }

    started = time.monotonic()
    report = format_result_report(payload, "human", lang="en")
    elapsed = time.monotonic() - started

    entrypoint = _entrypoint_section(report)
    assert entrypoint.count(_HYPOTHESIS_TAG) == 3
    assert "f3.py: violation 3" not in entrypoint
    assert _finding_section(report).count(_HYPOTHESIS_TAG) == 10
    assert elapsed < 10


# --- U4 scoped audit summary -----------------------------------------------


def test_scoped_summary_deterministic_refutation_keeps_counterexample_visible() -> None:
    result = _finalized(
        llm=False,
        counterexample_values=[
            {"function_name": "split_cents", "counterexample": {"recipients": 0}}
        ],
    )

    report = _human(result)

    assert "### Audit evidence scope" in report
    assert "audit verdict scope (`refuted`)" in report
    assert "defect evidence is limited to the lanes and evidence tiers" in report
    assert "extraction lane: `deterministic extraction lane`" in report
    assert "**verified defect evidence lane (default CI gate)**: `1`" in report
    assert "recipients=0" in report


def test_scoped_summary_verified_fixed_function_does_not_claim_host_body_verification() -> None:
    payload = {
        "success": True,
        "source_file": "fixed.py",
        "language": "python",
        "verification_status": "verified",
        "verification_violations": [],
        "spec_extraction_llm": False,
        "function_verification": {"fixed_last": "verified"},
        "body_ports": [],
        "native_replays": [],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "- Status: **Passed** (within recorded audit scope)" in report
    assert "not whole-host-function verification" in report
    assert "trusted/empty-body boundary" in report
    assert "does not verify host bodies" in report
    assert "per-function combined audit projection: `verified=1`" in report
    assert "optional body-port evidence: none recorded" in report
    assert "host/projection correspondence: semantic equivalence remains unchecked" in report


def test_scoped_summary_no_runtime_atoms_is_not_success_evidence() -> None:
    payload = {
        "success": True,
        "source_file": "constants.py",
        "language": "python",
        "verification_status": "no_runtime_atoms",
        "verification_violations": [],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "audit verdict scope (`no_runtime_atoms`)" in report
    assert "no runtime atoms were available to verify" in report
    assert "absence of findings is not proof" in report
    assert "trusted/empty-body boundary" in report
    assert "extraction lane: `unrecorded`" in report
    assert "combined audit projection" not in report


def test_scoped_summary_unverifiable_surfaces_causes_as_not_established() -> None:
    payload = {
        "success": False,
        "source_file": "wide.py",
        "language": "python",
        "verification_status": "unverifiable",
        "verification_violations": [],
        "triage": {
            "unverifiable": {"encoding_gap": ["wide.py"], "timeout": [], "other": []},
        },
        "finding_summary": {"not_established_files": 1},
    }

    report = format_result_report(payload, "human", lang="en")

    assert "audit verdict scope (`unverifiable`)" in report
    assert "neither proof nor counterexample evidence" in report
    assert "unverifiable causes: `encoding_gap=1`" in report
    assert "not-established files: `1`" in report
    assert "not defect evidence" in report


def test_scoped_summary_llm_hypothesis_stays_report_only() -> None:
    result = _finalized(llm=True)

    report = _human(result)

    assert "extraction lane: `LLM-influenced (model fidelity unverified)`" in report
    assert "**LLM hypothesis lane (report-only)**: `1`" in report
    assert "`refuted` rests only on LLM hypothesis rows" in report
    assert "not whole-host-function verification" not in report


@pytest.mark.parametrize("spec_extracted,extraction_status", [(False, None), (True, "failed")])
@pytest.mark.parametrize("lang,label", [("en", "extraction failed"), ("ja", "抽出失敗")])
def test_scoped_summary_single_file_extraction_failed(
    spec_extracted: bool, extraction_status: str | None, lang: str, label: str
) -> None:
    result = AuditResult(
        success=False,
        source_file="src/failed.py",
        language="python",
        spec_extracted=spec_extracted,
        extraction_status=extraction_status,
        verification_status="unverifiable",
    )

    report = format_result_report(result, "human", lang=lang)

    assert f"- extraction lane: `{label}`" in report.splitlines()
    machine = json.loads(_format_result(result, "json"))
    assert machine["spec_extracted"] is spec_extracted
    assert machine.get("extraction_status") == extraction_status
    assert machine["spec_extraction_llm"] is False


@pytest.mark.parametrize(
    "lang,label,note",
    [
        ("en", "per-function combined audit projection", "final audit status, not host-body proof"),
        ("ja", "関数ごとの統合監査プロジェクション", "最終監査ステータスであり、host本体の証明ではありません"),
    ],
)
def test_scoped_summary_function_refuted_by_native_replay(lang: str, label: str, note: str) -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": [],
        "function_verification": {"withdraw": "refuted"},
        "native_replays": [{"function": "withdraw", "verdict": "violates"}],
    }

    report = format_result_report(payload, "human", lang=lang)

    assert f"- {label}: `refuted=1` ({note})" in report.splitlines()
    assert "native replay evidence: `violates=1`" in report
    assert "per-function extracted-contract projection" not in report


def test_scoped_summary_body_port_and_native_replay_are_bounded_not_host_equivalence() -> None:
    payload = {
        "success": False,
        "source_file": "payment.py",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["body-port: withdraw — status=refuted counterexample {'x': 1}"],
        "body_ports": [
            {"function": "withdraw", "outcome": "refuted", "counterexample": {"x": 1}},
            {"function": "deposit", "outcome": "proven"},
        ],
        "native_replays": [
            {"function": "withdraw", "verdict": "violates"},
            {"function": "deposit", "verdict": "meets"},
        ],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "optional body-port evidence: `proven=1, refuted=1`" in report
    assert "ported-translation evidence, not direct host proof" in report
    assert "native replay evidence: `violates=1, meets=1`" in report
    assert "bounded input executions" in report
    assert "never whole-body equivalence proof" in report


def test_scoped_summary_field_effectiveness_is_measurement_not_host_semantics_proof() -> None:
    payload = {
        "success": True,
        "source_file": "fixed.py",
        "language": "python",
        "verification_status": "verified",
        "verification_violations": [],
        "field_effectiveness": {
            "schema": "mumei-agent.field-effectiveness/v1",
            "summary": {
                "classification": {
                    "discriminating": 2,
                    "vacuous_or_weak": 1,
                    "overstrict": 0,
                    "non_discriminating": 0,
                    "unsupported": 0,
                    "inconclusive": 0,
                }
            },
        },
    }

    report = format_result_report(payload, "human", lang="en")

    assert "field effectiveness: `discriminating=2, vacuous_or_weak=1`" in report
    assert "measurement on frozen paired projections" in report
    assert "not proof of host-language semantics" in report


def test_scoped_summary_is_human_only_and_machine_json_keys_stay_stable() -> None:
    result = AuditResult(
        success=True,
        source_file="fixed.py",
        language="python",
        spec_extracted=True,
        verification_status="verified",
        verification_violations=[],
        body_ports=[],
    )

    machine = _format_result(result, "json")
    human = _format_result(result, "human")
    payload = json.loads(machine)

    assert list(k for k in AUDIT_SCHEMA_KEYS if k in payload) == AUDIT_SCHEMA_KEYS
    assert payload["verification_status"] == "verified"
    assert "Audit evidence scope" not in machine
    assert "trusted/empty-body boundary" not in machine
    assert "Audit evidence scope" in human
    assert "trusted/empty-body boundary" in human


def test_scoped_summary_directory_dedupes_nested_rows_and_uses_japanese_boundary() -> None:
    row = {"function": "withdraw", "outcome": "refuted"}
    trusted = {"file": "src/a.py", "atom": "legacy", "line": 1}
    payload = {
        "success": False,
        "source_dir": "src",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["a.py: body-port failure"],
        "trusted_atoms": [trusted],
        "function_verification": {"src/a.py": {"withdraw": "refuted"}},
        "file_results": [
            {
                "source_file": "src/a.py",
                "spec_extraction_llm": False,
                "body_ports": [row],
                "trusted_atoms": [trusted],
                "function_verification": {"withdraw": "refuted"},
            }
        ],
    }

    report = format_result_report(payload, "human", lang="ja")

    assert "### 監査証拠の範囲" in report
    assert "extraction lane: `deterministic（決定論的抽出レーン）`" in report
    assert report.count("optional body-port evidence") == 1
    assert "optional body-port evidence: `refuted=1`" in report
    assert "trusted atom declarations: `1`" in report
    assert "関数ごとの統合監査プロジェクション: `refuted=1`" in report
    assert "trusted/empty-body境界" in report
    assert "host/projection対応" in report


def test_scan_and_fix_without_audit_payload_omits_audit_scope_section() -> None:
    payload = {
        "success": True,
        "audit": None,
        "contract_terms": AUDIT_CONTRACT_TERMS,
        "audit_schema": AUDIT_SCHEMA_KEYS,
        "next_steps": [],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "### Audit evidence scope" not in report
    assert "- Status: **Passed**\n" in report
    assert "within recorded audit scope" not in report


def test_scoped_summary_standalone_field_effectiveness_report_avoids_audit_boundaries() -> None:
    payload = {
        "schema": "mumei-agent.field-effectiveness/v1",
        "passed": True,
        "rows": [],
        "summary": {
            "classification": {
                "discriminating": 2,
                "vacuous_or_weak": 0,
                "overstrict": 0,
                "non_discriminating": 0,
                "unsupported": 0,
                "inconclusive": 0,
            }
        },
    }

    report = format_result_report(payload, "human", lang="en")

    assert "- Status: **Passed**" in report
    assert "### Field effectiveness evidence scope" in report
    assert "field effectiveness: `discriminating=2`" in report
    assert "not proof of host-language semantics" in report
    assert "audit verdict scope" not in report
    assert "trusted/empty-body boundary" not in report
    assert "optional body-port evidence" not in report
    assert "- Summary:" not in report


def test_scoped_summary_nested_field_effectiveness_without_audit_avoids_audit_boundaries() -> None:
    payload = {
        "field_effectiveness": {
            "schema": "mumei-agent.field-effectiveness/v1",
            "passed": True,
            "rows": [],
            "summary": {"classification": {"discriminating": 1}},
        }
    }

    report = format_result_report(payload, "human", lang="en")

    assert "- Status: **Passed**" in report
    assert "### Field effectiveness evidence scope" in report
    assert "field effectiveness: `discriminating=1`" in report
    assert "audit verdict scope" not in report
    assert "trusted/empty-body boundary" not in report


def test_scoped_summary_directory_preserves_same_rows_across_files_and_mixed_extraction() -> None:
    port = {"function": "withdraw", "outcome": "refuted"}
    replay = {"function": "withdraw", "verdict": "violates"}
    payload = {
        "success": False,
        "source_dir": "src",
        "language": "python",
        "verification_status": "refuted",
        "verification_violations": ["a.py: body-port failure", "b.py: body-port failure"],
        "file_results": [
            {
                "source_file": "src/a.py",
                "spec_extraction_llm": True,
                "body_ports": [dict(port)],
                "native_replays": [dict(replay)],
            },
            {
                "source_file": "src/b.py",
                "spec_extraction_llm": False,
                "body_ports": [dict(port)],
                "native_replays": [dict(replay)],
            },
        ],
    }

    report = format_result_report(payload, "human", lang="en")

    assert "extraction lane: `mixed LLM-influenced/deterministic lanes`" in report
    assert "LLM-influenced=1, deterministic=1, unrecorded=0" in report
    assert "optional body-port evidence: `refuted=2`" in report
    assert "native replay evidence: `violates=2`" in report


@pytest.mark.parametrize(
    "success_lane,en_label,ja_label,llm,deterministic",
    [
        (True, "LLM-influenced (model fidelity unverified)", "LLM-influenced（model fidelityは未検証）", 1, 0),
        (False, "deterministic extraction lane", "deterministic（決定論的抽出レーン）", 0, 1),
        (None, "extraction failed", "抽出失敗", 0, 0),
    ],
    ids=["llm-and-failed", "deterministic-and-failed", "all-failed"],
)
def test_scoped_summary_directory_excludes_failed_extractions_from_lanes(
    success_lane: bool | None, en_label: str, ja_label: str, llm: int, deterministic: int
) -> None:
    file_results = [
        {"source_file": "src/a.py", "spec_extracted": False, "spec_extraction_llm": False},
        {"source_file": "src/b.py", "extraction_status": "failed", "spec_extraction_llm": True},
    ]
    if success_lane is not None:
        file_results.append(
            {"source_file": "src/c.py", "spec_extracted": True, "spec_extraction_llm": success_lane}
        )
    payload = {
        "success": False,
        "source_dir": "src",
        "language": "python",
        "verification_status": "unverifiable",
        "verification_violations": [],
        "file_results": file_results,
    }

    detail = f"LLM-influenced={llm}, deterministic={deterministic}, unrecorded=0, failed=2"
    assert f"- extraction lane: `{en_label}` ({detail})" in format_result_report(payload, lang="en").splitlines()
    assert f"- extraction lane: `{ja_label}` ({detail})" in format_result_report(payload, lang="ja").splitlines()


def test_scan_and_fix_nested_audit_shape_renders_scope_and_extraction_lane() -> None:
    audit = {
        "success": True,
        "source_dir": "src",
        "language": "python",
        "verification_status": "verified",
        "verification_violations": [],
        "file_results": [
            {"source_file": "src/a.py", "spec_extraction_llm": True},
            {"source_file": "src/b.py", "spec_extraction_llm": True},
        ],
        "next_steps": [],
    }
    payload = {
        "audit": audit,
        "success": True,
        "source_dir": "src",
        "language": "python",
        "verification_status": "verified",
        "verification_violations": [],
        "contract_terms": AUDIT_CONTRACT_TERMS,
        "audit_schema": AUDIT_SCHEMA_KEYS,
        "next_steps": [],
    }

    report = format_scan_and_fix_report(payload, lang="en")

    assert "- Status: **Passed** (within recorded audit scope)" in report
    assert "### Audit evidence scope" in report
    assert "audit verdict scope (`verified`)" in report
    assert "extraction lane: `LLM-influenced (model fidelity unverified)`" in report
    assert "LLM-influenced=2, deterministic=0, unrecorded=0" in report

"""Fixture-matrix tests for audit evidence trust-tier validation (#1600).

Every tier plus boundary cases: LLM correct-but-unverified, verifier-backed
defect, vacuous/weak spec diagnostic, unsupported extraction, environment
failure, refinement candidate — and the fail-closed matrix: unknown tier,
missing tier, contradictory tier/basis metadata, schema drift, silent
policy loosening, absent not_established counting.
"""
from __future__ import annotations

import pytest

from agent.audit_findings import FINDINGS_SCHEMA, build_finding_summary
from agent.audit_models import AuditResult
from agent.audit_reporting import _finalize_audit_result
from agent.audit_tier_validation import (
    TIER_POLICY,
    validate_finding_row,
    validate_finding_rows,
    validate_report,
    validate_summary,
)


def _row(tier, basis, **overrides):
    row = {
        "schema": FINDINGS_SCHEMA,
        "category": "code",
        "severity": "error",
        "confidence": "high",
        "verification_basis": basis,
        "evidence_tier": tier,
        "message": "fixture",
        "source_file": "fixture.py",
        "line": None,
        "triage_bucket": "code_review",
        "fingerprint": "f" * 64,
    }
    row.update(overrides)
    return row


class TestPositiveTierMatrix:
    """Each vocabulary tier with a compatible basis must validate clean."""

    @pytest.mark.parametrize(
        ("tier", "basis"),
        [
            # verifier-backed defect: deterministic chains
            ("verified_defect_evidence", "native-replay"),
            ("verified_defect_evidence", "deterministic-static-analysis"),
            ("verified_defect_evidence", "z3"),
            # LLM correct-but-unverified: solver-backed, llm-influenced chain
            ("llm_hypothesis", "z3"),
            ("llm_hypothesis", "body-port"),
            # spec-quality diagnostics incl. vacuity/weak-spec signals
            ("spec_quality", "spec-health"),
            ("spec_quality", "z3-spec-health"),
            ("spec_quality", "cross-validation"),
            ("spec_quality", "trusted-atom"),
            # extraction coverage limitation
            ("unsupported_extraction", "mumei-encoding"),
            # solver/environment operational failure
            ("environment", "operational"),
            ("environment", "deterministic-extraction-check"),
            # refinement workflow candidates
            ("spec_refinement_candidate", "refinement-counterexample"),
            ("spec_refinement_candidate", "refinement-vacuity"),
        ],
    )
    def test_valid_tier_basis_pairs(self, tier, basis):
        assert validate_finding_row(_row(tier, basis)) == []

    def test_rows_and_report_validate(self):
        rows = [_row("verified_defect_evidence", "z3"), _row("llm_hypothesis", "z3")]
        assert validate_finding_rows(rows) == []
        summary = build_finding_summary(rows, not_established_files=1)
        report = validate_report({"findings": rows, "summary": summary})
        assert report["status"] == "validated", report["problems"]


class TestProducerConsumerContract:
    """Rows emitted by the real projection must pass the consumer boundary."""

    def _validated(self, result):
        return validate_report(
            {"findings": result.findings, "summary": result.finding_summary}
        )

    def test_emitted_spec_quality_rows_validate(self):
        result = _finalize_audit_result(
            AuditResult(
                success=True,
                source_file="src/example.py",
                language="python",
                spec_extracted=True,
                verification_status="unverifiable",
                spec_health_issues=["vacuity: requires is unreachable"],
                cross_validation_gaps=["spec omits constraint"],
                trusted_atoms=[{"atom": "fastpow", "line": 12}],
            )
        )

        assert any(row["verification_basis"] == "z3-spec-health" for row in result.findings)
        report = self._validated(result)
        assert report["status"] == "validated", report["problems"]

    def test_emitted_llm_hypothesis_rows_validate_without_promotion(self):
        result = _finalize_audit_result(
            AuditResult(
                success=False,
                source_file="src/example.py",
                language="python",
                spec_extracted=True,
                verification_status="refuted",
                verification_violations=["counterexample {'x': 1}"],
                spec_extraction_llm=True,
            )
        )

        assert [row["evidence_tier"] for row in result.findings] == ["llm_hypothesis"]
        report = self._validated(result)
        assert report["status"] == "validated", report["problems"]

    def test_emitted_environment_rows_validate(self):
        result = _finalize_audit_result(
            AuditResult(
                success=False,
                source_file="src/example.py",
                language="python",
                spec_extracted=True,
                verification_status="unverifiable",
                verification_violations=["mumei verify failed to start: missing executable"],
            )
        )

        assert [row["evidence_tier"] for row in result.findings] == ["environment"]
        report = self._validated(result)
        assert report["status"] == "validated", report["problems"]

    def test_validation_output_is_deterministic(self):
        rows = [_row("llm_hypothesis", "z3")]
        summary = build_finding_summary(rows, not_established_files=0)
        payload = {"findings": rows, "summary": summary}
        assert validate_report(payload) == validate_report(payload)


class TestContradictoryMetadataFailsClosed:
    @pytest.mark.parametrize(
        ("tier", "basis"),
        [
            # operational noise laundered into defect evidence
            ("verified_defect_evidence", "operational"),
            ("verified_defect_evidence", "spec-health"),
            ("llm_hypothesis", "operational"),
            ("llm_hypothesis", "mumei-encoding"),
            # defect evidence laundered into report-only tiers is also
            # contradictory — the matrix is exact, not directional
            ("spec_quality", "native-replay"),
            ("spec_quality", "deterministic-static-analysis"),
            # raw solver defect evidence must not launder into report-only
            # spec quality; solver-backed spec diagnostics use the explicit
            # z3-spec-health basis instead
            ("spec_quality", "z3"),
            ("environment", "z3"),
            ("unsupported_extraction", "z3"),
            ("spec_refinement_candidate", "z3"),
        ],
    )
    def test_contradictory_pairs_fail(self, tier, basis):
        problems = validate_finding_row(_row(tier, basis))
        assert any("contradictory" in p for p in problems), problems


class TestUnknownAndMissingFailClosed:
    def test_unknown_tier(self):
        problems = validate_finding_row(_row("llm_verified", "z3"))
        assert any("outside the pinned vocabulary" in p for p in problems)

    def test_missing_tier(self):
        row = _row("z3", "z3")
        del row["evidence_tier"]
        assert any("missing" in p for p in validate_finding_row(row))

    def test_empty_tier(self):
        assert validate_finding_row(_row("", "z3"))

    def test_missing_basis(self):
        row = _row("llm_hypothesis", "z3")
        del row["verification_basis"]
        assert validate_finding_row(row)

    def test_schema_drift(self):
        row = _row("llm_hypothesis", "z3", schema="mumei.audit-findings/v2")
        assert any("schema" in p for p in validate_finding_row(row))

    def test_non_object_row(self):
        assert validate_finding_row("not a dict")

    def test_non_list_rows(self):
        assert validate_finding_rows({"not": "a list"})


class TestSummaryValidation:
    def _summary(self, **overrides):
        rows = [_row("verified_defect_evidence", "z3")]
        summary = build_finding_summary(rows, not_established_files=0)
        summary.update(overrides)
        return summary

    def test_unknown_tier_key_in_counts(self):
        by_tier = dict(self._summary()["by_tier"])
        by_tier["llm_verified"] = 1
        problems = validate_summary(self._summary(by_tier=by_tier))
        assert any("unknown tier keys" in p for p in problems)

    def test_missing_tier_key_in_counts(self):
        by_tier = dict(self._summary()["by_tier"])
        del by_tier["environment"]
        problems = validate_summary(self._summary(by_tier=by_tier))
        assert any("omits tiers" in p for p in problems), problems

    def test_missing_policy_block(self):
        summary = self._summary()
        del summary["tier_policy"]
        assert any("tier_policy block missing" in p for p in validate_summary(summary))

    def test_policy_loosening_fails(self):
        policy = dict(TIER_POLICY)
        policy["default_fail_tiers"] = ["verified_defect_evidence", "llm_hypothesis"]
        problems = validate_summary(self._summary(tier_policy=policy))
        assert any("loosening" in p for p in problems), problems

    def test_missing_not_established(self):
        summary = self._summary()
        del summary["not_established_files"]
        assert any("not_established_files" in p for p in validate_summary(summary))

    def test_report_missing_parts(self):
        report = validate_report({})
        assert report["status"] == "not_established"
        assert len(report["problems"]) == 2


class TestPolicyHonesty:
    def test_hypotheses_never_fail_by_default(self):
        assert TIER_POLICY["default_fail_tiers"] == ["verified_defect_evidence"]
        assert "llm_hypothesis" in TIER_POLICY["report_only_tiers"]

    def test_summary_carries_policy_and_counts(self):
        rows = [_row("llm_hypothesis", "z3")]
        summary = build_finding_summary(rows, not_established_files=2)
        assert summary["tier_policy"]["schema"] == "mumei.audit-tier-policy/v1"
        assert summary["not_established_files"] == 2
        # zero-count tiers are explicit — absence is never collapsed away
        assert summary["by_tier"]["environment"] == 0
        assert summary["by_tier"]["spec_refinement_candidate"] == 0


def test_emitted_spec_refinement_candidate_rows_validate() -> None:
    result = _finalize_audit_result(
        AuditResult(
            success=False,
            source_file="src/example.py",
            language="python",
            spec_extracted=True,
            verification_status="refuted",
            spec_health_issues=["vacuity: postcondition mutation survived"],
            verification_violations=["counterexample {'x': 1}"],
            counterexample_values=[{"function_name": "withdraw", "counterexample": {"x": 1}}],
        )
    )

    candidates = [
        row for row in result.findings
        if row["evidence_tier"] == "spec_refinement_candidate"
    ]
    assert {row["verification_basis"] for row in candidates} == {
        "refinement-vacuity",
        "refinement-counterexample",
    }
    report = validate_report({"findings": result.findings, "summary": result.finding_summary})
    assert report["status"] == "validated", report["problems"]

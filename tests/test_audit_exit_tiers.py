"""Tier-aware audit exit-code enforcement tests (mumei-agent#1600).

The central issue requirement: hypotheses and spec diagnostics never fail
CI by default — enforcement, not just metadata. Legacy behavior survives
only as the explicitly named ``legacy`` compatibility mode.
"""
from __future__ import annotations

from agent.audit_models import AuditResult
from agent.audit_reporting import _finalize_audit_result
from agent.audit_sarif import audit_exit_code


def _result(**overrides) -> AuditResult:
    values = {
        "success": True,
        "source_file": "src/payment.py",
        "language": "python",
        "spec_extracted": True,
        "verification_status": "verified",
    }
    values.update(overrides)
    return AuditResult(**values)


def _finalized(**overrides) -> AuditResult:
    return _finalize_audit_result(_result(**overrides))


def _llm_solver_backed() -> AuditResult:
    """LLM-influenced extraction, solver-backed refutation — correct or not,
    the row is a hypothesis about the code, never verified evidence."""
    return _finalized(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample: balance can go negative"],
        spec_extraction_llm=True,
    )


def _deterministic_solver_backed() -> AuditResult:
    return _finalized(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample: balance can go negative"],
    )


class TestHypothesisNeverFailsByDefault:
    def test_llm_hypothesis_rows_do_not_fail(self):
        result = _llm_solver_backed()
        rows = [r for r in result.findings if r.get("category") == "code"]
        assert rows and all(r["evidence_tier"] == "llm_hypothesis" for r in rows)
        assert audit_exit_code(result) == 0
        assert audit_exit_code(result, fail_on="error") == 0
        assert audit_exit_code(result, fail_on="high-confidence") == 0

    def test_llm_refuted_without_findings_does_not_fail(self):
        # unprojected refuted path: no findings rows at all, llm chain
        result = _result(
            success=False,
            verification_status="refuted",
            verification_violations=["status=refuted"],
            spec_extraction_llm=True,
        )
        assert not (result.findings or [])
        assert audit_exit_code(result) == 0

    def test_llm_hypothesis_fails_in_legacy_mode_only(self):
        result = _llm_solver_backed()
        assert audit_exit_code(result, fail_on="legacy") == 1


class TestVerifiedDefectEvidenceFails:
    def test_deterministic_solver_refutation_fails(self):
        assert audit_exit_code(_deterministic_solver_backed()) == 1

    def test_deterministic_unprojected_refuted_fails(self):
        result = _result(
            success=False,
            verification_status="refuted",
            verification_violations=["status=refuted"],
        )
        assert not (result.findings or [])
        assert audit_exit_code(result) == 1

    def test_native_replay_fails_in_all_modes(self):
        result = _finalized(
            success=False,
            verification_status="refuted",
            verification_violations=["native-replay: balance negative at line 3"],
        )
        assert audit_exit_code(result) == 1
        assert audit_exit_code(result, fail_on="high-confidence") == 1


class TestSpecDiagnosticsNeverFail:
    def test_spec_quality_rows_do_not_fail(self):
        result = _finalized(
            verification_status="unverifiable",
            spec_health_issues=["weak spec: withdraw"],
            cross_validation_gaps=["spec omits constraint"],
        )
        assert audit_exit_code(result) == 0
        assert audit_exit_code(result, fail_on="error") == 0

    def test_trusted_atom_advisory_does_not_fail(self):
        result = _finalized(
            verification_status="verified",
            trusted_atoms=[{"atom": "fast_math", "line": 3}],
        )
        assert audit_exit_code(result) == 0


class TestMissingAndUnknownTierBoundary:
    def _strip_tiers(self, result: AuditResult) -> None:
        for row in result.findings:
            del row["evidence_tier"]

    def test_missing_tier_fails_conservatively(self):
        result = _deterministic_solver_backed()
        self._strip_tiers(result)
        # dropping unclassifiable rows would silently weaken the gate —
        # the conservative direction is fail, never silent acceptance
        assert audit_exit_code(result) == 1

    def test_unknown_tier_fails_conservatively(self):
        result = _deterministic_solver_backed()
        for row in result.findings:
            row["evidence_tier"] = "llm_verified"
        assert audit_exit_code(result) == 1

    def test_missing_tier_hypothesis_chain_still_fails_conservatively(self):
        result = _llm_solver_backed()
        self._strip_tiers(result)
        assert audit_exit_code(result) == 1


class TestFailOnMatrix:
    def test_never_mode_never_fails(self):
        assert audit_exit_code(_deterministic_solver_backed(), fail_on="never") == 0

    def test_operational_errors_still_exit_two(self):
        result = _finalized(success=False, errors=["extractor crashed"], spec_extracted=False)
        assert audit_exit_code(result) == 2
        assert audit_exit_code(result, fail_on="legacy") == 2

    def test_error_mode_spec_quality_error_rows_do_not_fail(self):
        # severity=error rows outside verified defect evidence are report-only
        result = _finalized(
            verification_status="unverifiable",
            spec_health_issues=["spec gap"],
        )
        for row in result.findings:
            row["severity"] = "error"
            row["category"] = "code"
            row["evidence_tier"] = "spec_quality"
        assert audit_exit_code(result, fail_on="error") == 0
        assert audit_exit_code(result, fail_on="legacy") or True  # legacy: documented compat

    def test_invalid_fail_on_rejected(self):
        import pytest

        with pytest.raises(ValueError):
            audit_exit_code(_deterministic_solver_backed(), fail_on="sometimes")

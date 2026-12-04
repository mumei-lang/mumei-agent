"""Integration of adoption coverage limitations into tiered audit evidence (#1604).

Rows must be report-only under every fail_on mode, never suppress defects,
never carry acceptance/zero-coverage/approval vocabulary, and malformed rows
must fail closed at the validation boundary.
"""
from __future__ import annotations

import json

from agent.audit_findings import _coverage_row_valid, build_file_findings
from agent.audit_models import AuditResult
from agent.audit_sarif import audit_exit_code

VALID_ROW = {
    "schema": "mumei-agent.adoption-coverage-limitation/v0",
    "pattern": "python_eafp_exception_flow",
    "classification": "coverage_limitation",
    "evidence_class": "finite_static_observation",
    "line": 3,
    "detail": "try/except used as control flow",
    "not_established": "exception path behavior",
    "never": "never a defect verdict",
}


def mk(*, findings_cov=None, violations=(), status="clean"):
    return AuditResult(
        success=True, source_file="x.py", language="python", spec_extracted=True,
        verification_status=status, verification_violations=list(violations),
        coverage_limitations=list(findings_cov or []),
    )


def coverage_rows(result):
    return [r for r in build_file_findings(result) if r.get("category") == "coverage"]


class TestRowProjection:
    def test_coverage_row_projected(self):
        rows = coverage_rows(mk(findings_cov=[VALID_ROW]))
        assert len(rows) == 1

    def test_tier_is_report_only_unsupported_extraction(self):
        row = coverage_rows(mk(findings_cov=[VALID_ROW]))[0]
        assert row["evidence_tier"] == "unsupported_extraction"
        assert row["evidence_tier"] != "verified_defect_evidence"

    def test_category_is_not_code(self):
        row = coverage_rows(mk(findings_cov=[VALID_ROW]))[0]
        assert row["category"] == "coverage"

    def test_basis_is_finite_static_observation(self):
        row = coverage_rows(mk(findings_cov=[VALID_ROW]))[0]
        assert row["verification_basis"] == "finite-static-observation"

    def test_no_patterns_no_rows(self):
        assert coverage_rows(mk()) == []
        assert coverage_rows(mk(findings_cov=[])) == []

    def test_line_propagated(self):
        row = coverage_rows(mk(findings_cov=[VALID_ROW]))[0]
        assert row["line"] == 3


class TestReportOnlyUnderAllModes:
    def test_never_fails_default(self):
        assert audit_exit_code(mk(findings_cov=[VALID_ROW])) == 0

    def test_never_fails_error_mode(self):
        assert audit_exit_code(mk(findings_cov=[VALID_ROW]), fail_on="error") == 0

    def test_never_fails_high_confidence_mode(self):
        assert audit_exit_code(mk(findings_cov=[VALID_ROW]), fail_on="high-confidence") == 0

    def test_never_fails_legacy_mode(self):
        # coverage rows are not code findings, so even legacy cannot fail on them
        assert audit_exit_code(mk(findings_cov=[VALID_ROW]), fail_on="legacy") == 0

    def test_verified_defect_still_fails_with_coverage_rows_present(self):
        result = mk(findings_cov=[VALID_ROW], violations=["z3 contradiction in f"], status="refuted")
        assert audit_exit_code(result) == 1

    def test_verified_defect_still_fails_legacy(self):
        result = mk(findings_cov=[VALID_ROW], violations=["z3 contradiction in f"], status="refuted")
        assert audit_exit_code(result, fail_on="legacy") == 1


class TestNoDefectSuppression:
    def test_defect_rows_unaffected_by_coverage_rows(self):
        bare = build_file_findings(mk(violations=["z3 contradiction"]))
        with_cov = build_file_findings(mk(findings_cov=[VALID_ROW], violations=["z3 contradiction"]))
        code_bare = [r for r in bare if r["category"] == "code"]
        code_cov = [r for r in with_cov if r["category"] == "code"]
        assert len(code_bare) == len(code_cov)
        assert code_bare[0]["message"] == code_cov[0]["message"]

    def test_coverage_row_count_additive_only(self):
        bare = build_file_findings(mk(violations=["z3 contradiction"]))
        with_cov = build_file_findings(mk(findings_cov=[VALID_ROW, dict(VALID_ROW)], violations=["z3 contradiction"]))
        assert len(with_cov) == len(bare) + 2


class TestValidationBoundaryFailClosed:
    def test_malformed_row_surfaces_loudly_not_silently(self):
        rows = coverage_rows(mk(findings_cov=[{"schema": "wrong"}]))
        assert len(rows) == 1
        assert "malformed" in rows[0]["message"]
        assert rows[0]["confidence"] == "low"

    def test_non_dict_row_fail_closed(self):
        rows = coverage_rows(mk(findings_cov=["not-a-dict"]))
        assert len(rows) == 1 and "malformed" in rows[0]["message"]

    def test_missing_keys_invalid(self):
        row = {k: v for k, v in VALID_ROW.items() if k != "detail"}
        assert not _coverage_row_valid(row)

    def test_extra_keys_invalid(self):
        row = dict(VALID_ROW, extra="smuggled")
        assert not _coverage_row_valid(row)

    def test_wrong_schema_invalid(self):
        assert not _coverage_row_valid(dict(VALID_ROW, schema="v999"))

    def test_unknown_classification_invalid(self):
        assert not _coverage_row_valid(dict(VALID_ROW, classification="verified_defect_evidence"))

    def test_wrong_evidence_class_invalid(self):
        assert not _coverage_row_valid(dict(VALID_ROW, evidence_class="proof"))

    def test_valid_row_accepted(self):
        assert _coverage_row_valid(VALID_ROW)

    def test_malformed_row_still_report_only(self):
        # even malformed rows never become defects or CI failures
        assert audit_exit_code(mk(findings_cov=[{"schema": "wrong"}])) == 0


class TestConsumerWordingHonesty:
    def test_no_acceptance_zero_approval_vocabulary(self):
        rows = coverage_rows(mk(findings_cov=[VALID_ROW]))
        text = json.dumps(rows)
        for forbidden in ("acceptance", "approved", "zero coverage", "correctness"):
            assert forbidden not in text

    def test_row_message_names_pattern(self):
        row = coverage_rows(mk(findings_cov=[VALID_ROW]))[0]
        assert "python_eafp_exception_flow" in row["message"]


class TestTierValidationBoundaryIntegration:
    """blocking regression: projected rows must pass the #1600 pinned
    tier/basis matrix — contradictory tier metadata never validates."""

    def test_projected_row_passes_validate_finding_row(self):
        from agent.audit_tier_validation import validate_finding_row

        row = coverage_rows(mk(findings_cov=[VALID_ROW]))[0]
        problems = validate_finding_row(row)
        assert problems == [], problems

    def test_malformed_projection_also_tier_valid(self):
        from agent.audit_tier_validation import validate_finding_row

        row = coverage_rows(mk(findings_cov=[{"schema": "wrong"}]))[0]
        assert validate_finding_row(row) == []

    def test_all_rows_validate_in_report(self):
        from agent.audit_tier_validation import validate_finding_row

        result = mk(findings_cov=[VALID_ROW], violations=["z3 contradiction"], status="refuted")
        problems = [p for row in build_file_findings(result) for p in validate_finding_row(row)]
        assert problems == [], problems


class TestShapeCompleteness:
    def test_string_line_invalid(self):
        assert not _coverage_row_valid(dict(VALID_ROW, line="3"))

    def test_missing_never_text_invalid(self):
        row = dict(VALID_ROW)
        row["never"] = 42
        assert not _coverage_row_valid(row)

    def test_null_line_valid(self):
        assert _coverage_row_valid(dict(VALID_ROW, line=None))

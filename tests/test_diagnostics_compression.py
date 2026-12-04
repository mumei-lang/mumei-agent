"""Pin tests for the additive diagnostics compression projections."""
from __future__ import annotations

import json

from agent.audit_findings import build_finding_summary
from agent.audit_reporting import _underspecified_subject_count


def _row(bucket: str) -> dict:
    return {"triage_bucket": bucket, "fingerprint": "x"}


def test_finding_summary_separates_actionable_buckets():
    rows = [
        _row("code_review"),
        _row("spec_review"),
        _row("model_limitation"),
        _row("model_limitation"),
        _row("operational"),
        _row("advisory"),
    ]
    summary = build_finding_summary(rows)
    assert summary["total"] == 6
    assert summary["actionable"] == 2
    assert summary["non_actionable"] == 4
    assert summary["by_bucket"]["model_limitation"] == 2
    assert summary["by_bucket"]["code_review"] == 1
    assert summary["schema"] == "mumei.audit-finding-summary/v1"


def test_finding_summary_empty_rows():
    summary = build_finding_summary([])
    assert summary == {
        "schema": "mumei.audit-finding-summary/v1",
        "total": 0,
        "actionable": 0,
        "non_actionable": 0,
        "by_bucket": {},
        # The tier projection keeps a stable shape even with no rows so
        # consumers can iterate all six tiers without special-casing.
        "by_tier": {
            "environment": 0,
            "llm_hypothesis": 0,
            "spec_quality": 0,
            "spec_refinement_candidate": 0,
            "unsupported_extraction": 0,
            "verified_defect_evidence": 0,
        },
        "not_established_files": 0,
        "tier_policy": summary["tier_policy"],
    }


def test_finding_summary_missing_bucket_counts_as_non_actionable():
    summary = build_finding_summary([{"fingerprint": "x"}])
    assert summary["total"] == 1
    assert summary["actionable"] == 0
    assert summary["by_bucket"]["other"] == 1


def test_finding_summary_json_serializable():
    json.dumps(build_finding_summary([_row("spec_review")]), sort_keys=True)


def test_underspecified_count_prefers_structured_key():
    step = {
        "action": "underspecified な意図を明文化（推測で補完しない）: a, b 他8件（subjectsキーに全件）",
        "subject_count": 10,
    }
    assert _underspecified_subject_count(step) == 10


def test_underspecified_count_legacy_action_parsing_fallback():
    step = {"action": "underspecified な意図を明文化（推測で補完しない）: alpha, beta, gamma"}
    assert _underspecified_subject_count(step) == 3


def test_underspecified_count_non_matching_step():
    assert _underspecified_subject_count({"action": "unrelated", "priority": "high"}) == 0
    assert _underspecified_subject_count({}) == 0


def test_underspecified_count_structured_zero_falls_back():
    step = {
        "action": "underspecified な意図を明文化（推測で補完しない）: only",
        "subject_count": 0,
    }
    assert _underspecified_subject_count(step) == 1

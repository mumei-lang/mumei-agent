"""Tests for replacement-draft reviewer-burden accounting (#1574/#1570).

Design-slice validator tests: negative coverage for missing artifacts,
partial refs, duplicate rows, and zero-vs-not-established confusion, plus
positive component-extraction coverage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agent.replacement_draft_burden import (
    CEILING,
    COMPONENT_VOCABULARY,
    assess_burden,
    assess_draft_components,
    resolve_draft_ref,
)


def write_draft(root: Path, name: str, draft: dict) -> dict:
    raw = json.dumps(draft).encode()
    (root / name).write_bytes(raw)
    return {"path": name, "sha256": hashlib.sha256(raw).hexdigest()}


FULL_DRAFT = {
    "schema": "mumei-agent.replacement-draft/v1",
    "base_requires": ["x >= 0"],
    "base_ensures": ["result.ok => value > 0"],
    "requires": ["x >= 0", "x <= 2147483647"],
    "ensures": ["result.ok => value > 0", "(value > 0) => result.ok"],
    "rationale": "strengthened biconditional after #1558 vacuity evidence",
    "unresolved_domain_questions": ["is zero a valid amount in this domain?"],
    "validation_transitions": {"before": {"status": "warning"}, "after": {"status": "valid"}},
    "terminal_state": "human_decision_required",
}


@pytest.fixture
def root(tmp_path):
    return tmp_path


class TestResolution:
    def test_valid_ref_resolves(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        draft, error = resolve_draft_ref(ref, root)
        assert error is None and draft is not None

    def test_partial_ref_missing_sha(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        del ref["sha256"]
        draft, error = resolve_draft_ref(ref, root)
        assert draft is None and "incomplete" in error

    def test_partial_ref_missing_path(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        del ref["path"]
        draft, error = resolve_draft_ref(ref, root)
        assert draft is None and error

    def test_missing_artifact(self, root) -> None:
        draft, error = resolve_draft_ref({"path": "absent.json", "sha256": "0" * 64}, root)
        assert draft is None
        assert "missing" in error or "mismatch" in error

    def test_digest_mismatch_rejected(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        ref["sha256"] = "0" * 64
        draft, error = resolve_draft_ref(ref, root)
        assert draft is None and "digest mismatch" in error

    def test_path_escape_rejected(self, root) -> None:
        draft, error = resolve_draft_ref({"path": "../../etc/passwd", "sha256": "0" * 64}, root)
        assert draft is None

    def test_no_evidence_root(self) -> None:
        draft, error = resolve_draft_ref({"path": "x.json", "sha256": "0" * 64}, None)
        assert draft is None and "no evidence root" in error

    def test_unparseable_artifact(self, root) -> None:
        raw = b"not json at all"
        (root / "bad.json").write_bytes(raw)
        ref = {"path": "bad.json", "sha256": hashlib.sha256(raw).hexdigest()}
        draft, error = resolve_draft_ref(ref, root)
        assert draft is None and "parseable" in error


class TestZeroVsNotEstablished:
    """The core confusion this slice exists to prevent: absence of evidence
    is never zero burden."""

    def test_empty_input_not_established_never_zero(self) -> None:
        artifact = assess_burden([], evidence_root=None)
        assert artifact["status"] == "not_established"
        assert "never zero burden" in artifact["reason"]
        assert "total_load" not in artifact or artifact.get("status") == "not_established"

    def test_all_unresolvable_not_established(self, root) -> None:
        artifact = assess_burden([{"path": "absent.json", "sha256": "0" * 64}], evidence_root=root)
        assert artifact["status"] == "not_established"
        assert artifact["denominator"]["drafts_resolved"] == 0

    def test_partial_coverage_visible_not_silent(self, root) -> None:
        good = write_draft(root, "good.json", FULL_DRAFT)
        artifact = assess_burden([good, {"path": "absent.json", "sha256": "0" * 64}], evidence_root=root)
        assert artifact["status"] == "partially_established"
        assert artifact["denominator"]["drafts_unresolved"] == 1
        assert len(artifact["resolution_failures"]) == 1

    def test_no_evidence_root_not_established(self) -> None:
        artifact = assess_burden([{"path": "x.json", "sha256": "0" * 64}], evidence_root=None)
        assert artifact["status"] == "not_established"


class TestDuplicates:
    def test_duplicate_rows_collapse_by_digest(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        artifact = assess_burden([ref, dict(ref), dict(ref)], evidence_root=root)
        assert artifact["denominator"]["duplicates_collapsed"] == 2
        assert artifact["denominator"]["drafts_resolved"] == 1
        # load counted once, not three times
        assert artifact["components"]["terminal_state_review"]["load"] == 1

    def test_distinct_drafts_not_collapsed(self, root) -> None:
        r1 = write_draft(root, "d1.json", FULL_DRAFT)
        r2 = write_draft(root, "d2.json", dict(FULL_DRAFT, rationale="different"))
        artifact = assess_burden([r1, r2], evidence_root=root)
        assert artifact["denominator"]["duplicates_collapsed"] == 0
        assert artifact["denominator"]["drafts_resolved"] == 2


class TestComponentExtraction:
    def test_clause_diff_counts_changes(self) -> None:
        comp = assess_draft_components(FULL_DRAFT)["clause_diff_review"]
        assert comp["status"] == "established"
        assert comp["clauses_added"] == 2  # x <= ..., biconditional reverse
        assert comp["clauses_removed"] == 0
        assert comp["load"] == 2

    def test_terminal_decision_states_load(self) -> None:
        assert assess_draft_components(FULL_DRAFT)["terminal_state_review"]["load"] == 1

    def test_draft_candidate_for_review_is_core_positive_load(self) -> None:
        """The canonical state that IS a draft awaiting review — zero here
        would structurally miss the central burden."""
        draft = dict(FULL_DRAFT, terminal_state="draft_candidate_for_review")
        comp = assess_draft_components(draft)["terminal_state_review"]
        assert comp["status"] == "established" and comp["load"] == 1
        assert comp["load_kind"] == "semantic_review"

    def test_canonical_terminal_mapping_pinned(self) -> None:
        expected = {
            "draft_candidate_for_review": "semantic_review",
            "human_decision_required": "semantic_review",
            "no_progress": "semantic_review",
            "solver_limitation": "operational_followup",
            "input_not_established": "operational_followup",
            "loop_bound_exhausted": "operational_followup",
        }
        for state, kind in expected.items():
            comp = assess_draft_components(dict(FULL_DRAFT, terminal_state=state))["terminal_state_review"]
            assert comp["status"] == "established", state
            assert comp["load"] == 1, state
            assert comp["load_kind"] == kind, state

    def test_unknown_terminal_string_not_established(self) -> None:
        """Producer cannot erase load with an unrecognized terminal string."""
        for bad in ("closed_verified", "done", "approved", ""):
            comp = assess_draft_components(dict(FULL_DRAFT, terminal_state=bad))["terminal_state_review"]
            assert comp["status"] == "not_established", bad

    def test_partial_transition_not_meaningful(self) -> None:
        partial = dict(FULL_DRAFT, validation_transitions={"before": None, "after": {"status": "valid"}})
        comp = assess_draft_components(partial)["validation_transitions_review"]
        assert comp["status"] == "not_established"

    def test_missing_questions_not_zero_confusion(self) -> None:
        no_q = {k: v for k, v in FULL_DRAFT.items() if k != "unresolved_domain_questions"}
        comp = assess_draft_components(no_q)["unresolved_domain_questions"]
        assert comp["status"] == "not_established"  # absent data != zero questions
        empty_q = dict(FULL_DRAFT, unresolved_domain_questions=[])
        comp2 = assess_draft_components(empty_q)["unresolved_domain_questions"]
        assert comp2["status"] == "established" and comp2["load"] == 0  # recorded empty IS zero

    def test_malformed_sections_fail_closed(self) -> None:
        bad = dict(FULL_DRAFT, unresolved_domain_questions="not-a-list")
        comp = assess_draft_components(bad)["unresolved_domain_questions"]
        assert comp["status"] == "not_established"


class TestArtifactHonesty:
    def test_ceiling_never_means_approval(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        artifact = assess_burden([ref], evidence_root=root)
        for forbidden in ("approval", "correctness", "adequacy", "defect detection", "semantic equivalence"):
            assert forbidden in artifact["ceiling"], f"ceiling must name {forbidden} as never-established"
        assert artifact["ceiling"] == CEILING

    def test_component_vocabulary_machine_readable(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        artifact = assess_burden([ref], evidence_root=root)
        assert set(artifact["component_vocabulary"]) == {
            "clause_diff_review", "rationale_review", "unresolved_domain_questions",
            "validation_transitions_review", "terminal_state_review",
        }
        assert artifact["component_vocabulary"] == COMPONENT_VOCABULARY

    def test_denominator_explicit(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        artifact = assess_burden([ref], evidence_root=root)
        denom = artifact["denominator"]
        assert denom["drafts_total"] == 1 and denom["drafts_resolved"] == 1
        assert "duplicates_collapsed" in denom

    def test_established_only_when_all_resolved(self, root) -> None:
        ref = write_draft(root, "d1.json", FULL_DRAFT)
        artifact = assess_burden([ref], evidence_root=root)
        assert artifact["status"] == "established"
        assert artifact["total_load"]["clause_diff_review"] == 2


class TestRecordedEmptyVsAbsentFields:
    """Parent-review blocking regressions: the slice's own central rule —
    recorded empty is genuine zero, absent field is not_established."""

    def test_recorded_empty_clause_lists_established_zero(self, root) -> None:
        empty = dict(FULL_DRAFT, base_requires=[], base_ensures=[], requires=[], ensures=[])
        comp = assess_draft_components(empty)["clause_diff_review"]
        assert comp["status"] == "established"
        assert comp["load"] == 0

    def test_missing_clause_fields_not_established(self) -> None:
        for field in ("base_requires", "base_ensures", "requires", "ensures"):
            broken = {k: v for k, v in FULL_DRAFT.items() if k != field}
            comp = assess_draft_components(broken)["clause_diff_review"]
            assert comp["status"] == "not_established", field
            assert field in comp["reason"]

    def test_missing_rationale_not_established(self) -> None:
        broken = {k: v for k, v in FULL_DRAFT.items() if k != "rationale"}
        comp = assess_draft_components(broken)["rationale_review"]
        assert comp["status"] == "not_established"
        # producer cannot erase load by dropping the field

    def test_explicit_null_rationale_is_recorded_zero(self) -> None:
        recorded = dict(FULL_DRAFT, rationale=None)
        comp = assess_draft_components(recorded)["rationale_review"]
        assert comp["status"] == "established" and comp["load"] == 0

    def test_all_components_absent_never_overall_established(self, root) -> None:
        """A fully resolvable draft with zero component evidence must not
        produce overall established — resolution ≠ burden evidence."""
        bare = {"schema": "mumei-agent.replacement-draft/v1"}
        ref = write_draft(root, "bare.json", bare)
        artifact = assess_burden([ref], evidence_root=root)
        assert artifact["status"] == "not_established"

    def test_partial_component_coverage_partially_established(self, root) -> None:
        partial = {
            "schema": "mumei-agent.replacement-draft/v1",
            "base_requires": [], "base_ensures": [], "requires": [], "ensures": [],
            "rationale": "some claim",
        }
        ref = write_draft(root, "partial.json", partial)
        artifact = assess_burden([ref], evidence_root=root)
        assert artifact["status"] == "partially_established"

    def test_schema_mismatch_fails_closed(self, root) -> None:
        wrong = dict(FULL_DRAFT, schema="mumei-agent.something-else/v1")
        ref = write_draft(root, "wrong.json", wrong)
        draft, error = resolve_draft_ref(ref, root)
        assert draft is None and "schema" in error

    def test_schema_absent_fails_closed(self, root) -> None:
        no_schema = {k: v for k, v in FULL_DRAFT.items() if k != "schema"}
        ref = write_draft(root, "nosch.json", no_schema)
        draft, error = resolve_draft_ref(ref, root)
        assert draft is None

    def test_full_draft_overall_established(self, root) -> None:
        """Positive control: a complete draft still reaches established."""
        ref = write_draft(root, "full.json", FULL_DRAFT)
        artifact = assess_burden([ref], evidence_root=root)
        assert artifact["status"] == "established"


class TestDedupOrderIndependence:
    def test_bad_path_first_good_path_second_still_resolves(self, root) -> None:
        """Same digest, bad path first — resolution must prefer any
        resolvable reference rather than skipping the good one as a
        duplicate."""
        ref_good = write_draft(root, "good.json", FULL_DRAFT)
        ref_bad = {"path": "absent.json", "sha256": ref_good["sha256"]}
        artifact = assess_burden([ref_bad, ref_good], evidence_root=root)
        assert artifact["denominator"]["drafts_resolved"] == 1
        assert artifact["denominator"]["duplicates_collapsed"] == 1
        assert artifact["status"] == "established"

    def test_both_paths_bad_is_single_failure(self, root) -> None:
        ref_good = write_draft(root, "good.json", FULL_DRAFT)
        bad1 = {"path": "absent1.json", "sha256": ref_good["sha256"]}
        bad2 = {"path": "absent2.json", "sha256": ref_good["sha256"]}
        artifact = assess_burden([bad1, bad2], evidence_root=root)
        assert artifact["denominator"]["drafts_resolved"] == 0
        assert len(artifact["resolution_failures"]) == 1  # one per digest, not per reference

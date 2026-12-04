"""Tests for the export-side classification evidence binding gap (#1625).

The export consumes classification evidence only when the exact artifact
bytes parse, validate clean, and digest-match a linked before/after entry in
the review artifact. Anything else degrades fail-closed — never silently
trusted, never silently dropped.
"""
from __future__ import annotations

import hashlib
import json

from agent.spec_refinement_export import derive_transition_candidate

BOUND = {
    "prior_binding": {"digest": "sha256:" + "c" * 64},
    "revised_binding": {"digest": "sha256:" + "d" * 64},
    "refinement_id": "ref-1",
}


def minimal_review(fce=None):
    review = {
        "schema": "mumei-agent.spec-refinement-review/v1",
        "refinements": [{
            "requirement_id": "REQ-1",
            "change_type": "modified",
            "before": {"status": "formalized", "linked_clauses": []},
            "after": {"status": "formalized", "linked_clauses": []},
            "weakening": True,
            "approval": {"state": "unreviewed"},
        }],
    }
    if fce is not None:
        review["failure_classification_evidence"] = fce
    return review


def classification(categories):
    return {
        "schema": "mumei-agent.failure-classification/v1",
        "classifications": [
            {
                "atom": f"a{i}",
                "category": category,
                "rationale": "machine-checkable evidence exists",
                "evidence_refs": [{"kind": kind} for kind in kinds],
            }
            for i, (category, kinds) in enumerate(categories)
        ],
    }


def exact_bytes(artifact) -> bytes:
    return json.dumps(artifact, indent=1, sort_keys=True).encode()


def linkage_for(raw: bytes, *, side="before") -> dict:
    return {
        side: {"status": "linked", "path": "fc.json", "sha256": hashlib.sha256(raw).hexdigest()},
        ("after" if side == "before" else "before"): {"status": "not_established", "reason": "none recorded"},
    }


def export(review, fc_inputs=None):
    return derive_transition_candidate(review, failure_classifications=fc_inputs, **BOUND)


CONTRADICTION = [("specification_defect_candidate", ["validation_contradiction"])]
VACUITY = [("weak_or_vacuous_specification", ["vacuity_or_weakness_evidence"])]


class TestPositiveBinding:
    def test_bound_contradiction_narrows_and_evidence_carries_exact_digest(self):
        artifact = classification(CONTRADICTION)
        raw = exact_bytes(artifact)
        digest = hashlib.sha256(raw).hexdigest()
        outcome = export(minimal_review(fce=linkage_for(raw)), fc_inputs=[raw])
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "contradiction"
        refs = {e["evidence_id"]: e["reference"] for e in outcome["record"]["evidence"]}
        assert refs["failure-classification-before"] == f"sha256:{digest}"

    def test_bound_vacuity_narrows_to_vacuity_trigger(self):
        artifact = classification(VACUITY)
        raw = exact_bytes(artifact)
        outcome = export(minimal_review(fce=linkage_for(raw)), fc_inputs=[raw])
        assert outcome["record"]["trigger"]["classification"] == "vacuity"

    def test_after_side_linkage_binds_equally(self):
        artifact = classification(CONTRADICTION)
        raw = exact_bytes(artifact)
        outcome = export(minimal_review(fce=linkage_for(raw, side="after")), fc_inputs=[raw])
        assert outcome["record"]["trigger"]["classification"] == "contradiction"
        refs = {e["evidence_id"]: e["reference"] for e in outcome["record"]["evidence"]}
        assert "failure-classification-after" in refs

    def test_linkage_evidence_emitted_without_caller_artifacts(self):
        raw = exact_bytes(classification(CONTRADICTION))
        digest = hashlib.sha256(raw).hexdigest()
        outcome = export(minimal_review(fce=linkage_for(raw)))
        refs = {e["evidence_id"]: e["reference"] for e in outcome["record"]["evidence"]}
        assert refs.get("failure-classification-before") == f"sha256:{digest}"

    def test_deterministic_repeat_export_stable(self):
        artifact = classification(CONTRADICTION)
        raw = exact_bytes(artifact)
        review = minimal_review(fce=linkage_for(raw))
        first = export(review, fc_inputs=[raw])
        second = export(review, fc_inputs=[raw])
        assert json.dumps(first["record"], sort_keys=True) == json.dumps(second["record"], sort_keys=True)

    def test_no_evidence_behavior_unchanged(self):
        outcome = export(minimal_review())
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_solver_limitation_only_still_non_transitioning(self):
        artifact = classification([("solver_limitation", ["solver_capability_evidence"])])
        raw = exact_bytes(artifact)
        outcome = export(minimal_review(fce=linkage_for(raw)), fc_inputs=[raw])
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None


class TestNegativeFailClosed:
    def test_malformed_bytes_never_narrow(self):
        outcome = export(minimal_review(fce={
            "before": {"status": "linked", "path": "fc.json", "sha256": hashlib.sha256(b"not json").hexdigest()},
            "after": {"status": "not_established", "reason": "x"},
        }), fc_inputs=[b"not json"])
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_digest_mismatch_never_narrows(self):
        artifact = classification(CONTRADICTION)
        raw = exact_bytes(artifact)
        wrong_linkage = {
            "before": {"status": "linked", "path": "fc.json", "sha256": "0" * 64},
            "after": {"status": "not_established", "reason": "x"},
        }
        outcome = export(minimal_review(fce=wrong_linkage), fc_inputs=[raw])
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_missing_linkage_never_narrows(self):
        artifact = classification(CONTRADICTION)
        raw = exact_bytes(artifact)
        outcome = export(minimal_review(), fc_inputs=[raw])
        assert outcome["record"]["trigger"]["classification"] == "not_established"
        assert "bound" in outcome["record"]["trigger"]["detail"] or "never guessed" in outcome["record"]["trigger"]["detail"]

    def test_wrong_schema_never_narrows(self):
        wrong = {"schema": "other", "classifications": [{"atom": "a", "category": "specification_defect_candidate", "rationale": "x", "evidence_refs": [{"kind": "validation_contradiction"}]}]}
        raw = exact_bytes(wrong)
        outcome = export(minimal_review(fce=linkage_for(raw)), fc_inputs=[raw])
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_validation_failing_artifact_never_narrows(self):
        # specification_defect_candidate requires validation_contradiction evidence — missing here
        invalid = classification([("specification_defect_candidate", [])])
        raw = exact_bytes(invalid)
        outcome = export(minimal_review(fce=linkage_for(raw)), fc_inputs=[raw])
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_bare_parsed_dict_never_narrows(self):
        artifact = classification(CONTRADICTION)
        outcome = export(minimal_review(), fc_inputs=[artifact])
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_malformed_linkage_digest_not_emitted(self):
        fce = {
            "before": {"status": "linked", "path": "fc.json", "sha256": "not-a-digest"},
            "after": {"status": "not_established", "reason": "x"},
        }
        outcome = export(minimal_review(fce=fce))
        refs = {e["evidence_id"] for e in outcome["record"]["evidence"]}
        assert "failure-classification-before" not in refs

    def test_not_established_linkage_emits_no_reference(self):
        fce = {
            "before": {"status": "not_established", "reason": "no artifact"},
            "after": {"status": "not_established", "reason": "no artifact"},
        }
        outcome = export(minimal_review(fce=fce))
        refs = {e["evidence_id"] for e in outcome["record"]["evidence"]}
        assert not any(r.startswith("failure-classification") for r in refs)

    def test_internal_review_state_never_approval(self):
        review = minimal_review()
        review["refinements"][0]["approval"] = {"state": "human_reviewed"}
        outcome = export(review)
        assert outcome["status"] == "emitted"
        assert "approval" not in outcome["record"]

    def test_mixed_bound_and_unbound_only_bound_counts(self):
        bound_artifact = classification(CONTRADICTION)
        bound_raw = exact_bytes(bound_artifact)
        unbound_artifact = classification([("inconclusive", ["verification_counterexample"])])
        unbound_raw = exact_bytes(unbound_artifact)
        outcome = export(minimal_review(fce=linkage_for(bound_raw)), fc_inputs=[unbound_raw, bound_raw])
        # contradiction from the bound artifact still wins; the unbound one contributes nothing
        assert outcome["record"]["trigger"]["classification"] == "contradiction"

    def test_unbound_alone_degrades_despite_real_signal(self):
        unbound = classification(CONTRADICTION)
        raw = exact_bytes(unbound)
        # linkage exists but binds a DIFFERENT artifact — supplied evidence is not the linked one
        other_raw = exact_bytes(classification([("inconclusive", ["verification_counterexample"])]))
        outcome = export(minimal_review(fce=linkage_for(other_raw)), fc_inputs=[raw])
        assert outcome["record"]["trigger"]["classification"] == "not_established"

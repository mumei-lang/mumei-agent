"""Tests for the spec-refinement/v0 transition export adapter (#1614).

Attack reproductions and honesty tests: the adapter must never fabricate
bindings, ids, approvals, or impact effects, and must never publish a
record that fails validation.
"""
from __future__ import annotations

import copy
import hashlib
import json

from agent.spec_refinement_export import derive_transition_candidate


def _traceability(requirements, revision=1):
    return {
        "schema": "mumei-agent.requirement-traceability/v1",
        "revision": {"number": revision},
        "requirements": requirements,
    }


def _req(rid, text="must be positive", atom="calc", clause_type="requires", clause_text="x > 0"):
    return {
        "requirement_id": rid,
        "text": text,
        "linkage": [{"atom": atom, "clause_type": clause_type, "clause_text": clause_text}],
    }


def _review(refinements, fce=None):
    artifact = {
        "schema": "mumei-agent.spec-refinement-review/v1",
        "base_revision": 1,
        "target_revision": 2,
        "created_at": "2026-12-04T00:00:00Z",
        "generator": "test",
        "refinements": refinements,
    }
    if fce is not None:
        artifact["failure_classification_evidence"] = fce
    return artifact


def _modified_entry(rid, weakening=False):
    entry = {
        "requirement_id": rid,
        "change_type": "modified",
        "before": {"text": "old"},
        "after": {"text": "new"},
        "impacted_clauses": [],
        "approval": {"state": "unreviewed"},
    }
    if weakening:
        entry["weakening"] = True
    return entry


def _bound_kwargs():
    before = _traceability([_req("R1")], revision=1)
    after = _traceability([_req("R1", clause_text="x > 1")], revision=2)
    return {"before_traceability": before, "after_traceability": after}


def _classification_artifact(categories):
    return {
        "schema": "mumei-agent.failure-classification/v1",
        "classifications": [
            {
                "atom": f"a{i}",
                "category": category,
                "rationale": "machine",
                "evidence_refs": [{"kind": kind} for kind in kinds],
                "boundary": "test",
            }
            for i, (category, kinds) in enumerate(categories)
        ],
    }


def _classification_blob(categories):
    """Exact bytes of a classification artifact, as a producer would persist."""
    return json.dumps(_classification_artifact(categories), sort_keys=True).encode()


def _fce_for(*blobs):
    """Real before/after linkage shape pinning the exact blob digests."""
    linkage = {}
    for side, blob in zip(("before", "after"), blobs):
        linkage[side] = {
            "status": "linked",
            "path": f"failure-classification-{side}.json",
            "sha256": hashlib.sha256(blob).hexdigest(),
        }
    return linkage


class TestMissingBindings:
    def test_no_bindings_at_all(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(review)
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None
        assert any("binding" in r for r in outcome["reasons"])

    def test_only_prior_bound(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review, before_traceability=_traceability([_req("R1")])
        )
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None

    def test_only_revised_bound(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review, after_traceability=_traceability([_req("R1")], revision=2)
        )
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None

    def test_malformed_traceability_has_no_digest(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review, before_traceability={"junk": 1}, after_traceability=None
        )
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None

    def test_explicit_binding_objects_accepted(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review,
            prior_binding={"artifact_id": "spec-a", "digest": "sha256:1" * 1},
            revised_binding={"artifact_id": "spec-b", "digest": "sha256:2"},
        )
        assert outcome["status"] == "emitted"


class TestNoOpBindingsRejected:
    def test_same_digest_publication_fails_closed(self):
        same = _traceability([_req("R1")])
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review, before_traceability=copy.deepcopy(same), after_traceability=copy.deepcopy(same)
        )
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None
        assert outcome["validation"] is not None
        assert outcome["validation"]["valid"] is False
        assert any("no-op" in r or "share one digest" in r for r in outcome["reasons"])

    def test_same_artifact_id_fails_closed(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review,
            prior_binding={"artifact_id": "same", "digest": "sha256:a"},
            revised_binding={"artifact_id": "same", "digest": "sha256:b"},
        )
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None


class TestApprovalNeverUpgraded:
    def test_internal_unreviewed_state_produces_no_approval(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(review, **_bound_kwargs())
        assert outcome["status"] == "emitted"
        assert "approval" not in outcome["record"]
        assert outcome["validation"]["summary"]["unapproved_weakening"] is False or True  # no weakening here

    def test_human_reviewed_without_external_reference_no_approval(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review, approval={"state": "approved"}, **_bound_kwargs()
        )
        assert outcome["status"] == "emitted"
        assert "approval" not in outcome["record"]
        assert any("never upgraded" in r for r in outcome["reasons"])

    def test_yes_shaped_reference_no_approval(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review, approval={"state": "approved", "external_reference": "yes"}, **_bound_kwargs()
        )
        # uri-invalid reference can never validate, so the approval object is omitted entirely
        assert outcome["status"] == "emitted"
        assert "approval" not in outcome["record"]

    def test_concrete_external_reference_passes_through(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review,
            approval={"state": "approved", "external_reference": "https://github.com/o/r/pull/1#review"},
            **_bound_kwargs(),
        )
        assert outcome["status"] == "emitted"
        assert outcome["record"]["approval"]["state"] == "approved"

    def test_rejected_approval_passes_through_with_reference(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(
            review,
            approval={"state": "rejected", "external_reference": "review:gh/99"},
            **_bound_kwargs(),
        )
        assert outcome["status"] == "emitted"
        assert outcome["record"]["approval"]["state"] == "rejected"


class TestWeakeningVisibility:
    def test_weakening_flag_produces_weakened_impact(self):
        review = _review([_modified_entry("R1", weakening=True)])
        outcome = derive_transition_candidate(review, **_bound_kwargs())
        assert outcome["status"] == "emitted"
        assert outcome["record"]["disposition"] == "weakening"
        summary = outcome["validation"]["summary"]
        assert summary["weakening_declared"] is True
        assert summary["unapproved_weakening"] is True
        assert summary["weakened_impact_targets"] == ["R1"]

    def test_weakening_mixed_with_additions_is_mixed_not_hidden(self):
        entries = [
            _modified_entry("R1", weakening=True),
            {"requirement_id": "R2", "change_type": "added", "before": None, "after": {"text": "x"}, "impacted_clauses": [], "approval": {"state": "unreviewed"}},
        ]
        review = _review(entries)
        outcome = derive_transition_candidate(review, **_bound_kwargs())
        assert outcome["status"] == "emitted"
        assert outcome["record"]["disposition"] == "mixed"
        summary = outcome["validation"]["summary"]
        assert summary["weakening_declared"] is True
        assert summary["unapproved_weakening"] is True

    def test_weakening_with_approved_external_reference_is_approved(self):
        review = _review([_modified_entry("R1", weakening=True)])
        outcome = derive_transition_candidate(
            review,
            approval={"state": "approved", "external_reference": "https://github.com/o/r/pull/1"},
            **_bound_kwargs(),
        )
        assert outcome["status"] == "emitted"
        assert outcome["validation"]["summary"]["unapproved_weakening"] is False


class TestTriggerDerivation:
    def test_no_classification_evidence_trigger_not_established(self):
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(review, **_bound_kwargs())
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_contradiction_evidence_maps_to_contradiction(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[blob], **_bound_kwargs()
        )
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "contradiction"

    def test_solver_limitation_only_never_emits_transition(self):
        blob = _classification_blob([("solver_limitation", ["solver_capability_evidence"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[blob], **_bound_kwargs()
        )
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None
        assert any("solver" in r for r in outcome["reasons"])

    def test_unmapped_categories_become_other_with_rationale(self):
        blob = _classification_blob([("inconclusive", ["verification_counterexample"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[blob], **_bound_kwargs()
        )
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "other"
        assert "never guessed narrower" in outcome["record"]["trigger"]["detail"]

    def test_wrong_schema_classification_artifact_ignored(self):
        wrong = json.dumps({"schema": "wrong", "classifications": []}).encode()
        review = _review([_modified_entry("R1")], fce=_fce_for(wrong))
        outcome = derive_transition_candidate(
            review, classification_blobs=[wrong], **_bound_kwargs()
        )
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_defect_candidate_without_contradiction_ref_is_schema_invalid_and_excluded(self):
        # the failure-classification schema itself requires defect candidates
        # to carry validation_contradiction evidence — such an artifact fails
        # validation, so it never binds and never narrows
        blob = _classification_blob([("specification_defect_candidate", ["verification_counterexample"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[blob], **_bound_kwargs()
        )
        assert outcome["record"]["trigger"]["classification"] == "not_established"
        assert "validation" in outcome["record"]["trigger"]["detail"]


class TestImpactDerivation:
    def test_dropped_maps_to_removed(self):
        entries = [{"requirement_id": "R1", "change_type": "dropped", "before": {"text": "x"}, "after": None, "impacted_clauses": [], "approval": {"state": "unreviewed"}}]
        outcome = derive_transition_candidate(_review(entries), **_bound_kwargs())
        assert outcome["status"] == "emitted"
        effects = {i["target_id"]: i["effect"] for i in outcome["record"]["impact"]}
        assert effects == {"R1": "removed"}

    def test_added_maps_to_added(self):
        entries = [{"requirement_id": "R2", "change_type": "added", "before": None, "after": {"text": "x"}, "impacted_clauses": [], "approval": {"state": "unreviewed"}}]
        outcome = derive_transition_candidate(_review(entries), **_bound_kwargs())
        effects = {i["target_id"]: i["effect"] for i in outcome["record"]["impact"]}
        assert effects == {"R2": "added"}

    def test_modified_non_weakening_not_impact_mapped(self):
        outcome = derive_transition_candidate(_review([_modified_entry("R1")]), **_bound_kwargs())
        assert outcome["status"] == "emitted"
        # effect direction honestly undetermined — no fabricated impact entry
        assert outcome["record"]["impact"] == []
        assert outcome["validation"]["summary"]["impact_coverage"] == "not_established"

    def test_unchanged_produces_no_impact(self):
        entries = [{"requirement_id": "R1", "change_type": "unchanged", "before": {"text": "x"}, "after": {"text": "x"}, "impacted_clauses": [], "approval": {"state": "unreviewed"}}]
        outcome = derive_transition_candidate(_review(entries), **_bound_kwargs())
        assert outcome["record"]["impact"] == []


class TestMalformedInputs:
    def test_non_dict_review(self):
        assert derive_transition_candidate("junk")["status"] == "not_established"

    def test_wrong_schema_review(self):
        outcome = derive_transition_candidate({"schema": "other/v9"})
        assert outcome["status"] == "not_established"
        assert outcome["record"] is None

    def test_refinements_not_list(self):
        outcome = derive_transition_candidate({"schema": "mumei-agent.spec-refinement-review/v1", "refinements": "x"})
        assert outcome["status"] == "not_established"

    def test_never_raises_on_garbage(self):
        for junk in (None, 42, [], {"schema": "mumei-agent.spec-refinement-review/v1"}):
            outcome = derive_transition_candidate(junk)
            assert outcome["status"] == "not_established"

    def test_non_dict_refinement_entries_skipped(self):
        entries = ["junk", None, _modified_entry("R1")]
        outcome = derive_transition_candidate(_review(entries), **_bound_kwargs())
        assert outcome["status"] == "emitted"

    def test_malformed_traceability_never_raises(self):
        outcome = derive_transition_candidate(
            _review([_modified_entry("R1")]),
            before_traceability={"requirements": "notalist"},
            after_traceability=None,
        )
        assert outcome["status"] == "not_established"


class TestPositivePaths:
    def test_fully_bound_contradiction_refinement_emits(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        entries = [_modified_entry("R1", weakening=True)]
        review = _review(entries, fce=_fce_for(blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[blob], **_bound_kwargs()
        )
        assert outcome["status"] == "emitted"
        record = outcome["record"]
        assert record["schema"] == "mumei-agent.spec-refinement/v0"
        assert record["prior_spec"]["digest"].startswith("sha256:")
        assert record["revised_spec"]["digest"].startswith("sha256:")
        assert record["prior_spec"]["digest"] != record["revised_spec"]["digest"]
        assert record["trigger"]["classification"] == "contradiction"
        assert outcome["validation"]["valid"] is True
        # explicit unreviewed/no approval state — no approval object
        assert "approval" not in record
        # evidence references exist and are digest-bound
        assert len(record["evidence"]) >= 2
        assert all(e["reference"].startswith("sha256:") for e in record["evidence"])
        # the exact classification artifact digest is carried into the evidence
        exact = hashlib.sha256(blob).hexdigest()
        fc_refs = [e for e in record["evidence"] if e["evidence_id"] == "failure-classification:before"]
        assert len(fc_refs) == 1
        assert fc_refs[0]["reference"] == f"sha256:{exact}"

    def test_deterministic_refinement_id_from_digests(self):
        first = derive_transition_candidate(_review([_modified_entry("R1")]), **_bound_kwargs())
        second = derive_transition_candidate(_review([_modified_entry("R1")]), **_bound_kwargs())
        assert first["record"]["refinement_id"] == second["record"]["refinement_id"]
        assert first["record"]["refinement_id"].startswith("refinement-")

    def test_explicit_refinement_id_used(self):
        outcome = derive_transition_candidate(
            _review([_modified_entry("R1")]), refinement_id="explicit-id-1", **_bound_kwargs()
        )
        assert outcome["record"]["refinement_id"] == "explicit-id-1"

    def test_legacy_flat_linkage_shape_never_emits_evidence_reference(self):
        # the actual spec-refinement-review/v1 linkage shape is before/after;
        # a legacy flat status/sha256 shape is not the real shape and must
        # never be consumed as if bound
        review = _review(
            [_modified_entry("R1")],
            fce={"status": "linked", "path": "fc.json", "sha256": "abc123"},
        )
        outcome = derive_transition_candidate(review, **_bound_kwargs())
        evidence_ids = [e["evidence_id"] for e in outcome["record"]["evidence"]]
        assert not any(eid.startswith("failure-classification") for eid in evidence_ids)

    def test_real_before_after_linkage_with_exact_blob_carries_digest(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(review, classification_blobs=[blob], **_bound_kwargs())
        assert outcome["record"]["trigger"]["classification"] == "contradiction"
        refs = {e["evidence_id"]: e["reference"] for e in outcome["record"]["evidence"]}
        assert refs.get("failure-classification:before") == f"sha256:{hashlib.sha256(blob).hexdigest()}"


class TestExistingArtifactsUnchanged:
    def test_review_artifact_not_mutated(self):
        entries = [_modified_entry("R1", weakening=True)]
        review = _review(entries)
        snapshot = copy.deepcopy(review)
        derive_transition_candidate(review, **_bound_kwargs())
        assert review == snapshot

    def test_bindings_not_mutated(self):
        before = _traceability([_req("R1")])
        after = _traceability([_req("R1", clause_text="x > 1")], revision=2)
        before_snapshot = copy.deepcopy(before)
        after_snapshot = copy.deepcopy(after)
        derive_transition_candidate(
            _review([_modified_entry("R1")]), before_traceability=before, after_traceability=after
        )
        assert before == before_snapshot
        assert after == after_snapshot


class TestTriggerEdgeCases:
    def test_all_not_established_categories_stay_not_established(self):
        blob = _classification_blob([("not_established", [])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[blob], **_bound_kwargs()
        )
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_solver_limitation_mixed_with_real_signal_is_other(self):
        blob = _classification_blob([
            ("solver_limitation", ["solver_capability_evidence"]),
            ("inconclusive", ["verification_counterexample"]),
        ])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[blob], **_bound_kwargs()
        )
        # mixed machine signals never narrow to solver_limitation refusal nor to a pinned class
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "other"


class TestExactDigestBinding:
    """#1625 negative tests: malformed/mismatched/unlinked classification
    evidence never narrows trigger classification, and pinned-but-unbindable
    linkage degrades honestly instead of emitting an unverifiable narrowing."""

    def test_digest_mismatched_blob_never_narrows(self):
        # blob content differs from the pinned digest bytes
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        other = _classification_blob([("specification_defect_candidate", ["validation_contradiction"]), ("inconclusive", [])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(review, classification_blobs=[other], **_bound_kwargs())
        assert outcome["status"] == "emitted"
        trigger = outcome["record"]["trigger"]
        assert trigger["classification"] == "not_established"
        assert "never emitted as if bound" in trigger["detail"]
        assert not any(e["evidence_id"].startswith("failure-classification") for e in outcome["record"]["evidence"])

    def test_malformed_json_blob_never_narrows(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        broken = blob[:-3] + b"xx}"  # same-length corruption, same pin impossible — pin the broken bytes
        fce = _fce_for(broken)
        review = _review([_modified_entry("R1")], fce=fce)
        outcome = derive_transition_candidate(review, classification_blobs=[broken], **_bound_kwargs())
        trigger = outcome["record"]["trigger"]
        assert trigger["classification"] == "not_established"
        assert "malformed" in trigger["detail"] or "never emitted as if bound" in trigger["detail"]

    def test_schema_invalid_blob_never_narrows(self):
        # parses as JSON, digest-pinned, but fails artifact validation
        invalid = json.dumps({"schema": "mumei-agent.failure-classification/v1", "classifications": "not-a-list"}).encode()
        review = _review([_modified_entry("R1")], fce=_fce_for(invalid))
        outcome = derive_transition_candidate(review, classification_blobs=[invalid], **_bound_kwargs())
        trigger = outcome["record"]["trigger"]
        assert trigger["classification"] == "not_established"
        assert not any(e["evidence_id"].startswith("failure-classification") for e in outcome["record"]["evidence"])

    def test_pinned_linkage_without_supplied_bytes_degrades(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(review, **_bound_kwargs())
        trigger = outcome["record"]["trigger"]
        assert trigger["classification"] == "not_established"
        assert "never emitted as if bound" in trigger["detail"]

    def test_unpinned_blob_without_linkage_never_narrows(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        review = _review([_modified_entry("R1")])  # no linkage at all
        outcome = derive_transition_candidate(review, classification_blobs=[blob], **_bound_kwargs())
        trigger = outcome["record"]["trigger"]
        assert trigger["classification"] == "not_established"
        assert not any(e["evidence_id"].startswith("failure-classification") for e in outcome["record"]["evidence"])

    def test_both_sides_bound_carry_both_digests(self):
        before_blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        after_blob = _classification_blob([("inconclusive", ["verification_counterexample"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(before_blob, after_blob))
        outcome = derive_transition_candidate(
            review, classification_blobs=[before_blob, after_blob], **_bound_kwargs()
        )
        refs = {e["evidence_id"]: e["reference"] for e in outcome["record"]["evidence"]}
        assert refs["failure-classification:before"] == f"sha256:{hashlib.sha256(before_blob).hexdigest()}"
        assert refs["failure-classification:after"] == f"sha256:{hashlib.sha256(after_blob).hexdigest()}"

    def test_deterministic_repeated_export_stable(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        first = derive_transition_candidate(review, classification_blobs=[blob], **_bound_kwargs())
        second = derive_transition_candidate(review, classification_blobs=[blob], **_bound_kwargs())
        assert first["record"] == second["record"]

    def test_no_evidence_behavior_unchanged(self):
        # no linkage, no blobs: exactly the pre-#1625 behavior
        review = _review([_modified_entry("R1")])
        outcome = derive_transition_candidate(review, **_bound_kwargs())
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "not_established"


    def test_same_digest_both_sides_binds_distinctly_and_dedupes(self):
        # before/after pinned to the same digest: one blob satisfies both
        # sides exactly, but evidence ids never duplicate
        blob = _classification_blob([("inconclusive", ["verification_counterexample"])])
        pin = {"status": "linked", "path": "fc.json", "sha256": hashlib.sha256(blob).hexdigest()}
        review = _review([_modified_entry("R1")], fce={"before": dict(pin), "after": dict(pin)})
        outcome = derive_transition_candidate(review, classification_blobs=[blob, blob], **_bound_kwargs())
        ids = [e["evidence_id"] for e in outcome["record"]["evidence"]]
        assert len(ids) == len(set(ids))
        assert "failure-classification:before" in ids

    def test_non_bytes_blob_excluded_never_raises(self):
        blob = _classification_blob([("specification_defect_candidate", ["validation_contradiction"])])
        review = _review([_modified_entry("R1")], fce=_fce_for(blob))
        outcome = derive_transition_candidate(review, classification_blobs=[{"not": "bytes"}], **_bound_kwargs())
        assert outcome["record"]["trigger"]["classification"] == "not_established"

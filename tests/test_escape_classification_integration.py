"""Tests for spec-only escape evidence integration into the failure
classification / refinement trigger chain (#1622).

Report-only integration: no spec edit, no adoption, no approval upgrade.
"""
from __future__ import annotations

import copy
import hashlib
import json

from agent.failure_classification import (
    classify_outcome,
    validate_classification_artifact,
)
from agent.spec_refinement_export import derive_transition_candidate

V1 = "mumei-agent.spec-escape-analysis/v1"
V2 = "mumei-agent.replacement-escape-evidence/v2"

ESCAPE_REF = {"path": "artifacts/escape.json", "sha256": "a" * 64}
VALIDATION_REF = {"path": "artifacts/validation.json", "sha256": "b" * 64}


def clean_validation(atom="f"):
    """Validation signals with no vacuity/contradiction/not_checkable —
    isolation so only escape evidence can drive weak_or_vacuous."""
    return {
        "atom_status": "valid",
        "per_check": {},
        "solver_statuses": {"precondition_satisfiability": "valid"},
        "findings": [],
        "has_contradiction": False,
        "has_vacuity_warning": False,
        "solver_not_checkable": False,
        "solver_unknown": False,
        "solver_all_valid": True,
    }


def escape_artifact(atom="f", outcome="escape_detected", schema=V2, **entry_extra):
    entry = {
        "atom": atom,
        "outcome": outcome,
        "detected_classes": ["never_success"] if outcome == "escape_detected" else [],
        "escape_classes": {"never_success": {"status": outcome}},
    }
    entry.update(entry_extra)
    return {"schema": schema, "atoms": [entry]}


def classify(atom="f", escape=None, validation=None):
    return classify_outcome(
        atom,
        validation=validation if validation is not None else clean_validation(atom),
        validation_ref=VALIDATION_REF,
        verification=None,
        verification_ref=None,
        escape_evidence=escape,
        escape_ref=ESCAPE_REF if escape is not None else None,
    )


class TestPositiveIntegration:
    def test_atom_bound_escape_detected_classifies_weak_or_vacuous(self):
        entry = classify(escape=escape_artifact())
        assert entry["category"] == "weak_or_vacuous_specification"
        kinds = [r.get("kind") for r in entry["evidence_refs"]]
        assert "vacuity_or_weakness_evidence" in kinds
        eref = next(r for r in entry["evidence_refs"] if r.get("evidence_kind") == "spec_only_escape")
        assert eref["sha256"] == ESCAPE_REF["sha256"]
        assert eref["escape_classes"] == ["never_success"]

    def test_evidence_kind_distinguishes_spec_only_from_body_relative(self):
        validation = clean_validation()
        validation["has_vacuity_warning"] = True
        entry = classify(escape=escape_artifact(), validation=validation)
        kinds = {r.get("evidence_kind") for r in entry["evidence_refs"]}
        assert kinds == {"spec_only_escape", "body_relative_solver_vacuity"}

    def test_body_relative_alone_carries_distinguishing_kind(self):
        validation = clean_validation()
        validation["has_vacuity_warning"] = True
        entry = classify(validation=validation)
        kinds = {r.get("evidence_kind") for r in entry["evidence_refs"]}
        assert kinds == {"body_relative_solver_vacuity"}

    def test_v1_schema_accepted(self):
        entry = classify(escape=escape_artifact(schema=V1))
        assert entry["category"] == "weak_or_vacuous_specification"

    def test_deterministic_repeat_identity(self):
        escape = escape_artifact()
        first = classify(escape=escape)
        second = classify(escape=copy.deepcopy(escape))
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


class TestNegativeFailClosed:
    def test_malformed_escape_artifact_never_classifies(self):
        entry = classify(escape={"atoms": "not-a-list", "schema": V2})
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_wrong_schema_never_classifies(self):
        entry = classify(escape={"schema": "something-else", "atoms": [{"atom": "f", "outcome": "escape_detected"}]})
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_atom_mismatch_never_classifies_other_atom(self):
        entry = classify(atom="g", escape=escape_artifact(atom="f"))
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_no_cataloged_escape_never_upgrades(self):
        entry = classify(escape=escape_artifact(outcome="no_cataloged_escape_detected"))
        assert entry["category"] in ("inconclusive", "not_established")
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_not_established_never_becomes_trigger_evidence(self):
        entry = classify(escape=escape_artifact(outcome="not_established"))
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_mixed_atom_outcomes_never_collapse(self):
        artifact = escape_artifact(atom="f", outcome="escape_detected")
        artifact["atoms"].append({"atom": "f", "outcome": "no_cataloged_escape_detected"})
        entry = classify(escape=artifact)
        # conflicting duplicate entries are ambiguous — fail closed
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_verifier_operational_failure_stays_operational(self):
        artifact = escape_artifact(outcome="not_established", failure_class="verifier_operational_failure")
        artifact["atoms"][0]["outcome"] = "escape_detected"
        artifact["atoms"][0]["detected_classes"] = ["never_success"]
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_forbidden_strength_vocabulary_rejected_in_input(self):
        artifact = escape_artifact()
        artifact["atoms"][0]["verdict"] = "non" + "_vacuous"
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_forbidden_vocabulary_rejected_in_output_artifact(self):
        artifact = {
            "schema": "mumei-agent.failure-classification/v1",
            "classifications": [{
                "atom": "f",
                "category": "inconclusive",
                "rationale": "spec is non" + "_vacuous",
                "evidence_refs": [],
            }],
        }
        problems = validate_classification_artifact(artifact)
        assert any("forbidden" in p for p in problems)

    def test_validate_accepts_escape_integrated_classification(self):
        entry = classify(escape=escape_artifact())
        artifact = {
            "schema": "mumei-agent.failure-classification/v1",
            "classifications": [entry],
        }
        assert validate_classification_artifact(artifact) == []


def minimal_review():
    return {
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


def classification_artifact(category, ref_kind):
    return {
        "schema": "mumei-agent.failure-classification/v1",
        "classifications": [{
            "atom": "f",
            "category": category,
            "rationale": "machine-checkable evidence exists",
            "evidence_refs": [{"kind": ref_kind, "sha256": "a" * 64}],
        }],
    }


def export_with(classification):
    """Export with the classification artifact bound byte-exactly through the
    real before/after linkage shape — the only path that may narrow triggers."""
    blob = json.dumps(classification, sort_keys=True).encode()
    review = minimal_review()
    review["failure_classification_evidence"] = {
        "before": {"status": "linked", "path": "fc-before.json", "sha256": hashlib.sha256(blob).hexdigest()},
    }
    return derive_transition_candidate(
        review,
        prior_binding={"digest": "sha256:" + "c" * 64},
        revised_binding={"digest": "sha256:" + "d" * 64},
        refinement_id="ref-1",
        classification_blobs=[blob],
    )


class TestTriggerChainIntegration:
    def test_weak_or_vacuous_classification_maps_to_vacuity_trigger(self):
        outcome = export_with(classification_artifact("weak_or_vacuous_specification", "vacuity_or_weakness_evidence"))
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "vacuity"

    def test_emitted_record_is_review_required_and_approval_free(self):
        outcome = export_with(classification_artifact("weak_or_vacuous_specification", "vacuity_or_weakness_evidence"))
        record = outcome["record"]
        blob = json.dumps(record)
        assert record.get("approval") is None or "approval" not in record
        assert '"approved"' not in blob

    def test_weak_or_vacuous_without_ref_kind_does_not_trigger(self):
        outcome = export_with(classification_artifact("weak_or_vacuous_specification", "free_text_claim"))
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] != "vacuity"

    def test_solver_limitation_only_emits_no_transition(self):
        outcome = export_with(classification_artifact("solver_limitation", "solver_capability_evidence"))
        # checkability evidence alone never justifies a transition
        assert outcome["status"] == "not_established"

    def test_not_established_only_never_triggers(self):
        outcome = export_with(classification_artifact("not_established", "vacuity_or_weakness_evidence"))
        assert outcome["status"] == "emitted"
        assert outcome["record"]["trigger"]["classification"] == "not_established"

    def test_contradiction_still_wins_over_vacuity(self):
        both = {
            "schema": "mumei-agent.failure-classification/v1",
            "classifications": [
                {"atom": "f", "category": "specification_defect_candidate", "rationale": "x", "evidence_refs": [{"kind": "validation_contradiction"}]},
                {"atom": "g", "category": "weak_or_vacuous_specification", "rationale": "y", "evidence_refs": [{"kind": "vacuity_or_weakness_evidence"}]},
            ],
        }
        outcome = export_with(both)
        assert outcome["record"]["trigger"]["classification"] == "contradiction"

    def test_internal_human_reviewed_state_is_not_approval(self):
        review = minimal_review()
        review["refinements"][0]["approval"] = {"state": "human_reviewed"}
        artifact = classification_artifact("weak_or_vacuous_specification", "vacuity_or_weakness_evidence")
        blob = json.dumps(artifact, sort_keys=True).encode()
        review["failure_classification_evidence"] = {
            "before": {"status": "linked", "path": "fc-before.json", "sha256": hashlib.sha256(blob).hexdigest()},
        }
        outcome = derive_transition_candidate(
            review,
            prior_binding={"digest": "sha256:" + "c" * 64},
            revised_binding={"digest": "sha256:" + "d" * 64},
            refinement_id="ref-1",
            classification_blobs=[blob],
        )
        if outcome["status"] == "emitted":
            blob = json.dumps(outcome["record"])
            assert '"external_reference"' not in blob or "human_reviewed" not in blob


class TestDetectionBindingFailClosed:
    def test_empty_detected_classes_never_classifies(self):
        artifact = escape_artifact()
        artifact["atoms"][0]["detected_classes"] = []
        artifact["atoms"][0]["escape_classes"] = {}
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_missing_detected_classes_without_escape_class_detail_never_classifies(self):
        artifact = escape_artifact()
        del artifact["atoms"][0]["detected_classes"]
        artifact["atoms"][0]["escape_classes"] = {}
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_non_list_detected_classes_never_classifies(self):
        artifact = escape_artifact()
        artifact["atoms"][0]["detected_classes"] = "never_success"
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_non_string_class_entry_never_classifies(self):
        artifact = escape_artifact()
        artifact["atoms"][0]["detected_classes"] = [42]
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_empty_string_class_entry_never_classifies(self):
        artifact = escape_artifact()
        artifact["atoms"][0]["detected_classes"] = ["  "]
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_absent_key_derives_from_escape_classes_detail(self):
        artifact = escape_artifact()
        del artifact["atoms"][0]["detected_classes"]
        artifact["atoms"][0]["escape_classes"] = {"never_success": {"status": "escape_detected"}}
        entry = classify(escape=artifact)
        assert entry["category"] == "weak_or_vacuous_specification"

    def test_conflicting_duplicate_same_outcome_different_classes_ambiguous(self):
        artifact = escape_artifact()
        dup = dict(artifact["atoms"][0])
        dup["detected_classes"] = ["constant_output"]
        artifact["atoms"].append(dup)
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_conflicting_duplicate_failure_class_ambiguous(self):
        artifact = escape_artifact()
        dup = dict(artifact["atoms"][0])
        dup["failure_class"] = "verifier_operational_failure"
        artifact["atoms"].append(dup)
        entry = classify(escape=artifact)
        assert entry["category"] != "weak_or_vacuous_specification"

    def test_identical_duplicate_collapses_and_classifies(self):
        artifact = escape_artifact()
        artifact["atoms"].append(dict(artifact["atoms"][0]))
        entry = classify(escape=artifact)
        assert entry["category"] == "weak_or_vacuous_specification"

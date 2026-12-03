"""Tests for the requirement traceability artifact (mumei-agent.requirement-traceability/v1)."""
from __future__ import annotations

import copy

import pytest

from agent.requirement_traceability import (
    APPROVAL_STATES,
    CLAUSE_TYPES,
    REQUIREMENT_STATUSES,
    SCHEMA_VERSION,
    ClauseLink,
    RequirementInput,
    TraceabilityError,
    artifact_digest,
    emit_traceability_artifact,
    spec_clause_index,
    validate_artifact,
)

GOLDEN_SPEC = {
    "task_id": "payment-transfer",
    "atoms": [
        {
            "name": "transfer",
            "requires": "amount > 0 && amount <= balance",
            "ensures": "result >= 0",
            "effects": ["Ledger"],
            "effect_pre": {"Ledger": "Open"},
            "effect_post": {"Ledger": "Settled"},
        }
    ],
}

CREATED = "2026-12-03T00:00:00Z"


def _req(req_id="REQ-001", **overrides):
    base = dict(
        requirement_id=req_id,
        source="requirements/payment.md#transfer-rules",
        extracted_text="The transfer amount must be positive.",
    )
    base.update(overrides)
    return RequirementInput(**base)


def _golden_requirements():
    return [
        _req(
            "REQ-001",
            linked_clauses=[ClauseLink(atom="transfer", clause_type="requires", clause_text="amount > 0 && amount <= balance")],
            evidence_paths=["evidence/payment-verify.json"],
            approval_state="approved",
            approval_actor="alice@example.com",
        ),
        _req("REQ-002", extracted_text="Refunds are not part of this iteration.", status="rejected", rationale="out of scope for v1", approval_state="approved", approval_actor="alice@example.com"),
        _req("REQ-003", extracted_text="The ledger settles atomically."),  # no links -> unformalized
        _req("REQ-004", extracted_text="Negative balances are impossible in practice.", status="assumed"),
        _req("REQ-005", extracted_text="Large transfers may need review.", status="needs_review"),
    ]


def emit_golden():
    return emit_traceability_artifact(_golden_requirements(), spec=GOLDEN_SPEC, spec_evidence_path="forge_tasks/payment.json", created_at=CREATED)


class TestGoldenFixture:
    def test_golden_artifact_validates_clean(self):
        assert validate_artifact(emit_golden()) == []

    def test_schema_is_versioned(self):
        assert emit_golden()["schema"] == "mumei-agent.requirement-traceability/v1"

    def test_statuses_distinguishable_per_requirement(self):
        artifact = emit_golden()
        statuses = {entry["requirement_id"]: entry["status"] for entry in artifact["requirements"]}
        assert statuses == {
            "REQ-001": "formalized",
            "REQ-002": "rejected",
            "REQ-003": "unformalized",
            "REQ-004": "assumed",
            "REQ-005": "needs_review",
        }

    def test_coverage_counts_match_entries(self):
        coverage = emit_golden()["coverage"]
        assert coverage["total"] == 5
        assert coverage["by_status"]["formalized"] == 1
        assert coverage["by_status"]["unformalized"] == 1
        assert coverage["formalized_ratio"] == pytest.approx(0.2)

    def test_formalized_entry_carries_clause_and_evidence(self):
        entry = emit_golden()["requirements"][0]
        assert entry["linked_clauses"][0]["clause_type"] == "requires"
        assert entry["evidence_paths"] == ["evidence/payment-verify.json"]
        assert entry["approval"] == {"state": "approved", "actor": "alice@example.com"}

    def test_artifact_digest_stable(self):
        assert artifact_digest(emit_golden()) == artifact_digest(emit_golden())


class TestFailClosedCoverage:
    def test_unlinked_requirement_becomes_unformalized_not_dropped(self):
        artifact = emit_traceability_artifact([_req()], created_at=CREATED)
        assert len(artifact["requirements"]) == 1
        assert artifact["requirements"][0]["status"] == "unformalized"

    def test_every_input_requirement_appears_exactly_once(self):
        artifact = emit_golden()
        ids = [entry["requirement_id"] for entry in artifact["requirements"]]
        assert sorted(ids) == ["REQ-001", "REQ-002", "REQ-003", "REQ-004", "REQ-005"]

    def test_duplicate_ids_rejected(self):
        with pytest.raises(TraceabilityError, match="duplicate"):
            emit_traceability_artifact([_req("REQ-001"), _req("REQ-001")], created_at=CREATED)

    def test_dangling_clause_link_rejected(self):
        req = _req(linked_clauses=[ClauseLink(atom="transfer", clause_type="requires", clause_text="amount > 999")])
        with pytest.raises(TraceabilityError, match="does not exist"):
            emit_traceability_artifact([req], spec=GOLDEN_SPEC, created_at=CREATED)

    def test_link_to_unknown_atom_rejected(self):
        req = _req(linked_clauses=[ClauseLink(atom="nonexistent", clause_type="requires", clause_text="x")])
        with pytest.raises(TraceabilityError, match="does not exist"):
            emit_traceability_artifact([req], spec=GOLDEN_SPEC, created_at=CREATED)

    def test_formalized_without_links_rejected(self):
        with pytest.raises(TraceabilityError, match="formalized requires"):
            emit_traceability_artifact([_req(status="formalized")], created_at=CREATED)

    def test_unformalized_with_links_rejected(self):
        link = ClauseLink(atom="transfer", clause_type="requires", clause_text="amount > 0 && amount <= balance")
        with pytest.raises(TraceabilityError, match="must not carry"):
            emit_traceability_artifact([_req(status="unformalized", linked_clauses=[link])], spec=GOLDEN_SPEC, created_at=CREATED)

    def test_rejected_requires_rationale(self):
        with pytest.raises(TraceabilityError, match="rationale"):
            emit_traceability_artifact([_req(status="rejected")], created_at=CREATED)

    def test_approval_actor_required_for_approved(self):
        with pytest.raises(TraceabilityError, match="approval_actor"):
            emit_traceability_artifact([_req(approval_state="approved")], created_at=CREATED)

    @pytest.mark.parametrize("field,value", [
        ("requirement_id", "not-a-req-id"),
        ("requirement_id", ""),
        ("source", ""),
        ("extracted_text", "  "),
    ])
    def test_malformed_identity_fields_rejected(self, field, value):
        with pytest.raises(TraceabilityError):
            emit_traceability_artifact([_req(**{field: value})], created_at=CREATED)

    def test_unknown_status_rejected(self):
        with pytest.raises(TraceabilityError, match="status"):
            emit_traceability_artifact([_req(status="verified")], created_at=CREATED)

    def test_links_without_spec_rejected(self):
        """Self-review finding: a link claim with no spec to validate against
        would be an unverifiable formalized claim — fail closed."""
        link = ClauseLink(atom="a", clause_type="requires", clause_text="x")
        with pytest.raises(TraceabilityError, match="without a spec"):
            emit_traceability_artifact([_req(linked_clauses=[link])], created_at=CREATED)

    def test_unlinked_emission_without_spec_allowed(self):
        artifact = emit_traceability_artifact([_req()], created_at=CREATED)
        assert artifact["requirements"][0]["status"] == "unformalized"

    def test_invalid_clause_type_rejected(self):
        with pytest.raises(TraceabilityError, match="clause_type"):
            emit_traceability_artifact(
                [_req(linked_clauses=[ClauseLink(atom="a", clause_type="postcondition", clause_text="x")])],
                created_at=CREATED,
            )


class TestRevisionMetadata:
    def test_first_revision_needs_no_reason(self):
        artifact = emit_traceability_artifact([_req()], revision=1, created_at=CREATED)
        assert artifact["revision"]["number"] == 1

    def test_later_revision_requires_change_reason(self):
        with pytest.raises(TraceabilityError, match="change_reason"):
            emit_traceability_artifact([_req()], revision=2, created_at=CREATED)

    def test_revision_chain_shape(self):
        artifact = emit_traceability_artifact(
            [_req()], revision=3, parent_revision=2, change_reason="REQ-002 rejected after review", created_at=CREATED
        )
        assert artifact["revision"]["parent_revision"] == 2
        assert artifact["revision"]["change_reason"] == "REQ-002 rejected after review"

    def test_parent_must_precede_revision(self):
        with pytest.raises(TraceabilityError, match="parent_revision"):
            emit_traceability_artifact([_req()], revision=2, parent_revision=2, change_reason="x", created_at=CREATED)

    def test_missing_created_at_rejected(self):
        with pytest.raises(TraceabilityError, match="created_at"):
            emit_traceability_artifact([_req()], created_at="")


class TestArtifactValidation:
    def test_valid_artifact_roundtrip(self):
        assert validate_artifact(emit_golden()) == []

    def test_wrong_schema_flagged(self):
        artifact = emit_golden()
        artifact["schema"] = "mumei-agent.requirement-traceability/v0"
        assert any("schema" in p for p in validate_artifact(artifact))

    def test_formalized_without_links_flagged(self):
        artifact = emit_golden()
        artifact["requirements"][2]["status"] = "formalized"
        assert any("formalized without" in p for p in validate_artifact(artifact))

    def test_coverage_mismatch_flagged(self):
        artifact = emit_golden()
        artifact["coverage"]["total"] = 99
        assert any("coverage.total" in p for p in validate_artifact(artifact))

    def test_by_status_mismatch_flagged(self):
        artifact = emit_golden()
        artifact["coverage"]["by_status"]["formalized"] = 5
        assert any("by_status" in p for p in validate_artifact(artifact))

    def test_duplicate_ids_flagged_in_foreign_artifact(self):
        artifact = emit_golden()
        artifact["requirements"].append(copy.deepcopy(artifact["requirements"][0]))
        assert any("duplicate" in p for p in validate_artifact(artifact))

    def test_rejected_without_rationale_flagged(self):
        artifact = emit_golden()
        victim = next(e for e in artifact["requirements"] if e["status"] == "rejected")
        del victim["rationale"]
        assert any("rejected without rationale" in p for p in validate_artifact(artifact))

    def test_non_dict_artifact_rejected(self):
        assert validate_artifact([1, 2]) == ["artifact must be a JSON object"]


class TestSpecClauseIndex:
    def test_requires_ensures_indexed(self):
        index = spec_clause_index(GOLDEN_SPEC)
        assert "amount > 0 && amount <= balance" in index[("transfer", "requires")]
        assert "result >= 0" in index[("transfer", "ensures")]

    def test_effect_clauses_indexed(self):
        index = spec_clause_index(GOLDEN_SPEC)
        effect_texts = index[("transfer", "effect")]
        assert "effect_pre:Ledger=Open" in effect_texts
        assert "effect_post:Ledger=Settled" in effect_texts
        assert "effects:Ledger" in effect_texts

    def test_effect_link_end_to_end(self):
        req = _req(linked_clauses=[ClauseLink(atom="transfer", clause_type="effect", clause_text="effect_post:Ledger=Settled")])
        artifact = emit_traceability_artifact([req], spec=GOLDEN_SPEC, created_at=CREATED)
        assert artifact["requirements"][0]["status"] == "formalized"


class TestVocabularyShape:
    def test_statuses_frozen_set(self):
        assert set(REQUIREMENT_STATUSES) == {"formalized", "unformalized", "rejected", "assumed", "needs_review"}

    def test_clause_types_frozen_set(self):
        assert set(CLAUSE_TYPES) == {"requires", "ensures", "effect", "invariant"}

    def test_approval_states_frozen_set(self):
        assert set(APPROVAL_STATES) == {"unreviewed", "approved", "rejected"}

    def test_schema_constant(self):
        assert SCHEMA_VERSION == "mumei-agent.requirement-traceability/v1"

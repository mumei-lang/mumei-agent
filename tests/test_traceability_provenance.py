"""Provenance vocabulary tests (#1548) — honest curation provenance,
human claims reserved for recorded review references."""
import pytest

from agent.requirement_traceability import (
    ClauseLink,
    RequirementInput,
    TraceabilityError,
    emit_traceability_artifact,
    validate_artifact,
    validate_provenance_block,
)


def base_requirement():
    return RequirementInput(
        requirement_id="REQ-R1",
        source="requirements.json",
        extracted_text="the system shall validate input",
        linked_clauses=[ClauseLink(atom="alpha", clause_type="requires", clause_text="requires x > 0")],
    )


SPEC = {"atoms": [{"name": "alpha", "requires": "requires x > 0"}]}


def emit(provenance=None):
    return emit_traceability_artifact(
        [base_requirement()], spec=SPEC, created_at="2026-12-03T00:00:00Z", provenance=provenance,
    )


def test_absent_provenance_backward_compatible():
    artifact = emit()
    assert "provenance" not in artifact
    assert validate_artifact(artifact) == []


def test_agent_authored_fixture_valid():
    artifact = emit({"kind": "agent_authored_fixture", "curated_source": "requirements.json",
                     "note": "rows authored by automation — no human review implied"})
    assert validate_artifact(artifact) == []


def test_human_reviewed_with_reference_valid():
    artifact = emit({"kind": "human_reviewed", "review_reference": "https://github.com/org/repo/pull/1#pullrequestreview-2"})
    assert validate_artifact(artifact) == []


def test_human_reviewed_without_reference_fails():
    problems = validate_provenance_block({"provenance": {"kind": "human_reviewed"}})
    assert any("no review_reference" in p for p in problems)
    assert any("recorded review event" in p for p in problems)


def test_human_reviewed_empty_reference_fails():
    problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": "  "}})
    assert problems, "whitespace-only reference is not a recorded review event"


def test_reviewer_curated_without_reference_fails():
    problems = validate_provenance_block({"provenance": {"kind": "reviewer-curated", "curated_source": "x"}})
    assert any("no review_reference" in p for p in problems), \
        "legacy human-implying kind equally requires a recorded review event"


def test_reviewer_curated_with_reference_valid():
    artifact = emit({"kind": "reviewer-curated", "review_reference": "pr-review-evt-123", "curated_source": "requirements.json"})
    assert validate_artifact(artifact) == []


def test_unknown_kind_fails_closed():
    problems = validate_provenance_block({"provenance": {"kind": "llm_generated"}})
    assert any("outside pinned vocabulary" in p for p in problems)
    assert any("never upgraded" in p for p in problems)


def test_malformed_provenance_not_dict_fails():
    assert validate_provenance_block({"provenance": "reviewer-curated"}) == ["provenance must be an object when present"]


def test_provenance_none_backward_compatible():
    assert validate_provenance_block({}) == []
    assert validate_provenance_block({"provenance": None}) == []


def test_emitter_rejects_fabricated_human_claim():
    with pytest.raises(TraceabilityError, match="review_reference"):
        emit({"kind": "human_reviewed"})


def test_emitter_rejects_unknown_kind():
    with pytest.raises(TraceabilityError, match="outside pinned vocabulary"):
        emit({"kind": "curated"})


def test_validate_artifact_integrates_provenance():
    artifact = emit({"kind": "agent_authored_fixture"})
    artifact["provenance"]["kind"] = "human_reviewed"  # tampered after emission
    problems = validate_artifact(artifact)
    assert any("review_reference" in p for p in problems)


def test_approval_semantics_unchanged():
    # provenance validation must not affect per-requirement approval semantics
    artifact = emit({"kind": "agent_authored_fixture"})
    artifact["requirements"][0]["approval"] = {"state": "approved"}  # missing actor
    problems = validate_artifact(artifact)
    assert any("approval without actor" in p for p in problems)


def test_kind_vocabulary_pinned():
    from agent.requirement_traceability import PROVENANCE_KINDS, HUMAN_IMPLYING_KINDS
    assert set(PROVENANCE_KINDS) == {"agent_authored_fixture", "human_reviewed", "reviewer-curated"}
    assert "agent_authored_fixture" not in HUMAN_IMPLYING_KINDS


def test_agent_fixture_may_carry_notes_freely():
    artifact = emit({"kind": "agent_authored_fixture", "note": "roadmap automation chain output",
                     "curated_source": "scenarios/x/requirements.json", "extra": "anything"})
    assert validate_artifact(artifact) == [], "agent fixture provenance constrains nothing beyond the pinned kind"


def test_rollup_input_unaffected():
    # spec_validation consumes requirements entries only — provenance block
    # must not break the existing consumer path
    from agent.spec_validation import _apply_traceability
    artifact = emit({"kind": "human_reviewed", "review_reference": "ref"})
    atom_entries = [{"atom": "alpha", "status": "valid", "traceability": {"status": "not_linked"}}]
    validation_doc: dict = {}
    _apply_traceability(atom_entries, validation_doc, artifact)
    assert validation_doc["requirements"], "roll-up consumption unaffected by the provenance block"

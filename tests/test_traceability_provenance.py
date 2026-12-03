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
    artifact = emit({"kind": "reviewer-curated", "review_reference": "https://github.com/org/repo/pull/7#pullrequestreview-42", "curated_source": "requirements.json"})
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
    artifact = emit({"kind": "human_reviewed", "review_reference": "https://example.com/review/1"})
    atom_entries = [{"atom": "alpha", "status": "valid", "traceability": {"status": "not_linked"}}]
    validation_doc: dict = {}
    _apply_traceability(atom_entries, validation_doc, artifact)
    assert validation_doc["requirements"], "roll-up consumption unaffected by the provenance block"


"""#1550 hardening — opaque strings are never externally inspectable review
events; well-formed references remain producer-declared."""


def test_opaque_string_reference_rejected():
    for opaque in ("ref", "pr-review-evt-123", "see the review", "12345"):
        problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": opaque}})
        assert any("not externally inspectable" in p for p in problems), opaque


def test_emitter_rejects_opaque_reference():
    with pytest.raises(TraceabilityError, match="not externally inspectable"):
        emit({"kind": "human_reviewed", "review_reference": "pr-review-evt-123"})


def test_malformed_urls_rejected():
    bad = [
        "github.com/org/repo/pull/1",  # no scheme — relative text, not a URL
        "ftp://example.com/review/1",  # non-http scheme
        "https://",  # no host
        "https://github.com",  # bare domain cannot locate an event
        "https://github.com/",  # root path cannot locate an event
        "not a url at all",
        "",
    ]
    for value in bad:
        problems = validate_provenance_block({"provenance": {"kind": "reviewer-curated", "review_reference": value}})
        assert problems, f"{value!r} must not pass as an inspectable review reference"


def test_userinfo_url_rejected():
    # credentials must never ride inside a committed evidence reference
    problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": "https://user:pw@example.com/review/1"}})
    assert problems, "userinfo URLs can carry credentials and must be rejected"


def test_nonstring_scalars_rejected():
    for value in (123, True, ["https://x.com/a"], None):
        problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": value}})
        assert problems, f"{value!r} is not an inspectable reference"


def test_wellformed_url_accepted_structurally():
    good = [
        "https://github.com/org/repo/pull/1#pullrequestreview-2",
        "https://github.com/org/repo/pull/1/checks",
        "http://review.internal.example.com/events/abc-123",
        "https://example.com/review?id=123",  # query-only locator is inspectable
    ]
    for value in good:
        problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": value}})
        assert problems == [], f"{value!r} is a locatable reference: {problems}"


def test_whitespace_and_control_characters_rejected():
    bad = [
        " https://example.com/review/1",  # leading whitespace — ambiguous locator
        "https://example.com/review/1 ",  # trailing whitespace
        "https://example.com/review\t/1",
        "https://example.com/review\n/1",
        "https://example.com/review/1\x7f",
        "https://example.com/re view/1",  # interior space
    ]
    for value in bad:
        problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": value}})
        assert problems, f"{value!r} must be rejected — whitespace/control characters never belong in evidence references"


def test_query_locator_accepted_but_producer_declared():
    # query-only locators remain structurally acceptable — but nothing is
    # verified about their content; secret detection is impossible and the
    # schema claims none
    value = "https://example.com/review?id=12345"
    problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": value}})
    assert problems == [], "query-only locators are inspectable in shape"
    # the reference passes shape validation even with query content that LOOKS
    # secret-like — pinning that the schema makes no detection claim either way:
    # producers bear the responsibility, consumers must not rely on non-detection
    looks_secret = "https://example.com/review?token=abcdef123456"
    assert validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": looks_secret}}) == [], (
        "shape validation neither detects nor clears secret-like query content — "
        "this test documents the boundary, it does not endorse the practice"
    )


def test_reference_object_form():
    ref = {"url": "https://github.com/org/repo/pull/1#pullrequestreview-2", "event": "pull_request_review", "captured_at": "2026-12-04"}
    problems = validate_provenance_block({"provenance": {"kind": "human_reviewed", "review_reference": ref}})
    assert problems == [], f"object form with locatable url must pass structurally: {problems}"


def test_reference_object_malformed():
    for bad in ({}, {"url": ""}, {"url": "opaque"}, {"url": 42}, {"link": "https://x.com/a"}):
        problems = validate_provenance_block({"provenance": {"kind": "reviewer-curated", "review_reference": bad}})
        assert problems, f"{bad!r} must fail closed"


def test_wellformed_reference_still_producer_declared():
    # structural acceptance must not change any approval or roll-up semantics:
    # a well-formed reference never evidences that the event exists or approves
    artifact = emit({"kind": "human_reviewed", "review_reference": "https://github.com/org/repo/pull/1#pullrequestreview-2"})
    assert validate_artifact(artifact) == []
    # provenance validation never inspects or upgrades per-requirement approval:
    artifact["requirements"][0]["approval"] = {"state": "unreviewed"}
    assert validate_artifact(artifact) == [], "unreviewed stays unreviewed — well-formed provenance upgrades nothing"


def test_agent_fixture_needs_no_reference():
    artifact = emit({"kind": "agent_authored_fixture"})
    assert validate_artifact(artifact) == [], "agent-authored fixtures are honest exactly because they claim no review"


def test_reference_shape_helper_edges():
    from agent.requirement_traceability import is_inspectable_review_reference
    assert is_inspectable_review_reference("https://a.b/c")
    assert not is_inspectable_review_reference("https://a.b")
    assert not is_inspectable_review_reference({"url": None})
    assert not is_inspectable_review_reference(None)
    assert not is_inspectable_review_reference(0)

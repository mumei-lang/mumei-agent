"""Unit and negative-control tests for agent.spec_refinement_decision (Slice B)."""

from __future__ import annotations

import pytest

from agent.spec_refinement_decision import (
    SCHEMA,
    STRENGTH_SCHEMA,
    consumer_acceptance_status,
    evaluate_refinement_decision,
    validate_refinement_decision,
)

_SHA_BEFORE = "a" * 64
_SHA_AFTER = "b" * 64


def _strength_report(
    *,
    relation: str = "domain_narrowing_with_guard",
    is_weakening: bool = False,
    vacuity_checked: bool = True,
    vacuous: bool | None = False,
    contract_satisfiable: bool | None = True,
    auto_provisional_eligible: bool = True,
    before_sha: str = _SHA_BEFORE,
    after_sha: str = _SHA_AFTER,
) -> dict:
    return {
        "schema": STRENGTH_SCHEMA,
        "atom": "split_cents",
        "before_spec_sha256": before_sha,
        "after_spec_sha256": after_sha,
        "strength_relation": relation,
        "is_weakening": is_weakening,
        "vacuity_checked": vacuity_checked,
        "vacuous": vacuous,
        "contract_satisfiable": contract_satisfiable,
        "auto_provisional_eligible": auto_provisional_eligible,
    }


def test_default_mode_is_human_required_not_auto() -> None:
    record = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(),
        failure_classification="missing_assumption",
        rationale="Add divisor != 0 guard",
    )
    assert record["schema"] == SCHEMA
    assert record["decision_mode"] == "human_required"
    assert record["approval_mode"] == "pending_human"
    assert record["promotable_to_production_acceptance"] is False
    assert record["adequacy_status"] == "not_established"
    assert validate_refinement_decision(record) == []

    consumer = consumer_acceptance_status(record)
    assert consumer["status"] == "not_established"
    assert consumer["requires_human_review"] is True
    assert consumer["promotable_to_production_acceptance"] is False


def test_opt_in_auto_provisional_accepts_guard_but_never_promotes() -> None:
    record = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(relation="domain_narrowing_with_guard"),
        failure_classification="missing_assumption",
        rationale="Explicit non-zero divisor guard from counterexample",
        decision_mode="auto_provisional",
    )
    assert record["approval_mode"] == "auto_provisional"
    assert record["human_reviewer"] is None
    assert record["external_reference"] is None
    assert record["adequacy_status"] == "not_established"
    assert record["promotable_to_production_acceptance"] is False
    assert record["block_reasons"] == []
    assert validate_refinement_decision(record) == []

    # Consumer defaults to needs_human_review.
    default_consumer = consumer_acceptance_status(record)
    assert default_consumer["status"] == "needs_human_review"
    assert default_consumer["requires_human_review"] is True
    assert default_consumer["promotable_to_production_acceptance"] is False

    # Even with explicit opt-in, consumer marks provisional only and never promotable.
    opt_in_consumer = consumer_acceptance_status(record, allow_auto_provisional=True)
    assert opt_in_consumer["status"] == "accepted_provisional_only"
    assert opt_in_consumer["requires_human_review"] is True
    assert opt_in_consumer["promotable_to_production_acceptance"] is False
    assert opt_in_consumer["adequacy_status"] == "not_established"


@pytest.mark.parametrize("opt_in", ["false", "true", 1, {"enabled": True}])
def test_consumer_requires_boolean_opt_in_for_auto_provisional(opt_in: object) -> None:
    record = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(),
        failure_classification="missing_assumption",
        rationale="Valid provisional",
        decision_mode="auto_provisional",
    )
    verdict = consumer_acceptance_status(record, allow_auto_provisional=opt_in)
    assert verdict["status"] == "needs_human_review"
    assert verdict["requires_human_review"] is True
    assert verdict["promotable_to_production_acceptance"] is False


def test_auto_provisional_rejects_weakening_fail_closed() -> None:
    record = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(
            relation="weakening",
            is_weakening=True,
            auto_provisional_eligible=False,
        ),
        failure_classification="spec_error",
        rationale="Relax postcondition to make proof pass",
        decision_mode="auto_provisional",
    )
    assert record["approval_mode"] == "blocked_needs_human"
    assert record["promotable_to_production_acceptance"] is False
    assert any("weakening" in r for r in record["block_reasons"])
    assert validate_refinement_decision(record) == []


def test_auto_provisional_rejects_policy_tradeoff_and_incomparable() -> None:
    for rel in ("policy_tradeoff", "incomparable", "not_checkable", "equivalent"):
        record = evaluate_refinement_decision(
            atom="rounding",
            strength_report=_strength_report(
                relation=rel,
                auto_provisional_eligible=False,
            ),
            failure_classification="spec_error",
            rationale="Switch rounding mode",
            decision_mode="auto_provisional",
        )
        assert record["approval_mode"] == "blocked_needs_human"
        assert record["promotable_to_production_acceptance"] is False


def test_auto_provisional_rejects_solver_limitation_and_implementation_bug() -> None:
    for cls in ("solver_limitation", "implementation_bug"):
        record = evaluate_refinement_decision(
            atom="split_cents",
            strength_report=_strength_report(relation="monotone_strengthening"),
            failure_classification=cls,
            rationale="Do not auto-edit spec for solver timeout or impl bug",
            decision_mode="auto_provisional",
        )
        assert record["approval_mode"] == "blocked_needs_human"
        assert record["promotable_to_production_acceptance"] is False
        assert any(cls in r for r in record["block_reasons"])


def test_auto_provisional_rejects_vacuous_or_unchecked() -> None:
    vacuous_rec = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(vacuous=True, auto_provisional_eligible=False),
        failure_classification="missing_assumption",
        rationale="Vacuous guard",
        decision_mode="auto_provisional",
    )
    assert vacuous_rec["approval_mode"] == "blocked_needs_human"

    unchecked_rec = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(vacuity_checked=False, vacuous=None, auto_provisional_eligible=False),
        failure_classification="missing_assumption",
        rationale="Unchecked vacuity",
        decision_mode="auto_provisional",
    )
    assert unchecked_rec["approval_mode"] == "blocked_needs_human"


def test_human_approved_requires_reviewer_and_valid_uri() -> None:
    approved = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(relation="weakening", is_weakening=True, auto_provisional_eligible=False),
        failure_classification="spec_error",
        rationale="Domain owner approved fee rounding rule",
        human_decision="approved",
        human_reviewer="AkiraTamai",
        external_reference="https://github.com/mumei-lang/mumei-demo/issues/582#issuecomment-1",
    )
    assert approved["approval_mode"] == "human_approved"
    assert approved["adequacy_status"] == "human_attested"
    assert approved["promotable_to_production_acceptance"] is True
    assert validate_refinement_decision(approved) == []

    consumer = consumer_acceptance_status(approved)
    assert consumer["status"] == "accepted_human_approved"
    assert consumer["requires_human_review"] is False
    assert consumer["promotable_to_production_acceptance"] is True

    # Missing valid URI fails closed.
    bad_ref = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(),
        failure_classification="missing_assumption",
        rationale="Bad ref",
        human_decision="approved",
        human_reviewer="AkiraTamai",
        external_reference="not a uri",
    )
    assert bad_ref["approval_mode"] == "blocked_needs_human"
    assert bad_ref["promotable_to_production_acceptance"] is False


def test_validator_rejects_laundered_auto_provisional_promotion() -> None:
    record = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(),
        failure_classification="missing_assumption",
        rationale="Valid provisional",
        decision_mode="auto_provisional",
    )
    # Tamper: try to promote auto_provisional to production acceptance.
    tampered = dict(record, promotable_to_production_acceptance=True)
    problems = validate_refinement_decision(tampered)
    assert any("promotable_to_production_acceptance" in p for p in problems)
    assert consumer_acceptance_status(tampered)["status"] == "rejected_malformed"

    # Tamper: try to inflate adequacy_status on auto_provisional.
    tampered_adeq = dict(record, adequacy_status="human_attested")
    assert any("adequacy_status" in p for p in validate_refinement_decision(tampered_adeq))

    # Tamper: try to smuggle weakening under auto_provisional.
    tampered_weak = dict(record, strength_relation="weakening")
    assert any("strength_relation" in p for p in validate_refinement_decision(tampered_weak))

    # Tamper: unknown extra key.
    tampered_extra = dict(record, lgtm=True)
    assert any("unknown key" in p for p in validate_refinement_decision(tampered_extra))

    tampered_blockers = dict(record, block_reasons=["unresolved blocker"])
    verdict = consumer_acceptance_status(tampered_blockers, allow_auto_provisional=True)
    assert verdict["status"] == "rejected_malformed"
    assert any("block_reasons" in problem for problem in verdict["problems"])

    for mutation in (
        {"HumanApproval": True},
        {"human-approval": True},
        {"approval_mode": "HUMAN_APPROVED"},
        {"decision_mode": "AUTO_PROVISIONAL"},
        {"approval_mode": {"human_approved": True}},
        {"block_reasons": [{"review": [{"HumanApproved": True}]}]},
    ):
        verdict = consumer_acceptance_status(dict(record, **mutation), allow_auto_provisional=True)
        assert verdict["status"] == "rejected_malformed", mutation
        assert verdict["adequacy_status"] == "not_established"
        assert verdict["promotable_to_production_acceptance"] is False


def test_strength_report_atom_mismatch_blocks_decision() -> None:
    record = evaluate_refinement_decision(
        atom="other_atom",
        strength_report=_strength_report(),  # atom="split_cents"
        failure_classification="missing_assumption",
        rationale="Mismatched atom report",
        decision_mode="auto_provisional",
    )
    assert record["approval_mode"] == "blocked_needs_human"
    assert record["promotable_to_production_acceptance"] is False
    assert any("does not match target atom" in r for r in record["block_reasons"])


def test_validator_rejects_inconsistent_human_approved_and_decision_mode_mismatch() -> None:
    approved = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(),
        failure_classification="missing_assumption",
        rationale="Approved by human",
        human_decision="approved",
        human_reviewer="AkiraTamai",
        external_reference="https://github.com/mumei-lang/mumei/issues/1713",
    )
    bad_promotable = dict(approved, promotable_to_production_acceptance=False)
    assert consumer_acceptance_status(bad_promotable)["status"] == "rejected_malformed"
    bad_adequacy = dict(approved, adequacy_status="not_established")
    assert consumer_acceptance_status(bad_adequacy)["status"] == "rejected_malformed"
    bad_blockers = dict(approved, block_reasons=["unresolved blocker"])
    assert consumer_acceptance_status(bad_blockers)["status"] == "rejected_malformed"
    for relation in ("domain_narrowing_with_guard", "weakening"):
        mixed_approval = dict(approved, decision_mode="auto_provisional", strength_relation=relation)
        verdict = consumer_acceptance_status(mixed_approval, allow_auto_provisional=True)
        assert verdict["status"] == "rejected_malformed"
        assert verdict["adequacy_status"] == "not_established"
        assert verdict["promotable_to_production_acceptance"] is False

    provisional = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(),
        failure_classification="missing_assumption",
        rationale="Provisional",
        decision_mode="auto_provisional",
    )
    wrong_mode = dict(provisional, decision_mode="human_required")
    assert any("decision_mode" in p for p in validate_refinement_decision(wrong_mode))
    assert consumer_acceptance_status(wrong_mode, allow_auto_provisional=True)["status"] == "rejected_malformed"

    for claims in (
        {"approval_mode": "rejected"},
        {"approval_mode": "pending_human", "human_reviewer": "example-reviewer"},
        {"approval_mode": "blocked_needs_human", "external_reference": "https://example.invalid/review"},
    ):
        mixed_record = dict(provisional, **claims)
        assert consumer_acceptance_status(mixed_record)["status"] == "rejected_malformed"


def test_validator_handles_unhashable_fields_without_crashing() -> None:
    provisional = evaluate_refinement_decision(
        atom="split_cents",
        strength_report=_strength_report(),
        failure_classification="missing_assumption",
        rationale="Provisional",
        decision_mode="auto_provisional",
    )
    malformed = dict(provisional, strength_relation=["monotone_strengthening"], failure_classification={"x": 1})
    problems = validate_refinement_decision(malformed)
    assert problems
    assert consumer_acceptance_status(malformed, allow_auto_provisional=True)["status"] == "rejected_malformed"

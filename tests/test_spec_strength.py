"""Unit and negative-control tests for agent.spec_strength (Slice A)."""

from __future__ import annotations

from unittest.mock import patch

import z3

from agent.spec_strength import (
    SCHEMA,
    compare_atom_specs,
    compare_spec_strength,
)


def test_monotone_strengthening_ensures_tightened() -> None:
    res = compare_spec_strength(
        atom="bounded_score",
        before_requires="x >= 0",
        before_ensures="result >= 0",
        after_requires="x >= 0",
        after_ensures="result >= 0 && result <= 100",
    )
    assert res["schema"] == SCHEMA
    assert res["strength_relation"] == "monotone_strengthening"
    assert res["is_weakening"] is False
    assert res["vacuity_checked"] is True
    assert res["vacuous"] is False
    assert res["contract_satisfiable"] is True
    assert res["auto_provisional_eligible"] is True
    assert res["before_spec_sha256"] != res["after_spec_sha256"]


def test_monotone_strengthening_requires_widened() -> None:
    res = compare_spec_strength(
        atom="abs_val",
        before_requires="x > 0",
        before_ensures="result >= 0",
        after_requires="x >= 0",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "monotone_strengthening"
    assert res["is_weakening"] is False
    assert res["auto_provisional_eligible"] is True


def test_domain_narrowing_with_guard_adds_nonzero_divisor() -> None:
    res = compare_spec_strength(
        atom="split_cents",
        before_requires="amount >= 0",
        before_ensures="result >= 0",
        after_requires="amount >= 0 && divisor > 0",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "domain_narrowing_with_guard"
    assert res["is_weakening"] is False
    assert res["vacuous"] is False
    assert res["auto_provisional_eligible"] is True


def test_equivalent_implication_and_disjunction() -> None:
    res = compare_spec_strength(
        atom="pep_check",
        before_requires="true",
        before_ensures="is_pep == 1 => result >= 3",
        after_requires="true",
        after_ensures="!(is_pep == 1) || result >= 3",
    )
    assert res["strength_relation"] == "equivalent"
    assert res["is_weakening"] is False
    assert res["auto_provisional_eligible"] is False


def test_weakening_relaxed_postcondition_rejected() -> None:
    res = compare_spec_strength(
        atom="positive",
        before_requires="x >= 0",
        before_ensures="result > 0",
        after_requires="x >= 0",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "weakening"
    assert res["is_weakening"] is True
    assert res["auto_provisional_eligible"] is False


def test_weakening_dropped_ensures_conjunct_rejected() -> None:
    res = compare_spec_strength(
        atom="bounded",
        before_requires="x >= 0",
        before_ensures="result >= 0 && result <= 100",
        after_requires="x >= 0",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "weakening"
    assert res["is_weakening"] is True
    assert res["auto_provisional_eligible"] is False


def test_weakening_tautological_ensures_true_rejected() -> None:
    res = compare_spec_strength(
        atom="taut",
        before_requires="x >= 0",
        before_ensures="result >= 0",
        after_requires="x >= 0",
        after_ensures="true",
    )
    assert res["strength_relation"] == "weakening"
    assert res["is_weakening"] is True
    assert res["vacuous"] is True
    assert res["auto_provisional_eligible"] is False


def test_weakening_vacuous_unsatisfiable_requires_rejected() -> None:
    res = compare_spec_strength(
        atom="vacuous_req",
        before_requires="x >= 0",
        before_ensures="result >= 0",
        after_requires="x > 0 && x < 0",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "weakening"
    assert res["is_weakening"] is True
    assert res["vacuous"] is True
    assert res["auto_provisional_eligible"] is False


def test_incomparable_policy_tradeoff_rejected_for_auto_provisional() -> None:
    res = compare_spec_strength(
        atom="rounding_policy",
        before_requires="x >= 0",
        before_ensures="result == x",
        after_requires="x >= 0",
        after_ensures="result == x + 1",
    )
    assert res["strength_relation"] == "incomparable"
    assert res["is_weakening"] is False
    assert res["auto_provisional_eligible"] is False


def test_incomparable_contradictory_after_contract_rejected() -> None:
    res = compare_spec_strength(
        atom="contra_ens",
        before_requires="x >= 0",
        before_ensures="result >= 0",
        after_requires="x >= 0",
        after_ensures="result > 0 && result < 0",
    )
    assert res["strength_relation"] == "incomparable"
    assert res["contract_satisfiable"] is False
    assert res["auto_provisional_eligible"] is False


def test_incomparable_disjoint_domain_shift_rejected() -> None:
    res = compare_spec_strength(
        atom="domain_shift",
        before_requires="x > 0",
        before_ensures="result >= 0",
        after_requires="x < 0",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "incomparable"
    assert res["auto_provisional_eligible"] is False


def test_fail_closed_on_non_canonical_operators() -> None:
    for bad_op in ("==>", "<=>"):
        res = compare_spec_strength(
            atom="bad_op",
            before_requires="true",
            before_ensures=f"x > 0 {bad_op} result > 0",
            after_requires="true",
            after_ensures="x > 0 => result > 0",
        )
        assert res["strength_relation"] == "not_checkable"
        assert res["vacuity_checked"] is False
        assert res["auto_provisional_eligible"] is False


def test_fail_closed_on_unsupported_syntax() -> None:
    res = compare_spec_strength(
        atom="quantified",
        before_requires="true",
        before_ensures="forall i. arr[i] >= 0",
        after_requires="true",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "not_checkable"
    assert res["vacuity_checked"] is False
    assert res["auto_provisional_eligible"] is False


def test_fail_closed_on_z3_unknown() -> None:
    with patch("agent.spec_strength.z3.Solver.check", return_value=z3.unknown):
        res = compare_spec_strength(
            atom="timeout_case",
            before_requires="x >= 0",
            before_ensures="result >= 0",
            after_requires="x >= 0",
            after_ensures="result > 0",
        )
    assert res["strength_relation"] == "not_checkable"
    assert res["vacuity_checked"] is False
    assert res["auto_provisional_eligible"] is False


def test_compare_atom_specs_parses_mm_sources() -> None:
    before_mm = """
atom safe_div(a: i64, b: i64)
    requires: a >= 0;
    ensures: result >= 0;
    body: { a / b }
"""
    after_mm = """
atom safe_div(a: i64, b: i64)
    requires: a >= 0 && b > 0;
    ensures: result >= 0;
    body: { a / b }
"""
    res = compare_atom_specs(before_mm, after_mm)
    assert res["atom"] == "safe_div"
    assert res["strength_relation"] == "domain_narrowing_with_guard"
    assert res["auto_provisional_eligible"] is True


def test_compare_atom_specs_missing_atom_fails_closed() -> None:
    res = compare_atom_specs("atom a(x: i64) requires: x >= 0; ensures: result >= 0; body: { x }", "", "a")
    assert res["strength_relation"] == "not_checkable"
    assert res["auto_provisional_eligible"] is False


def test_biconditional_conjunction_of_implications_strengthening_and_weakening() -> None:
    # Strengthening a one-way implication into a canonical biconditional `(A => B) && (B => A)`.
    strengthened = compare_spec_strength(
        atom="bicond",
        before_requires="true",
        before_ensures="x > 0 => result == 1",
        after_requires="true",
        after_ensures="(x > 0 => result == 1) && (result == 1 => x > 0)",
    )
    assert strengthened["strength_relation"] == "monotone_strengthening"
    assert strengthened["auto_provisional_eligible"] is True

    # Dropping one direction of a biconditional is weakening.
    weakened = compare_spec_strength(
        atom="bicond",
        before_requires="true",
        before_ensures="(x > 0 => result == 1) && (result == 1 => x > 0)",
        after_requires="true",
        after_ensures="x > 0 => result == 1",
    )
    assert weakened["strength_relation"] == "weakening"
    assert weakened["is_weakening"] is True
    assert weakened["auto_provisional_eligible"] is False

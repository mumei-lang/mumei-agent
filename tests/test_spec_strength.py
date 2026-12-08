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


def test_multi_clause_join_preserves_precedence_for_disjunction_and_implication() -> None:
    # Two separate ensures clauses: `(x == 0 || result > 0)` AND `(result <= 10)`.
    # Without parenthesizing each clause, `x == 0 || result > 0 && result <= 10`
    # would mis-bind as `x == 0 || (result > 0 && result <= 10)`, allowing result > 10 when x == 0.
    before_mm = """
atom multi(x: i64)
    requires: x >= 0;
    ensures: x == 0 || result > 0;
    ensures: result <= 10;
    body: { 1 }
"""
    after_mm = """
atom multi(x: i64)
    requires: x >= 0;
    ensures: x == 0 || (result > 0 && result <= 10);
    body: { 1 }
"""
    res = compare_atom_specs(before_mm, after_mm)
    assert res["strength_relation"] == "weakening"
    assert res["is_weakening"] is True
    assert res["auto_provisional_eligible"] is False


def test_commented_out_ensures_clause_is_detected_as_weakening() -> None:
    before_mm = """
atom guarded(x: i64)
    requires: x >= 0;
    ensures: result >= 0;
    body: { x }
"""
    after_mm = """
atom guarded(x: i64)
    requires: x > 0;
    // ensures: result >= 0;
    body: { x }
"""
    res = compare_atom_specs(before_mm, after_mm)
    assert res["strength_relation"] == "weakening"
    assert res["is_weakening"] is True
    assert res["auto_provisional_eligible"] is False


def test_mixed_bool_and_int_sort_for_same_symbol_fails_closed() -> None:
    # `flag == true` lowers `flag` as Bool, while `flag == other` lowers `flag` as Int.
    res = compare_spec_strength(
        atom="mixed_sort",
        before_requires="true",
        before_ensures="result >= 0",
        after_requires="flag == true && flag == other",
        after_ensures="result >= 0",
    )
    assert res["strength_relation"] == "not_checkable"
    assert res["auto_provisional_eligible"] is False
    assert any("conflicting Z3 sorts" in r for r in res["reasons"])


def test_partially_unrealizable_contract_is_not_strengthening() -> None:
    # Allowed input `x == 1` has no satisfying `result` because `after_ensures`
    # forces `x == 0`, even though `(x=0, result=1)` satisfies `after_requires && after_ensures`.
    res = compare_spec_strength(
        atom="unrealizable",
        before_requires="x >= 0",
        before_ensures="result >= 0",
        after_requires="x >= 0",
        after_ensures="x == 0 && result >= 1",
    )
    assert res["strength_relation"] == "incomparable"
    assert res["contract_satisfiable"] is False
    assert res["checks"]["after_contract_realizable"] is False
    assert res["auto_provisional_eligible"] is False


def test_block_comment_in_mm_source_fails_closed() -> None:
    before = """
atom f(x: i64) -> i64
  requires: x >= 0;
  ensures: result >= 0;
body: { x }
"""
    after = """
atom f(x: i64) -> i64
  requires: x >= 0;
  ensures: result >= x /* unsupported block comment */;
body: { x }
"""
    res = compare_atom_specs(before, after, atom_name="f")
    assert res["strength_relation"] == "not_checkable"
    assert res["auto_provisional_eligible"] is False
    assert any("block comment" in r for r in res["reasons"])


def test_input_only_partially_unrealizable_ensures_is_not_strengthening() -> None:
    res = compare_spec_strength(
        atom="no_result_ref",
        before_requires="x >= 0",
        before_ensures="x >= 0",
        after_requires="x >= 0",
        after_ensures="x > 0",
    )
    assert res["strength_relation"] == "incomparable"
    assert res["contract_satisfiable"] is False
    assert res["checks"]["after_contract_realizable"] is False
    assert res["auto_provisional_eligible"] is False

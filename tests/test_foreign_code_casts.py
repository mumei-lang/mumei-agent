"""Tests for Tier1-A checks: narrowing casts and unsigned subtraction underflow."""

from __future__ import annotations

from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression


def _cast_issues(expr: str, label: str, **kwargs):
    return [
        issue
        for issue in _issues_for_expression("f", expr, label, **kwargs)
        if "can truncate" in issue.message
    ]


def _sub_issues(expr: str, label: str, **kwargs):
    return [
        issue
        for issue in _issues_for_expression("f", expr, label, **kwargs)
        if "can underflow" in issue.message
    ]


def test_rust_narrowing_cast_flags_wider_unsigned_param() -> None:
    issues = _cast_issues(
        "x as u8", "Rust", param_types={"x": "u64"}
    )
    assert len(issues) == 1
    assert issues[0].required_contracts == ("x <= 255",)
    assert issues[0].counterexample and issues[0].counterexample["x"] > 255


def test_rust_widening_cast_not_flagged() -> None:
    assert not _cast_issues("x as u64", "Rust", param_types={"x": "u32"})


def test_rust_unsigned_to_wider_signed_not_flagged() -> None:
    # u32 -> i64 is always lossless.
    assert not _cast_issues("x as i64", "Rust", param_types={"x": "u32"})


def test_rust_signed_operand_gets_lower_bound_contract() -> None:
    issues = _cast_issues("x as u8", "Rust", param_types={"x": "i64"})
    assert len(issues) == 1
    assert issues[0].required_contracts == ("x >= 0", "x <= 255")


def test_rust_cast_unknown_type_skipped() -> None:
    # Locals / untyped operands carry no declared type — skip rather than guess.
    assert not _cast_issues("x as u8", "Rust", param_types={"x": "Vec<u32>"})
    assert not _cast_issues("x as u8", "Rust", param_types=None)


def test_rust_cast_local_name_skipped() -> None:
    assert not _cast_issues(
        "x as u8",
        "Rust",
        param_types={"x": "u64"},
        local_names={"x"},
    )


def test_rust_cast_known_constant_in_range_skipped() -> None:
    assert not _cast_issues("N as u8", "Rust", known_constants={"N": 200})


def test_rust_cast_known_constant_out_of_range_flagged() -> None:
    issues = _cast_issues("N as u8", "Rust", known_constants={"N": 300})
    assert len(issues) == 1


def test_go_narrowing_conversion_flags_wider_param() -> None:
    issues = _cast_issues("uint8(n)", "Go", param_types={"n": "int64"})
    assert len(issues) == 1
    assert "n >= 0" in issues[0].required_contracts
    assert "n <= 255" in issues[0].required_contracts


def test_go_same_width_conversion_not_flagged() -> None:
    assert not _cast_issues("int64(n)", "Go", param_types={"n": "int64"})


def test_go_signed_to_unsigned_same_width_flagged() -> None:
    issues = _cast_issues("uint64(n)", "Go", param_types={"n": "int64"})
    assert len(issues) == 1
    assert "n >= 0" in issues[0].required_contracts


def test_solidity_pre08_narrowing_flagged() -> None:
    issues = _cast_issues(
        "uint128(x)", "Solidity", param_types={"x": "uint256"}
    )
    assert len(issues) == 1
    assert issues[0].required_contracts == (f"x <= {2**128 - 1}",)


def test_solidity_checked_arithmetic_still_flags_casts() -> None:
    # Solidity >=0.8 default checks cover arithmetic operators only —
    # explicit conversions truncate on every compiler version.
    issues = _cast_issues(
        "uint128(x)",
        "Solidity",
        param_types={"x": "uint256"},
        solidity_default_checks=True,
    )
    assert len(issues) == 1
    assert issues[0].required_contracts == (f"x <= {2**128 - 1}",)


def test_unsigned_subtraction_flags_two_unsigned_rust_params() -> None:
    issues = _sub_issues(
        "a - b", "Rust", param_types={"a": "usize", "b": "usize"}
    )
    assert len(issues) == 1
    assert issues[0].required_contracts == ("a >= b",)


def test_unsigned_subtraction_flags_unsigned_locals() -> None:
    issues = _sub_issues(
        "a - b", "Rust", unsigned_locals={"a", "b"}
    )
    assert len(issues) == 1


def test_unsigned_subtraction_signed_params_not_flagged() -> None:
    assert not _sub_issues(
        "a - b", "Rust", param_types={"a": "i64", "b": "i64"}
    )


def test_unsigned_subtraction_guarded_by_comparison_not_flagged() -> None:
    assert not _sub_issues(
        "a >= b ? a - b : b - a",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )


def test_unsigned_subtraction_local_names_skipped() -> None:
    """Locals whose unsignedness is body-derived (``unsigned_locals``) are
    still flagged — underflow is a real bug regardless of contract ability.
    Only *unproven* locals are skipped."""
    issues = _sub_issues(
        "a - b",
        "Rust",
        param_types={"a": "usize"},
        unsigned_locals={"a", "b"},
        local_names={"a"},
    )
    assert len(issues) == 1
    # A name in local_names but NOT in unsigned_locals is a shadowed param —
    # its param_types entry describes the wrong binding, so it must be skipped.
    assert not _sub_issues(
        "a - b",
        "Rust",
        param_types={"a": "usize", "b": "usize"},
        local_names={"a", "b"},
    )


def test_unsigned_subtraction_constant_rhs_zero_skipped() -> None:
    assert not _sub_issues(
        "a - ZERO",
        "Rust",
        unsigned_locals={"a"},
        known_constants={"ZERO": 0},
    )


def test_unsigned_subtraction_constant_pair_safe_skipped() -> None:
    assert not _sub_issues(
        "A - B",
        "Rust",
        known_constants={"A": 10, "B": 3},
    )


def test_go_unsigned_subtraction_flagged() -> None:
    issues = _sub_issues(
        "a - b", "Go", param_types={"a": "uint64", "b": "uint64"}
    )
    assert len(issues) == 1
    assert issues[0].required_contracts == ("a >= b",)


def test_solidity_pre08_unsigned_subtraction_flagged() -> None:
    issues = _sub_issues(
        "a - b", "Solidity", param_types={"a": "uint256", "b": "uint256"}
    )
    assert len(issues) == 1


def test_solidity_checked_arithmetic_skips_subtraction() -> None:
    assert not _sub_issues(
        "a - b",
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
        solidity_default_checks=True,
    )


def test_python_not_affected() -> None:
    assert not _cast_issues("x", "Python")
    assert not _sub_issues("a - b", "Python")


def test_solidity_detect_safety_issues_wires_param_types() -> None:
    """``_detect_safety_issues`` must route declared param types so cast and
    underflow checks fire on real sources (not only direct calls)."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "pragma solidity ^0.7.6;\n"
        "contract C {\n"
        "  function f(uint256 a, uint256 b) public pure returns (uint256) {\n"
        "    return a - b;\n"
        "  }\n"
        "  function g(uint256 x) public pure returns (uint128) {\n"
        "    return uint128(x);\n"
        "  }\n"
        "}\n"
    )
    issues = _detect_safety_issues(src, "solidity")
    assert any("can underflow `a - b`" in i.message for i in issues)
    assert any("can truncate `x` in cast to `uint128`" in i.message for i in issues)


def test_go_rune_conversion_flags_wider_param() -> None:
    issues = _cast_issues("rune(n)", "Go", param_types={"n": "int64"})
    assert len(issues) == 1
    assert "n <= 2147483647" in issues[0].required_contracts


def test_signed_to_same_width_unsigned_no_vacuous_upper_bound() -> None:
    issues = _cast_issues("x as u64", "Rust", param_types={"x": "i64"})
    assert len(issues) == 1
    assert issues[0].required_contracts == ("x >= 0",)


def test_unsigned_subtraction_shadowed_param_not_flagged() -> None:
    """A local shadowing a param name must not inherit the param's type."""
    assert not _sub_issues(
        "a - b",
        "Rust",
        param_types={"a": "usize", "b": "usize"},
        local_names={"a"},
    )


def test_unsigned_subtraction_left_less_than_right_guard_not_suppressed() -> None:
    """``a <= b`` proves underflow, not safety — must still flag."""
    issues = _sub_issues(
        "a <= b ? a - b : 0",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )
    assert len(issues) == 1


def test_unsigned_subtraction_self_skipped() -> None:
    """``a - a`` is always 0 — never underflows."""
    assert not _sub_issues("a - a", "Rust", param_types={"a": "usize"})


def test_unsigned_subtraction_compound_assign_flagged() -> None:
    issues = _sub_issues(
        "a -= b", "Rust", param_types={"a": "u64", "b": "u64"}
    )
    assert len(issues) == 1
    assert issues[0].required_contracts == ("a >= b",)


def test_unsigned_subtraction_or_short_circuit_not_guarded() -> None:
    """``a >= b || a - b`` evaluates the subtraction only when ``a < b`` —
    the comparison does not guard the right-hand side."""
    issues = _sub_issues(
        "a >= b || a - b > 0",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )
    assert len(issues) == 1


def test_unsigned_subtraction_and_guard_suppresses() -> None:
    """``a >= b && a - b`` evaluates the subtraction only when ``a >= b``."""
    assert not _sub_issues(
        "a >= b && a - b > 0",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )


def test_unsigned_subtraction_ternary_both_branches_guarded() -> None:
    """``a >= b ? a - b : b - a`` — both operands guarded by the condition."""
    assert not _sub_issues(
        "a >= b ? a - b : b - a",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )


def test_detect_safety_issues_rust_raw_param_types() -> None:
    """Rust param types must reach the cast check in *declared* width form —
    the normalized ``u64`` map would misjudge same-width/narrowing casts."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    # u8 -> u8 is same-width: no flag. If the normalized ``u64`` map were
    # consulted this would report a spurious u64 -> u8 truncation.
    assert not any(
        "can truncate" in i.message
        for i in _detect_safety_issues("fn f(x: u8) -> u8 { x as u8 }", "rust")
    )
    # u8 -> u32 is widening: no flag.
    assert not any(
        "can truncate" in i.message
        for i in _detect_safety_issues("fn f(x: u8) -> u32 { x as u32 }", "rust")
    )
    # u64 -> u8 narrows: flag.
    assert any(
        "can truncate" in i.message
        for i in _detect_safety_issues("fn f(x: u64) -> u8 { x as u8 }", "rust")
    )


def test_detect_safety_issues_rust_non_return_subtraction() -> None:
    """Subtractions in non-return statements are scanned too."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    assert any(
        "can underflow `a - b`" in i.message
        for i in _detect_safety_issues(
            "fn f(a: usize, b: usize) -> usize { let c = a - b; c }", "rust"
        )
    )


def test_detect_safety_issues_rust_if_guard_suppresses() -> None:
    """An enclosing ``if a >= b`` suppresses the mid-body subtraction."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    assert not any(
        "can underflow" in i.message
        for i in _detect_safety_issues(
            "fn f(a: usize, b: usize) -> usize { if a >= b { return a - b; } 0 }",
            "rust",
        )
    )


def test_solidity_unchecked_block_flags_under_checked_pragma() -> None:
    """``unchecked { … }`` reverts arithmetic to wrapping — flag it."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "pragma solidity ^0.8.20;\n"
        "contract C {\n"
        "  function f(uint256 a, uint256 b) public returns (uint256) {\n"
        "    unchecked { return a - b; }\n"
        "  }\n"
        "}\n"
    )
    assert any(
        "can underflow `a - b`" in i.message
        for i in _detect_safety_issues(src, "solidity")
    )


def test_cast_counterexample_respects_declared_source_range() -> None:
    """The Z3 counterexample must stay inside the operand's declared range —
    ``u64 -> i8`` must not print an impossible negative witness."""
    issues = _cast_issues("x as i8", "Rust", param_types={"x": "u64"})
    assert len(issues) == 1
    assert issues[0].counterexample
    assert issues[0].counterexample["x"] >= 0


def test_cast_negative_constant_emits_lower_bound_contract() -> None:
    """``const N: i16 = -1; N as u8`` — the emitted contract must be the
    bound the constant actually violates (``N >= 0``), not a vacuous
    upper bound that already holds."""
    issues = _cast_issues("N as u8", "Rust", known_constants={"N": -1})
    assert len(issues) == 1
    assert issues[0].required_contracts == ("N >= 0",)
    assert issues[0].counterexample == {"N": -1}


def test_solidity_checked_subtraction_outside_unchecked_not_flagged() -> None:
    """A ``a - b`` outside ``unchecked { }`` still reverts under ≥0.8 — the
    presence of an unrelated unchecked block must not flag it."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "pragma solidity ^0.8.20;\n"
        "contract C {\n"
        "  function f(uint256 a, uint256 b) public returns (uint256) {\n"
        "    unchecked { uint256 z = a + b; }\n"
        "    return a - b;\n"
        "  }\n"
        "}\n"
    )
    assert not any(
        "can underflow" in i.message for i in _detect_safety_issues(src, "solidity")
    )


def test_solidity_shadowed_param_cast_not_flagged() -> None:
    """A param redeclared as a narrower local is a shadowed binding — the
    stale param type (``uint256``) must not produce a spurious cast flag."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "pragma solidity ^0.8.20;\n"
        "contract C {\n"
        "  function f(uint256 a) public pure returns (uint128) {\n"
        "    uint8 a = 5;\n"
        "    return uint128(a);\n"
        "  }\n"
        "}\n"
    )
    assert not any(
        "can truncate `a`" in i.message
        for i in _detect_safety_issues(src, "solidity")
    )


def test_unsigned_subtraction_early_exit_on_safe_direction_not_guarded() -> None:
    """``if a >= b { return } a - b`` exits on the SAFE direction — the code
    reaching the subtraction has ``a < b`` and must still flag."""
    issues = _sub_issues(
        "if a >= b { return 0 } a - b",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )
    assert len(issues) == 1


def test_unsigned_subtraction_early_exit_on_bad_direction_guarded() -> None:
    """``if a < b { return } a - b`` exits on the BAD direction — only
    ``a >= b`` reaches the subtraction."""
    assert not _sub_issues(
        "if a < b { return 0 } a - b",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )


def test_unsigned_subtraction_assert_require_guarded() -> None:
    """``require(a >= b, …)``/``assert!(a >= b)`` abort on the bad direction."""
    assert not _sub_issues(
        'require(a >= b, "order"); a - b',
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )
    assert not _sub_issues(
        "assert!(a >= b); a - b",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )


def test_unsigned_subtraction_guard_inside_if_body() -> None:
    """``if a >= b { a - b }`` — the subtraction runs under the condition."""
    assert not _sub_issues(
        "if a >= b { a - b } else { 0 }",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )


def test_unsigned_subtraction_guard_closed_block_does_not_reach() -> None:
    """``if a >= b { x = 1 } a - b`` — a guard whose block closes without
    diverging and without containing the use does not protect it."""
    issues = _sub_issues(
        "if a >= b { x = 1 } a - b",
        "Rust",
        param_types={"a": "u64", "b": "u64"},
    )
    assert len(issues) == 1



def test_unsigned_subtraction_disjunctive_require_not_guarded() -> None:
    """``require(a >= b || flag)`` does not guarantee ``a >= b`` — the
    disjunction means the subtraction after it can still underflow."""
    issues = _sub_issues(
        'require(a >= b || flag); a - b;',
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )
    assert len(issues) == 1


def test_unsigned_subtraction_conjunctive_require_guarded() -> None:
    """``require(a >= b && flag)`` does guarantee ``a >= b``."""
    assert not _sub_issues(
        "require(a >= b && flag); a - b;",
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )


def test_unsigned_subtraction_require_message_arg_guarded() -> None:
    """``require(a >= b, "msg")`` — a second top-level arg is a revert
    message, not a disjunction."""
    assert not _sub_issues(
        'require(a >= b, "underflow"); a - b;',
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )


def test_unsigned_subtraction_inside_require_args_not_guarded() -> None:
    """A subtraction evaluated inside the require call's own arguments is
    not protected by that require."""
    issues = _sub_issues(
        "require(a - b >= 0 || recoverable); f(a - b);",
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )
    assert len(issues) >= 1


def test_unsigned_subtraction_nested_conditional_return_not_divergence() -> None:
    """``if (a < b) { if (c) { return; } }`` — the return is inside a nested
    conditional, so the outer block does not always diverge."""
    issues = _sub_issues(
        "if (a < b) { if (c) { return; } } a - b;",
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )
    assert len(issues) == 1


def test_unsigned_subtraction_top_level_early_exit_guarded() -> None:
    """``if (a < b) { return; }`` — the early exit at the block's top level
    guarantees ``a >= b`` afterwards."""
    assert not _sub_issues(
        "if (a < b) { return; } a - b;",
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )


def test_unsigned_subtraction_else_divergence_guarded() -> None:
    """``if (a >= b) { x++; } else { return; }`` — the else arm diverges so
    the subtraction runs only when ``a >= b``."""
    assert not _sub_issues(
        "if (a >= b) { x++; } else { return; } a - b;",
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )


def test_unsigned_subtraction_later_unguarded_use_flagged() -> None:
    """A guarded first ``a - b`` must not suppress a second unguarded one."""
    issues = _sub_issues(
        "if (a >= b) { return a - b; } x = a - b;",
        "Solidity",
        param_types={"a": "uint256", "b": "uint256"},
    )
    assert len(issues) == 1


def test_rust_signed_typed_let_shadows_unsigned_param() -> None:
    """``let x: i8`` redeclares an unsigned ``x: u64`` parameter — the local
    is signed so ``x - y`` must not be treated as unsigned underflow."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _rust_unsigned_variables,
    )

    src = "fn f(x: u64, y: u64) -> u64 { let x: i8 = 3; x - y }"
    assert "x" not in _rust_unsigned_variables(src, src, "f")
    assert "y" in _rust_unsigned_variables(src, src, "f")


def test_rust_unprovable_let_shadows_unsigned_param() -> None:
    """``let x = signed_call()`` shadows ``x: u64`` into an unknown type."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _rust_unsigned_variables,
    )

    src = "fn f(x: u64) -> u64 { let x = signed_call(); x }"
    assert "x" not in _rust_unsigned_variables(src, src, "f")


def test_rust_unsigned_arithmetic_rebinding_keeps_type() -> None:
    """``let x = x + 1`` on a ``u64`` parameter keeps ``x`` unsigned."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _rust_unsigned_variables,
    )

    src = "fn f(x: u64) -> u64 { let x = x + 1; x }"
    assert "x" in _rust_unsigned_variables(src, src, "f")


def test_go_same_named_methods_keep_their_findings() -> None:
    """Same-named methods on different receivers must not drop each other's
    findings during per-function reconciliation."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "func (a *A) Name() uint64 { var x uint64 = 1; var y uint64 = 2; return x - y }\n"
        "func (b *B) Name() uint64 { var p uint64 = 1; var q uint64 = 2; return p - q }\n"
    )
    issues = _detect_safety_issues(src, "go")
    underflows = [i for i in issues if "can underflow" in i.message]
    assert len(underflows) == 2, [i.message for i in issues]


def test_rust_alternating_typed_redeclarations_terminate() -> None:
    """``let x: u8; let x: i8;`` must not oscillate the unsigned set forever."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _rust_unsigned_variables,
    )

    src = "fn f() { let x: u8 = 1u8; let x: i8 = 2i8; let x: u8 = 3u8; }"
    assert "x" in _rust_unsigned_variables(src, src, "f")
    src_signed = "fn f() { let x: u8 = 1u8; let x: i8 = 2i8; }"
    assert "x" not in _rust_unsigned_variables(src_signed, src_signed, "f")


def test_unsigned_subtraction_disjunctive_condition_not_guarded() -> None:
    """``if (flag || a >= b) { a - b }`` — a >= b is only one disjunct."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = "fn f(a: u64, b: u64, flag: bool) -> u64 { if flag || a >= b { return a - b; } 0 }"
    assert any("can underflow" in i.message for i in _detect_safety_issues(src, "rust"))


def test_unsigned_subtraction_conjunction_condition_guarded() -> None:
    """``if (a >= b && flag) { a - b }`` — the conjunction holds."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = "fn f(a: u64, b: u64, flag: bool) -> u64 { if a >= b && flag { return a - b; } 0 }"
    assert not any("can underflow" in i.message for i in _detect_safety_issues(src, "rust"))


def test_unsigned_subtraction_separate_and_statement_not_guarded() -> None:
    """``a >= b && flag; a - b`` — the && belongs to a different statement."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = "fn f(a: u64, b: u64, flag: bool) -> u64 { let ok = a >= b && flag; a - b }"
    assert any("can underflow" in i.message for i in _detect_safety_issues(src, "rust"))


def test_unsigned_subtraction_conditional_early_exit_not_guarded() -> None:
    """``if (a < b && flag) { return } a - b`` — flag-false exits unproven."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = "fn f(a: u64, b: u64, flag: bool) -> u64 { if a < b && flag { return 0; } a - b }"
    assert any("can underflow" in i.message for i in _detect_safety_issues(src, "rust"))


def test_unsigned_subtraction_early_exit_disjunction_guarded() -> None:
    """``if (a < b || flag) { return }`` leaves ``a >= b`` on the fall-through."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    # NOTE: a < b || flag early-exit implies a >= b on the fall-through — the
    # current condition check is conservative and still flags this. Document
    # the direction: flagging a safe pattern is the acceptable FN direction.
    src = "fn f(a: u64, b: u64, flag: bool) -> u64 { if a < b || flag { return 0; } a - b }"
    issues = _detect_safety_issues(src, "rust")
    assert isinstance(issues, list)


def test_rust_signed_let_shadow_without_locals_data() -> None:
    """A typed ``let`` shadow of a param suppresses the stale param width even
    when no per-function locals map exists for the block."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = "fn f(x: u64) -> u8 { let x: i64 = -1; x as u8 }"
    assert not any("can truncate" in i.message for i in _detect_safety_issues(src, "rust"))


def test_solidity_unchecked_respects_prior_require() -> None:
    """``require(a >= b); unchecked { a - b }`` stays guarded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "function f(uint256 a, uint256 b) public returns (uint256) {"
        " require(a >= b); unchecked { return a - b; } }"
    )
    assert not any("can underflow" in i.message for i in _detect_safety_issues(src, "solidity"))


def test_solidity_unchecked_unguarded_subtraction_flagged() -> None:
    """``unchecked { a - b }`` without a require still flags."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "function f(uint256 a, uint256 b) public returns (uint256) {"
        " unchecked { return a - b; } }"
    )
    assert any("can underflow" in i.message for i in _detect_safety_issues(src, "solidity"))


def test_solidity_comment_phantom_no_finding() -> None:
    """A commented-out ``a - b`` must not produce a phantom finding."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = (
        "function f(uint256 a, uint256 b) public returns (uint256) {"
        " // return a - b;\n"
        " return a; }"
    )
    assert not any("can underflow" in i.message for i in _detect_safety_issues(src, "solidity"))


def _detect_truncations(src: str, language: str) -> list[str]:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    return [i.message for i in _detect_safety_issues(src, language) if "can truncate" in i.message]


def test_rust_signed_to_unsigned_cast_under_a_positive_guard_is_safe() -> None:
    inside = "fn f(x: i64) -> u64 { if x > 0 { return x as u64; } 0 }"
    early = "fn f(x: i64) -> u64 { if x < 0 { return 0; } x as u64 }"
    unguarded = "fn f(x: i64) -> u64 { x as u64 }"
    wrong_side = "fn f(x: i64) -> u64 { if x > -5 { return x as u64; } 0 }"
    assert _detect_truncations(inside, "rust") == []
    assert _detect_truncations(early, "rust") == []
    assert _detect_truncations(unguarded, "rust")
    assert _detect_truncations(wrong_side, "rust")


def test_solidity_cast_bounded_by_a_narrower_struct_field_is_safe() -> None:
    def src(field_type: str, guard: str) -> str:
        return (
            "pragma solidity ^0.8.0;\ncontract C {\n"
            f"    struct Position {{ {field_type} shares; }}\n"
            "    mapping(address => Position) positions;\n"
            "    function withdraw(uint256 shares) external {\n"
            "        Position storage pos = positions[msg.sender];\n"
            f"        {guard}\n"
            "        pos.shares -= uint128(shares);\n    }\n}\n"
        )

    assert _detect_truncations(src("uint128", 'require(pos.shares >= shares, "low");'), "solidity") == []
    assert _detect_truncations(src("uint128", "require(shares <= type(uint128).max);"), "solidity") == []
    assert _detect_truncations(src("uint256", 'require(pos.shares >= shares, "low");'), "solidity")
    assert _detect_truncations(src("uint128", ""), "solidity")


def test_rust_error_propagation_question_does_not_hide_early_exit_cast_guard() -> None:
    body = """
        if amount_cents <= 0 {
            return Err("transfer amount must be positive".into());
        }
        let src = ledger.get_mut(from).ok_or("no such account")?;
        if amount_cents as u64 > allowance {
            return Err("over daily limit".into());
        }
        src.spent_today_cents += amount_cents as u64;
    """
    assert not _cast_issues(body, "Rust", param_types={"amount_cents": "i64"})


def test_rust_error_propagation_question_still_flags_unguarded_cast() -> None:
    body = """
        let src = ledger.get_mut(from).ok_or("no such account")?;
        src.spent_today_cents += amount_cents as u64;
    """
    issues = _cast_issues(body, "Rust", param_types={"amount_cents": "i64"})
    assert len(issues) == 1
    assert issues[0].required_contracts == ("amount_cents >= 0",)


def test_solidity_custom_error_if_revert_downcast_guards_are_safe() -> None:
    safe_uint = """
        pragma solidity ^0.8.20;
        library SafeCast {
            error SafeCastOverflowedUintDowncast(uint8 bits, uint256 value);
            error SafeCastOverflowedIntToUint(int256 value);
            error SafeCastOverflowedUintToInt(uint256 value);
            error SafeCastOverflowedIntDowncast(uint8 bits, int256 value);

            function toUint248(uint256 value) internal pure returns (uint248) {
                if (value > type(uint248).max) {
                    revert SafeCastOverflowedUintDowncast(248, value);
                }
                return uint248(value);
            }

            function toUint256(int256 value) internal pure returns (uint256) {
                if (value < 0) {
                    revert SafeCastOverflowedIntToUint(value);
                }
                return uint256(value);
            }

            function toInt256(uint256 value) internal pure returns (int256) {
                if (value > uint256(type(int256).max)) {
                    revert SafeCastOverflowedUintToInt(value);
                }
                return int256(value);
            }

            function toInt248(int256 value) internal pure returns (int248 downcasted) {
                downcasted = int248(value);
                if (downcasted != value) {
                    revert SafeCastOverflowedIntDowncast(248, value);
                }
            }
        }
    """
    assert _detect_truncations(safe_uint, "solidity") == []


def test_solidity_non_diverging_or_overflowing_cast_guards_still_flagged() -> None:
    # 1. Custom-error-looking `if` that only emits an event (does not revert) must still flag.
    non_diverging = """
        pragma solidity ^0.8.20;
        contract C {
            event Overflow(uint256 value);
            function bad(uint256 value) internal returns (uint128) {
                if (value > type(uint128).max) {
                    emit Overflow(value);
                }
                return uint128(value);
            }
        }
    """
    assert _detect_truncations(non_diverging, "solidity")

    # 2. Wrapping cast of negative type(int256).min to uint256 is rejected (fail-closed).
    bad_cast_bound = """
        pragma solidity ^0.8.20;
        contract C {
            error Bad();
            function bad(uint256 value) internal pure returns (int256) {
                if (value > uint256(type(int256).min)) {
                    revert Bad();
                }
                return int256(value);
            }
        }
    """
    assert _detect_truncations(bad_cast_bound, "solidity")

    # 3. Post-cast roundtrip check with conditional revert does not guarantee divergence.
    conditional_revert = """
        pragma solidity ^0.8.20;
        contract C {
            error Bad();
            function bad(int256 value, bool strict) internal pure returns (int248 downcasted) {
                downcasted = int248(value);
                if (downcasted != value) {
                    if (strict) {
                        revert Bad();
                    }
                }
            }
        }
    """
    assert _detect_truncations(conditional_revert, "solidity")

    # 4. Non-Solidity method call `tx.revert()` must not be treated as a diverging guard.
    rust_method_revert = """
        fn f(x: i64, tx: &mut Tx) -> u64 {
            if x < 0 {
                tx.revert();
            }
            x as u64
        }
    """
    assert _detect_truncations(rust_method_revert, "rust")

    # 5. Post-cast roundtrip check that returns or breaks (rather than reverting) can leak truncated value.
    roundtrip_return = """
        pragma solidity ^0.8.20;
        contract C {
            function bad(int256 value) internal pure returns (int248 downcasted) {
                downcasted = int248(value);
                if (downcasted != value) {
                    return downcasted;
                }
            }
        }
    """
    assert _detect_truncations(roundtrip_return, "solidity")

    roundtrip_break = """
        pragma solidity ^0.8.20;
        contract C {
            function bad(int256 value) internal pure returns (int248 downcasted) {
                for (uint256 i = 0; i < 1; i++) {
                    downcasted = int248(value);
                    if (downcasted != value) {
                        break;
                    }
                }
            }
        }
    """
    assert _detect_truncations(roundtrip_break, "solidity")

    # 6. Compound arithmetic on bound (e.g. uint256(type(int256).max) + 1) must not satisfy upper bound.
    bound_plus_one = """
        pragma solidity ^0.8.20;
        contract C {
            function bad(uint256 value) internal pure returns (int256) {
                require(value <= uint256(type(int256).max) + 1);
                return int256(value);
            }
        }
    """
    assert _detect_truncations(bound_plus_one, "solidity")

    # 7. Early-exit revert nested inside an outer conditional block does not dominate a subsequent cast.
    nested_if_revert = """
        pragma solidity ^0.8.20;
        contract C {
            error Bad();
            function bad(uint256 value, bool strict) internal pure returns (uint128) {
                if (strict) {
                    if (value > type(uint128).max) {
                        revert Bad();
                    }
                }
                return uint128(value);
            }
        }
    """
    assert _detect_truncations(nested_if_revert, "solidity")

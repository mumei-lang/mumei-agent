"""Function-local dataflow / path-sensitivity layer (``agent/dataflow_facts.py``).

Covers the roadmap item "外部コード安全性推論の意味モデル化（データフロー / パス感度）":
constant folding, guard propagation (``if`` / early ``return`` / loop
conditions), reaching definitions for divisors and indices, ``len``-derived
values, local aliases, closure / address-taking invalidation, and the new
dataflow-only bug categories (nil-map write, lock/unlock, open/close).
"""

from __future__ import annotations

from fractions import Fraction

import pytest

from agent import dataflow_facts, tree_sitter_extract
from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues


def _go(body: str, **kwargs: object) -> dataflow_facts.FunctionDataflow:
    flow = dataflow_facts.analyze_function(body, "go", **kwargs)  # type: ignore[arg-type]
    assert flow is not None
    return flow


def _facts(body: str, expr: str, **kwargs: object) -> dataflow_facts.PathFacts:
    facts = _go(body, **kwargs).facts_for_expression(expr)
    assert facts is not None, f"no facts reach {expr!r}"
    return facts


def _messages(source: str) -> list[str]:
    return [issue.message for issue in _detect_go_safety_issues(source)]


# --------------------------------------------------------------------------- #
# 1. constant folding
# --------------------------------------------------------------------------- #


def test_evaluate_constant_expression_arithmetic_and_shift() -> None:
    values = {"KB": Fraction(1024)}
    assert dataflow_facts.evaluate_constant_expression("KB * 4 + 1", values) == 4097
    assert dataflow_facts.evaluate_constant_expression("1 << 10", values) == 1024
    assert dataflow_facts.evaluate_constant_expression("(KB - 24) / 1000", values) == 1


def test_evaluate_constant_expression_rejects_unknown_names_and_calls() -> None:
    assert dataflow_facts.evaluate_constant_expression("N + 1", {}) is None
    assert dataflow_facts.evaluate_constant_expression("len(xs)", {}) is None
    assert dataflow_facts.evaluate_constant_expression("1 / 0", {}) is None


def test_fold_constants_resolves_derived_constants_in_dependency_order() -> None:
    folded = dataflow_facts.fold_constants(
        [("total", "rows * cols"), ("rows", "4"), ("cols", "rows * 2"), ("name", '"x"')]
    )
    assert folded == {"rows": 4, "cols": 8, "total": 32}


def test_local_const_block_is_folded_for_divisor() -> None:
    body = (
        "const (\n"
        "    base = 8\n"
        "    width = base * 2\n"
        ")\n"
        "return n / width\n"
    )
    facts = _facts(body, "n / width", param_names={"n"})
    assert facts.consts["width"] == 16
    assert "width" in facts.nonzero


def test_derived_constant_divisor_is_not_flagged() -> None:
    source = (
        "package demo\n"
        "const base = 8\n"
        "const bucket = base * 4\n"
        "func Hash(n int) int {\n"
        "    return n % bucket\n"
        "}\n"
    )
    assert _messages(source) == []


# --------------------------------------------------------------------------- #
# 2. guard propagation (if / early return / loop conditions)
# --------------------------------------------------------------------------- #


def test_if_guard_establishes_nonzero_on_true_branch() -> None:
    body = "if d != 0 {\n    return n / d\n}\nreturn 0\n"
    assert "d" in _facts(body, "n / d", param_names={"n", "d"}).nonzero


def test_early_return_establishes_nonzero_after_guard() -> None:
    body = "if d == 0 {\n    return 0\n}\nreturn n / d\n"
    assert "d" in _facts(body, "n / d", param_names={"n", "d"}).nonzero


def test_guard_on_the_wrong_branch_does_not_establish_fact() -> None:
    body = "if d == 0 {\n    return n / d\n}\nreturn 0\n"
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" not in facts.nonzero


def test_loop_condition_bounds_index() -> None:
    body = "for i := 0; i < len(xs); i++ {\n    if xs[i] == 0 {\n        return xs[i]\n    }\n}\nreturn 0\n"
    facts = _facts(body, "xs[i]", param_names={"xs"}, sequence_names={"xs"})
    assert "i" in facts.nonneg
    assert ("i", "xs") in facts.lt_len
    assert facts.bounded_indices([("xs", "i")]) == {"i"}


def test_len_on_left_guard_bounds_index() -> None:
    body = "if len(s) > i {\n    return s[i]\n}\nreturn 0\n"
    facts = _facts(body, "s[i]", param_names={"s", "i"}, sequence_names={"s"})
    assert ("i", "s") in facts.lt_len


def test_positive_loop_counter_keeps_nonzero_fact() -> None:
    body = "for i := 1; i <= n; i++ {\n    return a / i\n}\nreturn 0\n"
    facts = _facts(body, "a / i", param_names={"a", "n"})
    assert "i" in facts.nonzero


def test_positive_step_loop_counter_keeps_nonzero_fact() -> None:
    body = "for i := 1; i <= n; i += 2 {\n    return a / i\n}\nreturn 0\n"
    facts = _facts(body, "a / i", param_names={"a", "n"})
    assert "i" in facts.nonzero


def test_zero_or_negative_loop_counter_start_does_not_keep_nonzero_fact() -> None:
    for start in ("0", "-1"):
        body = f"for i := {start}; i <= n; i++ {{\n    return a / i\n}}\nreturn 0\n"
        facts = _facts(body, "a / i", param_names={"a", "n"})
        assert "i" not in facts.nonzero


def test_nonpositive_loop_step_does_not_keep_nonzero_fact() -> None:
    body = "for i := 1; i <= n; i += -1 {\n    return a / i\n}\nreturn 0\n"
    facts = _facts(body, "a / i", param_names={"a", "n"})
    assert "i" not in facts.nonzero


def test_loop_counter_reassigned_in_body_does_not_keep_nonzero_fact() -> None:
    body = "for i := 1; i <= n; i++ {\n    i = 0\n    return a / i\n}\nreturn 0\n"
    facts = _facts(body, "a / i", param_names={"a", "n"})
    assert "i" not in facts.nonzero


def test_reverse_loop_bounds_index() -> None:
    body = "for i := len(xs) - 1; i >= 0; i-- {\n    return xs[i]\n}\nreturn 0\n"
    facts = _facts(body, "xs[i]", param_names={"xs"}, sequence_names={"xs"})
    assert ("i", "xs") in facts.lt_len
    assert "i" in facts.nonneg


def test_range_over_sequence_bounds_index_but_map_keys_do_not() -> None:
    body = "for i := range xs {\n    return xs[i]\n}\nreturn 0\n"
    facts = _facts(body, "xs[i]", param_names={"xs"}, sequence_names={"xs"})
    assert ("i", "xs") in facts.lt_len

    body = "for id := range taskMap {\n    idx := id % len(colors)\n    return colors[idx]\n}\nreturn 0\n"
    facts = _facts(body, "colors[idx]", param_names={"taskMap", "colors"}, sequence_names={"colors"})
    assert ("idx", "colors") not in facts.lt_len


def test_switch_case_establishes_facts_per_case() -> None:
    body = (
        "switch {\n"
        "case d == 0:\n"
        "    return 0\n"
        "default:\n"
        "    return n / d\n"
        "}\n"
    )
    assert "d" in _facts(body, "n / d", param_names={"n", "d"}).nonzero


def test_facts_merge_conservatively_across_joining_paths() -> None:
    body = "if d == 0 {\n    d = fallback\n}\nreturn n / d\n"
    facts = _facts(body, "n / d", param_names={"n", "d", "fallback"})
    assert "d" not in facts.nonzero


# --------------------------------------------------------------------------- #
# 3. reaching definitions and len-derived values
# --------------------------------------------------------------------------- #


def test_reaching_constant_definition_of_divisor() -> None:
    body = "scale := 100\nreturn v / scale\n"
    facts = _facts(body, "v / scale", param_names={"v"})
    assert facts.consts["scale"] == 100
    assert "scale" in facts.nonzero


def test_redefinition_kills_previous_fact() -> None:
    body = "scale := 100\nscale = other\nreturn v / scale\n"
    facts = _facts(body, "v / scale", param_names={"v", "other"})
    assert "scale" not in facts.nonzero
    assert "scale" not in facts.consts


def test_len_derived_index_is_bounded_when_container_nonempty() -> None:
    body = "if len(xs) == 0 {\n    return 0\n}\nlast := len(xs) - 1\nreturn xs[last]\n"
    facts = _facts(body, "xs[last]", param_names={"xs"}, sequence_names={"xs"})
    assert ("last", "xs") in facts.lt_len
    assert "last" in facts.nonneg


def test_len_derived_index_unbounded_when_container_may_be_empty() -> None:
    body = "last := len(xs) - 1\nreturn xs[last]\n"
    facts = _facts(body, "xs[last]", param_names={"xs"}, sequence_names={"xs"})
    assert "last" not in facts.nonneg


def test_modulo_len_requires_nonempty_container() -> None:
    flagged = (
        "package demo\n"
        "func Pick(changes []int, k int) int {\n"
        "    idx := k % len(changes)\n"
        "    return changes[idx]\n"
        "}\n"
    )
    assert _messages(flagged) != []
    safe = (
        "package demo\n"
        "func Pick(changes []int, k uint) int {\n"
        "    if len(changes) == 0 {\n"
        "        return 0\n"
        "    }\n"
        "    idx := k % len(changes)\n"
        "    return changes[idx]\n"
        "}\n"
    )
    assert _messages(safe) == []


def test_grow_allocation_establishes_bound() -> None:
    body = (
        "if n >= len(funcTypes) {\n"
        "    funcTypes = make([]Type, n+1)\n"
        "}\n"
        "return funcTypes[n]\n"
    )
    facts = _facts(body, "funcTypes[n]", param_names={"n"}, nonneg_names={"n"}, sequence_names={"funcTypes"})
    assert ("n", "funcTypes") in facts.lt_len


# --------------------------------------------------------------------------- #
# 4. local aliases and invalidation
# --------------------------------------------------------------------------- #


def test_slice_alias_shares_length_facts() -> None:
    body = "ys := xs\nif i < len(ys) && i >= 0 {\n    return xs[i]\n}\nreturn 0\n"
    facts = _facts(body, "xs[i]", param_names={"xs", "i"}, sequence_names={"xs"})
    assert facts.bounded_indices([("xs", "i")]) == {"i"}


def test_closure_assignment_invalidates_facts() -> None:
    body = (
        "if d == 0 {\n    return 0\n}\n"
        "f := func() { d = 0 }\n"
        "f()\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" not in facts.nonzero


def test_address_taken_invalidates_facts_but_indexed_address_does_not() -> None:
    body = "if d == 0 {\n    return 0\n}\nreset(&d)\nreturn n / d\n"
    assert "d" not in _facts(body, "n / d", param_names={"n", "d"}).nonzero

    tree = tree_sitter_extract.extract_statements("p := &files[i]\nok := a && b\n", "go")
    assert tree is not None
    assert tree.address_taken == frozenset()


def test_extract_statements_returns_none_for_unsupported_language() -> None:
    assert tree_sitter_extract.extract_statements("x = 1", "cobol") is None
    assert dataflow_facts.analyze_function("x = 1", "cobol") is None


# --------------------------------------------------------------------------- #
# Historical false positives previously handled by dedicated helpers
# (``_go_zero_guarded_nonzero_*``, ``_go_dual_len_loop_guarded_indices``,
# ``_go_grow_guarded_indices``, ``_go_last_index_guarded_indices``,
# ``_go_reverse_loop_guarded_indices``, ``_go_modulo_bounded_indices``,
# ``_go_median_guarded_indices``, ``_go_sort_search_guarded_indices``).
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "source",
    [
        # zero-guarded nonzero param (early return)
        "package demo\nfunc Ratio(s Stats, n int) int {\n    if n == 0 {\n        return 0\n    }\n    return s.Total / n\n}\n",
        # zero-guarded nonzero local
        "package demo\nfunc Ratio(s Stats, xs []int) int {\n    n := len(xs)\n    if n == 0 {\n        return 0\n    }\n    return s.Total / n\n}\n",
        # dual-len loop
        "package demo\nfunc Dot(a, b []int) int {\n    for i := 0; i < len(a) && i < len(b); i++ {\n        return a[i] * b[i]\n    }\n    return 0\n}\n",
        # grow before index (make([]T, n+1))
        "package demo\nfunc Grow(limit uint64) int {\n    tmp := make([]int, limit+1)\n    return tmp[limit]\n}\n",
        # last index after emptiness check
        "package demo\nfunc Last(xs []int) int {\n    if len(xs) == 0 {\n        return 0\n    }\n    i := len(xs) - 1\n    return xs[i]\n}\n",
        # reverse loop
        "package demo\nfunc Rev(xs []int) int {\n    for i := len(xs) - 1; i >= 0; i-- {\n        return xs[i]\n    }\n    return 0\n}\n",
        # modulo bounded by nonempty length
        "package demo\nfunc Wrap(colors []string, k uint) string {\n    if len(colors) == 0 {\n        return \"\"\n    }\n    idx := k % uint(len(colors))\n    return colors[idx]\n}\n",
        # median idiom: ``mid := len(v)/2`` after an empty-slice early return
        "package demo\nfunc Median(values []float64) float64 {\n    if len(values) == 0 {\n        return 0\n    }\n    mid := len(values) / 2\n    return values[mid]\n}\n",
        # sort.Search: closure body is out of dataflow scope; the result index
        # is guarded by ``i < len(files)`` before use
        "package demo\nfunc lookup(files []file, name string) *file {\n    if len(files) == 0 {\n        return nil\n    }\n    i := sortSearch(len(files), func(i int) bool {\n        return files[i].name >= name\n    })\n    if i < len(files) && files[i].name == name {\n        return &files[i]\n    }\n    return nil\n}\n",
        # binary-search midpoint whose bounds come from len-alias facts alone
        # (``lo`` never reassigned in the loop body, so ``lo < hi`` keeps
        # ``lt_len(lo, arr)`` and ``(lo+hi)>>1`` stays bounded without the
        # dedicated helper). The index is in ``return`` position — a scanned
        # expression shape; the ``lo = m`` narrowing idiom itself still needs
        # the ``_go_binary_search_guarded_indices`` helper.
        "package demo\nvar arr []int\nfunc Mid(lo uint) int {\n    hi := len(arr)\n    for lo < hi {\n        m := int(uint(lo+hi) >> 1)\n        if m == 0 {\n            return arr[m]\n        }\n    }\n    return -1\n}\n",
    ],
)
def test_historical_false_positives_are_suppressed_by_dataflow(source: str) -> None:
    assert _messages(source) == []


def test_unguarded_variants_are_still_flagged() -> None:
    assert any(
        "divide by `n`" in m
        for m in _messages(
            "package demo\nfunc Ratio(s Stats, xs []int) int {\n    n := len(xs)\n    return s.Total / n\n}\n"
        )
    )
    assert any(
        "index `xs[i]`" in m
        for m in _messages(
            "package demo\nfunc Last(xs []int) int {\n    i := len(xs) - 1\n    return xs[i]\n}\n"
        )
    )


# --------------------------------------------------------------------------- #
# Expanded categories: nil-map write, lock/unlock, open/close
# --------------------------------------------------------------------------- #


def test_nil_map_write_is_reported() -> None:
    source = (
        "package demo\n"
        "func Build(keys []string) map[string]int {\n"
        "    var m map[string]int\n"
        "    for _, k := range keys {\n"
        "        m[k] = 1\n"
        "    }\n"
        "    return m\n"
        "}\n"
    )
    messages = _messages(source)
    assert any("never initialized" in m for m in messages), messages


def test_initialized_map_write_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Build(keys []string) map[string]int {\n"
        "    var m map[string]int\n"
        "    m = make(map[string]int)\n"
        "    for _, k := range keys {\n"
        "        m[k] = 1\n"
        "    }\n"
        "    return m\n"
        "}\n"
    )
    assert _messages(source) == []


def test_double_lock_is_reported() -> None:
    source = (
        "package demo\n"
        "func (c *Cache) Get(k string) int {\n"
        "    c.mu.Lock()\n"
        "    c.mu.Lock()\n"
        "    v := c.items[k]\n"
        "    c.mu.Unlock()\n"
        "    return v\n"
        "}\n"
    )
    messages = _messages(source)
    assert any("deadlock" in m for m in messages), messages


def test_lock_held_on_early_return_is_reported() -> None:
    source = (
        "package demo\n"
        "func (c *Cache) Get(k string) (int, bool) {\n"
        "    c.mu.Lock()\n"
        "    v, ok := c.items[k]\n"
        "    if !ok {\n"
        "        return 0, false\n"
        "    }\n"
        "    c.mu.Unlock()\n"
        "    return v, true\n"
        "}\n"
    )
    messages = _messages(source)
    assert any("still held" in m for m in messages), messages


def test_deferred_unlock_and_balanced_lock_are_not_reported() -> None:
    deferred = (
        "package demo\n"
        "func (c *Cache) Get(k string) (int, bool) {\n"
        "    c.mu.Lock()\n"
        "    defer c.mu.Unlock()\n"
        "    v, ok := c.items[k]\n"
        "    if !ok {\n"
        "        return 0, false\n"
        "    }\n"
        "    return v, true\n"
        "}\n"
    )
    assert _messages(deferred) == []
    balanced = (
        "package demo\n"
        "func (c *Cache) Get(k string) (int, bool) {\n"
        "    c.mu.Lock()\n"
        "    v, ok := c.items[k]\n"
        "    if !ok {\n"
        "        c.mu.Unlock()\n"
        "        return 0, false\n"
        "    }\n"
        "    c.mu.Unlock()\n"
        "    return v, true\n"
        "}\n"
    )
    assert _messages(balanced) == []


def test_open_without_close_on_error_path_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read(path string) ([]byte, error) {\n"
        "    f, err := os.Open(path)\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    data, err := io.ReadAll(f)\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    f.Close()\n"
        "    return data, nil\n"
        "}\n"
    )
    messages = _messages(source)
    assert any("resource leak" in m for m in messages), messages


def test_deferred_close_or_returned_handle_is_not_reported() -> None:
    deferred = (
        "package demo\n"
        "func Read(path string) ([]byte, error) {\n"
        "    f, err := os.Open(path)\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    defer f.Close()\n"
        "    data, err := io.ReadAll(f)\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    return data, nil\n"
        "}\n"
    )
    assert _messages(deferred) == []
    returned = (
        "package demo\n"
        "func OpenLog(path string) (*os.File, error) {\n"
        "    f, err := os.Open(path)\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    return f, nil\n"
        "}\n"
    )
    assert _messages(returned) == []


def test_dataflow_issues_are_appended_after_expression_issues() -> None:
    source = (
        "package demo\n"
        "func (c *Cache) Ratio(k string, d int) int {\n"
        "    c.mu.Lock()\n"
        "    c.mu.Lock()\n"
        "    c.mu.Unlock()\n"
        "    return c.items[k] / d\n"
        "}\n"
    )
    messages = _messages(source)
    assert len(messages) >= 2
    assert "d" in messages[0] and "deadlock" in messages[-1]


# --------------------------------------------------------------------------- #
# 8. soundness regressions (review findings)
# --------------------------------------------------------------------------- #


def test_switch_break_keeps_zero_divisor_path() -> None:
    body = (
        "d := 1\n"
        "switch mode {\n"
        "case 0:\n"
        "    d = 0\n"
        "    break\n"
        "default:\n"
        "    d = 2\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "mode"})
    assert "d" not in facts.nonzero


def test_break_inside_if_in_switch_keeps_path() -> None:
    body = (
        "d := 1\n"
        "switch {\n"
        "case mode > 0:\n"
        "    if flag {\n"
        "        d = 0\n"
        "        break\n"
        "    }\n"
        "    d = 2\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "mode", "flag"})
    assert "d" not in facts.nonzero


def test_forward_goto_merges_recorded_paths_at_the_label() -> None:
    # The fall-through assigns ``d = 1`` but the goto path skips it, so the
    # merged env at ``done`` cannot prove ``d`` nonzero.
    body = "if d == 0 {\n    goto done\n}\nd = 1\ndone:\nreturn n / d\n"
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" not in facts.nonzero


def test_forward_goto_resumes_past_a_dead_fallthrough() -> None:
    # ``return 0`` kills the fall-through, but the recorded goto path keeps
    # ``done:`` live — and its guarded env is the only one that lands there.
    body = "if d != 0 {\n    goto checked\n}\nreturn 0\nchecked:\nreturn n / d\n"
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" in facts.nonzero


def test_goto_out_of_a_loop_to_a_later_label() -> None:
    body = (
        "for i := 0; i < 3; i++ {\n"
        "    if i == 2 {\n"
        "        goto done\n"
        "    }\n"
        "}\n"
        "return n / d\n"
        "done:\n"
        "return n / d\n"
    )
    flow = _go(body, param_names={"n", "d"})
    facts = flow.facts_for_expression("n / d")
    assert facts is not None


def test_backward_goto_is_analysed_without_implicit_return() -> None:
    body = "again:\n    x = 1\n    goto again\n"
    flow = _go(
        body,
        param_names={"x"},
        contract_outputs={"out"},
    )
    assert not any(
        issue.category == "contract_output_unassigned"
        for issue in flow.issues
    )


def test_backward_goto_havocs_decremented_value_at_label() -> None:
    body = (
        "d := 1\n"
        "again:\n"
        "if c {\n"
        "    d = d - 1\n"
        "    goto again\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "c"})
    assert "d" not in facts.nonzero


def test_backward_goto_preserves_facts_not_assigned_in_region() -> None:
    body = (
        "if d == 0 {\n"
        "    return 0\n"
        "}\n"
        "again:\n"
        "x = x + 1\n"
        "if x < 10 {\n"
        "    goto again\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d", "x"})
    assert "d" in facts.nonzero


def test_backward_goto_rechecks_guard_after_havoc() -> None:
    body = (
        "again:\n"
        "if d == 0 {\n"
        "    d = f()\n"
        "    goto again\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" in facts.nonzero


def test_overlapping_backward_regions_extend_havoc_to_nested_target_end() -> None:
    body = (
        "d := 1\n"
        "L1:\n"
        "if c {\n"
        "    return n / d\n"
        "}\n"
        "L2:\n"
        "if e {\n"
        "    goto L1\n"
        "}\n"
        "d = 0\n"
        "goto L2\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d", "c", "e"})
    assert "d" not in facts.nonzero


def test_backward_goto_havocs_select_receive_target() -> None:
    body = (
        "d := 1\n"
        "again:\n"
        "select {\n"
        "case d = <-ch:\n"
        "}\n"
        "if c {\n"
        "    goto again\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d", "c", "ch"})
    assert "d" not in facts.nonzero


def test_for_havocs_select_receive_target() -> None:
    body = (
        "d := 1\n"
        "for {\n"
        "    select {\n"
        "    case d = <-ch:\n"
        "    }\n"
        "    break\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d", "ch"})
    assert "d" not in facts.nonzero


def test_expression_switch_cases_are_not_assignment_targets_in_havoc() -> None:
    body = (
        "d := 1\n"
        "again:\n"
        "switch x {\n"
        "case 1, 2:\n"
        "}\n"
        "if c {\n"
        "    goto again\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d", "x", "c"})
    assert "d" in facts.nonzero


def test_forward_and_backward_gotos_merge_at_the_label() -> None:
    body = (
        "if d == 0 {\n"
        "    goto again\n"
        "}\n"
        "d = 1\n"
        "again:\n"
        "if e {\n"
        "    goto again\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "c", "d", "e"})
    assert "d" not in facts.nonzero


def test_backward_goto_into_nonancestor_block_stays_unanalysed() -> None:
    body = (
        "if c {\n"
        "inside:\n"
        "    x = 1\n"
        "}\n"
        "goto inside\n"
        "return 0\n"
    )
    assert dataflow_facts.analyze_function(
        body, "go", param_names={"c", "x"}
    ) is None


def test_duplicate_goto_labels_stay_unanalysed() -> None:
    body = "again:\nx = 1\ngoto again\nagain:\nreturn 0\n"
    assert dataflow_facts.analyze_function(
        body, "go", param_names={"x"}
    ) is None


def test_forward_resume_skipping_backward_target_stays_unanalysed() -> None:
    body = (
        "goto B\n"
        "A:\n"
        "m[\"x\"] = 1\n"
        "B:\n"
        "if c {\n"
        "    goto A\n"
        "}\n"
        "return 0\n"
    )
    assert dataflow_facts.analyze_function(
        body, "go", param_names={"c"}
    ) is None


def test_return_resume_skipping_backward_target_stays_unanalysed() -> None:
    body = (
        "if c {\n"
        "    goto B\n"
        "}\n"
        "return 0\n"
        "A:\n"
        "m[\"x\"] = 1\n"
        "B:\n"
        "if e {\n"
        "    goto A\n"
        "}\n"
        "return 0\n"
    )
    assert dataflow_facts.analyze_function(
        body, "go", param_names={"c", "e"}
    ) is None


def test_backward_goto_does_not_join_held_resource_sets() -> None:
    body = (
        "mu.Lock()\n"
        "again:\n"
        "if c {\n"
        "    goto again\n"
        "}\n"
        "return 0\n"
    )
    flow = _go(body, param_names={"c"})
    assert any(issue.category == "lock_held_at_return" for issue in flow.issues)


def test_backward_goto_out_of_for_body_havocs_loop_assignments() -> None:
    body = (
        "if x == 0 {\n"
        "    return 0\n"
        "}\n"
        "again:\n"
        "for {\n"
        "    if c {\n"
        "        x = 0\n"
        "        goto again\n"
        "    }\n"
        "    out = 1\n"
        "    return n / x\n"
        "}\n"
    )
    flow = _go(
        body,
        param_names={"n", "x", "c"},
        contract_results={"out"},
    )
    facts = flow.facts_for_expression("n / x")
    assert facts is not None
    assert "x" not in facts.nonzero
    assert not any(
        issue.category == "contract_output_unassigned"
        for issue in flow.issues
    )


def test_labeled_break_from_nested_loop_keeps_outer_for_fallthrough() -> None:
    body = (
        "outer:\n"
        "for {\n"
        "    for {\n"
        "        break outer\n"
        "    }\n"
        "}\n"
        "if d == 0 {\n"
        "    return 0\n"
        "}\n"
        "return n / d\n"
    )
    flow = _go(body, param_names={"n", "d"})
    facts = flow.facts_for_expression("n / d")
    assert facts is not None
    assert "d" in facts.nonzero


def test_plain_break_keeps_conditionless_for_fallthrough() -> None:
    body = (
        "for {\n"
        "    if c {\n"
        "        break\n"
        "    }\n"
        "}\n"
        "if d == 0 {\n"
        "    return 0\n"
        "}\n"
        "return n / d\n"
    )
    flow = _go(body, param_names={"n", "d", "c"})
    facts = flow.facts_for_expression("n / d")
    assert facts is not None
    assert "d" in facts.nonzero


def test_conditionless_for_without_break_has_no_implicit_exit() -> None:
    flow = _go("for {}\nmu.Lock()\nreturn 0\n")
    assert not any(
        issue.category == "lock_held_at_return"
        for issue in flow.issues
    )


def test_goto_to_an_undeclared_label_stays_unanalysed() -> None:
    body = "goto nowhere\nreturn 0\n"
    assert dataflow_facts.analyze_function(body, "go") is None


def test_goto_into_an_inner_block_stays_unanalysed() -> None:
    # Illegal in Go (a jump cannot enter a block); fail closed.
    body = "goto inside\nif c {\ninside:\n    x = 1\n}\nreturn x\n"
    assert dataflow_facts.analyze_function(body, "go", param_names={"x", "c"}) is None


def test_goto_carried_resource_state_survives_the_jump() -> None:
    # ``mu.Lock`` held on the goto path is still held at the label, so the
    # fall-through return keeps reporting it.
    body = (
        "mu.Lock()\n"
        "if c {\n"
        "    goto done\n"
        "}\n"
        "mu.Unlock()\n"
        "done:\n"
        "return 0\n"
    )
    flow = _go(body, param_names={"c"})
    assert any(issue.category == "lock_held_at_return" for issue in flow.issues)


def test_goto_strips_facts_for_scope_local_names() -> None:
    # The inner ``d := 1`` shadows the parameter and dies at the jump —
    # its nonzero fact must not land on the outer ``d`` at the label.
    body = "if d == 0 {\n    d := 1\n    goto done\n}\nreturn 0\ndone:\nreturn n / d\n"
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" not in facts.nonzero


def test_goto_never_walks_the_statements_it_skips() -> None:
    # The ``defer`` after ``goto`` never runs on the jumped path, so the
    # lock is still held at ``done`` — no deferred release may register.
    body = (
        "mu.Lock()\n"
        "goto done\n"
        "defer mu.Unlock()\n"
        "done:\n"
        "return 0\n"
    )
    flow = _go(body, param_names=set())
    assert any(issue.category == "lock_held_at_return" for issue in flow.issues)


def test_outer_goto_still_analyses_a_pending_inner_label() -> None:
    # ``goto inner`` recorded a path to the label inside the block —
    # ``goto done`` ending the walk early must not skip it.
    body = (
        "if c {\n"
        "    if d != 0 {\n"
        "        goto inner\n"
        "    }\n"
        "    goto done\n"
        "inner:\n"
        "    return n / d\n"
        "}\n"
        "done:\n"
        "return 0\n"
    )
    facts = _facts(body, "n / d", param_names={"c", "d", "n"})
    assert facts is not None
    assert "d" in facts.nonzero


def test_goto_out_of_a_scope_drops_the_shadows_nil_state() -> None:
    # The inner ``var m`` nil-map marker dies with the shadowed binding —
    # the outer initialized map must not report nil_map_write.
    body = (
        "m := map[string]int64{}\n"
        "if c {\n"
        "    var m map[string]int64\n"
        "    goto done\n"
        "}\n"
        "done:\n"
        "m[\"k\"] = 1\n"
        "return 0\n"
    )
    flow = _go(body, param_names={"c"})
    assert not any(
        issue.category == "nil_map_write" for issue in flow.issues
    )


def test_goto_before_a_late_declaration_keeps_the_outer_state() -> None:
    # ``m := ...`` sits AFTER the goto and never ran on the jumped path —
    # the outer nil map's marker must survive to the label. The
    # ``return 0`` kills the fall-through so only the goto path reaches
    # ``done:``.
    body = (
        "var m map[string]int64\n"
        "if c {\n"
        "    goto done\n"
        "    m := map[string]int64{}\n"
        "}\n"
        "return 0\n"
        "done:\n"
        "m[\"k\"] = 1\n"
        "return 0\n"
    )
    flow = _go(body, param_names={"c"})
    assert any(issue.category == "nil_map_write" for issue in flow.issues)


def test_goto_out_of_a_scope_keeps_the_held_resource() -> None:
    # The inner ``mu := M(); mu.Lock()`` handle is still open past the
    # jump — its lock stays held at the return even though the name died.
    body = (
        "if c {\n"
        "    mu := M()\n"
        "    mu.Lock()\n"
        "    goto done\n"
        "}\n"
        "return 0\n"
        "done:\n"
        "return 0\n"
    )
    flow = _go(body, param_names={"c"})
    assert any(issue.category == "lock_held_at_return" for issue in flow.issues)




def test_fallthrough_enters_next_case_without_its_guard() -> None:
    body = (
        "switch d {\n"
        "case 0:\n"
        "    fallthrough\n"
        "default:\n"
        "    return n / d\n"
        "}\n"
        "return 0\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" not in facts.nonzero

    body = (
        "switch d {\n"
        "case 0:\n"
        "    return 0\n"
        "default:\n"
        "    return n / d\n"
        "}\n"
    )
    assert "d" in _facts(body, "n / d", param_names={"n", "d"}).nonzero


def test_block_local_constant_does_not_leak_to_same_named_parameter() -> None:
    body = (
        "if flag {\n"
        "    const d = 1\n"
        "    return n / d\n"
        "}\n"
        "return n / d\n"
    )
    flow = _go(body, param_names={"n", "d", "flag"})
    assert "d" not in flow.constants
    facts = flow.facts_for_expression("n / d")
    assert facts is not None
    assert "d" not in facts.nonzero and "d" not in facts.consts

    body = "if flag {\n    const d = 1\n    return n / d\n}\nreturn n / dd\n"
    facts = _facts(body, "n / dd", param_names={"n", "d", "dd", "flag"})
    assert "d" not in facts.consts


def test_signed_conversion_of_unsigned_does_not_bound_index() -> None:
    body = "i := int(u)\nif i < len(xs) {\n    return xs[i]\n}\nreturn 0\n"
    facts = _facts(
        body, "xs[i]", param_names={"u", "xs"}, nonneg_names={"u"}, sequence_names={"xs"}
    )
    assert "i" not in facts.nonneg
    assert facts.bounded_indices([("xs", "i")]) == set()

    body = "u := uint(i)\nreturn n / u\n"
    facts = _facts(body, "n / u", param_names={"n", "i"})
    assert "u" in facts.nonneg and "u" not in facts.nonzero

    body = "k := int64(3)\nreturn n / k\n"
    assert "k" in _facts(body, "n / k", param_names={"n"}).nonzero


def test_lock_without_any_unlock_is_reported() -> None:
    source = (
        "package demo\n"
        "func (c *Cache) Get(k string) int {\n"
        "    c.mu.Lock()\n"
        "    return c.items[k]\n"
        "}\n"
    )
    assert any("still held" in m for m in _messages(source))
    source = (
        "package demo\n"
        "func (c *Cache) Get(k string) int {\n"
        "    c.mu.Lock()\n"
        "    c.mu.Lock()\n"
        "    return c.items[k]\n"
        "}\n"
    )
    assert any("deadlock" in m for m in _messages(source))


def test_plain_assignment_and_pipe_handles_are_tracked() -> None:
    assigned = (
        "package demo\n"
        "func Read(path string) ([]byte, error) {\n"
        "    var f *os.File\n"
        "    var err error\n"
        "    f, err = os.Open(path)\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    data, err := io.ReadAll(f)\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    f.Close()\n"
        "    return data, nil\n"
        "}\n"
    )
    assert any("resource leak" in m for m in _messages(assigned))
    pipe = (
        "package demo\n"
        "func Reader() (*os.File, error) {\n"
        "    r, w, err := os.Pipe()\n"
        "    if err != nil {\n"
        "        return nil, err\n"
        "    }\n"
        "    return r, nil\n"
        "}\n"
    )
    messages = _messages(pipe)
    assert any("resource leak" in m and "w" in m for m in messages), messages
    assert not any("resource leak" in m and "'r'" in m for m in messages), messages


def test_unbounded_addition_may_overflow_and_loses_sign() -> None:
    body = "if n < 0 {\n    return 0\n}\nx := n + 1\nif x < len(xs) {\n    return xs[x]\n}\nreturn 0\n"
    facts = _facts(body, "xs[x]", param_names={"n", "xs"}, sequence_names={"xs"})
    assert "x" not in facts.nonneg
    assert facts.bounded_indices([("xs", "x")]) == set()

    body = "for i := 0; i < len(xs); i++ {\n    j := i + 1\n    if j < len(xs) {\n        return xs[j]\n    }\n}\nreturn 0\n"
    facts = _facts(body, "xs[j]", param_names={"xs"}, sequence_names={"xs"})
    assert facts.bounded_indices([("xs", "j")]) == {"j"}


def test_facts_for_expression_requires_whole_operand_match() -> None:
    body = "if d == 0 {\n    return 0\n}\nreturn n / dd\n"
    flow = _go(body, param_names={"n", "d", "dd"})
    assert flow.facts_for_expression("d") is None


def test_no_llm_path_is_deterministic() -> None:
    source = (
        "package demo\n"
        "func Avg(total, count int) int {\n"
        "    if count == 0 {\n"
        "        return 0\n"
        "    }\n"
        "    return total / count\n"
        "}\n"
    )
    assert _detect_go_safety_issues(source) == _detect_go_safety_issues(source)


def test_conditional_release_keeps_other_path_reported() -> None:
    """Held resources are may-facts: releasing on one branch of an ``if`` does
    not hide the branch that still holds them."""
    close_one_side = (
        "package demo\n"
        "func Read(path string, verbose bool) error {\n"
        "    f, err := os.Open(path)\n"
        "    if err != nil {\n"
        "        return err\n"
        "    }\n"
        "    if verbose {\n"
        "        f.Close()\n"
        "    }\n"
        "    return nil\n"
        "}\n"
    )
    assert any("without closing `f`" in m for m in _messages(close_one_side))
    unlock_one_side = (
        "package demo\n"
        "func (c *Cache) Get(k string, fast bool) int {\n"
        "    c.mu.Lock()\n"
        "    if fast {\n"
        "        c.mu.Unlock()\n"
        "    }\n"
        "    return c.items[k]\n"
        "}\n"
    )
    assert any("still held" in m for m in _messages(unlock_one_side))
    init_one_side = (
        "package demo\n"
        "func Fill(flag bool) map[string]int {\n"
        "    var m map[string]int\n"
        "    if flag {\n"
        "        m = make(map[string]int)\n"
        "    }\n"
        "    m[\"a\"] = 1\n"
        "    return m\n"
        "}\n"
    )
    assert any("nil map" in m for m in _messages(init_one_side))
    # ``if m == nil { m = make(...) }`` initialises on every path.
    guarded_init = (
        "package demo\n"
        "func Fill() map[string]int {\n"
        "    var m map[string]int\n"
        "    if m == nil {\n"
        "        m = make(map[string]int)\n"
        "    }\n"
        "    m[\"a\"] = 1\n"
        "    return m\n"
        "}\n"
    )
    assert not any("nil map" in m for m in _messages(guarded_init))
    both_sides = (
        "package demo\n"
        "func Read(path string, verbose bool) error {\n"
        "    f, err := os.Open(path)\n"
        "    if err != nil {\n"
        "        return err\n"
        "    }\n"
        "    if verbose {\n"
        "        f.Close()\n"
        "    } else {\n"
        "        f.Close()\n"
        "    }\n"
        "    return nil\n"
        "}\n"
    )
    assert not any("without closing" in m for m in _messages(both_sides))


def test_block_local_declaration_does_not_shadow_outer_facts_after_block() -> None:
    body = "{\n    d := 1\n    _ = d\n}\nreturn n / d\n"
    facts = _facts(body, "n / d", param_names={"n", "d"})
    assert "d" not in facts.nonzero
    if_body = "if flag {\n    d := 1\n    _ = d\n}\nreturn n / d\n"
    facts = _facts(if_body, "n / d", param_names={"n", "d", "flag"})
    assert "d" not in facts.nonzero
    # A shadowed name still keeps the *outer* facts once the block ends.
    outer_known = "if d == 0 {\n    return 0\n}\n{\n    d := 0\n    _ = d\n}\nreturn n / d\n"
    facts = _facts(outer_known, "n / d", param_names={"n", "d"})
    assert "d" in facts.nonzero
    # A block-local handle that is never closed is still a leak.
    leak = (
        "package demo\n"
        "func Read(path string) error {\n"
        "    {\n"
        "        f, err := os.Open(path)\n"
        "        if err != nil {\n"
        "            return err\n"
        "        }\n"
        "        fmt.Fprintln(f, \"x\")\n"
        "    }\n"
        "    return nil\n"
        "}\n"
    )
    assert any("without closing `f`" in m for m in _messages(leak))


def test_break_carries_held_resources_out_of_loop() -> None:
    for_break = (
        "package demo\n"
        "func (c *Cache) First(keys []string) int {\n"
        "    for i := 0; i < len(keys); i++ {\n"
        "        c.mu.Lock()\n"
        "        if keys[i] != \"\" {\n"
        "            break\n"
        "        }\n"
        "        c.mu.Unlock()\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert any("still held" in m for m in _messages(for_break))
    range_break = (
        "package demo\n"
        "func Open(paths []string) error {\n"
        "    for _, p := range paths {\n"
        "        f, err := os.Open(p)\n"
        "        if err != nil {\n"
        "            return err\n"
        "        }\n"
        "        if p != \"\" {\n"
        "            break\n"
        "        }\n"
        "        f.Close()\n"
        "    }\n"
        "    return nil\n"
        "}\n"
    )
    assert any("without closing `f`" in m for m in _messages(range_break))


def test_double_lock_reports_statement_offset() -> None:
    body = "c.mu.Lock()\nc.mu.Lock()\nreturn 0\n"
    flow = _go(body)
    doubles = [issue for issue in flow.issues if issue.category == "double_lock"]
    assert doubles and doubles[0].offset == body.index("c.mu.Lock()", 1)


# --------------------------------------------------------------------------- #
# Expanded categories: uninitialised nil-able values
# --------------------------------------------------------------------------- #


def _uninit_messages(source: str) -> list[str]:
    return [m for m in _messages(source) if "never initialized on this path" in m]


def test_uninitialised_pointer_deref_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read() int {\n"
        "    var p *int\n"
        "    return *p\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_pointer_field_access_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read() int {\n"
        "    var p *S\n"
        "    p.x = 5\n"
        "    return p.x\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_slice_index_is_reported() -> None:
    source = (
        "package demo\n"
        "func First() int {\n"
        "    var s []int\n"
        "    return s[0]\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_func_call_is_reported() -> None:
    source = (
        "package demo\n"
        "func Run() int {\n"
        "    var g func() int\n"
        "    return g()\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_interface_method_is_reported() -> None:
    source = (
        "package demo\n"
        "func Describe() string {\n"
        "    var e error\n"
        "    return e.Error()\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_interface_assertion_is_reported() -> None:
    source = (
        "package demo\n"
        "func Width() int {\n"
        "    var x any\n"
        "    return x.(int)\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_use_in_condition_is_reported() -> None:
    source = (
        "package demo\n"
        "func Sign() int {\n"
        "    var p *int\n"
        "    if *p > 0 {\n"
        "        return 1\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_alias_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read() int {\n"
        "    var p *int\n"
        "    q := p\n"
        "    return *q\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_renil_assignment_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read(x *int) int {\n"
        "    var p *int\n"
        "    p = x\n"
        "    p = nil\n"
        "    return *p\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_nil_guard_suppresses_uninitialised_use() -> None:
    source = (
        "package demo\n"
        "func Read() int {\n"
        "    var p *int\n"
        "    if p == nil {\n"
        "        return 0\n"
        "    }\n"
        "    return *p\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_assignment_suppresses_uninitialised_use() -> None:
    source = (
        "package demo\n"
        "func Read(x int) int {\n"
        "    var p *int\n"
        "    p = &x\n"
        "    return *p\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_nil_receiver_method_call_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Size() int {\n"
        "    var l *List\n"
        "    return l.Len()\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_multiplication_is_not_a_deref() -> None:
    source = (
        "package demo\n"
        "func Mul(a int) int {\n"
        "    var p *int\n"
        "    _ = p\n"
        "    return a * 3\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_reslice_and_len_on_nil_slice_are_not_reported() -> None:
    source = (
        "package demo\n"
        "func Prefix() int {\n"
        "    var s []int\n"
        "    _ = s[:0]\n"
        "    return len(s)\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_struct_zero_value_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Kick() int {\n"
        "    var w Worker\n"
        "    w.Start()\n"
        "    return 0\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_nil_map_read_is_not_uninitialised_use() -> None:
    source = (
        "package demo\n"
        "func Get() int {\n"
        "    var m map[string]int\n"
        "    return m[\"k\"]\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_grouped_var_uninitialised_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read() int {\n"
        "    var (\n"
        "        p *int\n"
        "        s []int\n"
        "    )\n"
        "    return *p + s[0]\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_grouped_var_nil_map_is_reported() -> None:
    source = (
        "package demo\n"
        "func Build() map[string]int {\n"
        "    var (\n"
        "        m map[string]int\n"
        "    )\n"
        "    m[\"k\"] = 1\n"
        "    return m\n"
        "}\n"
    )
    assert any("never initialized" in m for m in _messages(source)), _messages(source)


def test_func_literal_body_use_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Later(x *int) int {\n"
        "    var p *int\n"
        "    cb := func() int { return *p }\n"
        "    p = x\n"
        "    return cb()\n"
        "}\n"
    )
    assert _uninit_messages(source) == []


def test_deferred_nil_func_call_is_reported() -> None:
    source = (
        "package demo\n"
        "func Run() int {\n"
        "    var f func()\n"
        "    defer f()\n"
        "    return 0\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_uninitialised_use_in_case_label_is_reported() -> None:
    source = (
        "package demo\n"
        "func Pick(x int) int {\n"
        "    var p *int\n"
        "    switch x {\n"
        "    case *p:\n"
        "        return 1\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def test_go_nil_func_call_is_reported() -> None:
    source = (
        "package demo\n"
        "func Spawn() int {\n"
        "    var f func()\n"
        "    go f()\n"
        "    return 0\n"
        "}\n"
    )
    assert _uninit_messages(source), _messages(source)


def _transition_messages(source: str, category: str) -> list[str]:
    return [
        issue.message
        for issue in _detect_go_safety_issues(source)
        if issue.counterexample and issue.counterexample.get("category") == category
    ]


def test_send_on_closed_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    ch <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_reclose_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Done() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    close(ch)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_close_nil_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Done() int {\n"
        "    var ch chan int\n"
        "    close(ch)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "close_nil_channel")


def test_send_on_nil_channel_is_not_reported() -> None:
    # Sends on a nil channel block rather than panic (select-disable idiom).
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    var ch chan int\n"
        "    ch <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel") == []


def test_recv_from_closed_channel_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Pop() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    v := <-ch\n"
        "    return v\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel") == []


def test_select_send_on_closed_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    select {\n"
        "    case ch <- 1:\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_select_recv_on_closed_channel_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Pop() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    select {\n"
        "    case <-ch:\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel") == []


def test_channel_recreated_after_close_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    ch = make(chan int)\n"
        "    ch <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel") == []


def test_use_after_file_close_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read(p string) int {\n"
        "    f, _ := os.Open(p)\n"
        "    f.Close()\n"
        "    buf := 0\n"
        "    _, _ = f.Read(buf)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close")


def test_deferred_close_allows_reads() -> None:
    source = (
        "package demo\n"
        "func Read(p string) int {\n"
        "    f, _ := os.Open(p)\n"
        "    defer f.Close()\n"
        "    buf := 0\n"
        "    _, _ = f.Read(buf)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close") == []


def test_file_reopened_after_close_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Read(p, q string) int {\n"
        "    f, _ := os.Open(p)\n"
        "    f.Close()\n"
        "    f, _ = os.Open(q)\n"
        "    buf := 0\n"
        "    _, _ = f.Read(buf)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close") == []


def test_dotted_handle_close_then_read_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read() int {\n"
        "    resp, _ := get()\n"
        "    resp.Body.Close()\n"
        "    buf := 0\n"
        "    _, _ = resp.Body.Read(buf)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close")


def test_unlock_of_uninitialised_mutex_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_double_unlock_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    mu := sync.Mutex{}\n"
        "    mu.Lock()\n"
        "    mu.Unlock()\n"
        "    mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_paired_lock_unlock_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    mu.Lock()\n"
        "    mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked") == []


def test_deferred_unlock_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    mu.Lock()\n"
        "    defer mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked") == []


def test_rwlock_runlock_twice_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.RWMutex\n"
        "    mu.RLock()\n"
        "    mu.RUnlock()\n"
        "    mu.RUnlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_nil_chan_guard_close_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Done() int {\n"
        "    var ch chan int\n"
        "    if ch != nil {\n"
        "        close(ch)\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "close_nil_channel") == []


def test_nil_reassign_after_make_chan_is_reported() -> None:
    source = (
        "package demo\n"
        "func Done() int {\n"
        "    ch := make(chan int)\n"
        "    ch = nil\n"
        "    close(ch)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "close_nil_channel")


def test_send_through_alias_of_closed_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    ch2 := ch\n"
        "    close(ch)\n"
        "    ch2 <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_close_through_alias_marks_origin_closed() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    ch2 := ch\n"
        "    close(ch2)\n"
        "    ch <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_use_after_close_through_alias_is_reported() -> None:
    source = (
        "package demo\n"
        "func Read(p string) int {\n"
        "    f, _ := os.Open(p)\n"
        "    f2 := f\n"
        "    f.Close()\n"
        "    buf := 0\n"
        "    _, _ = f2.Read(buf)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close")


def test_unlock_on_copy_of_unlocked_mutex_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    mu := sync.Mutex{}\n"
        "    mu2 := mu\n"
        "    mu2.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_unlock_on_copy_of_locked_mutex_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    mu := sync.Mutex{}\n"
        "    mu.Lock()\n"
        "    mu2 := mu\n"
        "    mu2.Unlock()\n"
        "    mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked") == []


def test_unlock_after_branchy_unlock_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard(c bool) int {\n"
        "    var mu sync.Mutex\n"
        "    mu.Lock()\n"
        "    if c {\n"
        "        mu.Unlock()\n"
        "    }\n"
        "    mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_nil_reassign_after_make_slice_is_reported() -> None:
    source = (
        "package demo\n"
        "func Use() int {\n"
        "    s := make([]int, 3)\n"
        "    s = nil\n"
        "    return s[0]\n"
        "}\n"
    )
    assert _uninit_messages(source)


def test_nil_reassign_after_open_is_reported() -> None:
    source = (
        "package demo\n"
        "func Use(p string) int {\n"
        "    f, _ := os.Open(p)\n"
        "    f = nil\n"
        "    return *f\n"
        "}\n"
    )
    assert _uninit_messages(source)


def test_deferred_unlock_of_unlocked_mutex_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    defer mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_deferred_unlock_of_locked_mutex_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    mu.Lock()\n"
        "    defer mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked") == []


def test_nil_mutex_pointer_unlock_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu *sync.Mutex\n"
        "    mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _uninit_messages(source)


def test_closure_unlock_of_unlocked_mutex_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    defer func() { mu.Unlock() }()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_closure_close_of_nil_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Done() int {\n"
        "    var ch chan int\n"
        "    defer func() { close(ch) }()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "close_nil_channel")


def test_send_on_closed_channel_in_for_post_is_reported() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    for i := 0; i < 3; ch <- 1 {\n"
        "        i++\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_go_close_of_nil_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Done() int {\n"
        "    var ch chan int\n"
        "    go close(ch)\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "close_nil_channel")


def test_go_unlock_of_unlocked_mutex_is_reported() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    go mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_closure_send_on_closed_channel_is_reported() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    go func() { ch <- 1 }()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_closure_receive_on_closed_channel_is_not_reported() -> None:
    source = (
        "package demo\n"
        "func Pull() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    go func() { v := <-ch; _ = v }()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel") == []


def test_deferred_cleanup_call_preserves_closed_state() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var f *os.File\n"
        "    f.Close()\n"
        "    defer cleanup(f)\n"
        "    f.Read()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close")


def test_deferred_cleanup_call_preserves_unlocked_state() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    defer cleanup(mu)\n"
        "    mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "unlock_of_unlocked")


def test_go_unlock_does_not_release_lock_for_exit_check() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var mu sync.Mutex\n"
        "    mu.Lock()\n"
        "    go mu.Unlock()\n"
        "    return 0\n"
        "}\n"
    )
    issues = _detect_go_safety_issues(source)
    assert any(
        issue.counterexample.get("category") == "lock_held_at_return"
        for issue in issues
    )


def test_go_closure_does_not_discard_tracked_state() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var f *os.File\n"
        "    f.Close()\n"
        "    go func() { f.Close() }()\n"
        "    f.Read()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close")


def test_defer_closure_preserves_closed_state() -> None:
    source = (
        "package demo\n"
        "func Guard() int {\n"
        "    var f *os.File\n"
        "    f.Close()\n"
        "    defer func() { f.Close() }()\n"
        "    f.Read()\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "use_after_close")


# --------------------------------------------------------------------------- #
# contract-derived postcondition reaching-defs
# --------------------------------------------------------------------------- #


def test_named_result_unassigned_on_bare_return_is_reported() -> None:
    source = (
        "package demo\n"
        "// ensures: r > 0\n"
        "func F() (r int) {\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_named_result_assigned_is_not_reported() -> None:
    source = (
        "package demo\n"
        "// ensures: r > 0\n"
        "func F() (r int) {\n"
        "    r = 1\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_named_result_assigned_on_one_path_only_is_reported() -> None:
    source = (
        "package demo\n"
        "// ensures: r > 0\n"
        "func F(x int) (r int) {\n"
        "    if x > 0 {\n"
        "        r = 1\n"
        "        return\n"
        "    }\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_explicit_return_values_satisfy_named_results() -> None:
    source = (
        "package demo\n"
        "// ensures: r > 0\n"
        "func F() (r int) {\n"
        "    return 5\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_fall_off_end_leaves_named_result_unassigned() -> None:
    source = (
        "package demo\n"
        "// ensures: r > 0\n"
        "func F() (r int) {\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_shadowing_define_does_not_establish_result() -> None:
    source = (
        "package demo\n"
        "// ensures: r > 0\n"
        "func F() (r int) {\n"
        "    if true {\n"
        "        r := 9\n"
        "        _ = r\n"
        "    }\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_output_param_unwritten_is_reported() -> None:
    source = (
        "package demo\n"
        "// @ensures out >= 0\n"
        "func G(out *int) {\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_output_param_written_is_not_reported() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) {\n"
        "    *out = 1\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_output_param_passed_to_call_is_not_reported() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) {\n"
        "    fill(out)\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_output_param_still_flagged_on_explicit_return() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) int {\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_ensures_without_matching_name_reports_nothing() -> None:
    source = (
        "package demo\n"
        "// ensures: x > 0\n"
        "func K(x int) int {\n"
        "    return x\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_block_comment_ensures_is_parsed() -> None:
    source = (
        "package demo\n"
        "/* Contract.\n"
        "ensures: r > 0\n"
        "*/\n"
        "func F() (r int) {\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_no_contract_reports_nothing() -> None:
    source = (
        "package demo\n"
        "func F() (r int) {\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_output_param_pointer_reassign_does_not_establish() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) {\n"
        "    out = new(int)\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_output_param_address_arg_does_not_establish() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) {\n"
        "    f(&out)\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_output_param_field_write_establishes() -> None:
    source = (
        "package demo\n"
        "// ensures: out ok\n"
        "func G(out *S) {\n"
        "    out.x = 1\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_named_result_compound_assign_establishes() -> None:
    source = (
        "package demo\n"
        "// ensures: r > 0\n"
        "func F() (r int) {\n"
        "    r += 3\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_go_call_arg_does_not_establish_output_param() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) {\n"
        "    go fill(out)\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned")


def test_defer_call_arg_establishes_output_param() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) {\n"
        "    defer fill(out)\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_parenthesised_deref_assign_establishes_output_param() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int) {\n"
        "    (*out) = 1\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_parenthesised_deref_field_write_establishes_output_param() -> None:
    source = (
        "package demo\n"
        "// ensures: out.x >= 0\n"
        "func G(out *S) {\n"
        "    (*out).x = 1\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


def test_switch_case_call_arg_establishes_output_param() -> None:
    source = (
        "package demo\n"
        "// ensures: out >= 0\n"
        "func G(out *int, x int) {\n"
        "    switch x {\n"
        "    case fill(out):\n"
        "    }\n"
        "    return\n"
        "}\n"
    )
    assert _transition_messages(source, "contract_output_unassigned") == []


# --------------------------------------------------------------------------- #
# switch initializer self-reference / shadow-restore soundness
# --------------------------------------------------------------------------- #


def test_switch_init_self_assign_keeps_nilable_facts() -> None:
    # ``switch f = f; f().(type)`` — the init reads ``f`` before writing it,
    # so its nil state must survive into the guard check.
    flow = _go(
        "var f func() any\n"
        "switch f = f; f().(type) {\n"
        "case int:\n"
        "    return 1\n"
        "}\n"
        "return 0"
    )
    assert any(
        issue.category == "uninitialized_use" and issue.subject == "f"
        for issue in flow.issues
    )


def test_multi_assign_swap_reads_pre_assignment_facts() -> None:
    # ``a, b = b, a`` evaluates both values before either write — ``a`` ends
    # up holding ``b``'s old (nil) value, so dereferencing it still panics.
    flow = _go("var a *int\nvar b *int\na = new(int)\na, b = b, a\nreturn *a")
    assert any(
        issue.category == "uninitialized_use" and issue.subject == "a"
        for issue in flow.issues
    )
    assert not any(
        issue.category == "uninitialized_use" and issue.subject == "b"
        for issue in flow.issues
    )
    # ...and ``b`` provably carries ``a``'s old non-nil value.
    facts = _go(
        "var a *int\nvar b *int\na = new(int)\na, b = b, a\nreturn *b"
    ).facts_for_expression("*b")
    assert facts is not None and "b" in facts.nonnil


def test_switch_shadowed_index_does_not_revive_stale_len_bound() -> None:
    # A case that shrinks ``s`` must not restore the shadowed ``i``'s
    # pre-switch ``i < len(s)`` bound for the outer ``i``.
    facts = _facts(
        "s := []int{1, 2, 3}\n"
        "i := len(s) - 1\n"
        "switch i := 0; x {\n"
        "case 1:\n"
        "    s = s[:1]\n"
        "}\n"
        "return s[i]",
        "s[i]",
    )
    assert ("i", "s") not in facts.lt_len


def test_switch_shadowed_index_keeps_bound_when_cases_do_not_write() -> None:
    # Same shape with no case write: the outer bound must still come back.
    facts = _facts(
        "s := []int{1, 2, 3}\n"
        "i := len(s) - 1\n"
        "switch i := 0; x {\n"
        "case 1:\n"
        "    _ = 0\n"
        "}\n"
        "return s[i]",
        "s[i]",
    )
    assert ("i", "s") in facts.lt_len


def test_switch_shadowed_handle_keeps_leak_when_case_writes_other_names() -> None:
    # The held fact's site operand (the ``err`` pairing) being written
    # inside a case must not drop the outer handle's tracking.
    flow = _go(
        'f, err := os.Open("p")\n'
        "switch f := 1; x {\n"
        "case 0:\n"
        "    err = nil\n"
        "}\n"
        "return 0"
    )
    assert any(
        issue.category == "resource_leak" and issue.subject == "f"
        for issue in flow.issues
    )


def test_parallel_assign_does_not_revive_stale_len_bound() -> None:
    # ``i, s = i, s[:1]`` — the bound's other side is a co-target whose
    # value just changed, so the old ``i < len(s)`` must not come back.
    facts = _facts(
        "s := []int{1, 2, 3}\n"
        "i := len(s) - 1\n"
        "i, s = i, s[:1]\n"
        "return s[i]",
        "s[i]",
    )
    assert ("i", "s") not in facts.lt_len


def test_err_wrap_inside_failed_open_discharges_handle() -> None:
    # Inside ``if err != nil`` the open provably failed — rewriting
    # ``err`` there must drop the held entry, not report a leak on a
    # file that never opened.
    flow = _go(
        'f, err := os.Open("p")\n'
        "if err != nil {\n"
        '    err = fmt.Errorf("w")\n'
        "    return 0\n"
        "}\n"
        "return f"
    )
    assert not any(issue.category == "resource_leak" for issue in flow.issues)


def test_err_wrap_after_successful_open_still_reports() -> None:
    # On the success path ``err`` was nil, so rewriting it loses the
    # pairing — the file is still open and must keep reporting.
    flow = _go(
        'f, err := os.Open("p")\n'
        "if err == nil {\n"
        '    err = fmt.Errorf("w")\n'
        "    return 0\n"
        "}\n"
        "return 0"
    )
    assert any(
        issue.category == "resource_leak" and issue.subject == "f"
        for issue in flow.issues
    )


def test_parallel_assign_element_target_drops_its_nonzero() -> None:
    # ``i, d[i] = i, 0`` rewrites ``d[i]`` — its old non-zero fact must
    # not come back through the ``i`` copy-back, or ``10 / d[i]`` is
    # silently trusted. The guard above the assignment proves ``d[i]``
    # was known non-zero beforehand.
    facts = _facts(
        "d := []int{1, 2}\n"
        "d[0] = 3\n"
        "i := 0\n"
        "if d[i] == 0 {\n"
        "    return 0\n"
        "}\n"
        "i, d[i] = i, 0\n"
        "return 10 / d[i]",
        "10 / d[i]",
    )
    assert "d[i]" not in facts.nonzero


def test_self_reslice_keeps_uninitialized_slice_state() -> None:
    # ``buf = buf[:0]`` re-slices the same backing — a nil slice stays
    # nil, so ``buf[0]`` still panics.
    source = (
        "package demo\n"
        "func First() int {\n"
        "    var buf []int\n"
        "    buf = buf[:0]\n"
        "    return buf[0]\n"
        "}\n"
    )
    assert _transition_messages(source, "uninitialized_use")


def test_reslice_result_inherits_source_nil_state() -> None:
    # ``x := buf[:0]`` is nil exactly when ``buf`` is.
    source = (
        "package demo\n"
        "func First() int {\n"
        "    var buf []int\n"
        "    x := buf[:0]\n"
        "    return x[0]\n"
        "}\n"
    )
    assert _transition_messages(source, "uninitialized_use")


def test_channel_direction_cast_keeps_closed_state() -> None:
    # ``chan<- int(ch)`` is the same channel — its closed state must
    # survive the conversion.
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    sendCh := chan<- int(ch)\n"
        "    sendCh <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_append_to_nil_slice_does_not_report() -> None:
    # ``buf = append(buf, 1)`` produces a non-nil slice — no nil
    # index warning may fire on it.
    source = (
        "package demo\n"
        "func First() int {\n"
        "    var buf []int\n"
        "    buf = append(buf, 1)\n"
        "    return buf[0]\n"
        "}\n"
    )
    assert not _transition_messages(source, "uninitialized_use")


def test_reseated_channel_does_not_keep_closed_state() -> None:
    # ``ch = make(chan int, cap(ch))`` binds a fresh channel — the old
    # closed state must not transfer, or the send reports a panic.
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int, 1)\n"
        "    close(ch)\n"
        "    ch = make(chan int, cap(ch))\n"
        "    ch <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel") == []


def test_reseated_map_does_not_keep_nil_state() -> None:
    # ``m = make(map[string]int, len(m))`` binds a fresh map — the old
    # nil-map state must not transfer, or the write reports a panic.
    source = (
        "package demo\n"
        "func Put() int {\n"
        "    var m map[string]int\n"
        "    m = make(map[string]int, len(m))\n"
        "    m[\"a\"] = 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "write_to_nil_map") == []


def test_field_site_survives_nonnil_root_reseat() -> None:
    # ``p.err`` pairs the open result with a field — reseating
    # non-nil ``p`` must not read ``p``'s non-nil as ``p.err``'s.
    flow = _go(
        "type T struct{ err error }\n"
        "p := new(T)\n"
        'f, p.err := os.Open("p")\n'
        "p = new(T)\n"
        "return 0"
    )
    assert any(
        issue.category == "resource_leak" and issue.subject == "f"
        for issue in flow.issues
    )


def test_shadowed_err_site_survives_scope_exit() -> None:
    # The inner ``err`` pairs the open; leaving the block restores the
    # outer non-nil ``err`` — the pairing must be blanked, not read as
    # the outer variable's proven state.
    flow = _go(
        'err := errors.New("x")\n'
        "{\n"
        '    f, err := os.Open("p")\n'
        "}\n"
        "return 0"
    )
    assert any(
        issue.category == "resource_leak" and issue.subject == "f"
        for issue in flow.issues
    )


def test_grouped_multi_name_var_zero_values_keep_each_type() -> None:
    flow = _go(
        "var (\n"
        "p, q *int\n"
        "r = 1\n"
        ")\n"
        "_ = p\n"
        "_ = r\n"
        "return *q"
    )
    assert any(
        issue.category == "uninitialized_use" and issue.subject == "q"
        for issue in flow.issues
    )


def test_multi_name_var_initializer_escape_reaches_outer_environment() -> None:
    # The assignment-like mention hands the open handle off during initializer
    # evaluation. Forgetting that transfer only in the per-binding scratch
    # would leave a false leak on the outer name.
    flow = _go(
        'f, err := os.Open("p")\n'
        "if err != nil { return 0 }\n"
        "var g, x = f, 1\n"
        "_ = g\n"
        "_ = x\n"
        "return 0"
    )
    assert not any(issue.category == "resource_leak" for issue in flow.issues)


def test_multi_name_var_string_literal_does_not_transfer_file_ownership() -> None:
    # ``"f"`` is only string data: it must not count as a bare mention that
    # hands the open handle owned by variable ``f`` to another owner.
    flow = _go(
        'f, err := os.Open("p")\n'
        "if err != nil { return 0 }\n"
        'var g, x = "f", 1\n'
        "_ = g\n"
        "_ = x\n"
        "return 0"
    )
    assert any(
        issue.category == "resource_leak" and issue.subject == "f"
        for issue in flow.issues
    )


def test_multi_name_var_exact_slice_aliases_keep_equal_length() -> None:
    # Both new bindings copy the same outer slice, so they remain equal-length
    # aliases of one another even though the outer name is shadowed.
    facts = _facts(
        "s := []int{1}\n"
        "i := 0\n"
        "if i < len(s) {\n"
        "var s, t = s, s\n"
        "return t[i]\n"
        "}\n"
        "return 0",
        "t[i]",
    )
    assert ("i", "t") in facts.lt_len


def test_double_labeled_grouped_var_specs_stay_source_ordered() -> None:
    # Valid Go: both forward gotos land directly on their labels, then fall
    # through the declarations; neither jumps over the bindings.
    facts = _facts(
        "if n == 0 { goto Outer }\n"
        "if n == 1 { goto Inner }\n"
        "Outer: Inner: var (\n"
        "d = 1\n"
        "x = 1/d\n"
        ")\n"
        "return x",
        "x",
    )
    assert facts.consts["x"] == 1


def test_multi_name_var_distinct_initializer_does_not_alias_new_shadow() -> None:
    # ``t`` copies the outer slice, while the new ``s`` is empty. Their names
    # collide after shadowing, but the objects are different lengths.
    facts = _facts(
        "s := []int{1}\n"
        "i := 0\n"
        "if i < len(s) {\n"
        "var s, t = []int{}, s\n"
        "if i < len(t) {\n"
        "return s[i]\n"
        "}\n"
        "return 0\n"
        "}\n"
        "return 0",
        "s[i]",
    )
    assert ("i", "s") not in facts.lt_len


def test_comment_quote_does_not_hide_file_ownership_transfer() -> None:
    flow = _go(
        'f, err := os.Open("p")\n'
        "if err != nil { return 0 }\n"
        "takeOwnership(/* caller's file */ f)\n"
        "return 0"
    )
    assert not any(
        issue.category == "resource_leak" and issue.subject == "f"
        for issue in flow.issues
    )


def test_line_comment_newline_preserves_slice_colon() -> None:
    source = (
        "package demo\n"
        "func First() int {\n"
        "    var buf []int\n"
        "    x := buf[// bound\n"
        "        :1]\n"
        "    return x[0]\n"
        "}\n"
    )
    assert _transition_messages(source, "uninitialized_use")


def test_constant_numeric_edge_forms_stay_resolved() -> None:
    facts = _facts(
        "d := int(2.)\nreturn 10 / d",
        "10 / d",
    )
    assert facts.consts["d"] == 2

    trailing = _facts(
        "d := int(2,)\nreturn 10 / d",
        "10 / d",
    )
    assert trailing.consts["d"] == 2


def test_unicode_constant_name_resolves_in_expression() -> None:
    facts = _facts(
        "const 幅 = 2\nd := 幅 + 1\nreturn 12 / d",
        "12 / d",
    )
    assert facts.consts["d"] == 3


def test_deep_constant_expression_stays_unknown_without_losing_analysis() -> None:
    depth = 5000
    expression = "1" + "+(1" * depth + ")" * depth
    flow = _go(f"d := int({expression})\nreturn 1 / d")
    facts = flow.facts_for_expression("1 / d")
    assert facts is not None
    assert "d" not in facts.consts
    assert "d" not in facts.nonzero


def test_go_bitwise_precedence_is_not_python_precedence() -> None:
    facts = _facts("d := 2 + 'a' & 4 - 2\nreturn 1 / d", "1 / d")
    assert facts.consts["d"] == 0


def test_rune_literal_arithmetic_keeps_zero_constant() -> None:
    facts = _facts("d := '0' - 48\nreturn 1 / d", "1 / d")
    assert facts.consts["d"] == 0


def test_parenthesized_channel_copy_keeps_closed_state() -> None:
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    {\n"
        "        var ch, out = (ch), ch\n"
        "        ch <- 1\n"
        "    }\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")


def test_inner_stacked_label_goto_path_is_not_dropped() -> None:
    # Valid Go: ``Outer`` is used by the backward goto, while the only path
    # that first reaches the declarations is the forward ``goto Inner``.
    facts = _facts(
        "d := 0\n"
        "if n == 0 { goto Inner }\n"
        "d = 1\n"
        "return 0\n"
        "Outer: Inner: var (\n"
        "x = 1/d\n"
        ")\n"
        "if n == 2 { goto Outer }\n"
        "return x",
        "x",
        param_names={"n"},
    )
    assert facts.consts["d"] == 0


def test_shadowed_slice_alias_does_not_share_outer_length_with_new_slice() -> None:
    facts = _facts(
        "s := []int{1}\n"
        "{\n"
        "var s, t = s[:0], s\n"
        "return len(t) / len(s)\n"
        "}\n"
        "return 0",
        "len(t) / len(s)",
    )
    assert "len(t)" in facts.nonzero
    assert "len(s)" not in facts.nonzero
    assert "s" not in facts.len_ge


def test_multi_name_var_spec_initializers_read_outer_bindings() -> None:
    # One VarSpec's bindings enter scope only after its initializer list:
    # ``1/d`` reads the outer zero-valued ``d``, so the result must not be
    # folded through the new ``d = 1`` binding. Separate grouped specs are
    # sequential and do see the earlier new binding.
    same_spec = _facts(
        "d := 0\n{\nvar d, x = 1, 1/d\nreturn x\n}\nreturn 0", "x"
    )
    assert "x" not in same_spec.nonzero
    assert "x" not in same_spec.consts

    separate_specs = _facts(
        "d := 0\n{\nvar (\nd = 1\nx = 1/d\n)\nreturn x\n}\nreturn 0", "x"
    )
    assert "x" in separate_specs.nonzero
    assert separate_specs.consts["x"] == 1


def test_var_self_reference_drops_outer_facts() -> None:
    # ``var d = d - 1`` shadows the outer ``d`` — its nonzero/consts
    # facts must not leak into the inner binding.
    facts = _facts(
        "d := 1\n{ var d = d - 1; return 4 / d }\nreturn 0",
        "4 / d",
    )
    assert "d" not in facts.nonzero
    assert "d" not in facts.consts


def test_map_index_with_colon_key_is_not_a_reslice() -> None:
    # ``m["a:b"]`` is a map index whose key contains a colon — the
    # reslice propagation must not fire, so ``p`` does not inherit
    # the map's non-nil state.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "if m == nil {\n    return 0\n}\np := m[\"a:b\"]\nreturn p", "go"
    )
    assert flow is not None
    facts = flow.facts_for_expression("p")
    assert facts is not None
    assert "p" not in facts.nonnil


def test_function_named_channel_is_not_a_chan_cast() -> None:
    # ``channel(ch)`` is an ordinary call — its result must not carry
    # ``ch``'s closed state, so the send below stays unreported.
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    out := channel(ch)\n"
        "    out <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel") == []



def test_parenthesized_chan_cast_keeps_closed_state() -> None:
    # ``(chan int)(ch)`` / ``chan int(ch)`` convert the same channel —
    # the closed state must survive even though ``_norm`` erased the
    # whitespace between the type and the argument.
    source = (
        "package demo\n"
        "func Push() int {\n"
        "    ch := make(chan int)\n"
        "    close(ch)\n"
        "    sendCh := (chan int)(ch)\n"
        "    sendCh <- 1\n"
        "    return 0\n"
        "}\n"
    )
    assert _transition_messages(source, "send_on_closed_channel")



def test_reslice_index_result_is_not_a_reslice() -> None:
    # ``slots[:1][0]`` is an element read off a reslice — the element
    # must not inherit the slice's non-nil state.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "if slots == nil {\n    return 0\n}\np := slots[:1][0]\nreturn p", "go"
    )
    assert flow is not None
    facts = flow.facts_for_expression("p")
    assert facts is not None
    assert "p" not in facts.nonnil


def test_reslice_with_indexed_bound_propagates_nonnil() -> None:
    # ``s[:bounds[0]]`` is a reslice whose bound is an index expression —
    # the result keeps the source's nil state.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "if s == nil {\n    return 0\n}\n"
        "part := s[:bounds[0]]\n"
        "return part[0]",
        "go",
    )
    assert flow is not None
    facts = flow.facts_for_expression("part[0]")
    assert facts is not None
    assert "part" in facts.nonnil


def test_map_key_with_slice_expression_is_not_a_reslice() -> None:
    # ``m[string(key[:])]`` — the colon sits inside a nested call, so the
    # expression is a map index, not a reslice of ``m``.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "if m == nil {\n    return 0\n}\n"
        "p := m[string(key[:])]\n"
        "return *p",
        "go",
    )
    assert flow is not None
    facts = flow.facts_for_expression("*p")
    assert facts is not None
    assert "p" not in facts.nonnil


def test_map_key_with_composite_literal_is_not_a_reslice() -> None:
    # ``m[Point{X: v}]`` — the colon belongs to the composite literal's
    # field, so the expression is a map index, not a reslice.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "if m == nil {\n    return 0\n}\n"
        "p := m[Point{X: grid[0][0]}]\n"
        "return *p",
        "go",
    )
    assert flow is not None
    facts = flow.facts_for_expression("*p")
    assert facts is not None
    assert "p" not in facts.nonnil


def test_reslice_bound_with_raw_string_brace_propagates_nonnil() -> None:
    # ``s[:len(`{`)]`` — the brace lives inside a backtick raw string, so
    # it is not structure: the bound still makes this a reslice.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "if s == nil {\n    return 0\n}\n"
        "part := s[:len(`{`)]\n"
        "return part[0]",
        "go",
    )
    assert flow is not None
    facts = flow.facts_for_expression("part[0]")
    assert facts is not None
    assert "part" in facts.nonnil


def test_quote_inside_raw_string_does_not_swallow_bracket_join() -> None:
    # ``slots[:f(`"`)][g("h")]`` — the ``"`` inside the backtick raw
    # string must not open a quoted literal: pairing it with the later
    # ``"`` would erase the ``][`` join and fake a plain reslice.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "if slots == nil {\n    return 0\n}\n"
        'p := slots[:f(`"`)][g("h")]\n'
        "return p",
        "go",
    )
    assert flow is not None
    facts = flow.facts_for_expression("p")
    assert facts is not None
    assert "p" not in facts.nonnil


def test_stacked_label_does_not_scope_the_inner_statement() -> None:
    # ``L1: L2: x := 0`` is not a Go block — the declaration lands in
    # the function scope, so its value reaches the division.
    from agent.dataflow_facts import analyze_function

    flow = analyze_function(
        "L1: L2: x := 0\nreturn 1 / x", "go"
    )
    assert flow is not None
    facts = flow.facts_for_expression("1 / x")
    assert facts is not None
    assert facts.consts.get("x") == 0


def test_continue_inside_conditionless_loop_does_not_escape() -> None:
    body = (
        "for _, v := range xs {\n"
        "    for {\n"
        "        if v == 0 {\n"
        "            return 0\n"
        "        }\n"
        "        continue\n"
        "    }\n"
        "}\n"
        "if d == 0 {\n"
        "    return 0\n"
        "}\n"
        "return n / d\n"
    )
    facts = _facts(body, "n / d", param_names={"n", "d", "xs"})
    assert "d" in facts.nonzero


def test_assignment_expression_facts_are_position_specific() -> None:
    from agent import tree_sitter_extract
    from agent.dataflow_facts import analyze_function

    body = """if cond {
    if len(xs) == 0 { return 0 }
    q := total / len(xs)
} else {
    q := total / len(xs)
}
return q
"""
    tree = tree_sitter_extract.extract_statements(body, "go")
    assert tree is not None
    positions = []

    def collect(statements) -> None:
        for statement in statements:
            if statement.kind in {"define", "assign", "var"}:
                for index, value in enumerate(statement.values):
                    if "len(xs)" in value:
                        positions.append((statement.start, index, value))
            collect(statement.init)
            collect(statement.body)
            collect(statement.orelse)
            collect(statement.post)

    collect(tree.statements)
    assert len(positions) == 2
    flow = analyze_function(body, "go")
    assert flow is not None
    guarded = flow.facts_for_assignment_expression(positions[0][2], positions[0][:2])
    unguarded = flow.facts_for_assignment_expression(positions[1][2], positions[1][:2])
    assert guarded is not None and "len(xs)" in guarded.nonzero
    assert unguarded is not None and "len(xs)" not in unguarded.nonzero

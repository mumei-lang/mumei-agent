from __future__ import annotations

from textwrap import indent

import pytest
import z3

from agent.cross_validation_foreign import _infer_foreign_contracts_with_patterns
from agent.cross_validation_z3 import _clause_to_z3
from agent.strategies.foreign_code_strategy import ForeignCodeExtractor, to_mumei_atom


def _ensures(source: str, language: str, name: str = "f") -> str:
    return next(
        atom.ensures for atom in _infer_foreign_contracts_with_patterns(source, language)
        if atom.name == name
    )


@pytest.mark.parametrize(
    ("body", "clause"),
    [
        ("return abs(x)", "result >= 0 && (result == x || result == -x)"),
        ("return abs(-7)", "result >= 0"),
        ("return len(s)", "result >= 0"),
        ("return len(get_sequence())", "result >= 0"),
        ("return x * x", "result >= 0"),
        ("return x ** 2", "result >= 0"),
        ("return x ** 2 if ok else len(s)", "result >= 0"),
        ("return min(x, y)", "result <= x && result <= y && (result == x || result == y)"),
        ("return max(x, y)", "result >= x && result >= y && (result == x || result == y)"),
        ("if x <= y:\n    return x\nreturn y", "result <= x && result <= y && (result == x || result == y)"),
        ("return x if x >= y else y", "result >= x && result >= y && (result == x || result == y)"),
        ("if x < 0:\n    return -x\nreturn x", "result >= 0 && (result == x || result == -x)"),
        ("if x < 5:\n    return 5\nreturn x", "result >= 5"),
        ("if x >= 10:\n    return 10\nreturn x", "result <= 10"),
        ("if x < -3:\n    return -3\nif x > 8:\n    return 8\nreturn x", "-3 <= result && result <= 8"),
        ("if x > 2:\n    return 2\nif x < 2:\n    return 2\nreturn x", "2 <= result && result <= 2"),
        ("if ok:\n    return 4\nreturn 4", "result == 4"),
        ("if ok:\n    return -5\nelif x:\n    return 3\nelse:\n    return 7", "-5 <= result && result <= 7"),
        ("if ok:\n    if x:\n        return 8\nreturn -1", "-1 <= result && result <= 8"),
        ("return -2 if ok else 1", "-2 <= result && result <= 1"),
        ("return 3 if ok else 3", "result == 3"),
        ("return x + y", "result == x + y"),
    ],
)
def test_python_patterns(body: str, clause: str) -> None:
    source = "def f(x: int, y: int, s: str, ok: bool) -> int:\n" + indent(body, "    ")
    assert _ensures(source, "python") == clause
    spec, = ForeignCodeExtractor().extract_python(source)
    assert spec.postconditions == [clause]
    assert f"ensures: {clause};" in to_mumei_atom(spec)


def test_async_python_clamp_lowers_as_a_closed_integer_range() -> None:
    source = "async def f(x: int, /) -> 'int':\n    if x < -3:\n        return -3\n    return x"
    clause = _ensures(source, "python")
    assert clause == "result >= -3"
    spec, = ForeignCodeExtractor().extract_python(source)
    assert f"ensures: {clause};" in to_mumei_atom(spec)
    result = z3.Int("result")
    constraints, warnings = _clause_to_z3(clause, {"result": result, "x": z3.Int("x")})
    assert not warnings
    solver = z3.Solver()
    solver.add(*constraints, result < -3)
    assert solver.check() == z3.unsat


def test_nested_generator_does_not_mark_outer_python_function_as_generator() -> None:
    source = "async def f():\n    async def inner():\n        yield 10\n    return 4"
    assert _ensures(source, "python") == "result == 4"


@pytest.mark.parametrize("expression", ["result", "result + 1", "result(x)"])
def test_python_result_name_cannot_bind_to_contract_return_variable(expression: str) -> None:
    source = f"def f(x: int) -> int:\n    return {expression}"
    assert _ensures(source, "python") == "true"
    spec, = ForeignCodeExtractor().extract_python(source)
    assert spec.postconditions == []


def test_python_relational_clause_references_declared_keyword_and_positional_parameters() -> None:
    source = "def f(a: int, /, *, b: int) -> int: return min(a, b)"
    atom, = _infer_foreign_contracts_with_patterns(source, "python")
    spec, = ForeignCodeExtractor().extract_python(source)
    assert [param.name for param in atom.params] == list(spec.params) == ["a", "b"]
    assert atom.ensures == "result <= a && result <= b && (result == a || result == b)"
    assert spec.postconditions == [atom.ensures]
    assert "atom f(a: i64, b: i64)" in to_mumei_atom(spec)


@pytest.mark.parametrize("expression", ["[x for x in items]", "{x for x in items}", "{x: x for x in items}", "(x for x in items)"])
def test_python_comprehension_target_does_not_rebind_parameter(expression: str) -> None:
    source = f"def f(x: int, items):\n    values = {expression}\n    return x"
    assert _ensures(source, "python") == "result == x"


@pytest.mark.parametrize(
    "source",
    [
        "@decorate\ndef f(x: int): return x",
        "def f(call: int): return min(call, call)",
        "def f(x: int):\n    match (1,):\n        case (x,): pass\n    return x",
        "def f(x: int):\n    match (1,):\n        case [*x]: pass\n    return x",
        "def f(x: int):\n    match {}:\n        case {**x}: pass\n    return x",
        "def f(x: int, items):\n    values = [(x := y) for y in items]\n    return x",
        "def f(*items): return items",
        "def f(**options): return options",
        "def f(x: int):\n    def x(): pass\n    return x",
        "def f(x: int) -> 'str': return len(x)",
        "def f() -> int: return False",
        "def f() -> int: return -9223372036854775808",
        "def f(x: bool): return -9223372036854775808 if x else 1",
        "def f(x: int):\n    if x < 0:\n        return -x",
        "def f(x: int):\n    if x < 0:\n        return x\n    return -x",
        "def f(x: int):\n    if x < 0:\n        return -x\n    if x > 3:\n        return -9\n    return x",
        "def f(x: int):\n    x = -4\n    return x * x",
        "def f(x: int):\n    if (x := -1) < 0:\n        return -x\n    return x",
        "def f(x: int):\n    yield 1\n    return abs(x)",
        "def f(x: int) -> str:\n    return abs(x)",
        "def f(x: int) -> bool:\n    return abs(x)",
        "def f(x: complex):\n    return x ** 2",
        "def f(x):\n    return abs(x)",
        "def f(x):\n    return abs(unknown(x))",
        "def f(x: int, abs):\n    return abs(x)",
        "def abs(x): return -100\ndef f(x: int): return abs(x)",
        "from lib import *\ndef f(x): return len(x)",
        "def f(x):\n    len = get_length_function()\n    return len(x)",
        "def f(x: int):\n    if x < 5:\n        return 5\n    if x > 1:\n        return 1\n    return x",
        "def f(x):\n    if x:\n        return\n    return 1",
        "def f(x):\n    if x:\n        return False\n    return 1",
        "def f(x):\n    if x:\n        return x // 2\n    return 1",
        "def f(x):\n    if x:\n        do_side_effect()\n        return 3\n    return 1",
        "def f(x: int):\n    return len(x) if hook() else 0",
        "def f(x):\n    try:\n        return 1\n    finally:\n        return -10",
    ],
)
def test_python_incomplete_or_unsupported_paths(source: str) -> None:
    assert _ensures(source, "python") == "true"
    spec = next(spec for spec in ForeignCodeExtractor().extract_python(source) if spec.function_name == "f")
    assert spec.postconditions == []


@pytest.mark.parametrize(
    ("language", "source", "clause"),
    [
        ("go", "package p\nfunc f(x int) int { if x < 0 { return -8 }; return 3 }", "-8 <= result && result <= 3"),
        ("go", "package p\nfunc f(a, b int) int { if a <= b { return a }; return b }", "result <= a && result <= b && (result == a || result == b)"),
        ("go", "package p\nfunc f(x int) int { if x < 0 { return 0 }; if x > 9 { return 9 }; return x }", "0 <= result && result <= 9"),
        ("go", "package p\nfunc f(x bool) uint32 { if x { return unknown() }; return 0 }", "result >= 0"),
        ("go", "package p\nfunc f(x bool) int { if x { return 4 } else { return 4 } }", "result == 4"),
        ("rust", "fn f(x: i64) -> i64 { if x < 0 { return -8; } 3 }", "-8 <= result && result <= 3"),
        ("rust", "fn f(x: i64) -> i64 { if x < 0 { -8 } else { 3 } }", "-8 <= result && result <= 3"),
        ("rust", "fn f(a: i64, b: i64) -> i64 { if a > b { return a; } b }", "result >= a && result >= b && (result == a || result == b)"),
        ("rust", "fn f(x: i64) -> i64 { if x < 0 { return 0; } x }", "result >= 0"),
        ("rust", "fn f() -> u64 { unknown() }", "result >= 0"),
        ("rust", "fn f(x: &[u8]) -> usize { x.len() }", "result >= 0"),
        ("typescript", "function f(x: boolean): number { if (x) return -8; else return 3; }", "-8 <= result && result <= 3"),
        ("typescript", "function f(x: boolean): number { if (x) return 0; else return 9007199254740991; }", "0 <= result && result <= 9007199254740991"),
        ("typescript", "const f = (x: boolean): number => { if (x) { return 5; } return 2; };", "2 <= result && result <= 5"),
        ("solidity", "contract C { function f(int256 x) pure public returns (int256) { if (x < 0) return -8; return 3; } }", "-8 <= result && result <= 3"),
        ("solidity", "contract C { function f(int256 x) pure public returns (int256) { if (x > 3) return 3; return x; } }", "result <= 3"),
        ("solidity", "contract C { function f() public returns (uint256) { return unknown(); } }", "result >= 0"),
    ],
)
def test_foreign_patterns(language: str, source: str, clause: str) -> None:
    assert _ensures(source, language) == clause
    spec, = ForeignCodeExtractor().extract(source, language)
    assert spec.postconditions == [clause]
    assert f"ensures: {clause};" in to_mumei_atom(spec)


@pytest.mark.parametrize(
    ("language", "source"),
    [
        ("go", "package p\nfunc f(x int) int { inc(&x); return x }"),
        ("go", "package p\nfunc f(x int) int { func(){x++}(); return x }"),
        ("go", "package p\nfunc f() (r int) { defer func(){r=2}(); return 1 }"),
        ("go", "package p\nfunc f(x int8) int8 { return x + 1 }"),
        ("rust", "fn f(mut x: i64) -> i64 { inc(&mut x); x }"),
        ("rust", "fn f(x: i64) -> i64 { x;\n choose! { 1 }\n }"),
        ("rust", "fn f(x: i8) -> i8 { -x }"),
        ("rust", "fn f(x: i64) -> i64 { x +\n    2 }"),
        ("rust", "fn f(x: i64) -> i64 { unsafe { x } }"),
        ("rust", "fn f(x: &i64) -> i64 { *x }"),
        ("rust", "fn f(x: &i64) -> i64 { return (*x); }"),
        ("typescript", "function f(x: number): number { function update(){x++;} update(); return x; }"),
        ("typescript", "function f(x: number): number { return x + 1; }"),
        ("typescript", "function f(): number { return 1 << 31; }"),
        ("typescript", "function f(x: boolean) { if (x) return 0; else return 9007199254740993; }"),
        ("typescript", "function f(x: boolean) { if (x) return -9007199254740993; else return 0; }"),
        ("solidity", "contract C { function f(int x) public returns (int) { assembly { x := 1 } return x; } }"),
        ("solidity", "contract C { function f() public returns (uint) { assembly { return(0, 32) } } }"),
        ("go", "package p\nfunc f(x int) int { if x < 0 { return -x }; return x }"),
        ("go", "package p\nfunc f(x int) int { x += 1; if x < 0 { return 0 }; return x }"),
        ("go", "package p\nfunc f(x int) int { x++; return x }"),
        ("go", "package p\ntype int = float64\nfunc f(a, b int) int { if a < b { return a }; return b }"),
        ("go", "package p\nfunc f(x bool) (uint64, error) { if x { return 4, nil }; return 2, nil }"),
        ("go", "package p\nfunc f(x int) string { if x < 0 { return \"a\" }; return \"b\" }"),
        ("go", "package p\nfunc len(x []int) int { return -5 }; func f(x []int) int { return len(x) }"),
        ("rust", "fn f(x: i64) -> i64 { if x < 0 { return -x; } x }"),
        ("rust", "fn f(x: bool) -> i64 { if x { return 0; } unknown() }"),
        ("rust", "fn f(x: bool) -> i64 { if x { 1 } else { 2 }; }"),
        ("rust", "type u64 = f64; fn f() -> u64 { unknown() }"),
        ("rust", "fn f(mut x: i64) -> i64 {\n    x += 1;\n    x\n}"),
        ("typescript", "function f(x: number, y: number): number { if (x < y) return x; return y; }"),
        ("typescript", "function f(x: boolean) { if (x) return 1; }"),
        ("typescript", "function f(x: number): number { x += 1; return x; }"),
        ("typescript", "function f(x: boolean): number | undefined { if (x) return 1; return; }"),
        ("typescript", "function f(x: boolean): boolean { if (x) return true; return false; }"),
        ("typescript", "function f(x: boolean): void { if (x) return; }"),
        ("solidity", "contract C { function f(int256 x) public returns (int256) { if (x < 0) return -x; return x; } }"),
        ("solidity", "contract C { function f(bool x) public returns (bool) { if (x) return true; return false; } }"),
        ("solidity", "contract C { function f(int256 x) public custom returns (int256) { if (x < 0) return -1; return 2; } }"),
        ("solidity", "contract C { function f(int256 x) public custom returns (int256) { return x; } }"),
        ("solidity", "contract C { function f(int256 x) public returns (int256) { x += 2; return x; } }"),
    ],
)
def test_foreign_incomplete_or_unsupported_paths(language: str, source: str) -> None:
    assert _ensures(source, language) == "true"
    spec = next(spec for spec in ForeignCodeExtractor().extract(source, language) if spec.function_name == "f")
    assert spec.postconditions == []


def test_authored_postcondition_takes_precedence() -> None:
    source = 'def f(x: int):\n    """Ensures: result == 0 or result == 1"""\n    return 0 if x else 1'
    spec, = ForeignCodeExtractor().extract_python(source)
    assert spec.postconditions == ["result == 0 or result == 1"]


@pytest.mark.parametrize("use_tree_sitter", [True, False])
def test_go_authored_postcondition_takes_precedence(monkeypatch, use_tree_sitter: bool) -> None:
    if not use_tree_sitter:
        monkeypatch.setattr("agent.strategies.foreign_code_strategy._extract_go_with_tree_sitter", lambda _: None)
    source = "package p\n// Ensures: result >= -1\nfunc f() int { return 2 }"
    spec, = ForeignCodeExtractor().extract_go(source)
    assert spec.postconditions == ["result >= -1"]


@pytest.mark.parametrize("use_tree_sitter", [True, False])
def test_duplicate_go_methods_preserve_their_own_signatures(monkeypatch, use_tree_sitter: bool) -> None:
    if not use_tree_sitter:
        monkeypatch.setattr("agent.strategies.foreign_code_strategy._extract_go_with_tree_sitter", lambda _: None)
    source = """
package p
type First struct{}
type Second struct{}
func (self *First) f(étiquette, état string) {}
func (b *Second) f(self, s string) int { return 42 }
"""
    first, second = ForeignCodeExtractor().extract_go(source)
    assert first.params == {"self": "i64", "étiquette": "Str", "état": "Str"}
    assert second.params == {"b": "i64", "self": "Str", "s": "Str"}
    assert [first.return_type, second.return_type] == ["()", "i64"]
    assert first.postconditions == second.postconditions == []


@pytest.mark.parametrize("use_tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("signature", "first_type", "clause"),
    [
        ("enabled bool", "bool", "result == enabled"),
        ("enabled bool, enabled_ string", "bool", "true"),
        ("enabled_ string, enabled bool", "Str", "true"),
    ],
)
def test_go_parameter_type_collision_fails_closed(
    monkeypatch, use_tree_sitter: bool, signature: str, first_type: str, clause: str,
) -> None:
    if not use_tree_sitter:
        monkeypatch.setattr("agent.cross_validation_foreign._infer_go_contracts_tree_sitter", lambda _: None)
        monkeypatch.setattr("agent.strategies.foreign_code_strategy._extract_go_with_tree_sitter", lambda _: None)
    source = f"package p\nfunc f({signature}) bool {{ return enabled }}"
    atom, = _infer_foreign_contracts_with_patterns(source, "go")
    spec, = ForeignCodeExtractor().extract_go(source)
    assert [(param.name, param.type) for param in atom.params] == [("enabled", first_type)]
    assert spec.params == {"enabled": first_type}
    assert atom.ensures == clause
    assert spec.postconditions == ([] if clause == "true" else [clause])


def test_existing_postcondition_is_not_duplicated() -> None:
    source = "/** @ensures result == 3 */\nfunction f(): number { return 3; }"
    spec, = ForeignCodeExtractor().extract_typescript(source)
    assert spec.postconditions == ["result == 3"]


def test_identical_method_names_do_not_share_clauses() -> None:
    source = """
    contract A { function f() public pure returns (int) { return 1; } }
    contract B { function f() public pure returns (int) { return 2; } }
    """
    specs = ForeignCodeExtractor().extract_solidity(source)
    assert [spec.postconditions for spec in specs] == [[], []]


@pytest.mark.parametrize("language", ["go", "python", "rust", "solidity", "typescript"])
def test_empty_source(language: str) -> None:
    assert _infer_foreign_contracts_with_patterns("", language) == []
    assert ForeignCodeExtractor().extract("", language) == []

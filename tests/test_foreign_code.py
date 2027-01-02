"""Tests for foreign-code contract extraction and verification."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

from agent import mcp_server
from agent.strategies.foreign_code_strategy import (
    ForeignCodeExtractor,
    ForeignCodeSpec,
    ForeignCodeVerifier,
    main as foreign_code_main,
    build_parser,
    to_mumei_atom,
)
from agent.adoption_edge_patterns import scan_python_source, scan_source
from agent.strategies.foreign_code_strategy_helpers import (
    _detect_python_safety_issues,
    _detect_safety_issues,
    _detect_solidity_contract_issues,
    _python_split_index_issues,
    build_solidity_access_control_proof_certificate,
    build_solidity_cei_proof_certificate,
    build_solidity_guard_trace_proof_certificate,
    extract_solidity_access_control_atoms,
    extract_solidity_cei_atoms,
)
from agent.cross_validation import validate_foreign_code
from agent.config import AgentConfig
from agent.strategies.foreign_code_strategy import _handled_pattern_coverage_rows, _production_coverage_rows, _source_has_function_declarations


FIXTURES = Path(__file__).parent / "fixtures"


def _payload(raw: str) -> dict:
    assert isinstance(raw, str)
    return json.loads(raw)


def test_extract_python_function_contracts_from_ast_docstrings() -> None:
    source = (FIXTURES / "sample_python.py").read_text(encoding="utf-8")

    specs = ForeignCodeExtractor().extract_python(source)

    assert [spec.function_name for spec in specs] == ["safe_divide", "is_positive"]
    assert specs[0].params == {"a": "i64", "b": "i64"}
    assert specs[0].return_type == "i64"
    assert specs[0].preconditions == ["b != 0"]
    assert specs[0].postconditions == ["result * b == a"]
    assert specs[1].return_type == "bool"
    assert specs[1].postconditions == ["result == (x > 0)"]


def test_extract_python_skips_type_checking_only_functions() -> None:
    source = (
        "import typing\n"
        "if typing.TYPE_CHECKING:\n"
        "    from typing import Protocol\n"
        "    class BaseHTTPConnection(Protocol):\n"
        "        def connect(self) -> None:\n"
        "            return None\n"
        "        def is_closed(self) -> bool:\n"
        "            return True\n"
        "else:\n"
        "    def runtime_else():\n"
        "        return 2\n"
        "def runtime():\n"
        "    return 3\n"
    )

    specs = ForeignCodeExtractor().extract_python(source)

    assert sorted(spec.function_name for spec in specs) == ["runtime", "runtime_else"]


def test_extract_python_type_checking_only_module_has_no_specs() -> None:
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    class ProtocolLike:\n"
        "        def connect(self):\n"
        "            return None\n"
    )

    assert ForeignCodeExtractor().extract_python(source) == []


def test_type_checking_boolean_or_runtime_branch_not_skipped() -> None:
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING or DEBUG:\n"
        "    def sometimes_runtime():\n"
        "        return 1\n"
    )

    assert [spec.function_name for spec in ForeignCodeExtractor().extract_python(source)] == ["sometimes_runtime"]


def test_type_checking_else_branch_is_runtime() -> None:
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    def typing_only():\n"
        "        return 1\n"
        "else:\n"
        "    def runtime_impl():\n"
        "        return 2\n"
    )

    assert [spec.function_name for spec in ForeignCodeExtractor().extract_python(source)] == ["runtime_impl"]


def test_source_has_function_declarations_ignores_type_checking_only_python() -> None:
    source = (
        "import typing\n"
        "if typing.TYPE_CHECKING:\n"
        "    class ProtocolLike:\n"
        "        def connect(self):\n"
        "            return None\n"
    )

    assert _source_has_function_declarations(source, "python") is False


def test_source_has_function_declarations_keeps_runtime_sibling() -> None:
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    def typing_only():\n"
        "        return 1\n"
        "def runtime():\n"
        "    return 2\n"
    )

    assert _source_has_function_declarations(source, "python") is True


def test_extract_typescript_function_contracts_from_jsdoc() -> None:
    source = (FIXTURES / "sample_typescript.ts").read_text(encoding="utf-8")

    specs = ForeignCodeExtractor().extract_typescript(source)

    assert [spec.function_name for spec in specs] == ["addBalances", "hasFunds"]
    assert specs[0].params == {"a": "i64", "b": "i64"}
    assert specs[0].preconditions == ["a >= 0", "b >= 0"]
    assert specs[0].postconditions == ["result == a + b"]
    assert specs[1].return_type == "bool"
    assert specs[1].postconditions == ["result == (balance > 0)"]


def test_extract_rust_function_contracts_from_doc_comments() -> None:
    source = """
/// requires: x >= 0
/// ensures: result >= x
pub fn widen(x: i64) -> i64 {
    x + 1
}
"""

    specs = ForeignCodeExtractor().extract_rust(source)

    assert specs == [
        ForeignCodeSpec(
            function_name="widen",
            params={"x": "i64"},
            return_type="i64",
            preconditions=["x >= 0"],
            postconditions=["result >= x"],
            source_line=4,
        )
    ]


def test_extract_go_generic_function_signature() -> None:
    source = """
package ssz

// SliceRoot computes the root of a slice of hashable objects.
func SliceRoot[T Hashable](slice []T, limit uint64) ([32]byte, error) {
    return [32]byte{}, nil
}
"""

    specs = ForeignCodeExtractor().extract_go(source)

    assert len(specs) == 1
    assert specs[0].function_name == "SliceRoot"
    assert specs[0].params == {"slice": "i64", "limit": "i64"}
    assert specs[0].return_type == "i64"
    assert specs[0].source_line == 5


def test_extract_solidity_function_contracts_from_natspec() -> None:
    source = (FIXTURES / "sample_solidity.sol").read_text(encoding="utf-8")

    specs = ForeignCodeExtractor().extract_solidity(source)

    assert [spec.function_name for spec in specs] == ["safeDivide", "add"]
    assert specs[0].params == {"a": "u64", "b": "u64"}
    assert specs[0].preconditions == ["b != 0"]
    assert specs[0].postconditions == ["result * b == a"]
    assert specs[1].function_name == "add"
    assert specs[1].postconditions == ["result == a + b"]


def test_verifier_reports_solidity_uint256_overflow_counterexample() -> None:
    from agent.audit_reporting import _verification_issue_strings

    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    result = ForeignCodeVerifier(mumei_client=mumei).verify(
        "function add(uint256 a, uint256 b) public pure returns (uint256) {\n"
        "    return a + b;\n"
        "}\n",
        "solidity",
    )

    assert result["success"] is False
    assert result["counterexample"] == {
        "a": 2**256 - 1,
        "b": 1,
    }
    violations = _verification_issue_strings(result)
    assert any("can overflow `a + b`" in violation for violation in violations)
    assert any("uint256 bounds contract" in violation for violation in violations)


def test_solidity_overflow_ignores_method_call_receiver() -> None:
    """`result + SafeCast.toUint(...)` must not model `SafeCast` as uint256 (#281)."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    expr = "result + SafeCast.toUint(unsignedRoundsUp(rounding) && result * result < a)"
    issues = _issues_for_expression("sqrt", expr, "Solidity")
    assert not any("can overflow" in issue.message for issue in issues)
    assert all("SafeCast" not in issue.message for issue in issues)

    # A genuine two-variable addition is still flagged.
    real = _issues_for_expression("add", "a + b", "Solidity")
    assert any("can overflow `a + b`" in issue.message for issue in real)


def test_solidity_nonzero_constant_divisor_not_flagged() -> None:
    """A non-zero `constant` divisor (e.g. curve order N) can't be zero (#296)."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = _issues_for_expression(
        "verifySolidity",
        "(x % N) == r",
        "Solidity",
        known_constants={"N": 0xFFFFFFFF00000000},
    )
    assert not any("divide by" in issue.message for issue in issues)

    # Unknown divisor is still flagged.
    unknown = _issues_for_expression("f", "a % b", "Solidity")
    assert any("divide by `b`" in issue.message for issue in unknown)


def test_solidity_constant_index_pins_value_keeps_upper_bound() -> None:
    """A `constant` index (EVM_TREE_RADIX=16) is pinned to 16, not modeled as -1,
    but the upper-bound check is preserved (#296, PR #299)."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = [
        issue
        for issue in _issues_for_expression(
            "tryTraverse",
            "decoded[EVM_TREE_RADIX]",
            "Solidity",
            known_constants={"EVM_TREE_RADIX": 16},
        )
        if "can index" in issue.message
    ]
    assert len(issues) == 1
    issue = issues[0]
    # No impossible negative index; the constant value is used instead.
    assert issue.counterexample["EVM_TREE_RADIX"] == 16
    # The redundant `>= 0` contract is dropped; the real upper bound stays.
    assert issue.required_contracts == ("EVM_TREE_RADIX < len_decoded",)

    # Unknown index is still flagged with both bounds.
    unknown = _issues_for_expression("f", "decoded[i]", "Solidity")
    idx = [issue for issue in unknown if "can index `decoded[i]`" in issue.message]
    assert idx and idx[0].required_contracts == ("i >= 0", "i < len_decoded")


def test_solidity_declared_constants_parses_hex_and_decimal() -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    source = (
        "uint256 internal constant N =\n"
        "    0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551;\n"
        "uint256 internal constant EVM_TREE_RADIX = 16;\n"
        "uint256 private constant DERIVED = EVM_TREE_RADIX + 1;\n"
    )
    constants = _solidity_declared_constants(source)
    assert constants["N"] != 0
    assert constants["EVM_TREE_RADIX"] == 16
    assert constants["DERIVED"] == 17  # derived constant expressions are resolved


def test_solidity_declared_constants_follows_relative_imports(tmp_path) -> None:
    """Constants declared in an imported sibling file seed the model, so local
    aliases like ``TREE_HEIGHT = POSEIDON_TREE_HEIGHT`` resolve. Found by
    dogfooding zERC20's PoseidonAggregationLib.sol, whose bounds check needs
    constants from PoseidonAggregationConfig.sol."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    config = tmp_path / "PoseidonAggregationConfig.sol"
    config.write_text(
        "uint256 constant POSEIDON_TREE_HEIGHT = 6;\n"
        "uint256 constant POSEIDON_ZERO_HASH_COUNT = POSEIDON_TREE_HEIGHT + 1;\n",
        encoding="utf-8",
    )
    lib = tmp_path / "PoseidonAggregationLib.sol"
    lib.write_text(
        'import {POSEIDON_TREE_HEIGHT, POSEIDON_ZERO_HASH_COUNT} from "./PoseidonAggregationConfig.sol";\n'
        "uint256 private constant TREE_HEIGHT = POSEIDON_TREE_HEIGHT;\n",
        encoding="utf-8",
    )

    constants = _solidity_declared_constants(
        lib.read_text(encoding="utf-8"), source_file=lib
    )
    assert constants["POSEIDON_TREE_HEIGHT"] == 6
    assert constants["POSEIDON_ZERO_HASH_COUNT"] == 7
    assert constants["TREE_HEIGHT"] == 6


def test_solidity_declared_constants_import_cycle_terminates(tmp_path) -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    a = tmp_path / "A.sol"
    b = tmp_path / "B.sol"
    a.write_text('import "./B.sol";\nuint256 constant A_VAL = 1;\n', encoding="utf-8")
    b.write_text('import "./A.sol";\nuint256 constant B_VAL = A_VAL + 1;\n', encoding="utf-8")

    constants = _solidity_declared_constants(
        a.read_text(encoding="utf-8"), source_file=a
    )
    assert constants["A_VAL"] == 1


def test_solidity_declared_constants_transitive_imports(tmp_path) -> None:
    """A -> B -> C: constants in C must resolve when scanning A."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    (tmp_path / "C.sol").write_text(
        "uint256 constant HEIGHT = 6;\n", encoding="utf-8"
    )
    (tmp_path / "B.sol").write_text(
        'import "./C.sol";\nuint256 constant B_VAL = HEIGHT + 1;\n',
        encoding="utf-8",
    )
    a = tmp_path / "A.sol"
    a.write_text(
        'import "./B.sol";\nuint256 constant A_VAL = B_VAL * HEIGHT;\n',
        encoding="utf-8",
    )

    constants = _solidity_declared_constants(
        a.read_text(encoding="utf-8"), source_file=a
    )
    assert constants["HEIGHT"] == 6
    assert constants["B_VAL"] == 7
    assert constants["A_VAL"] == 42


def test_solidity_declared_constants_selective_import_shadowing(tmp_path) -> None:
    """Only the names a selective import lists are bound; a local constant may
    legally reuse an unselected imported-file name and must win."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    (tmp_path / "Config.sol").write_text(
        "uint256 constant LIMIT = 2;\nuint256 constant OTHER = 9;\n",
        encoding="utf-8",
    )
    main = tmp_path / "Main.sol"
    main.write_text(
        'import {OTHER} from "./Config.sol";\n'
        "uint256 constant LIMIT = 10;\n",
        encoding="utf-8",
    )

    constants = _solidity_declared_constants(
        main.read_text(encoding="utf-8"), source_file=main
    )
    assert constants["OTHER"] == 9
    assert constants["LIMIT"] == 10  # local shadows the unselected import


def test_solidity_fixed_array_lengths_are_function_scoped(tmp_path) -> None:
    """A ``uint[10]`` parameter must not mask a same-named ``uint[2]``
    parameter in another function — the unsafe access stays reported."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_safety_issues,
    )

    source = """
uint256 constant LIMIT_IDX = 9;
contract C {
    function f(uint256[10] memory data) public pure returns (uint256) {
        return data[LIMIT_IDX];
    }
    function g(uint256[2] memory data) public pure returns (uint256) {
        return data[LIMIT_IDX];
    }
}
"""
    f = tmp_path / "C.sol"
    f.write_text(source, encoding="utf-8")

    issues = _detect_safety_issues(source, "solidity", source_file=str(f))
    unsafe = [i for i in issues if "can index `data[LIMIT_IDX]`" in i.message]
    # f is safe (9 < 10) and must not be reported; g is unsafe (9 >= 2).
    assert [i.function_name for i in unsafe] == ["g"]


def test_solidity_fixed_array_lengths_overload_scoped(tmp_path) -> None:
    """Overloaded functions sharing a name must get independent array
    lengths — the second overload's length must not mask the first."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_safety_issues,
    )

    source = """
uint256 constant IDX = 9;
contract C {
    function f(uint256[2] memory data) public pure returns (uint256) {
        return data[IDX];
    }
    function f(uint256[10] memory data, bool flag) public pure returns (uint256) {
        return data[IDX];
    }
}
"""
    f = tmp_path / "C.sol"
    f.write_text(source, encoding="utf-8")

    issues = _detect_safety_issues(source, "solidity", source_file=str(f))
    unsafe = [i for i in issues if "can index `data[IDX]`" in i.message]
    # First overload is unsafe (9 >= 2); second is safe (9 < 10).
    assert len(unsafe) == 1
    assert "uint256[2]" not in unsafe[0].message or unsafe[0].function_name == "f"


def test_solidity_imported_contract_members_not_globals(tmp_path) -> None:
    """Constants inside an imported contract are not unqualified globals —
    a same-named parameter must not be pinned to the imported value."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_safety_issues,
        _solidity_declared_constants,
    )

    (tmp_path / "Config.sol").write_text(
        "contract Config { uint256 constant divisor = 1; }\n"
        "uint256 constant FILE_LEVEL = 7;\n",
        encoding="utf-8",
    )
    main = tmp_path / "Main.sol"
    main.write_text(
        'import "./Config.sol";\n'
        "contract Main {\n"
        "    function divide(uint256 x, uint256 divisor) public pure returns (uint256) {\n"
        "        return x / divisor;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    constants = _solidity_declared_constants(
        main.read_text(encoding="utf-8"), source_file=main
    )
    assert constants.get("FILE_LEVEL") == 7
    assert "divisor" not in constants  # contract member, not importable

    issues = _detect_safety_issues(
        main.read_text(encoding="utf-8"), "solidity", source_file=str(main)
    )
    assert any("can divide by `divisor`" in i.message for i in issues)


def test_solidity_repeated_imports_bind_all_aliases(tmp_path) -> None:
    """Importing the same file twice under different aliases binds every
    clause — the second import must reuse the cached result, not be skipped."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    (tmp_path / "Cfg.sol").write_text(
        "uint256 constant X = 5;\n", encoding="utf-8"
    )
    main = tmp_path / "Main.sol"
    main.write_text(
        'import {X as FIRST} from "./Cfg.sol";\n'
        'import {X as SECOND} from "./Cfg.sol";\n',
        encoding="utf-8",
    )

    constants = _solidity_declared_constants(
        main.read_text(encoding="utf-8"), source_file=main
    )
    assert constants["FIRST"] == 5
    assert constants["SECOND"] == 5


def test_solidity_import_cannot_escape_root(tmp_path) -> None:
    """``../`` imports resolving above the entry file's root (nearest .git
    ancestor, else its directory) are ignored — no arbitrary host reads."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    (tmp_path / "outside.sol").write_text(
        "uint256 constant LEAK = 42;\n", encoding="utf-8"
    )
    sub = tmp_path / "proj"
    sub.mkdir()
    main = sub / "Main.sol"
    main.write_text(
        'import "../outside.sol";\nuint256 constant LOCAL = 1;\n',
        encoding="utf-8",
    )

    constants = _solidity_declared_constants(
        main.read_text(encoding="utf-8"), source_file=main
    )
    assert constants["LOCAL"] == 1
    assert "LEAK" not in constants


def test_solidity_import_within_repo_root_allowed(tmp_path) -> None:
    """Inside a git repo, ``../`` imports that stay under the repo root do
    resolve."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _solidity_declared_constants,
    )

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "cfg").mkdir()
    (repo / "cfg" / "C.sol").write_text(
        "uint256 constant VAL = 3;\n", encoding="utf-8"
    )
    sub = repo / "src"
    sub.mkdir()
    main = sub / "Main.sol"
    main.write_text('import "../cfg/C.sol";\n', encoding="utf-8")

    constants = _solidity_declared_constants(
        main.read_text(encoding="utf-8"), source_file=main
    )
    assert constants["VAL"] == 3


def test_go_declared_constants_parses_all_literal_bases_and_skips_expressions() -> None:
    """Go const values may be hex, binary, octal, or have ``_`` separators."""
    from agent.strategies.foreign_code_strategy_helpers import _go_declared_constants

    source = """
const (
    gcmStandardNonceSize = 12
    gcmTagSize = 16
    maxHex = 0x7FFFFFFFFFFFFFFF
    withSep = 1_000_000
    binLit = 0b101
    octLit = 0o777
    derived = 1 << 5
)
"""
    constants = _go_declared_constants(source)
    assert constants["gcmStandardNonceSize"] == 12
    assert constants["gcmTagSize"] == 16
    assert constants["maxHex"] == 0x7FFFFFFFFFFFFFFF
    assert constants["withSep"] == 1_000_000
    assert constants["binLit"] == 0b101
    assert constants["octLit"] == 0o777
    assert constants["derived"] == 32  # constant expression is evaluated


def test_go_declared_constants_ignore_function_local_declarations() -> None:
    """A block-local ``const`` must not be treated as a package constant."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_go_safety_issues,
        _go_declared_constants,
        _go_nonzero_constants,
    )

    source = """package demo

const pkgScale = 100

func Ratio(n, d int, flag bool) int {
    if flag {
        const d = 1
        return n / d
    }
    return n / d
}
"""
    assert _go_declared_constants(source) == {"pkgScale": 100}
    assert "d" not in _go_nonzero_constants(source)
    issues = _detect_go_safety_issues(source)
    assert any("`d`" in issue.message for issue in issues), issues

    # Scope is decided by brace depth, not indentation: an indented package
    # declaration still counts, a column-0 declaration inside a function
    # (or a grouped ``const (...)`` inside one) does not. Braces inside
    # strings / comments must not disturb the depth.
    odd_formatting = """package demo

  const indentedPkg = 7
  const (
      grouped = 3
  )
const s = "{" // } not a block
/* { */

func Ratio(n, d int) int {
const d = 1
const (
    e = 2
)
return n / d
}
"""
    assert _go_declared_constants(odd_formatting) == {
        "indentedPkg": 7,
        "grouped": 3,
    }
    assert {"d", "e"}.isdisjoint(_go_nonzero_constants(odd_formatting))


def test_go_value_type_param_not_flagged_nil() -> None:
    """A Go value-type param (`reflect.Value`) can never be nil (#295)."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_go_safety_issues,
    )

    source = (
        "package rlp\n"
        "func decodeUint(s *Stream, val reflect.Value) error {\n"
        "    return val.Kind()\n"
        "}\n"
    )
    issues = _detect_go_safety_issues(source)
    assert not any("val" in issue.message and "non-nil" in issue.message for issue in issues)


def test_go_pointer_param_still_flagged_nil() -> None:
    """A genuine pointer param must still get a non-nil requirement (#295)."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_go_safety_issues,
    )

    source = "package users\nfunc age(user *User) int { return user.Age }\n"
    issues = _detect_go_safety_issues(source)
    assert any("user" in issue.message and "non-nil" in issue.message for issue in issues)


def test_go_data_receiver_nonnil() -> None:
    """Pointer receivers of internal ``*Data`` container structs are non-nil (#260)."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_go_safety_issues,
    )

    source = (
        "package client\n"
        "type storeData struct { initialized bool }\n"
        "func (d *storeData) isInitialized() bool { return d.initialized }\n"
    )
    issues = _detect_go_safety_issues(source)
    assert not any("d" in issue.message and "non-nil" in issue.message for issue in issues)


def test_go_to_proto_receiver_nonnil() -> None:
    """Pointer receivers with ``ToProto`` JSON/SSZ conversion methods are non-nil (#261)."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_go_safety_issues,
    )

    source = (
        "package builder\n"
        "type ExecPayloadResponseCapella struct { Data struct{} }\n"
        "func (r *ExecPayloadResponseCapella) ToProto() (*X, error) { return r.Data.Method() }\n"
    )
    issues = _detect_go_safety_issues(source)
    assert not any("r" in issue.message and "non-nil" in issue.message for issue in issues)


def test_go_cross_validation_value_param_not_flagged_nil() -> None:
    """The contract-inference path must also skip value types (#295, PR #298)."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = (
        "package rlp\n"
        "func decodeUint(s *Stream, val reflect.Value) bool {\n"
        "    return val.Kind()\n"
        "}\n"
    )
    atoms = _infer_go_contracts(source)
    assert atoms
    assert "val != nil" not in atoms[0].requires
    # A genuine pointer receiver/param is still required to be non-nil.
    ptr = _infer_go_contracts(
        "package users\nfunc age(user *User) bool { return user.Age }\n"
    )
    assert ptr and "user != nil" in ptr[0].requires


def test_go_type_is_nillable_matrix() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _go_type_is_nillable

    for nillable in ("*Stream", "[]byte", "map[string]int", "chan int", "error", "any", "func() int"):
        assert _go_type_is_nillable(nillable), nillable
    for value_type in ("reflect.Value", "time.Time", "int", "uint64", "MyStruct", "big.Int"):
        assert not _go_type_is_nillable(value_type), value_type


def test_solidity_value_param_not_flagged_null() -> None:
    """Solidity `bytes` params are never null; no non-null violation (#295)."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = _issues_for_expression("tryRecover", "signature.length", "Solidity")
    assert not any("non-null" in issue.message for issue in issues)


def test_typescript_null_deref_still_flagged() -> None:
    """TS null/undefined dereference must still be reported (#295 keeps TS)."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = _issues_for_expression("len", "name!.length", "TypeScript")
    assert any("non-null" in issue.message for issue in issues)


def test_typescript_nullable_param_names_classify_optionality_and_types() -> None:
    """Nullable TS parameters are identified by optional markers or null/undefined/any types."""
    from agent.strategies.foreign_code_strategy_helpers import _typescript_nullable_param_names

    source = (
        "export function fn1(a: string, b?: string, c: string | null, d: any): number { return 1; }\n"
        "export const fn2 = (items: number[], maybe: number | undefined) => items.length;\n"
    )
    names = _typescript_nullable_param_names(source)
    assert names["fn1"] == {"b", "c", "d"}
    assert names["fn2"] == {"maybe"}


def test_typescript_safety_skips_non_nullable_array_params() -> None:
    """Well-typed array/object parameters should not trigger false positive null/bounds issues."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = "export function last(items: number[]): number { return items[items.length - 1]; }\n"
    issues = _detect_safety_issues(source, "typescript")
    assert not issues


def test_typescript_safety_ignores_index_bounds() -> None:
    """JS/TS out-of-bounds access returns ``undefined``; do not emit index safety issues."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = "export function at(items: number[], i: number): number { return items[i]; }\n"
    issues = _detect_safety_issues(source, "typescript")
    assert not any("index" in issue.message.lower() for issue in issues)


def test_typescript_safety_skips_local_array_length() -> None:
    """Local arrays returned by helpers like ``takeRight`` are not nullable params."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """const Matchers: FC<MatchersProps> = ({ matchers }) => {
  const rest = takeRight(matchers, matchers.length - 5);
  return rest.length > 0 && rest.map((m) => m);
};
"""
    issues = _detect_safety_issues(source, "typescript")
    assert not any("non-null" in issue.message for issue in issues)


def test_rust_go_overflow_requires_ignore_method_call_receiver() -> None:
    """`a + SomeStruct.method()` must not bound `SomeStruct` as a free integer (#281)."""
    from agent.cross_validation_foreign import (
        _integer_overflow_requires_for_expression,
    )

    reqs = _integer_overflow_requires_for_expression("a + SomeStruct.method()")
    assert reqs == []

    # A genuine two-variable addition still emits overflow bounds.
    real = _integer_overflow_requires_for_expression("a + b")
    assert any("a + b <=" in req for req in real)


def test_rust_const_divisor_not_flagged_cross_language() -> None:
    """A non-zero Rust ``const`` divisor is pinned like a Solidity constant (#296)."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = "const N: i64 = 7;\npub fn modn(a: i64) -> i64 { a % N }\n"
    issues = _detect_safety_issues(source, "rust")
    assert not any("divide by" in issue.message for issue in issues)

    # An unknown divisor is still flagged.
    unknown = _detect_safety_issues(
        "pub fn divide(a: i64, b: i64) -> i64 { a / b }\n", "rust"
    )
    assert any("divide by `b`" in issue.message for issue in unknown)


def test_typescript_const_divisor_not_flagged_cross_language() -> None:
    """A non-zero TypeScript ``const`` divisor is pinned like a Solidity constant (#296)."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = "const K = 5;\nexport function divk(a: number): number { return a / K; }\n"
    issues = _detect_safety_issues(source, "typescript")
    assert not any("divide by" in issue.message for issue in issues)


def test_infer_rust_const_divisor_requires_dropped() -> None:
    """The contract-inference (requires) path also honors Rust ``const`` (#296)."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    atoms = _infer_rust_contracts(
        "const N: i64 = 7;\npub fn modn(a: i64) -> i64 { a % N }\n"
    )
    assert atoms and "N != 0" not in atoms[0].requires
    # Unknown divisor still yields a non-zero requirement.
    unknown = _infer_rust_contracts("pub fn divide(a: i64, b: i64) -> i64 { a / b }\n")
    assert unknown and "b != 0" in unknown[0].requires


def test_value_type_length_not_flagged_null_cross_language() -> None:
    """`.length`/`.len` on a value type is not a null dereference (#295).

    Only TypeScript (where a value may genuinely be null/undefined) keeps the
    contract; Solidity value types and Rust references never do.
    """
    from agent.cross_validation_foreign import _safety_requires_for_expression

    assert _safety_requires_for_expression("signature.length", "solidity") == "true"
    assert _safety_requires_for_expression("v.len()", "rust") == "true"
    # TypeScript still guards a possibly-null receiver.
    ts = _safety_requires_for_expression("name!.length", "typescript")
    assert "name != null" in ts


def test_generic_fallback_null_suppression_is_language_aware() -> None:
    """The regex fallback path (used when tree-sitter is unavailable) also honors
    per-language nullability (#295)."""
    from agent.cross_validation_foreign import (
        _generic_safety_requires_for_expression,
    )

    assert _generic_safety_requires_for_expression("v.len", language="rust") == []
    assert (
        _generic_safety_requires_for_expression("sig.length", language="solidity") == []
    )
    ts = _generic_safety_requires_for_expression("name.length", language="typescript")
    assert "name != null" in ts and "name != undefined" in ts


def test_verifier_reports_solidity_reentrancy_and_access_control_heuristics() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "solidity")

    assert result["success"] is False
    assert any("may be vulnerable to reentrancy" in error for error in result["errors"])
    assert any("Checks-Effects-Interactions" in error for error in result["errors"])
    assert any("no access-control guard" in error for error in result["errors"])
    assert any("withdraw" in error and "reentrancy" in error for error in result["errors"])
    assert any("setOwner" in error and "access-control guard" in error for error in result["errors"])
    assert all("withdrawAll" not in error for error in result["errors"])
    assert all("getBalance" not in error for error in result["errors"])
    assert result["counterexample"]["guard"] == "absent"
    assert result["counterexample"]["reentrancy_trace"] == [
        "externalCall: msg.sender.call{value: amount}(\"\");",
        "stateWrite: balances[msg.sender]",
    ]
    mumei.verify.assert_called_once()


def test_verifier_ignores_go_literals_and_comments_in_safety_heuristics() -> None:
    source = (
        "package demo\n"
        "// http://example.com and/or other notes should not matter\n"
        "func unmarshalText(input []byte) error {\n"
        '    return fmt.Errorf("invalid hex or decimal integer %q", input)\n'
        "}\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "go")

    assert result["success"] is True
    assert all("divide by" not in error for error in result["errors"])
    assert all("overflow" not in error for error in result["errors"])


def test_validate_foreign_code_ignores_go_literals_and_comments_in_safety_requires() -> None:
    result = validate_foreign_code(
        (
            "package demo\n"
            "// http://example.com and/or other notes should not matter\n"
            "func unmarshalText(input []byte) error {\n"
            '    return fmt.Errorf("invalid hex or decimal integer %q", input)\n'
            "}\n"
        ),
        "go",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is True
    assert result.inferred_atoms[0].requires == "true"


def test_validate_foreign_code_keeps_real_go_division_requirement() -> None:
    result = validate_foreign_code(
        "package demo\nfunc divide(a int, b int) int { return a / b }\n",
        "go",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is True
    assert result.inferred_atoms[0].requires == "b != 0"


def test_validate_foreign_code_keeps_rust_lifetimes_and_division_requirement() -> None:
    result = validate_foreign_code(
        "pub fn divide<'a>(a: i64, b: i64, x: &'a str) -> i64 { a / b }\n",
        "rust",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is True
    assert result.inferred_atoms[0].requires == "b != 0"


def test_validate_foreign_code_ignores_rust_literals_and_comments_in_safety_requires() -> None:
    result = validate_foreign_code(
        "pub fn render<'a>(x: &'a str) -> &'a str {\n"
        "    // / still should not count\n"
        '    "http://example.com/and/or".into()\n'
        "}\n",
        "rust",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is True
    assert result.inferred_atoms[0].requires == "true"


def test_verifier_suppresses_solidity_reentrancy_when_guarded() -> None:
    source = (FIXTURES / "sample_solidity_guarded.sol").read_text(encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "solidity")

    # Both withdrawals only move the caller's own balance, so they are not
    # access-control findings either.
    assert all("no access-control guard" not in error for error in result["errors"])
    assert all("may be vulnerable to reentrancy" not in error for error in result["errors"])
    assert "counterexample" not in result
    mumei.verify.assert_called_once()


def test_build_solidity_guard_trace_proof_certificate_from_vulnerable_fixture() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")

    cert = build_solidity_guard_trace_proof_certificate(
        source,
        source_file=FIXTURES / "sample_solidity_vulnerable.sol",
        package_name="sample_solidity_vulnerable",
        package_version="0",
        mumei_version="agent",
        timestamp="2026-07-06T00:00:00Z",
    )

    atoms = {atom["name"]: atom for atom in cert["atoms"]}
    assert set(atoms) == {"withdraw_guard_trace", "withdrawAll_guard_trace"}
    assert atoms["withdraw_guard_trace"]["translator_ir"]["guard_trace"]["ops"] == [
        "externalCall"
    ]
    assert atoms["withdraw_guard_trace"]["translator_ir"]["guard_trace_expected_outcome"] == "none"
    assert atoms["withdraw_guard_trace"]["translator_ir"]["theorem_goal"] == (
        "runGuard GuardState.Unlocked [GuardOp.externalCall] = none"
    )
    assert atoms["withdraw_guard_trace"]["logic_fragment_tag"] == "smart_contract_guard_trace"
    assert atoms["withdraw_guard_trace"]["unknown_obligation_domain"] == "smart_contract"
    assert atoms["withdraw_guard_trace"]["translator_ir"]["obligation_class"] == (
        "smart_contract_guard_trace_obligation"
    )
    assert atoms["withdrawAll_guard_trace"]["translator_ir"]["guard_trace"]["ops"] == [
        "externalCall"
    ]
    assert atoms["withdrawAll_guard_trace"]["translator_ir"]["guard_trace_expected_outcome"] == "none"
    assert cert["file"] == str(FIXTURES / "sample_solidity_vulnerable.sol")
    assert cert["package_name"] == "sample_solidity_vulnerable"
    assert cert["all_verified"] is False


def test_solidity_certificate_hashes_are_independent_of_source_file_path() -> None:
    # Regression for mumei-agent#1445: content/certificate hashes previously
    # mixed the runtime audit path into the payload, so the same file audited
    # from different absolute paths produced different hashes and false
    # positive spec-drift across checkouts or machines.
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")

    def build_at(path: str) -> dict:
        return build_solidity_guard_trace_proof_certificate(
            source,
            source_file=path,
            package_name="sample_solidity_vulnerable",
            package_version="0",
            mumei_version="agent",
            timestamp="2026-07-06T00:00:00Z",
        )

    first = build_at("/tmp/run-a-copy/src/sample_solidity_vulnerable.sol")
    second = build_at("/var/tmp/other-checkout/contracts/sample_solidity_vulnerable.sol")

    first_atoms = {atom["name"]: atom for atom in first["atoms"]}
    second_atoms = {atom["name"]: atom for atom in second["atoms"]}
    assert set(first_atoms) == set(second_atoms)
    for name in first_atoms:
        assert first_atoms[name]["content_hash"] == second_atoms[name]["content_hash"]
        assert first_atoms[name]["proof_hash"] == second_atoms[name]["proof_hash"]
    assert first["certificate_hash"] == second["certificate_hash"]

    # Provenance still records the audited path; only the hash inputs changed.
    assert first["file"] != second["file"]

    # Negative control: a genuine content change still changes the hashes.
    mutated = source.replace("withdrawAll", "withdrawEverything")
    changed = build_solidity_guard_trace_proof_certificate(
        mutated,
        source_file="/tmp/run-a-copy/src/sample_solidity_vulnerable.sol",
        package_name="sample_solidity_vulnerable",
        package_version="0",
        mumei_version="agent",
        timestamp="2026-07-06T00:00:00Z",
    )
    assert changed["certificate_hash"] != first["certificate_hash"]


def test_solidity_access_control_and_cei_atom_hashes_are_path_independent() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")

    def collect(path: str) -> dict:
        atoms = {}
        for atom in extract_solidity_access_control_atoms(source, source_file=path):
            atoms[atom["name"]] = atom
        for atom in extract_solidity_cei_atoms(source, source_file=path):
            atoms[atom["name"]] = atom
        return atoms

    first = collect("/tmp/scratch-one/RewardVault.sol")
    second = collect("/home/user/elsewhere/RewardVault.sol")
    assert set(first) == set(second) and first, "fixture should produce access-control or CEI atoms"
    for name in first:
        assert first[name]["content_hash"] == second[name]["content_hash"]
        assert first[name]["proof_hash"] == second[name]["proof_hash"]


def test_build_solidity_guard_trace_proof_certificate_from_guarded_fixture() -> None:
    source = (FIXTURES / "sample_solidity_guarded.sol").read_text(encoding="utf-8")

    cert = build_solidity_guard_trace_proof_certificate(
        source,
        source_file=FIXTURES / "sample_solidity_guarded.sol",
        package_name="sample_solidity_guarded",
        package_version="0",
        mumei_version="agent",
        timestamp="2026-07-06T00:00:00Z",
    )

    atoms = {atom["name"]: atom for atom in cert["atoms"]}
    assert set(atoms) == {"withdraw_guard_trace", "manualWithdraw_guard_trace"}
    for atom in atoms.values():
        guard_trace = atom["translator_ir"]["guard_trace"]
        assert guard_trace["ops"][0] == "lock"
        assert guard_trace["ops"][-1] == "unlock"
        assert guard_trace["expected_outcome"] == "safe"
        assert atom["translator_ir"]["guard_trace_expected_outcome"] == "safe"
        assert atom["translator_ir"]["theorem_goal"].endswith(
            "= some GuardState.Unlocked"
        )
        assert atom["translator_ir"]["requires_bridge_lemmas"] == [
            "MumeiLean.SmartContract.no_external_call_without_lock"
        ]


def test_validate_foreign_code_can_upgrade_guard_trace_certificate_via_lean_bridge() -> None:
    source = (FIXTURES / "sample_solidity_guarded.sol").read_text(encoding="utf-8")
    config = AgentConfig(api_key="test", mumei_lean_repo="/tmp/mumei-lean")

    lean_cert = {
        "atoms": [
            {
                "name": "withdraw_guard_trace",
                "z3_check_result": "lean_verified",
                "status": "verified",
            },
            {
                "name": "manualWithdraw_guard_trace",
                "z3_check_result": "lean_verified",
                "status": "verified",
            },
        ]
    }

    with patch("agent.cross_validation.run_lean_bridge_and_merge_proof_cert") as bridge_mock:
        bridge_mock.return_value = (
            {
                "atoms": [
                    {
                        "name": "withdraw_guard_trace",
                        "z3_check_result": "lean_verified",
                        "status": "verified",
                    },
                    {
                        "name": "manualWithdraw_guard_trace",
                        "z3_check_result": "lean_verified",
                        "status": "verified",
                    },
                ]
            },
            {
                "success": True,
                "lean_cert": lean_cert,
                "diagnostics": ["bridge diag"],
                "stdout": "",
                "stderr": "",
            },
        )
        result = validate_foreign_code(
            source,
            "solidity",
            config=config,
            use_llm=False,
            run_mumei=False,
            enable_lean_bridge=True,
        )

    bridge_mock.assert_called_once()
    assert result.proof_certificate is not None
    atoms = {atom["name"]: atom for atom in result.proof_certificate["atoms"]}
    assert atoms["withdraw_guard_trace"]["z3_check_result"] == "lean_verified"
    assert atoms["withdraw_guard_trace"]["status"] == "verified"
    assert atoms["manualWithdraw_guard_trace"]["z3_check_result"] == "lean_verified"
    assert result.lean_bridge is not None
    assert result.lean_bridge["success"] is True
    assert "bridge diag" in result.warnings


def test_extract_solidity_access_control_atoms_distinguishes_guards() -> None:
    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    uint256 public value;
    function setOwner(address newOwner) public { owner = newOwner; }
    function withdrawAll() public onlyOwner { value = 0; }
    function setValue(uint v) external {
        require(msg.sender == owner, "not owner");
        value = v;
    }
    function readValue() public view returns (uint) { return value; }
    function pureAdd(uint a, uint b) public pure returns (uint) { return a + b; }
    function internalTouch() internal { value = 1; }
}
"""
    atoms = {
        atom["name"]: atom
        for atom in extract_solidity_access_control_atoms(source, source_file="Vault.sol")
    }
    # view/pure/internal functions carry no access-control obligation.
    assert set(atoms) == {
        "setOwner_access_control",
        "withdrawAll_access_control",
        "setValue_access_control",
    }
    # Unguarded external state mutation -> the missing-auth theorem (none).
    unguarded = atoms["setOwner_access_control"]["translator_ir"]
    assert unguarded["access_control"]["ops"] == ["stateWrite"]
    assert unguarded["access_control_expected_outcome"] == "none"
    assert unguarded["theorem_goal"] == (
        "runAccess AccessState.Unchecked [AccessOp.stateWrite] = none"
    )
    assert unguarded["obligation_class"] == "smart_contract_access_control_obligation"
    assert unguarded["requires_bridge_lemmas"] == [
        "MumeiLean.SmartContract.no_state_write_without_auth"
    ]
    # Modifier-guarded mutation -> guarded trace reaching Checked.
    modifier_guarded = atoms["withdrawAll_access_control"]["translator_ir"]
    assert modifier_guarded["access_control"]["ops"] == ["authCheck", "stateWrite"]
    assert modifier_guarded["access_control_expected_outcome"] == "safe"
    assert modifier_guarded["theorem_goal"] == (
        "runAccess AccessState.Unchecked [AccessOp.authCheck, AccessOp.stateWrite] "
        "= some AccessState.Checked"
    )
    # Body ``require(msg.sender == owner)`` guard is recognized too.
    body_guarded = atoms["setValue_access_control"]["translator_ir"]
    assert body_guarded["access_control"]["ops"] == ["authCheck", "stateWrite"]
    assert body_guarded["access_control_expected_outcome"] == "safe"


def test_build_solidity_access_control_proof_certificate_from_vulnerable_fixture() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")

    cert = build_solidity_access_control_proof_certificate(
        source,
        source_file=FIXTURES / "sample_solidity_vulnerable.sol",
        package_name="sample_solidity_vulnerable",
        package_version="0",
        mumei_version="agent",
        timestamp="2026-07-06T00:00:00Z",
    )

    atoms = {atom["name"]: atom for atom in cert["atoms"]}
    # getBalance is view -> no obligation.
    assert set(atoms) == {
        "withdraw_access_control",
        "setOwner_access_control",
        "withdrawAll_access_control",
    }
    assert atoms["setOwner_access_control"]["logic_fragment_tag"] == (
        "smart_contract_access_control"
    )
    assert atoms["setOwner_access_control"]["translator_ir"][
        "access_control_expected_outcome"
    ] == "none"
    # withdrawAll is modifier-guarded (onlyOwner).
    assert atoms["withdrawAll_access_control"]["translator_ir"][
        "access_control_expected_outcome"
    ] == "safe"
    assert cert["all_verified"] is False


def test_validate_foreign_code_can_upgrade_access_control_certificate_via_lean_bridge() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")
    config = AgentConfig(api_key="test", mumei_lean_repo="/tmp/mumei-lean")

    def _verified(name: str) -> dict:
        return {"name": name, "z3_check_result": "lean_verified", "status": "verified"}

    with patch("agent.cross_validation.run_lean_bridge_and_merge_proof_cert") as bridge_mock:
        def _merge(cert, _repo):
            merged = {
                "atoms": [_verified(atom["name"]) for atom in cert["atoms"]],
            }
            return merged, {
                "success": True,
                "lean_cert": merged,
                "diagnostics": ["bridge diag"],
                "stdout": "",
                "stderr": "",
            }

        bridge_mock.side_effect = _merge
        result = validate_foreign_code(
            source,
            "solidity",
            config=config,
            use_llm=False,
            run_mumei=False,
            enable_lean_bridge=True,
        )

    bridge_mock.assert_called_once()
    assert result.proof_certificate is not None
    atoms = {atom["name"]: atom for atom in result.proof_certificate["atoms"]}
    # Access-control atoms escalated alongside the guard-trace atoms in one pass.
    assert atoms["setOwner_access_control"]["z3_check_result"] == "lean_verified"
    assert atoms["withdrawAll_access_control"]["status"] == "verified"
    assert atoms["withdraw_guard_trace"]["z3_check_result"] == "lean_verified"


def test_extract_solidity_cei_atoms_distinguishes_ordering() -> None:
    source = """
pragma solidity ^0.8.0;
contract Bank {
    mapping(address => uint256) public balances;
    address owner;
    // CEI violation: interaction precedes the effect.
    function withdrawUnsafe() external {
        uint256 amt = balances[msg.sender];
        (bool ok, ) = msg.sender.call{value: amt}("");
        balances[msg.sender] = 0;
    }
    // CEI-safe: effect precedes the interaction.
    function withdrawSafe() external {
        uint256 amt = balances[msg.sender];
        balances[msg.sender] = 0;
        (bool ok, ) = msg.sender.call{value: amt}("");
    }
    // No external interaction -> no CEI obligation.
    function setOwner(address newOwner) external { owner = newOwner; }
    // No state write -> no CEI obligation.
    function ping(address to) external { (bool ok, ) = to.call(""); }
    // view -> no CEI obligation.
    function read() external view returns (uint256) { return balances[msg.sender]; }
}
"""
    atoms = {
        atom["name"]: atom
        for atom in extract_solidity_cei_atoms(source, source_file="Bank.sol")
    }
    # Only functions that both write state and perform an interaction qualify.
    assert set(atoms) == {"withdrawUnsafe_cei", "withdrawSafe_cei"}

    unsafe = atoms["withdrawUnsafe_cei"]["translator_ir"]
    assert unsafe["cei"]["ops"] == ["interaction", "effect"]
    assert unsafe["cei_expected_outcome"] == "none"
    assert unsafe["theorem_goal"] == (
        "runCei CeiState.Effects [CeiOp.interaction, CeiOp.effect] = none"
    )
    assert unsafe["obligation_class"] == "smart_contract_cei_obligation"
    assert unsafe["lowering_rules"] == ["smart_contract_cei_lowering"]
    assert unsafe["requires_bridge_lemmas"] == [
        "MumeiLean.SmartContract.effect_after_interaction_is_none"
    ]

    safe = atoms["withdrawSafe_cei"]["translator_ir"]
    assert safe["cei"]["ops"] == ["effect", "interaction"]
    assert safe["cei_expected_outcome"] == "interacted"
    assert safe["theorem_goal"] == (
        "runCei CeiState.Effects [CeiOp.effect, CeiOp.interaction] "
        "= some CeiState.Interacted"
    )


def test_build_solidity_cei_proof_certificate_from_vulnerable_fixture() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")

    cert = build_solidity_cei_proof_certificate(
        source,
        source_file=FIXTURES / "sample_solidity_vulnerable.sol",
        package_name="sample_solidity_vulnerable",
        package_version="0",
        mumei_version="agent",
        timestamp="2026-07-06T00:00:00Z",
    )

    atoms = {atom["name"]: atom for atom in cert["atoms"]}
    # withdraw: call before write (violation); withdrawAll: write before transfer.
    assert set(atoms) == {"withdraw_cei", "withdrawAll_cei"}
    assert atoms["withdraw_cei"]["logic_fragment_tag"] == "smart_contract_cei"
    assert atoms["withdraw_cei"]["translator_ir"]["cei_expected_outcome"] == "none"
    assert (
        atoms["withdrawAll_cei"]["translator_ir"]["cei_expected_outcome"]
        == "interacted"
    )
    assert cert["all_verified"] is False


def test_validate_foreign_code_can_upgrade_cei_certificate_via_lean_bridge() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")
    config = AgentConfig(api_key="test", mumei_lean_repo="/tmp/mumei-lean")

    def _verified(name: str) -> dict:
        return {"name": name, "z3_check_result": "lean_verified", "status": "verified"}

    with patch("agent.cross_validation.run_lean_bridge_and_merge_proof_cert") as bridge_mock:
        def _merge(cert, _repo):
            merged = {
                "atoms": [_verified(atom["name"]) for atom in cert["atoms"]],
            }
            return merged, {
                "success": True,
                "lean_cert": merged,
                "diagnostics": ["bridge diag"],
                "stdout": "",
                "stderr": "",
            }

        bridge_mock.side_effect = _merge
        result = validate_foreign_code(
            source,
            "solidity",
            config=config,
            use_llm=False,
            run_mumei=False,
            enable_lean_bridge=True,
        )

    bridge_mock.assert_called_once()
    assert result.proof_certificate is not None
    atoms = {atom["name"]: atom for atom in result.proof_certificate["atoms"]}
    # CEI atoms escalate alongside the guard-trace and access-control atoms.
    assert atoms["withdraw_cei"]["z3_check_result"] == "lean_verified"
    assert atoms["withdrawAll_cei"]["status"] == "verified"
    assert atoms["withdraw_guard_trace"]["z3_check_result"] == "lean_verified"
    assert atoms["setOwner_access_control"]["z3_check_result"] == "lean_verified"


def test_to_mumei_atom_emits_trusted_contract() -> None:
    atom = to_mumei_atom(
        ForeignCodeSpec(
            function_name="safe_divide",
            params={"a": "i64", "b": "i64"},
            return_type="i64",
            preconditions=["b != 0"],
            postconditions=["result * b == a"],
        )
    )

    assert "trusted atom safe_divide(a: i64, b: i64) -> i64 {" in atom
    assert "requires: b != 0;" in atom
    assert "ensures: result * b == a;" in atom


def test_to_mumei_atom_maps_byte_slice_types_to_string() -> None:
    """Byte-slice types have no faithful mumei representation: they fall back
    to i64 rather than emitting the invalid lowercase ``string`` spelling
    (which silently verified as an integer anyway). Host string types still
    map to ``Str``."""
    atom = to_mumei_atom(
        ForeignCodeSpec(
            function_name="FromHex",
            params={"s": "string", "b": "[]byte"},
            return_type="[]byte",
        )
    )

    assert "trusted atom FromHex(s: Str, b: i64) -> i64 {" in atom


def test_mumei_type_maps_none_void_unit_to_unit_type() -> None:
    """None/void/unit annotations mean the function returns no value.

    The mumei unit type ``()`` is the honest spelling — a boolean encoding
    would let ``result``-bearing clauses read arbitrary meaning into a
    valueless return, and the value-based inference lane already maps
    ``None`` returns to ``()``.
    """
    from agent.strategies.foreign_code_strategy_helpers import _mumei_type

    assert _mumei_type("None") == "()"
    assert _mumei_type("void") == "()"
    assert _mumei_type("unit") == "()"
    assert _mumei_type("()") == "()"


def test_mumei_type_maps_byte_and_buffer_types() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _mumei_type

    assert _mumei_type("[]byte") == "i64"
    assert _mumei_type("Vec<u8>") == "i64"
    assert _mumei_type("&[u8]") == "i64"
    assert _mumei_type("Uint8Array") == "i64"
    assert _mumei_type("bytes32") == "i64"
    # Non-byte integers are unaffected.
    assert _mumei_type("i64") == "i64"
    assert _mumei_type("u32") == "u64"


def test_to_mumei_atom_drops_ensures_referencing_undeclared_helper() -> None:
    """`ensures: result == Hex2Bytes(s)` can't verify in a single-atom skeleton (#283)."""
    atom = to_mumei_atom(
        ForeignCodeSpec(
            function_name="FromHex",
            params={"s": "string"},
            return_type="string",
            postconditions=["result == Hex2Bytes(s)"],
        )
    )

    assert "Hex2Bytes" not in atom
    assert "ensures: true;" in atom


def test_to_mumei_atom_keeps_ensures_using_declared_names_and_builtins() -> None:
    atom = to_mumei_atom(
        ForeignCodeSpec(
            function_name="pad",
            params={"b": "string", "n": "i64"},
            return_type="string",
            postconditions=["len(result) >= n"],
        )
    )

    assert "ensures: len(result) >= n;" in atom


def test_verifier_runs_mumei_client_on_extracted_atom() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    result = ForeignCodeVerifier(mumei_client=mumei).verify(
        "def safe_divide(a: int, b: int) -> int:\n"
        '    """requires: b != 0\n    ensures: result * b == a"""\n'
        "    return a // b\n",
        "python",
    )

    assert result["success"] is True
    assert result["specs"][0]["function_name"] == "safe_divide"
    assert result["source_line_map"] == {"safe_divide": 1}
    assert "trusted atom safe_divide" in result["mumei_source"]
    mumei.verify.assert_called_once()


def test_verifier_does_not_report_covered_safety_contracts() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    result = ForeignCodeVerifier(mumei_client=mumei).verify(
        "/**\n"
        " * requires: name != null\n"
        " * ensures: result >= 0\n"
        " */\n"
        "export function len(name?: string): number { return name!.length; }\n",
        "typescript",
    )

    assert result["success"] is True
    assert result["errors"] == []
    assert "counterexample" not in result


def test_mcp_verify_foreign_code_tool_returns_json_payload() -> None:
    result = _payload(
        mcp_server.verify_foreign_code(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            "python",
            use_llm=False,
            run_mumei=False,
        )
    )

    assert result["status"] == "ok"
    assert result["success"] is True
    assert result["inferred_atoms"][0]["name"] == "add"


def test_cli_verify_foreign_writes_json_report(tmp_path: Path) -> None:
    source = tmp_path / "code.py"
    output = tmp_path / "report.json"
    source.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    args = build_parser().parse_args(
        ["--file", str(source), "--language", "python", "--output", str(output)]
    )
    fake_client = MagicMock()
    fake_client.verify.return_value = {"success": True, "report": {}, "stdout": "{}", "stderr": ""}

    with patch(
        "agent.strategies.foreign_code_strategy.create_mumei_client",
        return_value=fake_client,
    ):
        result = foreign_code_main(args)

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert result["success"] is True
    assert payload["success"] is True
    assert payload["specs"][0]["function_name"] == "add"


def test_rust_contract_inference_preserves_bool_return_and_balanced_braces() -> None:
    """Retain the boolean type without equating distinct returns."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = "pub fn flag(cond: bool) -> bool {\n    if cond { return true; }\n    false\n}\n"
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "true"


def test_rust_contract_inference_skips_trailing_punctuation_in_tail_expression() -> None:
    """Tail expressions that end with a closing brace/comma are not valid Rust expressions."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = (
        "pub fn add_u8_range_check(&mut self, a: u8, b: u8) {\n"
        "    self.add_byte_lookup_event(ByteLookupEvent {\n"
        "        opcode: ByteOpcode::U8Range,\n"
        "        a: 0,\n"
        "        b: a,\n"
        "        c: b,\n"
        "    });\n"
        "}\n"
    )
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 1
    # The method call spans multiple lines and cannot be captured as a single-line tail;
    # the extractor must not emit ``result == }`` or ``result == c,`` garbage.
    assert atoms[0].ensures == "true"


def test_rust_contract_inference_bool_ensures_checks_param_type() -> None:
    """Boolean Rust functions must not emit ``result == <non-bool-param>`` for macro args."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = '''
fn is_literal_null_or_number(expr: &Expr) -> bool {
    matches!(
        expr,
        Expr::Literal(
            ScalarValue::Null | ScalarValue::Int64(_) | ScalarValue::Float64(_),
            _
        )
    )
}
'''
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].return_type == "bool"
    # ``expr`` is ``&Expr`` (mapped to ``i64``), so it must not be used as a bool RHS.
    assert atoms[0].ensures == "true"


def test_rust_contract_inference_preserves_unsigned_int_return_type() -> None:
    """Rust ``usize``/``u64`` return types must map to Mumei ``u64``."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    atoms = _infer_rust_contracts("pub fn len(v: Vec<i64>) -> usize { v.len() }\n")
    assert atoms[0].return_type == "u64"


def test_go_contract_inference_preserves_bool_return_type() -> None:
    """Go ``bool`` return types must map to Mumei ``bool``."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = "package demo\nfunc is_true() bool { return true }\n"
    atoms = _infer_go_contracts(source)
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "result == true"


def test_go_contract_inference_captures_composite_literal_return() -> None:
    """Go return statements with composite/struct literals must not be truncated at ``}``."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = (
        "package demo\n"
        "func new_timer(t int64, ch string) *systemTimer {\n"
        "    return &systemTimer{t, ch}\n"
        "}\n"
    )
    atoms = _infer_go_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].ensures == "result == &systemTimer{t, ch}"


def test_go_contract_inference_guards_nil_with_or_condition() -> None:
    """An ``if c == nil || other == nil { return }`` guard makes both non-nil."""
    from agent.strategies.foreign_code_strategy_helpers import _go_nil_guarded_return_values

    body = "if c == nil || other == nil { return c == other }\nreturn bytes.Equal(c.Raw, other.Raw)"
    assert _go_nil_guarded_return_values(body) == {"c", "other"}


def test_go_contract_inference_uses_last_return_for_safety_multiple_returns() -> None:
    """With multiple returns, the last (fall-through) return drives safety ``requires``."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = (
        "package demo\n"
        "func Equal(c, other *T) bool {\n"
        "    if c == nil || other == nil { return c == other }\n"
        "    return bytes.Equal(c.Raw, other.Raw)\n"
        "}\n"
    )
    atoms = _infer_go_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].requires == "c != nil && other != nil"


def test_go_contract_inference_avoids_false_postcondition_for_multiple_returns() -> None:
    """Functions with early returns must not be summarised by their final ``return`` only."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = (
        "package demo\n"
        "func isHex(str string) bool {\n"
        "    if len(str)%2 != 0 { return false }\n"
        "    for _, c := range []byte(str) {\n"
        "        if !isHexCharacter(c) { return false }\n"
        "    }\n"
        "    return true\n"
        "}\n"
    )
    atoms = _infer_go_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].ensures == "true"


def test_go_contract_inference_ignores_multi_value_return() -> None:
    """Go functions returning multiple values cannot use a single ``result`` equality."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = (
        "package demo\n"
        "func SafeAdd(x, y uint64) (uint64, bool) {\n"
        "    sum, carryOut := bits.Add64(x, y, 0)\n"
        "    return sum, carryOut != 0\n"
        "}\n"
    )
    atoms = _infer_go_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].ensures == "true"


def test_go_contract_inference_extracts_assembly_forward_declarations() -> None:
    """Go assembly forward declarations without a body produce trusted atoms."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = (
        "package demo\n"
        "//go:noescape\n"
        "func add(c, a, b *Int)\n"
        "func scale(out, in *Int, n uint64)\n"
    )
    atoms = _infer_go_contracts(source)
    names = {atom.name for atom in atoms}
    assert names == {"add", "scale"}
    assert all(atom.requires == "true" and atom.ensures == "true" for atom in atoms)


def test_foreign_code_verifier_accepts_go_assembly_forward_declarations() -> None:
    """Files containing only build-tag guarded assembly stubs are verified, not unverifiable."""
    from agent.strategies.foreign_code_strategy import ForeignCodeVerifier

    source = (
        "//go:build (loong64 || riscv64) && !purego\n"
        "package sha512\n"
        "//go:noescape\n"
        "func block(dig *Digest, p []byte)\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "errors": [], "warnings": []}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "go")
    assert result["success"] is True
    assert result["errors"] == []


def test_raw_return_statement_expression_keeps_single_value_with_comma_in_string() -> None:
    """A comma inside a returned string literal must not be read as a multi-value return."""
    from agent.cross_validation_foreign import _raw_return_statement_expression

    source = 'package demo\nfunc greeting() string {\n    return "hello, world"\n}\n'
    assert _raw_return_statement_expression(source) == '"hello, world"'


def test_params_from_signature_handles_nested_commas_in_generics() -> None:
    """Generic Rust parameters must not be split on commas inside nested parentheses."""
    from agent.cross_validation_foreign import _params_from_signature

    signature = "table: impl IntoIterator<Item = (K, &'a V)> + 'a, hide_zeros: bool"
    params = _params_from_signature(signature)
    assert [param.name for param in params] == ["table", "hide_zeros"]


def test_rust_trait_methods_are_extracted_as_trusted_atoms() -> None:
    """Rust trait declarations without a body must still produce atoms."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = (
        "pub trait ComputeInstructions {\n"
        "    fn add(&mut self, rd: u32, rs1: u32, rs2: u32);\n"
        "    fn result(&self) -> u64;\n"
        "}\n"
    )
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 2
    add = [a for a in atoms if a.name == "add"][0]
    assert [p.name for p in add.params] == ["rd", "rs1", "rs2"]
    assert add.return_type == "()"
    assert add.requires == "true"
    assert add.ensures == "true"
    result = [a for a in atoms if a.name == "result"][0]
    assert result.return_type == "u64"
    assert [p.name for p in result.params] == []


def test_rust_trait_methods_skip_lifetime_annotated_self() -> None:
    """Rust receivers with lifetimes such as ``&'a self`` and ``&'a mut self`` are skipped."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = (
        "pub trait Parser {\n"
        "    fn parse<'a>(&'a self, input: &'a str) -> &'a str;\n"
        "    fn parse_mut<'a>(&'a mut self, input: &'a str) -> &'a str;\n"
        "}\n"
    )
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 2
    for atom in atoms:
        assert [p.name for p in atom.params] == ["input"]


def test_rust_fixed_size_array_return_is_not_misclassified_as_external() -> None:
    """A function returning ``[T; N]`` must have its body analyzed, not trusted."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = (
        "pub fn digest() -> [u8; 32] {\n"
        "    arr\n"
        "}\n"
    )
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].return_type == "i64"
    assert atoms[0].ensures == "result == arr"


def test_rust_source_line_map_handles_where_clauses_and_impl_returns() -> None:
    """Rust source-line map must include functions with ``where`` clauses and ``impl`` return types."""
    from agent.cross_validation_foreign import _infer_foreign_source_line_map

    source = (
        "pub fn sorted_table_lines<'a, K, V>(\n"
        "    table: impl IntoIterator<Item = (K, &'a V)> + 'a,\n"
        ") -> (usize, impl Iterator<Item = (String, &'a V)>)\n"
        "where\n"
        "    K: Ord + Display + 'a,\n"
        "    V: Ord + Display + 'a,\n"
        "{\n"
        "    (0, std::iter::empty())\n"
        "}\n"
    )
    line_map = _infer_foreign_source_line_map(source, "rust")
    assert "sorted_table_lines" in line_map


def test_python_contract_inference_preserves_bool_return_type() -> None:
    """Python ``-> bool`` annotations must map to Mumei ``bool``."""
    from agent.cross_validation_foreign import _infer_python_contracts

    source = "def is_true() -> bool:\n    return True\n"
    atoms = _infer_python_contracts(source)
    assert atoms[0].return_type == "bool"
    # ``True`` is normalized to mumei's canonical ``true`` boolean literal.
    assert "result == true" in atoms[0].ensures


def test_python_contract_inference_skips_overload_stubs() -> None:
    """Python ``@overload`` stubs and ``...`` bodies must not be inferred as atoms."""
    from agent.cross_validation_foreign import _infer_python_contracts

    source = (
        "from typing import overload\n"
        "@overload\n"
        "def f(x: int) -> int: ...\n"
        "@overload\n"
        "def f(x: str) -> str: ...\n"
        "def f(x):\n"
        "    return x\n"
    )
    atoms = _infer_python_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "f"
    assert atoms[0].ensures == "result == x"


def test_python_contract_inference_includes_class_methods_and_skips_self() -> None:
    """Python class methods and async methods must be inferable, with self/cls skipped."""
    from agent.cross_validation_foreign import _infer_python_contracts

    source = (
        "class Series:\n"
        "    @property\n"
        "    def name(self) -> str:\n"
        "        return self._name\n"
        "    @name.setter\n"
        "    def name(self, value: str) -> None:\n"
        "        self._name = value\n"
        "    @staticmethod\n"
        "    def static_name(x: int) -> int:\n"
        "        return x\n"
        "    @classmethod\n"
        "    def from_dict(cls, d: dict) -> 'Series':\n"
        "        return cls(d)\n"
        "    async def refresh(self) -> bool:\n"
        "        return True\n"
        "\n"
        "def top(x: int) -> int:\n"
        "    return x\n"
    )
    atoms = _infer_python_contracts(source)
    names = [atom.name for atom in atoms]
    assert "name" in names
    assert "static_name" in names
    assert "from_dict" in names
    assert "refresh" in names
    assert "top" in names

    name_getter = [atom for atom in atoms if atom.name == "name" and not atom.params][0]
    assert name_getter.return_type == "Str"
    # String equality over receiver state is unencodable twice over (string
    # result and ``self`` attribute access), so the honest emission is the
    # vacuous ensures rather than a clause that predictably fails lowering.
    assert name_getter.ensures == "true"

    static = [atom for atom in atoms if atom.name == "static_name"][0]
    assert [p.name for p in static.params] == ["x"]

    from_dict = [atom for atom in atoms if atom.name == "from_dict"][0]
    assert [p.name for p in from_dict.params] == ["d"]

    refresh = [atom for atom in atoms if atom.name == "refresh"][0]
    assert refresh.return_type == "bool"
    assert not refresh.params


@pytest.mark.parametrize(
    "source, expected",
    [
        (
            "class First:\n    def calculate(self, x): return x + 1\n"
            "class Second:\n    def calculate(self, x): return x + 2\n",
            [("First_calculate", "result == x + 1"), ("Second_calculate", "result == x + 2")],
        ),
        (
            "class First:\n    def calculate(self, x): return x + 1\n"
            "def calculate(x): return x + 2\n"
            "def First_calculate(x): return x + 3\n",
            [("First_calculate_2", "result == x + 1"), ("calculate", "result == x + 2"),
             ("First_calculate", "result == x + 3")],
        ),
        (
            "class Outer:\n    class Inner:\n        def calculate(self, x): return x + 1\n"
            "class Other:\n    class Inner:\n        def calculate(self, x): return x + 2\n"
            "class Outer_Inner:\n    def calculate(self, x): return x + 3\n",
            [("Outer_Inner_calculate", "result == x + 1"), ("Other_Inner_calculate", "result == x + 2"),
             ("Outer_Inner_calculate_2", "result == x + 3")],
        ),
        (
            "class First:\n    @staticmethod\n    def calculate(x): return x + 1\n"
            "class Second:\n    @classmethod\n    def calculate(cls, x): return x + 2\n"
            "class Third:\n    async def calculate(self, x): return x + 3\n",
            [("First_calculate", "true"), ("Second_calculate", "true"),
             ("Third_calculate", "result == x + 3")],
        ),
        (
            "class First:\n    def calculate(self, x): return x + 1\n"
            "class Second:\n    @typing.overload\n    def calculate(self, x): return x + 2\n"
            "class Third:\n    def calculate(self, x): ...\n",
            [("calculate", "result == x + 1")],
        ),
        (
            "class First:\n    def calculate(self, x): return x + 1\n"
            "class Second:\n    def calculate(self, x): return x + 2\n"
            "class Third:\n    def First_calculate(self, x): return x + 3\n",
            [("First_calculate_2", "result == x + 1"), ("Second_calculate", "result == x + 2"),
             ("First_calculate", "result == x + 3")],
        ),
        (
            "class Équipe:\n    def calculate(self, x): return x + 1\n"
            "class Second:\n    def calculate(self, x): return x + 2\n",
            [("_quipe_calculate", "result == x + 1"), ("Second_calculate", "result == x + 2")],
        ),
        (
            "class First:\n    def calculate(self, x): return x + 1\n"
            "class Second:\n    def calculate(self, x): return x + 2\n"
            "class Third:\n    def First_calculate(self, x): return x + 3\n"
            "class Fourth:\n    def First_calculate(self, x): return x + 4\n",
            [("First_calculate_2", "result == x + 1"), ("Second_calculate", "result == x + 2"),
             ("Third_First_calculate", "result == x + 3"), ("Fourth_First_calculate", "result == x + 4")],
        ),
        ("", []),
        ("class First:", []),
    ],
    ids=["siblings", "module-and-suffix", "nested-and-suffix", "decorated-and-async",
         "ignore-stubs", "reserve-unique-method", "ascii-atom", "reserve-ambiguous-bare-name",
         "empty", "syntax-error"],
)
def test_python_contract_inference_distinguishes_method_names(source, expected) -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(source)
    assert [(atom.name, atom.ensures) for atom in atoms] == expected
    assert all([param.name for param in atom.params] == ["x"] for atom in atoms)


def test_solidity_contract_inference_preserves_bool_return_type() -> None:
    """Solidity ``returns (bool)`` must map to Mumei ``bool``."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = (
        "function isPositive(uint256 x) public pure returns (bool) {\n"
        "    return true;\n"
        "}\n"
    )
    atoms = _infer_solidity_contracts(source)
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "result == true"


def test_solidity_contract_inference_balances_function_type_params() -> None:
    """Function-type parameters must not stop the top-level parameter parser early."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = (
        "function sort(\n"
        "    bytes32[] memory array,\n"
        "    function(bytes32, bytes32) pure returns (bool) comp\n"
        ") internal pure returns (bytes32[] memory) {\n"
        "    return array;\n"
        "}\n"
    )
    atoms = _infer_solidity_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "sort"
    assert atoms[0].return_type == "i64"
    assert [p.name for p in atoms[0].params] == ["array", "comp"]
    assert atoms[0].ensures == "result == array"


def test_solidity_mapping_lookup_does_not_generate_array_bounds_requires() -> None:
    """Mappings are total key lookups, not numeric arrays with a ``len``."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """
contract Vault {
    mapping(address => uint256) private rewards;
    function rewardsOf(address user) external view returns (uint256) {
        return rewards[user];
    }
}
"""
    atom = _infer_solidity_contracts(source)[0]
    assert atom.name == "rewardsOf"
    assert atom.requires == "true"


def test_solidity_array_lookup_still_generates_bounds_requires() -> None:
    """Dynamic arrays must keep their index bounds contracts."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """
contract Vault {
    uint256[] private values;
    function valueAt(uint256 index) external view returns (uint256) {
        return values[index];
    }
}
"""
    atom = _infer_solidity_contracts(source)[0]
    assert "index >= 0" in atom.requires
    assert "index < len_values" in atom.requires


def test_solidity_array_declaration_collision_disables_mapping_suppression() -> None:
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """
contract A {
    mapping(address => uint256) private values;
}
contract B {
    uint256[] private values;
    function valueAt(uint256 index) external view returns (uint256) {
        return values[index];
    }
}
"""
    atoms = {atom.name: atom for atom in _infer_solidity_contracts(source)}
    assert "index < len_values" in atoms["valueAt"].requires


def test_solidity_commented_mapping_declaration_does_not_hide_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """
contract Vault {
    // mapping(address => uint256) private values;
    uint256[] private values;
    function valueAt(uint256 index) external view returns (uint256) {
        return values[index];
    }
}
"""
    atom = _infer_solidity_contracts(source)[0]
    assert "index < len_values" in atom.requires


def test_solidity_mapping_lookup_does_not_hide_same_index_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """
contract Vault {
    mapping(address => uint256) private rewards;
    uint256[] private values;
    function combined(address user, uint256 index) external view returns (uint256) {
        return (rewards[user]) + (values[index]);
    }
}
"""
    atom = _infer_solidity_contracts(source)[0]
    assert "index >= 0" in atom.requires
    assert "index < len_values" in atom.requires
    assert "user < len_rewards" not in atom.requires


def test_solidity_nonzero_exponent_divisor_and_constant_are_not_requires() -> None:
    """``1e18`` and a constant initialized to it are statically non-zero."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """
contract Rewards {
    uint256 private constant ACC_PRECISION = 1e18;
    function scaled(uint256 amount) external pure returns (uint256) {
        return amount / 1e18;
    }
    function scaledByConstant(uint256 amount) external pure returns (uint256) {
        return amount / ACC_PRECISION;
    }
    function scaledByInput(uint256 amount, uint256 divisor) external pure returns (uint256) {
        return amount / divisor;
    }
}
"""
    atoms = {atom.name: atom for atom in _infer_solidity_contracts(source)}
    assert atoms["scaled"].requires == "true"
    assert atoms["scaledByConstant"].requires == "true"
    assert "divisor != 0" in atoms["scaledByInput"].requires




def test_typescript_record_array_declaration_keeps_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export const table: Record<string, number>[] = [];
export function direct(index: number): number {
  return table[index];
}
"""
    atom = _infer_typescript_contracts(source)[0]
    assert "index < len_table" in atom.requires


def test_typescript_destructured_shadow_keeps_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export const values: Record<string, number> = {};
export function destructured(index: number): number {
  const { values } = { values: [1] };
  return values[index];
}
"""
    atom = _infer_typescript_contracts(source)[0]
    assert "index < len_values" in atom.requires


def test_typescript_loop_catch_and_arrow_shadowing_keep_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export const values: Record<string, number> = {};
export function shadows(rows: number[][], index: number): number {
  for (const values of rows) {
    return values[index];
  }
  try {
    return rows[0][index];
  } catch (values) {
    return values[index];
  }
}
export function arrow(index: number): number {
  return [[1]].map(values => values[index])[0];
}
"""
    atoms = {atom.name: atom for atom in _infer_typescript_contracts(source)}
    assert "index < len_values" in atoms["arrow"].requires

    from agent.cross_validation_foreign import _typescript_visible_associative_containers

    loop_catch_body = """
  for (const values of rows) {
    return values[index];
  }
  try {
    return rows[0][index];
  } catch (values) {
    return values[index];
  }
"""
    assert (
        _typescript_visible_associative_containers(
            {"values"}, loop_catch_body, {"rows", "index"}, "rows: number[][], index: number"
        )
        == set()
    )


def test_typescript_rest_parameter_and_union_array_keep_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export const values: Record<string, number> = {};
export const table: Record<string, number> | number[] = [];
export const callbackTable: Record<string, number> | ((key: string) => number[]) | number[] = [];
export const objectTable: Record<string, number> | { nested: number; other: number } | number[] = [];
export function restAt(index: number, ...values: number[]): number {
  return values[index];
}
export function unionAt(index: number): number {
  return table[index] + callbackTable[index] + objectTable[index];
}
"""
    atoms = {atom.name: atom for atom in _infer_typescript_contracts(source)}
    assert "index < len_values" in atoms["restAt"].requires
    assert "index < len_table" in atoms["unionAt"].requires
    assert "index < len_callbackTable" in atoms["unionAt"].requires
    assert "index < len_objectTable" in atoms["unionAt"].requires


def test_typescript_nested_record_and_typeof_reference_do_not_generate_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export const nested: Record<number, Record<string, number>> = {};
export const costs: Record<string, number> = {};
export function nestedAt(index: number): Record<string, number> {
  return nested[index];
}
export function costOf(key: keyof typeof costs): number {
  return costs[key];
}
"""
    atoms = {atom.name: atom for atom in _infer_typescript_contracts(source)}
    assert atoms["nestedAt"].requires == "true"
    assert atoms["costOf"].requires == "true"


def test_typescript_unrelated_local_does_not_shadow_record() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export const prices: Record<string, number> = {};
export function priceOf(key: string): number {
  const fee = 2;
  return prices[key] + fee;
}
"""
    atom = _infer_typescript_contracts(source)[0]
    assert atom.requires == "true"


def test_solidity_fixed_array_bytes_collision_and_override_mapping() -> None:
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """
contract A {
    mapping(address => uint256) private values;
    mapping(address => bytes) private data;
    mapping(address => uint256) public override balances;
    function balanceOf(address user) external view returns (uint256) { return balances[user]; }
}
contract B {
    uint256[4] private values;
    bytes data;
    function valueAt(uint256 index) external view returns (uint256) { return values[index]; }
    function byteAt(uint256 index) external view returns (bytes1) { return data[index]; }
}
"""
    atoms = {atom.name: atom for atom in _infer_solidity_contracts(source)}
    assert atoms["balanceOf"].requires == "true"
    assert "index < len_values" in atoms["valueAt"].requires
    assert "index < len_data" in atoms["byteAt"].requires


def test_solidity_mapping_value_label_does_not_disable_mapping_suppression() -> None:
    from agent.cross_validation_foreign import _solidity_mapping_names

    source = """
contract A {
    mapping(uint256 => bytes payload) public payload;
}
"""
    assert _solidity_mapping_names(source) == {"payload"}


def test_solidity_interface_functions_are_extracted_as_trusted_atoms() -> None:
    """Solidity interface declarations without a body must still produce atoms."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = (
        "interface IERC2981 {\n"
        "    function royaltyInfo(uint256 tokenId, uint256 salePrice)\n"
        "        external view returns (address receiver, uint256 royaltyAmount);\n"
        "}\n"
    )
    atoms = _infer_solidity_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "royaltyInfo"
    assert atoms[0].requires == "true"
    assert atoms[0].ensures == "true"
    assert [p.name for p in atoms[0].params] == ["tokenId", "salePrice"]


def test_typescript_source_line_map_includes_class_methods() -> None:
    """TypeScript class methods must be present in the source-line map."""
    from agent.cross_validation_foreign import _infer_foreign_source_line_map

    source = (
        "export class StreamingApi {\n"
        "  async write(input: Uint8Array | string): Promise<StreamingApi> {\n"
        "    return this\n"
        "  }\n"
        "  abort() {\n"
        "    this.aborted = true\n"
        "  }\n"
        "  private static async bar(x: number) {\n"
        "    return x\n"
        "  }\n"
        "}\n"
    )
    line_map = _infer_foreign_source_line_map(source, "typescript")
    assert "write" in line_map
    assert "abort" in line_map
    assert "bar" in line_map


def test_validate_foreign_code_void_functions_use_unit_body() -> None:
    """Void foreign functions must produce a unit return type and a unit body."""
    from agent.cross_validation import validate_foreign_code
    from agent.config import AgentConfig

    result = validate_foreign_code(
        "package demo\nfunc noop() {}\n",
        "go",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )
    assert result.success is True
    assert "-> ()" in result.mumei_source
    assert "body: {\n        ()" in result.mumei_source


def test_python_unannotated_bool_return_type() -> None:
    """Unannotated Python functions returning ``True``/``False`` must map to ``bool``."""
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts("def is_true():\n    return True\n")
    assert atoms[0].return_type == "bool"
    # ``True`` is normalized to mumei's canonical ``true`` boolean literal.
    assert "result == true" in atoms[0].ensures


def test_python_unannotated_comparison_return_type() -> None:
    """Unannotated Python comparison returns must map to ``bool``."""
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts("def is_positive(x):\n    return x > 0\n")
    assert atoms[0].return_type == "bool"


def test_python_unannotated_isinstance_return_type() -> None:
    """Unannotated Python ``isinstance`` calls return ``bool``."""
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts("def is_int(x):\n    return isinstance(x, int)\n")
    assert atoms[0].return_type == "bool"


def test_python_unannotated_string_return_type() -> None:
    """Unannotated Python string constants return the mumei ``Str`` type."""
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts("def greeting():\n    return 'hi'\n")
    assert atoms[0].return_type == "Str"


def test_python_unannotated_float_return_uses_float_body() -> None:
    """Unannotated Python float returns must map to ``f64`` and a ``0.0`` body."""
    from agent.cross_validation import validate_foreign_code
    from agent.config import AgentConfig

    result = validate_foreign_code(
        "def pi():\n    return 3.14\n",
        "python",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )
    assert result.success is True
    assert "-> f64" in result.mumei_source
    assert "body: {\n        0.0" in result.mumei_source


def test_python_return_type_inference_ignores_nested_function_returns() -> None:
    """Return statements from nested functions must not influence the outer function."""
    from agent.cross_validation_foreign import _infer_python_contracts

    source = (
        "def setup():\n"
        "    def callback():\n"
        "        return True\n"
    )
    atoms = _infer_python_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "setup"
    assert atoms[0].return_type == "()"
    assert "result == True" not in atoms[0].ensures


def test_python_return_type_inference_with_nested_and_outer_returns() -> None:
    """Outer returns take precedence when a nested function has a different type."""
    from agent.cross_validation_foreign import _infer_python_contracts

    source = (
        "def outer():\n"
        "    def inner():\n"
        "        return 42\n"
        "    return True\n"
    )
    atoms = _infer_python_contracts(source)
    outer = [atom for atom in atoms if atom.name == "outer"][0]
    assert outer.return_type == "bool"


def test_rust_contract_inference_handles_nested_generics_and_lifetimes() -> None:
    """Rust generics with nested ``<>`` and lifetimes must be parsed correctly."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = (
        "pub async fn await_scoped_vec<F: Future<Output = T> + Send, T: Send + 'static>(\n"
        "    f: impl IntoIterator<Item = F>,\n"
        ") -> Result<Vec<T>, JoinError> {\n"
        "    unsafe { TokioScope::scope_and_collect(|scope| { f.into_iter().map(|f| scope.spawn(f)).collect::<Vec<_>>() }) }\n"
        "        .await\n"
        "        .1\n"
        "        .into_iter()\n"
        "        .collect::<Result<Vec<_>, _>>()\n"
        "}\n"
    )
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "await_scoped_vec"
    assert atoms[0].return_type == "i64"
    assert any(param.name == "f" for param in atoms[0].params)


def test_rust_contract_inference_handles_fn_trait_bound_arrow() -> None:
    """The ``->`` arrow in ``FnOnce() -> T`` bounds must not close the generic list."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = (
        "pub async fn await_blocking<F: FnOnce() -> T + Send, T: Send + 'static>(f: F) -> Result<T, JoinError> {\n"
        "    unsafe { TokioScope::scope_and_collect(|scope| scope.spawn_blocking(f)) }.await.1.pop().unwrap()\n"
        "}\n"
    )
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "await_blocking"
    assert atoms[0].return_type == "i64"


def test_typescript_return_type_recognizes_type_predicates() -> None:
    """TypeScript ``value is SomeType`` and ``asserts`` return types map to ``bool``."""
    from agent.cross_validation_foreign import _typescript_return_type

    assert _typescript_return_type("obj is TokenHeader") == "bool"
    assert _typescript_return_type("value is string") == "bool"
    assert _typescript_return_type("asserts obj is SomeType") == "bool"


def test_typescript_raw_return_expression_captures_multiline_parenthesized_return() -> None:
    """A single parenthesised return expression that spans several lines is captured whole."""
    from agent.cross_validation_foreign import _typescript_raw_return_expression

    body = (
        "{\n"
        "  return (\n"
        "    'alg' in objWithAlg &&\n"
        "    true\n"
        "  )\n"
        "}"
    )
    expr = _typescript_raw_return_expression(body)
    assert "'alg' in objWithAlg" in expr
    assert expr.endswith(")")


def test_typescript_raw_return_expression_returns_empty_for_multiple_returns() -> None:
    """Multiple top-level returns do not have a single deterministic postcondition."""
    from agent.cross_validation_foreign import _typescript_raw_return_expression

    body = "{\n  if (x) { return 1; }\n  return 2;\n}"
    assert _typescript_raw_return_expression(body) == ""


def test_typescript_contract_inference_balances_body_with_type_literal() -> None:
    """Nested type literals and ``if``/``return`` branches must not truncate the body
    or produce a contradictory ``result == false`` postcondition.
    """
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        "export function isTokenHeader(obj: unknown): obj is TokenHeader {\n"
        "  if (typeof obj === 'object' && obj !== null) {\n"
        "    const objWithAlg = obj as { [key: string]: unknown }\n"
        "    return (\n"
        "      'alg' in objWithAlg &&\n"
        "      true\n"
        "    )\n"
        "  }\n"
        "  return false\n"
        "}\n"
    )
    atoms = _infer_typescript_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "true"


def test_typescript_contract_inference_extracts_class_methods() -> None:
    """Class methods without the ``function`` keyword must be inferable as atoms."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        "export class StreamingApi {\n"
        "  async write(input: Uint8Array | string): Promise<StreamingApi> {\n"
        "    return this\n"
        "  }\n"
        "  abort() {\n"
        "    this.aborted = true\n"
        "  }\n"
        "  private static async bar(x: number) {\n"
        "    return x\n"
        "  }\n"
        "}\n"
    )
    atoms = _infer_typescript_contracts(source)
    names = {atom.name for atom in atoms}
    assert "write" in names
    assert "abort" in names
    assert "bar" in names


def test_typescript_contract_inference_class_method_with_callback_param_type() -> None:
    """A ``=>`` inside a class-method parameter type must not be mistaken for an arrow body."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        "class Api {\n"
        "  onAbort(listener: () => void | Promise<void>) {\n"
        "    this.subscribers.push(listener)\n"
        "  }\n"
        "}\n"
    )
    atoms = _infer_typescript_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "onAbort"
    assert atoms[0].ensures == "true"


def test_typescript_contract_inference_extracts_generic_arrow_functions() -> None:
    """Generic arrow functions like ``const f = <T>(x: T) => ...`` must produce atoms."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        "export const create = <T>(value: T): T => {\n"
        "  const boxed = { value }\n"
        "  return boxed.value\n"
        "}\n"
    )
    atoms = _infer_typescript_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "create"
    assert [p.name for p in atoms[0].params] == ["value"]
    assert atoms[0].return_type == "i64"


def test_typescript_arrow_functions_dedup_with_non_ascii_prefix() -> None:
    """Top-level arrow functions must not be duplicated when non-ASCII characters precede them."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        '// コメント\n'
        'const double = (x: number): number => x * 2\n'
    )
    atoms = _infer_typescript_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "double"
    assert [p.name for p in atoms[0].params] == ["x"]


def test_typescript_contract_inference_extracts_unparenthesized_arrow_functions() -> None:
    """Single-parameter arrow functions without parentheses must keep their parameter."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = "const inc = x => x + 1\n"
    atoms = _infer_typescript_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "inc"
    assert [p.name for p in atoms[0].params] == ["x"]
    assert atoms[0].ensures == "true"


def test_typescript_raw_return_expression_ignores_nested_callback_returns() -> None:
    """A ``return`` inside a nested callback arrow function must not be counted as a top-level return."""
    from agent.cross_validation_foreign import _typescript_raw_return_expression

    body = (
        "{\n"
        "  items.forEach((item) => { return item * 2; });\n"
        "  return items.length;\n"
        "}"
    )
    expr = _typescript_raw_return_expression(body)
    assert "items.length" in expr


def test_typescript_contract_inference_ignores_nested_function_returns() -> None:
    """A ``return`` inside a nested ``function`` declaration must not be counted as a top-level return."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        "export function outer(items: number[]): number {\n"
        "  function inner(x: number): number {\n"
        "    return x * 2;\n"
        "  }\n"
        "  return items.map(inner).length;\n"
        "}\n"
    )
    atoms = _infer_typescript_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].name == "outer"
    assert "items_map(inner).length" in atoms[0].ensures


def test_last_expression_ignores_leading_dot_numeric_literal() -> None:
    """A bare ``.0`` tuple-field/method-chain fragment must not be returned as the tail expression.

    ``.0`` is valid Python syntax for the float literal ``0.0``, but in Rust it is a
    fragment of a multi-line method/tuple chain such as
    ``std::mem::take(...).0.into_iter()...``. The line-based tail-expression scanner
    must not treat it as a complete return expression.
    """
    from agent.cross_validation_foreign import _last_expression

    body = (
        "Box::new(self.index.into_iter().enumerate().filter(|(_, i)| *i != NO_PAGE).flat_map(\n"
        "    move |(i, index)| {\n"
        "        let upper = i << LOG_PAGE_LEN;\n"
        "        std::mem::take(&mut self.page_table[index as usize])\n"
        "            .0\n"
        "            .into_iter()\n"
        "            .enumerate()\n"
        "            .filter_map(move |(lower, v)| {\n"
        "                v.map(|v| (Self::decompress_addr(upper + lower), v))\n"
        "            })\n"
        "    },\n"
        "))\n"
    )
    assert _last_expression(body) == ""


def test_last_expression_skips_return_inside_nested_closures() -> None:
    """``return`` statements inside closures/blocks must not be mistaken for the function tail."""
    from agent.cross_validation_foreign import _last_expression

    body = (
        "if code.is_empty() { return None; }\n"
        "let mut partial_match = None;\n"
        "self.iter()\n"
        "    .find(|(_, contract)| {\n"
        "        let Some(deployed_code) = &contract.deployed_bytecode else {\n"
        "            return false;\n"
        "        };\n"
        "        false\n"
        "    })\n"
        "    .or(partial_match)\n"
    )
    # The tail is a multi-line method chain that cannot be captured as a single line;
    # the nested ``return false`` must not be used as ``result == false``.
    assert _last_expression(body) == ""


def test_last_expression_ignores_braces_inside_string_literals() -> None:
    """Braces inside string/char literals must not corrupt depth tracking."""
    from agent.cross_validation_foreign import _last_expression

    body = (
        'let msg = "}";\n'
        "for x in v {\n"
        "    return 3;\n"
        "}\n"
        "0\n"
    )
    # The real tail is the final ``0`` on the top level, not the nested ``return 3``.
    assert _last_expression(body) == "0"


# --------------------------------------------------------------------------- #
# Layer B stage 2: syntax-tree expression analysis (with regex fallback)
# --------------------------------------------------------------------------- #


def test_syntax_tree_ignores_operators_inside_string_literal() -> None:
    """`/`, `[`, `+` inside a Solidity string literal are not real operators."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = _issues_for_expression("f", 'concat("a/b", "c[d]", "e+f")', "Solidity")
    assert issues == []


def test_syntax_tree_ignores_operators_inside_comment() -> None:
    """Operators inside a Rust line comment must not trigger safety issues."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = _issues_for_expression("f", "g() // a / b + c and d[e]", "Rust")
    assert issues == []


def test_syntax_tree_handles_nested_indexing() -> None:
    """`a[b[c]]` yields bounds for the real index `c < len_b`, not `b < len_a`."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = [i for i in _issues_for_expression("f", "a[b[c]]", "Rust") if "can index" in i.message]
    contracts = {contract for issue in issues for contract in issue.required_contracts}
    assert "c < len_b" in contracts
    assert not any("len_a" in contract for contract in contracts)


def test_syntax_tree_method_chain_operator_not_division() -> None:
    """`obj.a / obj.b` divides by a member access, not a free variable `b`/`a`."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    issues = _issues_for_expression("f", "obj.a / obj.b", "Rust")
    assert not any("divide by" in issue.message for issue in issues)

    real = _issues_for_expression("f", "a / b", "Rust")
    assert any("divide by `b`" in issue.message for issue in real)


def test_syntax_tree_addition_inside_index_and_call_receiver() -> None:
    """Additions embedded in a call receiver are excluded from overflow bounds."""
    from agent.cross_validation_foreign import _integer_overflow_requires_for_expression

    # `a + b.method()` -> `b` is a receiver, so no overflow pair is emitted.
    assert _integer_overflow_requires_for_expression("a + b.method()", "rust") == []


def test_regex_fallback_used_when_tree_sitter_unavailable(monkeypatch) -> None:
    """With tree-sitter forced unavailable, the regex heuristics still fire."""
    import agent.cross_validation_foreign as cvf
    import agent.strategies.foreign_code_strategy_helpers as helpers
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    monkeypatch.setattr(cvf.tree_sitter_extract, "analyze_expression", lambda *a, **k: None)
    monkeypatch.setattr(helpers.tree_sitter_extract, "analyze_expression", lambda *a, **k: None)

    issues = _issues_for_expression("f", "a / b", "Rust")
    assert any("divide by `b`" in issue.message for issue in issues)

    idx = _issues_for_expression("f", "values[idx]", "Go")
    assert any("can index `values[idx]`" in issue.message for issue in idx)

    reqs = cvf._integer_overflow_requires_for_expression("a + b", "rust")
    assert any("a + b <=" in req for req in reqs)


def test_go_regex_fallback_string_literal_return_spells_str(monkeypatch) -> None:
    """The non-tree-sitter Go fallback must spell the string type ``Str``.

    Lowercase ``string`` is not a known mumei type: upstream verification
    fails closed on unknown type annotations, so a string-literal-returning
    Go function extracted through the regex fallback would otherwise produce
    a spec that hard-errors instead of verifying.
    """
    import agent.cross_validation_foreign as cvf

    monkeypatch.setattr(cvf, "_infer_go_contracts_tree_sitter", lambda code: None)
    # Declared ``int`` with a string-literal body is the branch the
    # string-literal override covers: the declared type maps to ``i64``
    # before the override corrects it from the returned literal.
    atoms = cvf._infer_go_contracts(
        "package main\n\nfunc greet() int {\n\treturn \"hello\"\n}\n"
    )
    assert atoms, "regex fallback should extract the Go function"
    greet = next(atom for atom in atoms if atom.name == "greet")
    assert greet.return_type == "Str"


def test_regex_fallback_matches_tree_sitter_for_multilanguage(monkeypatch) -> None:
    """The tree-sitter and regex paths agree on canonical safety requirements."""
    import agent.cross_validation_foreign as cvf

    assert cvf._safety_requires_for_expression("values[idx]", "go") == (
        "idx >= 0 && idx < len_values"
    )
    assert cvf._safety_requires_for_expression("a / b", "rust") == "b != 0"

    monkeypatch.setattr(cvf.tree_sitter_extract, "analyze_expression", lambda *a, **k: None)
    assert cvf._safety_requires_for_expression("values[idx]", "go") == (
        "idx >= 0 && idx < len_values"
    )
    assert cvf._safety_requires_for_expression("a / b", "rust") == "b != 0"


def test_normalize_foreign_expression_strips_trailing_line_comments() -> None:
    """Trailing ``//`` comments must not leak into Mumei contract clauses."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression("x > 0 // always positive") == "(x > 0)"


def test_normalize_foreign_expression_preserves_comment_markers_inside_strings() -> None:
    """``//`` or ``/*`` inside string literals must not be treated as comments."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression('"a // b"') == '"a // b"'
    assert _normalize_foreign_expression("'/* not a comment */'") == "'/* not a comment */'"


def test_normalize_foreign_expression_strips_block_comments() -> None:
    """``/* ... */`` block comments must be removed before Mumei normalization."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression("x + 1 /* increment */ > 0") == "(x + 1  > 0)"


def test_normalize_foreign_expression_preserves_regex_literals_with_slashes() -> None:
    """JS/TS regex literals containing ``/`` must not be truncated as ``//`` comments."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression("str.replace(/\\//g, '_')") == "str_replace(/\\//g, '_')"
    assert _normalize_foreign_expression("str.replace(/_|_/g, '_')") == "str_replace(/_|_/g, '_')"
    assert _normalize_foreign_expression("x / /a/g") == "x / /a/g"


def test_normalize_foreign_expression_does_not_treat_division_as_regex() -> None:
    """Ordinary division ``a / b`` must not be consumed as a regex literal."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression("a / b") == "a / b"
    assert _normalize_foreign_expression("(a + b) / c") == "(a + b) / c"


def test_normalize_foreign_expression_parenthesizes_comparisons() -> None:
    """Comparison expressions that feed ``result == ...`` must be grouped."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression("i > i0") == "(i > i0)"
    assert _normalize_foreign_expression("a && b") == "(a and b)"


def test_normalize_foreign_expression_coerces_typeof_and_string_literals() -> None:
    """``typeof`` and string-literal comparisons are coerced to ``true``."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert (
        _normalize_foreign_expression("typeof value === 'object' && value !== null")
        == "(value != null)"
    )
    assert _normalize_foreign_expression("x == 'foo'") == "true"


def test_normalize_foreign_expression_rewrites_bit_shifts() -> None:
    """Bit shifts are rewritten to exponentiation so Mumei can lower them."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression("1 << n") == "(1 * 2**n)"
    assert _normalize_foreign_expression("x >> k") == "(x / 2**k)"


def test_typescript_contract_inference_strips_trailing_comments() -> None:
    """Arrow-function expression bodies with trailing line comments must not include the comment in ``ensures``."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        "const isRaw = (request: unknown): request is Request => 'headers' in request // comment\n"
    )
    atoms = _infer_typescript_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].ensures == "true"


def test_go_contract_inference_skips_blank_identifier_and_test_entry_points() -> None:
    """Go blank-identifier compile checks and test entry points must not become atoms."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = (
        "package ent\n"
        "func _() {}\n"
        "func TestFoo(t *testing.T) {}\n"
        "func BenchmarkBar(b *testing.B) {}\n"
        "func String() string { return \"\" }\n"
    )
    atoms = _infer_go_contracts(source)
    names = {atom.name for atom in atoms}
    assert names == {"String"}


def test_go_source_line_map_skips_blank_identifier_and_test_entry_points() -> None:
    """The Go source line map must also exclude test entry points and the blank identifier."""
    from agent.cross_validation_foreign import _infer_foreign_source_line_map

    source = (
        "package ent\n"
        "func _() {}\n"
        "func TestFoo() {}\n"
        "func String() string { return \"\" }\n"
    )
    line_map = _infer_foreign_source_line_map(source, "go")
    assert "String" in line_map
    assert "cross_validation_atom" not in line_map
    assert "TestFoo" not in line_map


def test_rust_contract_inference_skips_test_attribute_functions() -> None:
    """Rust functions annotated with ``#[test]`` or ``#[bench]`` must not become atoms."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = (
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    #[test]\n"
        "    fn calc_mean_empty() {}\n"
        "    #[bench]\n"
        "    fn bench_foo() {}\n"
        "    #[test]\n"
        "    #[should_panic]\n"
        "    fn ignored_test() {}\n"
        "}\n"
        "pub fn mean() -> u64 { 0 }\n"
    )
    atoms = _infer_rust_contracts(source)
    names = {atom.name for atom in atoms}
    assert names == {"mean"}


def test_verifier_treats_solidity_struct_only_as_no_functions() -> None:
    """Issue 1: struct-only Solidity files should not produce a verification error."""
    source = """pragma solidity >=0.6.2;

struct PoolKey {
    address currency0;
    address currency1;
    uint24 fee;
    int24 tickSpacing;
    address hooks;
}
"""
    result = ForeignCodeVerifier(mumei_bin="mumei").verify(source, "solidity")
    assert result["success"] is True
    assert result["errors"] == []
    assert result["verification"] is not None
    assert any("No function signatures were extracted" in w for w in result["warnings"])


def test_source_has_function_declarations() -> None:
    """_source_has_function_declarations correctly detects Solidity functions and struct-only sources."""
    from agent.strategies.foreign_code_strategy import _production_coverage_rows, _source_has_function_declarations

    assert _source_has_function_declarations("function f() {}", "solidity") is True
    assert (
        _source_has_function_declarations("struct S { uint x; }", "solidity") is False
    )
    assert _source_has_function_declarations("func F() {}", "go") is True
    assert _source_has_function_declarations("pub fn f() {}", "rust") is True
    assert _source_has_function_declarations("func TestFoo(t *testing.T) {}", "go") is False
    assert _source_has_function_declarations("func fuzzCopies[T any](t *testing.T, obj T) {}", "go") is False
    assert _source_has_function_declarations("// errorcheck\nfunc f() {}", "go") is False
    assert (
        _source_has_function_declarations("#[test]\nfn foo() {}", "rust") is False
    )
    assert (
        _source_has_function_declarations("#[test_log::test]\nfn foo() {}", "rust")
        is False
    )
    assert _source_has_function_declarations("#[test]\nfn foo() {}\nfn bar() {}", "rust") is True


def test_contract_lines_filters_go_human_language_preconditions() -> None:
    """Natural-language Go preconditions are lowered to true instead of invalid Mumei."""
    from agent.strategies.foreign_code_strategy_helpers import _contract_lines

    comment = "Precondition: the Types, Uses and Defs maps are populated."
    preconditions, _ = _contract_lines(comment)
    assert preconditions == ["true"]

    comment = "Precondition: path must not be empty."
    preconditions, _ = _contract_lines(comment)
    assert preconditions == ["true"]


def test_normalize_foreign_expression_coerces_undefined_and_bang() -> None:
    """``undefined`` comparisons and prefix ``!`` lower to Mumei booleans."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert (
        _normalize_foreign_expression("x !== undefined && !x")
        == "(x == false)"
    )
    assert _normalize_foreign_expression("x === undefined") == "false"
    assert _normalize_foreign_expression("x != undefined") == "true"


def test_typescript_return_type_infers_boolean_from_expression() -> None:
    """Arrow functions without an explicit return type are inferred as ``bool`` when appropriate."""
    from agent.cross_validation_foreign import _typescript_return_type

    assert _typescript_return_type("number", "typeof x !== 'undefined'") == "bool"
    assert _typescript_return_type("", "a > 0 && b < 10") == "bool"
    assert _typescript_return_type("number", "Array.from(...).filter(...)") == "i64"
    assert _typescript_return_type("number", "x + 1") == "i64"


def test_generic_safety_requires_skips_typescript_divisors() -> None:
    """JS/TS ``/`` and ``%`` by zero are not exceptions and must not add ``divisor != 0``."""
    from agent.cross_validation_foreign import _generic_safety_requires_for_expression

    assert _generic_safety_requires_for_expression("a / b", language="typescript") == []
    assert _generic_safety_requires_for_expression("a % b", language="javascript") == []
    assert _generic_safety_requires_for_expression("a / b", language="go") == ["b != 0"]


def test_ensures_for_return_expression_falls_back_for_strings() -> None:
    """String and compound boolean return expressions cannot be lowered, so ``ensures`` falls back to ``true``."""
    from agent.cross_validation_foreign import _ensures_for_return_expression

    assert _ensures_for_return_expression('"/" + suffix', "string") == "true"
    # Mumei's vacuity-check lowerer only supports ``result == <bool var/lit>``.
    assert _ensures_for_return_expression("(x > 0)", "bool") == "true"
    assert _ensures_for_return_expression("(x and y)", "bool", {"x", "y"}) == "true"
    assert _ensures_for_return_expression("x", "bool", {"x"}) == "result == x"
    assert _ensures_for_return_expression("true", "bool") == "result == true"


def test_ensures_for_return_expression_suppresses_canonical_str_return_type() -> None:
    """The canonical Mumei string spelling ``Str`` must hit the same suppression guard as lowercase ``string``.

    ``_mumei_return_type`` canonicalizes every string annotation to ``Str``, so a guard comparing
    against lowercase ``string`` alone never fires and string-equality identity clauses reach the
    lowering layer, where they predictably fail as encoding-gap noise.
    """
    from agent.cross_validation_foreign import _ensures_for_return_expression

    assert _ensures_for_return_expression("target", "Str", {"target"}) == "true"
    assert _ensures_for_return_expression("target", "string", {"target"}) == "true"
    # Non-string returns are unaffected.
    assert _ensures_for_return_expression("x", "i64", {"x"}) == "result == x"


def test_typescript_string_validator_identity_clause_is_vacuous() -> None:
    """TS validate-and-return functions over ``unknown`` params must not emit string-equality identity clauses."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = (
        "export function validateTarget(target: unknown): string {\n"
        "  if (typeof target !== \"string\") { throw new Error(\"bad\"); }\n"
        "  return target;\n"
        "}\n"
    )
    atoms = _infer_typescript_contracts(source)
    target = [atom for atom in atoms if atom.name == "validateTarget"][0]
    assert target.return_type == "Str"
    assert target.ensures == "true"


def test_python_string_identity_clause_is_vacuous() -> None:
    """Python functions returning a string parameter must not emit string-equality identity clauses."""
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts("def stage(path: str) -> str:\n    return path\n")
    stage = [atom for atom in atoms if atom.name == "stage"][0]
    assert stage.return_type == "Str"
    assert stage.ensures == "true"


def test_python_receiver_state_len_clause_omits_receiver() -> None:
    """State is unrepresentable, but the builtin length still bounds the result."""
    from agent.cross_validation_foreign import _infer_python_contracts

    source = (
        "class Store:\n"
        "    def open_count(self) -> int:\n"
        "        return len(self._connections)\n"
    )
    atoms = _infer_python_contracts(source)
    count = [atom for atom in atoms if atom.name == "open_count"][0]
    assert count.ensures == "result >= 0"


def test_is_expression_lowerable_rejects_receiver_references() -> None:
    """``self``/``this``/``cls`` tokens denote object state and can never lower."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert _is_expression_lowerable("len(self._connections)", set(), {}, set()) is False
    assert _is_expression_lowerable("this.count + 1", {"x"}, {}, set()) is False
    # Plain parameter expressions stay lowerable.
    assert _is_expression_lowerable("len(items)", {"items"}, {}, set()) is True
    assert _is_expression_lowerable("x + 1", {"x"}, {}, set()) is True


def test_ensures_for_return_expression_falls_back_for_unknown_field_access() -> None:
    """Boolean field accesses on parameters cannot be lowered, so ``ensures`` falls back to ``true``."""
    from agent.cross_validation_foreign import _ensures_for_return_expression

    assert _ensures_for_return_expression("(role_delegatable == false)", "bool", {"role"}) == "true"
    # Known property/method names and method calls are still lowerable.
    assert _ensures_for_return_expression("items_map(inner).length", "i64", {"items"}) == "result == items_map(inner).length"
    assert _ensures_for_return_expression("fork_HashTreeRoot()", "i64", {"fork"}) == "result == fork_HashTreeRoot()"


def test_ensures_for_return_expression_falls_back_for_ternary_and_closures() -> None:
    """Ternary and arrow-function return bodies cannot be lowered, so ``ensures`` is ``true``."""
    from agent.cross_validation_foreign import _ensures_for_return_expression

    assert _ensures_for_return_expression("zeroForOne ? a : b", "i64", {"zeroForOne"}) == "true"
    assert _ensures_for_return_expression("queries_some((q) => len_entries > 0)", "bool", {"queries"}) == "true"


def test_ensures_for_return_expression_falls_back_for_map_index() -> None:
    """Go map key access cannot be lowered to a Mumei equality."""
    from agent.cross_validation_foreign import _ensures_for_return_expression

    assert _ensures_for_return_expression("m[s]", "i64", {"m", "s"}, param_types={"m": "map[string]int"}) == "true"
    assert _ensures_for_return_expression("(*m)[s]", "i64", {"m", "s"}, param_types={"m": "*map[string]int"}) == "true"


def test_ensures_for_return_expression_falls_back_for_multi_declared_local() -> None:
    """A return of a multi-variable short-declaration local should not be lowered."""
    from agent.cross_validation_foreign import _ensures_for_return_expression, _local_variable_names

    body = '''
func QueryBool(name string) bool {
    v, _ := strconv.ParseBool(name)
    return v
}
'''
    local_names = _local_variable_names(body, "go")
    assert "v" in local_names
    assert _ensures_for_return_expression("v", "bool", {"name"}, local_names=local_names) == "true"


def test_is_expression_lowerable_rejects_jsx() -> None:
    """JSX/TSX element literals cannot be lowered into Mumei equalities."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert _is_expression_lowerable("(<Component prop={x} />", {"x"}) is False
    assert _is_expression_lowerable("x + 1", {"x"}) is True


def test_raw_return_statement_expression_handles_multiline_ternary() -> None:
    """Multi-line Solidity/TypeScript ternary returns must be captured in full."""
    from agent.cross_validation_foreign import _raw_return_statement_expression

    source = '''{
        return zeroForOne
            ? getNextSqrtPriceFromAmount0RoundingUp(s, l, a, true)
            : getNextSqrtPriceFromAmount1RoundingDown(s, l, a, true);
    }'''
    expr = _raw_return_statement_expression(source)
    assert "?" in expr and ":" in expr


def test_normalize_bitwise_and_and_inline_constants() -> None:
    """Solidity ``&`` rewrites to ``bit_and`` and constants are inlined."""
    from agent.cross_validation_foreign import _normalize_foreign_expression, _normalize_bitwise_and

    assert _normalize_foreign_expression("self & OVERRIDE_FEE_FLAG != 0", {"OVERRIDE_FEE_FLAG": 0x400000}) == "(bit_and(self, 4194304) != 0)"
    assert _normalize_foreign_expression("self & REMOVE_OVERRIDE_MASK", {"REMOVE_OVERRIDE_MASK": 0xBFFFFF}) == "bit_and(self, 12582911)"
    # Chained ``&`` and parenthesised operands must also collapse to nested bit_and.
    assert _normalize_bitwise_and("a & b & c") == "bit_and(bit_and(a, b), c)"
    assert _normalize_bitwise_and("(a & b) & c") == "bit_and(bit_and(a, b), c)"


def test_extract_go_unicode_identifier() -> None:
    """Go identifiers containing non-ASCII letters are extracted and audited."""
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    source = """package þfoo

var þbarV int = 101

func þbar(x int) int {
    defer func() { þbarV += 3 }()
    return þblix(x)
}

func þblix(x int) int {
    defer func() { þbarV += 9 }()
    return þbarV + x
}
"""

    specs = ForeignCodeExtractor().extract_go(source)
    names = {s.function_name for s in specs}
    assert names == {"þbar", "þblix"}


def test_extract_go_caller_contracts_from_doc() -> None:
    """Go doc comments such as ``r must not be empty`` are turned into ``requires r != nil``."""
    from agent.strategies.foreign_code_strategy import _extract_go_caller_contracts

    assert _extract_go_caller_contracts("Next returns the next ring element. r must not be empty.") == ["r != nil"]
    assert _extract_go_caller_contracts("Move moves the ring. r must not be nil.") == ["r != nil"]
    assert _extract_go_caller_contracts("No contract here.") == []


def test_go_nil_guarded_return_values() -> None:
    """``if x == nil { return }`` should prevent spurious nil-deref issues on the final return."""
    from agent.strategies.foreign_code_strategy_helpers import _go_nil_guarded_return_values

    assert _go_nil_guarded_return_values("if fork == nil { return [] } return fork.HashTreeRoot()") == {"fork"}
    assert _go_nil_guarded_return_values("if x != nil { return x } return y") == set()


def test_normalize_foreign_expression_inlines_go_char_literals() -> None:
    """Go rune literals are lowered to integer code points for Mumei."""
    from agent.cross_validation_foreign import _normalize_foreign_expression

    assert _normalize_foreign_expression("'A'", language="go") == "65"
    assert _normalize_foreign_expression("c >= 'A' && c <= 'Z'", language="go") == "(c >= 65 and c <= 90)"


def test_local_variable_names_detects_single_letter_locals() -> None:
    """Single-letter locals declared with var/let/const must be recognised."""
    from agent.cross_validation_foreign import _local_variable_names

    assert _local_variable_names("var m = regMask{}", "go") == {"m"}
    assert _local_variable_names("let m = 1;", "rust") == {"m"}
    assert _local_variable_names("const m = 0;", "typescript") == {"m"}
    assert _local_variable_names("uint m = 0;", "solidity") == {"m"}


def test_raw_return_statement_expression_masks_nested_go_function_literals() -> None:
    """Returns inside nested closures must not leak into the outer function."""
    from agent.cross_validation_foreign import _raw_return_statement_expression, _all_return_expressions

    body = 'sort.Slice(deps, func(i, j int) bool { return deps[i].order() < deps[j].order() })\nreturn nil'
    assert _raw_return_statement_expression(body, "go") == "nil"
    assert _all_return_expressions(body, "go") == ["nil"]


def test_raw_return_statement_expression_ignores_func_type_fields() -> None:
    """String contents next to a ``func`` type field must not be parsed as a return."""
    from agent.cross_validation_foreign import _raw_return_statement_expression

    body = '''tests := []struct {
        name      string
        callback  func(string) error
    }{
        {
            name: "does not return deleted object",
        },
    }
    return true
'''
    assert _raw_return_statement_expression(body, "go") == "true"


def test_all_return_expressions_stops_at_case_labels() -> None:
    """Go ``switch`` ``case`` / ``default`` labels terminate a return expression."""
    from agent.cross_validation_foreign import _all_return_expressions

    body = """switch x {
case 1:
    return 1
case 2:
    if y {
        return 2
    }
default:
    return 3
}
return 0"""
    assert _all_return_expressions(body, "go") == ["1", "2", "3", "0"]


def test_all_return_expressions_does_not_chop_case_suffixed_identifiers() -> None:
    """Return values whose names contain ``case`` or ``default`` are not truncated."""
    from agent.cross_validation_foreign import _all_return_expressions

    body = """switch x {
case 1:
    return lowercase
case 2:
    return snake_case
}
return is_default"""
    assert _all_return_expressions(body, "go") == ["lowercase", "snake_case", "is_default"]


def test_infer_go_contracts_ignores_comments_in_switch_cases() -> None:
    """Comments with ``/`` inside a switch case must not produce spurious divisors."""
    from agent.cross_validation_foreign import _infer_go_contracts

    source = '''package demo
func f(x int) int {
    switch x {
    case 1:
        // See: https://example.org/p/path
        return 1
    default:
        return 0
    }
}
'''
    atoms = _infer_go_contracts(source)
    f_atom = next(a for a in atoms if a.name == "f")
    assert f_atom.requires == "true"


def test_detect_go_safety_issues_skips_sort_interface_index_bounds() -> None:
    """sort.Interface Less/Swap parameters are guaranteed in-bounds by the caller."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''
package demo
type byPos struct{ a []*T }
func (x byPos) Less(i, j int) bool { return x.a[i].Pos() < x.a[j].Pos() }
'''
    issues = _detect_go_safety_issues(source)
    assert not any("index" in issue.message for issue in issues)


def test_issues_for_expression_respects_nonzero_guard() -> None:
    """A preceding ``rate > 0`` guard suppresses divide-by-zero on ``rate``."""
    from agent.strategies.foreign_code_strategy_helpers import _issues_for_expression

    expr = "rate > 0 && cheaprandu64()%rate == 0"
    issues = _issues_for_expression("Sample", expr, "Go")
    assert not any("divide" in issue.message.lower() for issue in issues)


def test_guaranteed_nonzero_with_no_spaces_around_operator() -> None:
    """Short-circuit guard detection must work without whitespace around ``&&``."""
    from agent.strategies.foreign_code_strategy_helpers import _guaranteed_nonzero_in_expression

    assert "rate" in _guaranteed_nonzero_in_expression("rate>0&&(cheaprandu64()%rate==0)")
    assert "x" in _guaranteed_nonzero_in_expression("(x!=0)&&(1/x)")


def test_i64_overflow_safety_issue_skips_pointer_arithmetic() -> None:
    """Pointer conversions such as ``muintptr(x + y)`` should not emit i64 overflow issues."""
    from agent.strategies.foreign_code_strategy_helpers import _i64_overflow_safety_issue

    assert _i64_overflow_safety_issue("WaitListHead", "highBits", "mutexMOffset", "Go", "muintptr(highBits + mutexMOffset)") is None


def test_is_expression_lowerable_rejects_multi_token_local_variables() -> None:
    """Expressions that reference local variables must not be lowered into postconditions."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert _is_expression_lowerable("epochStart and altairEpoch", {"slot"}, local_names={"epochStart", "altairEpoch"}) is False
    assert _is_expression_lowerable("m > 0", set(), local_names={"m"}) is False


def test_is_expression_lowerable_rejects_object_literals() -> None:
    """Object literals cannot be lowered into a Mumei equality."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert _is_expression_lowerable("{ a: 1, b: 2 }", {"x"}) is False


def test_is_expression_lowerable_rejects_method_access_on_index_results() -> None:
    """Method or field access on an index result cannot be lowered."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert _is_expression_lowerable("ids[i].Pos() < ids[j].Pos()", {"ids", "i", "j"}) is False
    assert _is_expression_lowerable("slot + 1", {"slot"}, local_names=set()) is True


def test_extract_solidity_interface_as_trusted_atoms() -> None:
    """Solidity interfaces with no function body should be extracted as trusted specs."""
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    source = '''
interface IERC4626 {
    function asset() external view returns (address assetTokenAddress);
    function convertToShares(uint256 assets) external view returns (uint256 shares);
}
'''
    specs = ForeignCodeExtractor().extract_solidity(source)
    assert [s.function_name for s in specs] == ["asset", "convertToShares"]
    assert all(s.return_type == "i64" for s in specs if s.function_name == "asset")
    assert all(s.preconditions == [] for s in specs)


def test_go_method_receiver_type() -> None:
    """Receiver types are extracted from Go method parameter lists."""
    from agent.strategies.foreign_code_strategy_helpers import _go_method_receiver_type

    assert _go_method_receiver_type("f *durationOrCountFlag") == "*durationOrCountFlag"
    assert _go_method_receiver_type("b *B, n int") == "*B"
    assert _go_method_receiver_type("s string, n int") is None


def test_go_flag_value_receiver_types() -> None:
    """A type with String + Set methods and a pointer String receiver is recognised as flag.Value."""
    from agent.strategies.foreign_code_strategy_helpers import _go_flag_value_receiver_types

    class Fn:
        def __init__(self, name: str, params_text: str):
            self.name = name
            self.params_text = params_text

    functions = [
        Fn("String", "f *durationOrCountFlag"),
        Fn("Set", "f *durationOrCountFlag, s string"),
        Fn("String", "r BenchmarkResult"),
    ]
    assert _go_flag_value_receiver_types(functions) == {"*durationOrCountFlag"}


def test_i64_overflow_safety_issue_skips_local_variables() -> None:
    """Overflow checks cannot be expressed as preconditions on local variables."""
    from agent.strategies.foreign_code_strategy_helpers import _i64_overflow_safety_issue

    assert _i64_overflow_safety_issue("indexTagEnd", "res", "i", "Go", "res + i", local_names={"res", "i"}) is None


def test_go_method_receiver_helpers() -> None:
    """Receiver name/type extraction distinguishes methods from functions."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _go_method_receiver_name,
        _go_method_receiver_type,
    )

    assert _go_method_receiver_name("f *FlagSet") == "f"
    assert _go_method_receiver_type("f *FlagSet") == "*FlagSet"
    assert _go_method_receiver_name("name string, n int") is None
    assert _go_method_receiver_type("name string, n int") is None


def test_go_caller_contract_receiver_types_flagset() -> None:
    """flag.FlagSet is identified as a caller-contract receiver type."""
    from agent.strategies.foreign_code_strategy_helpers import _go_caller_contract_receiver_types

    source = "package flag\n\ntype FlagSet struct { formal map[string]*Flag }\n"
    assert _go_caller_contract_receiver_types(source) == {"FlagSet"}
    assert _go_caller_contract_receiver_types("package other\ntype FlagSet struct {}") == set()


def test_detect_go_safety_issues_suppresses_flagset_nil() -> None:
    """Nil-deref issues on *FlagSet methods are caller-contract false positives."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''
package flag

type FlagSet struct { formal map[string]*Flag }

func (f *FlagSet) Lookup(name string) *Flag {
    return f.formal[name]
}

func (f *FlagSet) Set(name, value string) error {
    flag := f.formal[name]
    _ = flag
    return nil
}
'''
    issues = _detect_go_safety_issues(source)
    assert all(i.function_name not in {"Lookup", "Set"} for i in issues)


def test_detect_go_safety_issues_suppresses_flag_value_get() -> None:
    """flag.Value Get methods are called by the flag package with non-nil receivers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''
package flag

type boolValue bool

func (b *boolValue) Set(s string) error { *b = boolValue(s == "true"); return nil }
func (b *boolValue) String() string { return strconv.FormatBool(bool(*b)) }
func (b *boolValue) Get() any { return bool(*b) }
'''
    issues = _detect_go_safety_issues(source)
    assert not any(i.function_name in {"String", "Get"} for i in issues)


def test_detect_safety_issues_skips_generated_files() -> None:
    """Generated source files are not audited for safety issues."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '// Code generated by stringer; DO NOT EDIT.\n\nfunc (i Tag) String() string { return _Tag_index_0[i] }'
    assert _detect_safety_issues(source, "go") == []


def test_detect_safety_issues_skips_goexperiment_files() -> None:
    """Go files gated by ``goexperiment`` build tags are skipped on the production path."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """//go:build goexperiment.simd

package simd_test

func add[T number](x, y T) T { return x + y }
"""
    assert _detect_safety_issues(source, "go") == []


def test_detect_solidity_safety_issues_skips_mapping_key_access() -> None:
    """Solidity mapping key access is always safe and should not require index bounds."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''
pragma solidity ^0.8.0;

contract C {
    mapping(uint256 => uint256) private _values;

    function get(uint256 key) public view returns (uint256) {
        return _values[key];
    }
}
'''
    issues = _detect_safety_issues(source, "solidity")
    assert not any("_values" in i.message for i in issues)


def test_detect_solidity_safety_issues_default_checked_division_by_zero() -> None:
    """Solidity >=0.8 reverts on division by zero by default, so no contract is needed."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''
pragma solidity ^0.8.0;

contract C {
    function div(uint256 a, uint256 b) internal pure returns (uint256) {
        return a / b;
    }

    function mod(uint256 a, uint256 b) internal pure returns (uint256) {
        return a % b;
    }
}
'''
    issues = _detect_safety_issues(source, "solidity")
    assert not any("b" in i.message and "non-zero" in i.message for i in issues)


def test_detect_rust_safety_issues_static_str_return() -> None:
    """Rust functions returning ``&'static str`` should not produce int-ensures errors."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''
pub trait AsMetricStr {
    fn as_metric_str(&self) -> &\'static str;
}

impl AsMetricStr for X {
    fn as_metric_str(&self) -> &\'static str {
        "restore"
    }
}
'''
    issues = _detect_safety_issues(source, "rust")
    assert not any("restore" in i.message for i in issues)


def test_detect_go_safety_issues_top_nil_guarded_receiver() -> None:
    """Receivers checked with ``if s == nil { return }`` at the top are non-nil."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package models
type NotificationSettings struct{ a, b int }
func (s *NotificationSettings) Validate() error {
    if s == nil {
        return nil
    }
    if s.a != 0 && s.b != 0 {
        return nil
    }
    return nil
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("s" in i.message and "non-nil" in i.message for i in issues)


def test_detect_go_safety_issues_word_bits_nonzero() -> None:
    """Go word-size constant ``_W`` is always nonzero and should not trigger divide-by-zero checks."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package bigmod
func addMulVVW1024(z, x *uint, y uint) (c uint) {
    return addMulVVWWasm(z, x, y, 1024/_W)
}
func addMulVVWWasm(z, x *uint, y uint, n uintptr) (carry uint) { return 0 }
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("_W" in i.message and "non-zero" in i.message for i in issues)


def test_detect_ts_safety_issues_mask_nested_arrow_functions() -> None:
    """Nested arrow functions in a TypeScript object literal must not leak into the outer function."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''
export const getJoinByLabelsTransformer: () => any = () => ({
  id: 'joinByLabels',
  transformer: (options: any) => {
    return (data: any[]) => {
      if (!data || !data.length) {
        return data;
      }
      return [data.map((frame) => frame.refId).join('-')];
    };
  },
});
'''
    issues = _detect_safety_issues(source, "typescript")
    assert not any("data" in i.message for i in issues)


def test_detect_go_safety_issues_dual_len_loop_guarded() -> None:
    """``for i := 0; i < len(x) && i < len(y); i++`` guards both ``x[i]`` and ``y[i]``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package demo
func nameLess(x, y string) bool {
    for i := 0; i < len(x) && i < len(y); i++ {
        if x[i] != y[i] {
            return x[i] < y[i]
        }
    }
    return len(x) < len(y)
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_binary_search_guarded() -> None:
    """Binary-search midpoint ``m`` indexing ``All[m]`` is bounded by ``len(All)``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package godebugs
var All []Info
type Info struct{ Name string }
func Lookup(name string) *Info {
    lo := 0
    hi := len(All)
    for lo < hi {
        m := int(uint(lo+hi) >> 1)
        mid := All[m].Name
        if name == mid {
            return &All[m]
        }
        if name < mid {
            hi = m
        } else {
            lo = m + 1
        }
    }
    return nil
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_rand_modulo_param_nonzero() -> None:
    """A function returning ``randInt() % n`` implicitly requires ``n != 0``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package net
func runtime_rand() uint64
func randInt() int { return int(uint(runtime_rand()) >> 1) }
func randIntn(n int) int {
    return randInt() % n
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("n=0" in str(i.counterexample) for i in issues)


def test_detect_go_safety_issues_block_receiver_nonnil() -> None:
    """Methods on compiler/graph ``*Block`` receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package ssa
type Block struct{ ID int; Kind int }
func (b *Block) String() string {
    return fmt.Sprintf("b%d", b.ID)
}
func (b *Block) Log() {
    _ = b.Kind
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message for i in issues)


def test_detect_go_safety_issues_negative_or_len_guard() -> None:
    """``if id < 0 || int(id) >= len(arr) { return }`` guards ``arr[id]``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package gob
var idToTypeSlice []int
func idToType(id int32) int {
    if id < 0 || int(id) >= len(idToTypeSlice) {
        return 0
    }
    return idToTypeSlice[id]
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("idToTypeSlice" in i.message and "bounds" in i.message for i in issues)


def test_detect_go_safety_issues_hpke_sender_recipient_nonnil() -> None:
    """crypto/hpke Sender/Recipient receivers are non-nil when methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package hpke
type context struct{ export func(string, uint16) ([]byte, error) }
type Sender struct{ *context }
func (s *Sender) Export(ctx string, l int) ([]byte, error) {
    return s.export(ctx, uint16(l))
}
type Recipient struct{ *context }
func (r *Recipient) Export(ctx string, l int) ([]byte, error) {
    return r.export(ctx, uint16(l))
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message for i in issues)


def test_detect_go_safety_issues_abi_type_metadata_nonnil() -> None:
    """runtime/abi type descriptor receivers are non-nil when methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package abi
type Type struct{ Kind_ uint8 }
func (t *Type) Kind() uint8 { return t.Kind_ }
type FuncType struct{ Type }
func (t *FuncType) NumIn() int { return 0 }
type InterfaceType struct{ Type }
func (t *InterfaceType) NumMethod() int { return 0 }
type StructField struct{ Name string }
func (f *StructField) Embedded() bool { return false }
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message for i in issues)


def test_detect_go_safety_issues_waitreason_and_runtime_ptr_nonnil() -> None:
    """runtime waitReason and maybeTraceablePtr are non-nil when methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package runtime
type waitReason uint8
var waitReasonStrings = [...]string{""}
var isWaitingForSuspendG = [len(waitReasonStrings)]bool{}
func (w waitReason) isWaitingForSuspendG() bool { return isWaitingForSuspendG[w] }
type maybeTraceablePtr struct{ vu uintptr }
func (p *maybeTraceablePtr) get() unsafe.Pointer { return unsafe.Pointer(p.vu) }
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message or "bounds" in i.message for i in issues)


def test_detect_go_safety_issues_math_gamma_float_divisor() -> None:
    """math.Gamma small-case denominator is a floating-point expression."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package math
func Gamma(x float64) float64 {
    const Euler = 0.5772
    if x == 0 {
        return Inf(1)
    }
    z := 1.0
    return z / ((1 + Euler*x) * x)
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("divide by" in i.message for i in issues)


def test_detect_go_safety_issues_tls_msg_and_cryptobyte_nonnil() -> None:
    """crypto/tls message and cryptobyte.String receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package tls
import "golang.org/x/crypto/cryptobyte"
type clientHelloMsg struct{ vers uint16 }
func (m *clientHelloMsg) marshal() ([]byte, error) { return nil, nil }
func readUint8LengthPrefixed(s *cryptobyte.String, out *[]byte) bool {
    return s.ReadUint8LengthPrefixed((*cryptobyte.String)(out))
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message for i in issues)


def test_detect_go_safety_issues_runtime_trace_time_div_nonzero() -> None:
    """runtime traceTimeDiv is a compile-time non-zero constant."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package runtime
const traceTimeDiv = 64
func traceClockNow() uint64 { return uint64(cputicks() / traceTimeDiv) }
'''
    issues = _detect_go_safety_issues(source)
    assert not any("divide by" in i.message for i in issues)


def test_detect_go_safety_issues_reverse_loop_len_minus_k() -> None:
    """Reverse for loops starting at len(arr) - k are bounded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package cover
import "strings"
func PackageName() string {
    elems := strings.Split("foo/bar", "/")
    for i := len(elems) - 2; i >= 0; i-- {
        if elems[i] != "" { return elems[i] }
    }
    return ""
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_debug_elf_file_nonnil() -> None:
    """debug/elf File and Prog receivers are non-nil when methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package elf
type File struct { Class uint8 }
func (f *File) getSymbols() uint8 { return f.Class }
type Prog struct { sr *Section }
type Section struct{}
func (p *Prog) Open() *Section { return p.sr }
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message for i in issues)


def test_detect_go_safety_issues_binary_search_lo_guarded() -> None:
    """Binary-search ``lo`` is non-negative and a subsequent ``lo < len(arr)`` guard is enough."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package unicode
type foldPair struct{ From, To uint16 }
var caseOrbit []foldPair
func SimpleFold(r rune) rune {
    lo := 0
    hi := len(caseOrbit)
    for lo < hi {
        m := int(uint(lo+hi) >> 1)
        if rune(caseOrbit[m].From) < r {
            lo = m + 1
        } else {
            hi = m
        }
    }
    if lo < len(caseOrbit) && rune(caseOrbit[lo].From) == r {
        return rune(caseOrbit[lo].To)
    }
    return r
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_unicode_case_range_nonnil() -> None:
    """unicode CaseRange helper functions receive a live, non-nil pointer."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package unicode
type CaseRange struct{ Lo, Hi uint32; Delta [3]int32 }
func convertCase(c int, r rune, cr *CaseRange) rune {
    return r + cr.Delta[c]
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message for i in issues)


def test_detect_go_safety_issues_ssa_value_nonnil() -> None:
    """cmd/compile/internal/ssa *Value helpers receive a live node."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package ssa
type Value struct{ Type int }
func offsetFrom(from *Value, offset int64) int {
    return from.Type
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("dereference" in i.message for i in issues)


def test_detect_go_safety_issues_slices_index_func_guarded() -> None:
    """slices.IndexFunc result guarded by ``i >= 0`` is a valid index."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package main
import "slices"
type Command struct{ Name string }
func checkCommandList(commands []*Command, name string) *Command {
    if i := slices.IndexFunc(commands, func(c *Command) bool { return c.Name == name }); i >= 0 {
        return commands[i]
    }
    return nil
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_bitmap_bitset_word_index() -> None:
    """Bitmap bitset helpers divide an unsigned bit index by 32."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package loader
type Sym uint32
type Bitmap []uint32
func (bm Bitmap) Set(i Sym) {
    n, r := uint(i)/32, uint(i)%32
    bm[n] |= 1 << r
}
func (bm Bitmap) Has(i Sym) bool {
    n, r := uint(i)/32, uint(i)%32
    return bm[n]&(1<<r) != 0
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("bounds" in i.message for i in issues)


def test_detect_safety_issues_typescript_nullish_coalescing_return() -> None:
    """``return a ?? b;`` must not swallow the rest of the function body."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''export function calculateFieldDisplayName(
  field: Field,
  frame?: DataFrame,
  allFrames?: DataFrame[],
  commonLabels?: Labels
): string {
  if (field.type === FieldType.time && !field.labels) {
    return displayName ?? TIME_SERIES_TIME_FIELD_NAME;
  }

  let parts: string[] = [];

  if (allFrames && allFrames.length > 1) {
    for (let i = 1; i < allFrames.length; i++) {
      const f = allFrames[i];
    }
  }

  return displayName;
}
'''
    issues = _detect_safety_issues(source, 'typescript')
    assert not any('allFrames' in i.message for i in issues)


def test_detect_ts_safety_issues_truthiness_guarded_length() -> None:
    """``message && message.length`` is guarded by the truthiness check."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''export function isMessageTooLong(message?: string) {
  return message && message.length > 500;
}
'''
    issues = _detect_safety_issues(source, 'typescript')
    assert not any("message" in i.message for i in issues)


def test_detect_go_safety_issues_zero_guarded_nonzero_local() -> None:
    """Local variables checked with ``if v == 0 { return }`` are safe divisors."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package main

import "time"

func jitterForKey(maxAge time.Duration) int {
	if maxAge <= 0 {
		return 0
	}
	h := uint64(123)
	jitterRange := uint64(maxAge / 2)
	if jitterRange == 0 {
		return 0
	}
	return int(h % jitterRange)
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "jitterForKey" for i in issues)


def test_detect_go_safety_issues_modulo_len_index_guard() -> None:
    """``idx := unsignedValue % len(arr)`` bounds ``idx`` for ``arr[idx]``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package trace

var colorForTask = []string{"red", "green", "blue"}

func pickTaskColor(id uint64) string {
	idx := id % uint64(len(colorForTask))
	return colorForTask[idx]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "pickTaskColor" for i in issues)


def test_detect_go_safety_issues_signed_modulo_len_index_is_guarded() -> None:
    """Signed non-negative ``idx := expr % len(arr)`` bounds ``arr[idx]`` when
    ``arr`` is provably non-empty (symmetric to Rust ``% container.len()``)."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package changes

func pickChange(paths []string) string {
	names := []string{"add", "update", "delete"}
	k := len(names)
	idx := k % len(names)
	return names[idx]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "pickChange" for i in issues)


def test_detect_go_safety_issues_modulo_empty_container_not_guarded() -> None:
    """``idx := expr % len(container)`` stays flagged when the container may be
    empty (unknown-length slice parameter): ``expr % 0`` panics, so the bounds
    obligation is preserved."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package changes

func pickChange(changes []string) string {
	k := len(changes)
	idx := k % len(changes)
	return changes[idx]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert any(
        i.function_name == "pickChange" and "can index" in i.message for i in issues
    )


def test_detect_go_safety_issues_signed_modulo_negative_dividend_not_guarded() -> None:
    """A signed, possibly-negative dividend keeps the warning: Go ``%`` yields a
    negative result for a negative dividend, so ``arr[idx]`` may be out of bounds."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package changes

var palette = []string{"red", "green", "blue"}

func colorFor(h int) string {
	idx := h % len(palette)
	return palette[idx]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert any(
        i.function_name == "colorFor" and "can index" in i.message for i in issues
    )


def test_detect_go_safety_issues_range_over_map_key_modulo_not_guarded() -> None:
    """A range over a map binds the *key* (not a 0-based index) to the first
    variable. For a signed-int key type the key can be negative, so Go ``%``
    can yield a negative index — the bounds warning must be preserved."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package changes

var colors = []string{"red", "green", "blue"}

func colorForTask(taskMap map[int]string) string {
	for id := range taskMap {
		idx := id % len(colors)
		return colors[idx]
	}
	return ""
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert any(
        i.function_name == "colorForTask" and "can index" in i.message
        for i in issues
    )


def test_detect_go_safety_issues_range_over_slice_index_modulo_is_guarded() -> None:
    """The companion safe case: ranging over a slice binds a genuine 0-based
    index, so ``slice[i % len(nonEmpty)]`` remains bounds-safe (guards against
    the map fix over-broadening and re-introducing the false positive)."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package changes

var colors = []string{"red", "green", "blue"}

func colorForItem(items []string) string {
	for i := range items {
		idx := i % len(colors)
		return colors[idx]
	}
	return ""
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "colorForItem" for i in issues)


def test_detect_go_safety_issues_2d_slice_loop_col_index() -> None:
    """Range over a 2-D slice with inner non-nil guard implies the index is valid."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package util

import "fmt"

func Typeof(values [][]any, colIndex int) string {
	for _, value := range values {
		if value != nil && value[colIndex] != nil {
			return fmt.Sprintf("%T", value[colIndex])
		}
	}
	return "null"
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "Typeof" for i in issues)


def test_detect_go_safety_issues_loop_bound_overflow_guard() -> None:
    """Compiler loop-bound helpers compare ``x`` with ``min+y`` / ``max-y``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssa

func subWillUnderflow(x, y, min int64) bool {
	if y < 0 {
		base.Fatalf("expecting positive value")
	}
	return x < min+y
}

func addWillOverflow(x, y, max int64) bool {
	if y < 0 {
		base.Fatalf("expecting positive value")
	}
	return x > max-y
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name in {"subWillUnderflow", "addWillOverflow"} for i in issues)


def test_detect_go_safety_issues_nonzero_global_slice_length() -> None:
    """``i % len(globalSlice)`` is safe when the slice initializer is non-empty."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package main

var adjectives = []string{
	"azure", "bright",
}

var nouns = []string{
	"anchor", "beacon",
}

func randomName(i int) string {
	return adjectives[i%len(adjectives)] + "-" + nouns[(i/len(adjectives))%len(nouns)]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "randomName" for i in issues)


def test_detect_go_safety_issues_encoding_binary_decoder_non_nil() -> None:
    """``encoding/binary`` ``*decoder`` / ``*encoder`` receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package binary

type decoder struct{ order ByteOrder; buf []byte; offset int }
type encoder struct{ order ByteOrder; buf []byte; offset int }
type ByteOrder interface{}

func (d *decoder) int8() int8 { return int8(d.uint8()) }
func (d *decoder) int16() int16 { return int16(d.uint16()) }
func (d *decoder) int32() int32 { return int32(d.uint32()) }
func (d *decoder) int64() int64 { return int64(d.uint64()) }

func (d *decoder) uint8() uint8 { return d.buf[d.offset] }
func (d *decoder) uint16() uint16 { return d.order.Uint16(d.buf[d.offset:]) }
func (d *decoder) uint32() uint32 { return d.order.Uint32(d.buf[d.offset:]) }
func (d *decoder) uint64() uint64 { return d.order.Uint64(d.buf[d.offset:]) }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name in {"int8", "int16", "int32", "int64"} for i in issues)


def test_detect_go_safety_issues_net_http_internal_non_nil() -> None:
    """``net/http`` internal receiver types are non-nil when methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package http

type wantConnQueue struct{ head, tail []*wantConn; headPos int }
type connLRU struct{ m map[*persistConn]*list.Element }
type connectMethod struct{ proxyURL *url.URL; targetScheme, targetAddr string }
type transportRequest struct{ extra Header; mu sync.Mutex; err error }
type persistConn struct{}
type list struct{}
type Element struct{}
type Header map[string][]string

func (q *wantConnQueue) len() int { return len(q.head) - q.headPos + len(q.tail) }
func (cl *connLRU) len() int { return len(cl.m) }
func (cm *connectMethod) scheme() string { return cm.targetScheme }
func (tr *transportRequest) extraHeaders() Header { return tr.extra }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name in {"len", "scheme", "extraHeaders"} for i in issues)


def test_detect_go_safety_issues_cnames_enum_index_guard() -> None:
    """``cmd/internal/obj`` arch name tables indexed by class constants are guarded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package arm64

const ( C_NONE = iota + 1; C_NCLASS )

var cnames7 = []string{
	"",     // C_NONE starts from 1
	"NONE",
	"REG",
}

func DRconv(a int) string {
	if a >= C_NONE && a <= C_NCLASS {
		return cnames7[a]
	}
	return "C_??"
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "DRconv" for i in issues)


def test_detect_go_safety_issues_sys_uint8_string_table_index() -> None:
    """``internal/runtime/sys`` 256-byte string tables indexed by ``uint8``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package sys

const ntz8tab = "\\x00\\x01..."
const len8tab = "\\x00\\x01..."

func TrailingZeros8(x uint8) int { return int(ntz8tab[x]) }
func Len8(x uint8) int { return int(len8tab[x]) }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name in {"TrailingZeros8", "Len8"} for i in issues)


def test_detect_go_safety_issues_token_file_and_position_non_nil() -> None:
    """``go/token.File`` and ``*Position`` receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package token

type Position struct{ Line int }
type File struct{ base int }

func (pos *Position) IsValid() bool { return pos.Line > 0 }
func (f *File) Base() int { return f.base }
func (f *File) Position(p Pos) Position { return f.position(p, true) }
func (f *File) position(p Pos, adjusted bool) (pos Position) { return }
type Pos int
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name in {"IsValid", "Base", "Position"} for i in issues)


def test_detect_go_safety_issues_next_size_growth_overflow_guarded() -> None:
    """``cmd/compile/internal/syntax.nextSize`` growth addition is guarded by prior branches."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package syntax

func nextSize(size int) int {
	const min = 4 << 10
	const max = 1 << 20
	if size < min {
		return min
	}
	if size <= max {
		return size << 1
	}
	return size + max
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "nextSize" for i in issues)


def test_typescript_boolean_parameter_return_type_infer_bool() -> None:
    """Arrow function returning a ``boolean`` parameter should have bool return type."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''export interface FieldConfigSettings {}
export interface FieldOverrideContext {}

export const booleanOverrideProcessor = (
  value: boolean,
  _context: FieldOverrideContext,
  _settings?: FieldConfigSettings
) => {
  return value;
};
'''
    issues = _detect_safety_issues(source, 'typescript')
    assert not issues


def test_detect_go_safety_issues_mapfast_index_guarded() -> None:
    """``mapfast`` result indexing ``mapdelete`` / ``mapaccess`` tables is guarded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package walk

type mapnames [5]string

var mapdelete = mapnames{"a", "b", "c", "d", "e"}

func mapfast(t int) int { return t }

func walkDelete(t int) string {
	fast := mapfast(t)
	return mapdelete[fast]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(i.function_name == "walkDelete" for i in issues)


def test_detect_go_safety_issues_ir_compiler_node_receivers_non_nil() -> None:
    """Compiler ``ir.*Expr`` / ``*Stmt`` / ``*Name`` / ``*Nodes`` nodes are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package walk

type CallExpr struct{ Args []int }
type Nodes struct{}

func (n *CallExpr) Type() int { return 0 }
func (init *Nodes) Append(x int) {}

func walkDelete(init *Nodes, n *CallExpr) int {
	init.Append(n.Args[0])
	return n.Type()
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(
        i.function_name == "walkDelete" for i in issues
    )


def test_detect_go_safety_issues_sort_and_profile_stack_accessor_index_guarded() -> None:
    """sort.Interface / profile ``Stack`` accessor indices are guarded by callers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package pprof

type stackProfile [][]uintptr

func (x stackProfile) Len() int              { return len(x) }
func (x stackProfile) Stack(i int) []uintptr { return x[i] }
func (x stackProfile) Label(i int) *labelMap { return nil }

type labelMap struct{}

type byCount struct{ keys []string; count map[string]int }

func (x *byCount) Len() int           { return len(x.keys) }
func (x *byCount) Less(i, j int) bool { return x.count[x.keys[i]] < x.count[x.keys[j]] }
func (x *byCount) Swap(i, j int)      { x.keys[i], x.keys[j] = x.keys[j], x.keys[i] }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(
        i.function_name in {"Stack", "Label", "Less", "Swap"} for i in issues
    )


def test_detect_go_safety_issues_link_symbol_builder_and_loader_non_nil() -> None:
    """``cmd/link`` ``*SymbolBuilder`` / ``*Loader`` / ``*sys.Arch`` are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package loader

import "encoding/binary"

type Arch struct{ ByteOrder binary.ByteOrder }

type Loader struct{}
func (l *Loader) SubSym(i int) int { return 0 }
func (l *Loader) CreateSymForUpdate(name string) *SymbolBuilder { return nil }

type Sym int

type SymbolBuilder struct {
	symIdx Sym
	size   int64
	data   []byte
	kind   int
}

func (sb *SymbolBuilder) Grow(n int64) {}
func (sb *SymbolBuilder) AddUint16(arch *Arch, v uint16) int64 {
	return sb.AddUintXX(arch, uint64(v), 2)
}
func (sb *SymbolBuilder) AddUintXX(arch *Arch, v uint64, wid int) int64 {
	off := sb.size
	sb.setUintXX(arch, off, v, int64(wid))
	return off
}
func (sb *SymbolBuilder) setUintXX(arch *Arch, off int64, v uint64, wid int64) int64 {
	if sb.size < off+wid {
		sb.size = off + wid
		sb.Grow(sb.size)
	}
	switch wid {
	case 2:
		arch.ByteOrder.PutUint16(sb.data[off:], uint16(v))
	}
	return off + wid
}
'''
    issues = _detect_safety_issues(source, 'go')
    # Scoped to nil-safety findings: ``setUintXX`` contains a deliberate
    # ``uint16(v)`` truncation (``wid`` selects the stored width), which the
    # narrowing-cast check legitimately reports as a range-contract gap.
    assert not any(
        i.function_name
        in {"SubSym", "CreateSymForUpdate", "AddUint16", "AddUintXX", "setUintXX"}
        and "nil" in i.message
        for i in issues
    )


def test_detect_go_safety_issues_io_pipe_receivers_non_nil() -> None:
    """``io.PipeReader``, ``io.PipeWriter``, and ``io.onceError`` receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package io

import "errors"

type pipe struct{}
func (p *pipe) read(data []byte) (int, error) { return 0, nil }
func (p *pipe) write(data []byte) (int, error) { return 0, nil }
func (p *pipe) closeRead(err error) error { return nil }
func (p *pipe) closeWrite(err error) error { return nil }

type PipeReader struct{ pipe *pipe }
type PipeWriter struct{ r PipeReader }

func (r *PipeReader) Read(data []byte) (int, error) { return r.pipe.read(data) }
func (r *PipeReader) Close() error { return r.CloseWithError(nil) }
func (r *PipeReader) CloseWithError(err error) error { return r.pipe.closeRead(err) }

func (w *PipeWriter) Write(data []byte) (int, error) { return w.r.pipe.write(data) }
func (w *PipeWriter) Close() error { return w.CloseWithError(nil) }
func (w *PipeWriter) CloseWithError(err error) error { return w.r.pipe.closeWrite(err) }

type onceError struct{ err error }

func (a *onceError) Store(err error) {
	a.err = err
}
func (a *onceError) Load() error {
	return a.err
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(
        i.function_name in {"Read", "Close", "CloseWithError", "Write", "Store", "Load"}
        for i in issues
    )


def test_detect_go_safety_issues_session_db_tx_receivers_non_nil() -> None:
    """Grafana ``*SessionDB`` / ``*SessionTx`` receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package session

import "context"

type sqlxtx struct{}
func (tx *sqlxtx) NamedExecContext(ctx context.Context, query string, arg any) (any, error) { return nil, nil }
func (tx *sqlxtx) Rebind(query string) string { return query }

type SessionTx struct{ sqlxtx *sqlxtx }

func (gtx *SessionTx) NamedExec(ctx context.Context, query string, arg any) (any, error) {
	return gtx.sqlxtx.NamedExecContext(ctx, gtx.sqlxtx.Rebind(query), arg)
}

type SessionDB struct{}

func (gs *SessionDB) DriverName() string { return "" }
func (gs *SessionDB) Get(ctx context.Context, dest any, query string, args ...any) error { return nil }

func execWithReturningId(ctx context.Context, driverName string, query string, sess any, args ...any) (int64, error) { return 0, nil }

func (gs *SessionDB) ExecWithReturningId(ctx context.Context, query string, args ...any) (int64, error) {
	return execWithReturningId(ctx, gs.DriverName(), query, gs, args...)
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(
        i.function_name in {"NamedExec", "ExecWithReturningId"} for i in issues
    )


def test_detect_typescript_optional_chain_length_not_null_deref() -> None:
    """TypeScript optional chaining ``workflows?.length`` is null-safe."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''export interface RepoWorkflows extends Array<any> {}

export function getIsReadOnlyWorkflows(workflows?: RepoWorkflows): boolean {
  return workflows?.length === 0;
}
'''
    issues = _detect_safety_issues(source, 'typescript')
    assert not any("workflows" in i.message for i in issues)


def test_detect_go_safety_issues_obj_assembler_pointers_non_nil() -> None:
    """``cmd/internal/obj`` pointer parameters (Link, LSym, Prog, Addr, Reloc, AsmBuf) are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package x86

import "strings"

type Link struct{ Headtype int; Arch struct{ Family int }; Flag_shared bool }
type LSym struct{ Name string }
type Prog struct{}
type Addr struct{ Reg, Type int }
type Reloc struct{}
type AsmBuf struct{ buf []byte; off int }

func useAbs(ctxt *Link, s *LSym) bool {
	if ctxt.Headtype == 0 {
		return strings.HasPrefix(s.Name, "libc_")
	}
	return ctxt.Arch.Family == 0 && !ctxt.Flag_shared
}

func vaddr(ctxt *Link, p *Prog, a *Addr, r *Reloc) int64 {
	if r != nil {
		*r = Reloc{}
	}
	switch a.Type {
	case 0:
		return 0
	}
	return 0
}

func isax(a *Addr) bool { return a.Reg == 0 }

func (ab *AsmBuf) Last() byte { return ab.buf[ab.off-1] }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(
        i.function_name in {"useAbs", "vaddr", "isax", "Last"} for i in issues
    )


def test_detect_go_safety_issues_ssa_aux_receivers_non_nil() -> None:
    """Compiler SSA aux types ``*AuxCall`` and ``*AuxNameOffset`` are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssa

import "fmt"

type LSym struct{ Name string }
type irName struct{ FrameOffset int64; Sym func() *LSym }

type AuxNameOffset struct {
	Name   *irName
	Offset int64
}

func (a *AuxNameOffset) String() string {
	return fmt.Sprintf("%s+%d", a.Name.Sym().Name, a.Offset)
}

func (a *AuxNameOffset) FrameOffset() int64 {
	return a.Name.FrameOffset() + a.Offset
}

type AuxCall struct{ Fn *LSym }

func (a *AuxCall) String() string { return "" }
func (a *AuxCall) NArgs() int64   { return 0 }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(
        i.function_name in {"String", "FrameOffset", "NArgs"} for i in issues
    )


def test_detect_go_safety_issues_storage_and_rest_receivers_non_nil() -> None:
    """Kubernetes-style ``*...Storage`` and ``*...REST`` receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package queryschema

type resourceInfo struct{}
func (r *resourceInfo) NewFunc() runtime.Object { return nil }

type queryTypeStorage struct{ resourceInfo *resourceInfo }

func (s *queryTypeStorage) New() runtime.Object { return s.resourceInfo.NewFunc() }

type queryValidationREST struct{}

func (r *queryValidationREST) New() runtime.Object { return nil }

type runtime interface{ Object() }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("New" in i.message for i in issues)


def test_detect_go_safety_issues_runtime_internal_descriptor_receivers_non_nil() -> None:
    """Runtime internal descriptors (Func, _func, moduledata, stackmap, Frame) are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package runtime

import "unsafe"

type Func struct{ opaque struct{} }
type _func struct{ entry uintptr }
type moduledata struct{ funcnametab []byte }
type Frame struct{ funcInfo funcInfo; startLine int }
type stackmap struct{ n, nbit int32; bytedata [1]byte }

func (f *Func) funcInfo() funcInfo { return f.raw().funcInfo() }
func (f *Func) raw() *_func       { return (*_func)(unsafe.Pointer(f)) }
func (f *_func) funcInfo() funcInfo { return funcInfo{f, nil} }
func (md *moduledata) funcName(nameOff int32) string { return string(md.funcnametab[nameOff]) }
func runtime_FrameStartLine(f *Frame) int { return f.startLine }
func runtime_FrameSymbolName(f *Frame) string { return f.Function }
func stackmapdata(stkmap *stackmap, n int32) bitvector { return bitvector{} }

type bitvector struct{}
type funcInfo struct{}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any(
        i.function_name in {"funcInfo", "funcName", "runtime_FrameStartLine", "runtime_FrameSymbolName", "stackmapdata"}
        for i in issues
    )


def test_detect_go_safety_issues_root_receiver_non_nil() -> None:
    """``*Root`` receivers (e.g. ``os.Root``) are non-nil when methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package os

type Root struct{ root *File }

func (r *Root) Open(name string) (*File, error) {
	return r.OpenFile(name, O_RDONLY, 0)
}

func (r *Root) OpenFile(name string, flag int, perm FileMode) (*File, error) {
	rf, err := rootOpenFileNolog(r, name, flag, perm)
	if err != nil {
		return nil, err
	}
	return rf, nil
}

func rootOpenFileNolog(r *Root, name string, flag int, perm FileMode) (*File, error) { return nil, nil }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("Open" in i.message for i in issues)


def test_detect_go_safety_issues_alignment_bitmask_with_space() -> None:
    """``(x + y - 1) & ^(y - 1)`` is the alignment idiom even with spaces."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package syscall

const NLMSG_ALIGNTO = 4

func nlmAlignOf(msglen int) int {
	return (msglen + NLMSG_ALIGNTO - 1) & ^(NLMSG_ALIGNTO - 1)
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("nlmAlignOf" in i.message for i in issues)


def test_detect_go_safety_issues_net_fd_and_listener_receivers_non_nil() -> None:
    """``*netFD`` and ``*TCPListener`` receivers are non-nil when methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package net

import "os"

type netFD struct{ data *os.File }

func (fd *netFD) dup() (*os.File, error) {
	if !fd.ok() || fd.data == nil {
		return nil, nil
	}
	return fd.data, nil
}

func (fd *netFD) ok() bool { return fd != nil && fd.data != nil }

type TCPListener struct{ fd *netFD }

func (l *TCPListener) dup() (*os.File, error) {
	if !l.fd.ok() {
		return nil, nil
	}
	return l.fd.data, nil
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("dup" in i.message for i in issues)


def test_detect_go_safety_issues_overflow_self_guard() -> None:
    """``offset+length < offset`` is an overflow self-check, not an overflow bug."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package asn1

func invalidLength(offset, length, sliceLength int) bool {
	return offset+length < offset || offset+length > sliceLength
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("invalidLength" in i.message for i in issues)


def test_detect_go_safety_issues_config_ptr_size_nonzero_local() -> None:
    """A local ``ptrSize := ...Config.PtrSize`` is a non-zero divisor."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssa

type Config struct{ PtrSize int64 }
type Func struct{ Config *Config }
type Block struct{ Func *Func }
type Value struct{ Block *Block }

func needWBdst(ptr, mem *Value) bool {
	var off int64
	for ptr.Op == 0 {
		off += 1
		ptr = ptr.Args[0]
	}
	ptrSize := ptr.Block.Func.Config.PtrSize
	if off%ptrSize != 0 {
		return true
	}
	_ = uint64(1) << (off / ptrSize)
	return false
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("needWBdst" in i.message for i in issues)


def test_detect_go_safety_issues_atomic_pointer_wrapper_non_nil() -> None:
    """Atomic pointer wrapper methods are called on non-nil receivers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package runtime

import "unsafe"

type atomicMSpanPointer struct{ p unsafe.Pointer }

func (p *atomicMSpanPointer) Load() *mspan {
	return (*mspan)(p.p)
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("Load" in i.message for i in issues)


def test_detect_go_safety_issues_validator_response_non_nil() -> None:
    """Grafana ``*...Validator`` receivers and ``*...Response`` DTO params are non-nil."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package migrations

import "context"

type BulkResponse struct{ Summary []Summary; Rejected []Rejected }
type Summary struct{ Group, Resource, Namespace string }
type Rejected struct{ Key Key; Error string }
type Key struct{ Namespace, Group, Resource, Name string }
type CountValidator struct{ resource GroupResource }
type GroupResource struct{ Group, Resource string }

type Validator interface {
	Validate(ctx context.Context, sess any, response *BulkResponse, log any) error
}

func (v *CountValidator) Validate(ctx context.Context, sess any, response *BulkResponse, log any) error {
	if len(response.Rejected) > 0 {
		_ = response.Rejected[0].Key.Namespace
	}
	if len(response.Summary) == 0 {
		return nil
	}
	_ = v.resource
	return nil
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("Validate" in i.message for i in issues)


def test_detect_go_safety_issues_fake_net_fd_receiver_non_nil() -> None:
    """Pointer-receiver methods on ``fakeNetFD`` are called on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package net

type fakeNetFD struct{ queue *fakeNetFDQueue }

type fakeNetFDQueue struct{}

func (q *fakeNetFDQueue) closeRead() error { return nil }
func (q *fakeNetFDQueue) closeWrite() error { return nil }

func (ffd *fakeNetFD) closeRead() error {
	return ffd.queue.closeRead()
}

func (ffd *fakeNetFD) closeWrite() error {
	if ffd.peer == nil {
		return nil
	}
	return ffd.peer.queue.closeWrite()
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("closeRead" in i.message or "closeWrite" in i.message for i in issues)


def test_detect_go_safety_issues_short_circuit_or_index_guard() -> None:
    """``len(arr) == idx || arr[idx]`` is safe due to short-circuit evaluation."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package cgroup

func hasPathPrefix(p, prefix []byte) bool {
	i := len(prefix)
	if i == 1 {
		return true
	}
	if len(p) < i || !equal(prefix, p[:i]) {
		return false
	}
	return len(p) == i || p[i] == '/'
}

func equal(a, b []byte) bool { return false }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("hasPathPrefix" in i.message for i in issues)


def test_detect_go_safety_issues_panic_nonzero_guard() -> None:
    """``if n <= 0 { panic(...) }`` guards a subsequent division by ``n``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package rand

type Rand struct{}

func (r *Rand) Int63n(n int64) int64 {
	if n <= 0 {
		panic("invalid argument")
	}
	return 0 % n
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("Int63n" in i.message for i in issues)


def test_detect_ts_safety_issues_array_isarray_guard() -> None:
    """``Array.isArray(x) && x.length`` narrows ``x`` to a non-null array."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''export const isArray = (
  current: string | Array<string> | undefined
): current is Array<string> => {
  return Array.isArray(current) && current.length > 0 && current[0] !== '';
};
'''
    issues = _detect_safety_issues(source, 'typescript')
    assert not any("current" in i.message for i in issues)


def test_detect_go_safety_issues_sort_search_index() -> None:
    """``sort.Search``/``sortSearch`` closures and results are bounded by ``len(arr)``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package embed

func lookup(files []file, name string) *file {
	if len(files) == 0 {
		return nil
	}
	i := sortSearch(len(files), func(i int) bool {
		return files[i].name >= name
	})
	if i < len(files) && files[i].name == name {
		return &files[i]
	}
	return nil
}

func sortSearch(n int, f func(int) bool) int { return 0 }
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("lookup" in i.message for i in issues)


def test_detect_go_safety_issues_uint64pow10_index() -> None:
    """``nd := log10Pow2(bits.Len64(d))`` indexing ``uint64pow10[nd]`` is in bounds."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package strconv

import "math/bits"

var uint64pow10 = [...]uint64{
	1, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9,
	1e10, 1e11, 1e12, 1e13, 1e14, 1e15, 1e16, 1e17, 1e18, 1e19,
}

func log10Pow2(x int) int { return (x * 78913) >> 18 }

func numDigits(d uint64) int {
	nd := log10Pow2(bits.Len64(d))
	return nd + (d >= uint64pow10[nd])
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("numDigits" in i.message for i in issues)


def test_detect_go_safety_issues_median_mid_index() -> None:
    """``mid := len(values) / 2`` in a median helper with an empty-array return is bounded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package mathexp

import "sort"

func Median(values []float64) *float64 {
	if len(values) == 0 {
		return nil
	}
	sort.Float64s(values)
	mid := len(values) / 2
	if len(values)%2 == 0 {
		v := (values[mid-1] + values[mid]) / 2
		return &v
	}
	return &values[mid]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("Median" in i.message for i in issues)


def test_detect_go_safety_issues_array_accessor_index_guard() -> None:
    """``if len(a) > index { a[index] }`` is treated as a bounds guard."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package simplejson

type Json struct{ data any }

func (j *Json) GetIndex(index int) *Json {
	a, err := j.Array()
	if err == nil {
		if len(a) > index {
			return &Json{a[index]}
		}
	}
	return &Json{nil}
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("GetIndex" in i.message for i in issues)


def test_detect_go_safety_issues_const_with_trailing_line_comment() -> None:
    """Single-line Go constants with trailing ``//`` comments are parsed."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package goobj

const stringRefSize = 8 // two uint32s
const SymSize = stringRefSize + 2 + 1 + 1 + 1 + 4 + 4

func NPkg(r []byte, off int) int {
	return (len(r) - off) / stringRefSize
}

func NSym(r []byte, off int) int {
	return (len(r) - off) / SymSize
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("stringRefSize" in i.message or "SymSize" in i.message for i in issues)


def test_detect_go_safety_issues_unsigned_index_guard_with_leading_and() -> None:
    """Unsigned ``size < len(table)`` guard works when prefixed by ``&&``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package runtime

var mallocNoScanTable = [...]func(uintptr, *_type, bool) unsafe.Pointer{}
var mallocScanTable = [...]func(uintptr, *_type, bool) unsafe.Pointer{}

func mallocgc(size uintptr, typ *_type, needzero bool) unsafe.Pointer {
	if cond && size < uintptr(len(mallocNoScanTable)) {
		return mallocNoScanTable[size](size, typ, needzero)
	}
	if cond && size < uintptr(len(mallocScanTable)) {
		return mallocScanTable[size](size, typ, needzero)
	}
	return nil
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("mallocNoScanTable" in i.message or "mallocScanTable" in i.message for i in issues)


def test_detect_go_safety_issues_runtime_pages_per_arena_nonzero() -> None:
    """Runtime ``pagesPerArena`` is treated as a non-zero divisor."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package runtime

func spanOf(p uintptr) *mspan {
	return mheap_.arenas[0].spans[(p/pageSize)%pagesPerArena]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("pagesPerArena" in i.message for i in issues)


def test_detect_go_safety_issues_config_receiver_non_nil() -> None:
    """Pointer receivers of ``*Config`` types are treated as non-nil."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package printer

type Config struct{ Tabwidth int }

func (cfg *Config) Fprint(output string) string {
    return cfg.fprint()
}

func (cfg *Config) fprint() string {
    return "ok"
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("Fprint" in i.message for i in issues)


def test_detect_go_safety_issues_punycode_adapt() -> None:
    """RFC 3492 Punycode ``adapt`` arithmetic is trusted."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package cookiejar

const (
	base        int32 = 36
	damp        int32 = 700
	initialBias int32 = 72
	initialN    int32 = 128
	skew        int32 = 38
	tmax        int32 = 26
	tmin        int32 = 1
)

func adapt(delta, numPoints int32, firstTime bool) int32 {
	if firstTime {
		delta /= damp
	} else {
		delta /= 2
	}
	delta += delta / numPoints
	k := int32(0)
	for delta > ((base-tmin)*tmax)/2 {
		delta /= base - tmin
		k += base
	}
	return k + (base-tmin+1)*delta/(delta+skew)
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("adapt" in i.message for i in issues)


def test_detect_go_safety_issues_enum_table_indexed_by_receiver() -> None:
    """Enum-typed receiver indexing a package-level ``...Table`` is in bounds."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssa

type Op int32

const (
	OpInvalid Op = iota
	OpAdd
	OpSub
)

type opInfo struct{ name string }

var opcodeTable = [...]opInfo{
	{name: "OpInvalid"},
	{name: "Add"},
	{name: "Sub"},
}

func (o Op) String() string {
	return opcodeTable[o].name
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("opcodeTable" in i.message for i in issues)


def test_detect_go_safety_issues_byte_index_into_256_array() -> None:
    """A ``byte`` index into a package-level ``[256]T`` is always in bounds."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package url

type encoding uint8

var table = [256]encoding{}

func ishex(c byte) bool {
	return table[c]&1 != 0
}

func shouldEscape(c byte, mode encoding) bool {
	return table[c]&mode == 0
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("ishex" in i.message or "shouldEscape" in i.message for i in issues)


def test_detect_go_safety_issues_evaluation_receiver_non_nil() -> None:
    """Pointer receivers of ``*Evaluation`` are treated as non-nil containers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package schedule

type Evaluation struct{ rule string }

func (e *Evaluation) Fingerprint() string {
    return e.rule
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("Fingerprint" in i.message for i in issues)


def test_detect_go_safety_issues_impl_receiver_non_nil() -> None:
    """Pointer receivers named ``*Impl`` are treated as non-nil containers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package query

type ServiceImpl struct{}

func (s *ServiceImpl) GetSQLSchemas() string {
    return s.parseMetricRequest()
}

func (s *ServiceImpl) parseMetricRequest() string {
    return "ok"
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("GetSQLSchemas" in i.message for i in issues)


def test_detect_go_safety_issues_reverse_loop_sliced_alias() -> None:
    """Reverse loop over a local ``size`` indexing a same-length slice alias."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package bigmod

type Nat struct{ limbs []uint }

func (x *Nat) BitLenVarTime() int {
    size := len(x.limbs)
    xLimbs := x.limbs[:size]
    for i := size - 1; i >= 0; i-- {
        if xLimbs[i] != 0 {
            return i
        }
    }
    return 0
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("xLimbs" in i.message for i in issues)


def test_detect_go_safety_issues_enum_lookup_table_named_index() -> None:
    """Named enum parameter indexing ``kind2tok`` keyed by enum constants."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package syntax

type LitKind int

const (
	IntLit LitKind = iota
	FloatLit
	ImagLit
	RuneLit
	StringLit
)

type token int

var kind2tok = [...]token{
	IntLit:    1,
	FloatLit:  2,
	ImagLit:   3,
	RuneLit:   4,
	StringLit: 5,
}

func makeFromLiteral(lit string, kind LitKind) token {
	return kind2tok[kind]
}
'''
    issues = _detect_safety_issues(source, 'go')
    assert not any("kind2tok" in i.message for i in issues)


def test_detect_go_safety_issues_local_map_alias_and_assertion() -> None:
    """Short map aliases and type-asserted map variables are map accesses."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''package gob
var typeInfoMapInit = make(map[string]int)
func lookupTypeInfo(rt string) int {
    if m := typeInfoMapInit; m != nil {
        return m[rt]
    }
    v, _ := cache.Load().(map[string]int)
    return v[rt]
}
'''
    issues = _detect_go_safety_issues(source)
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_skips_map_key_access() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = '''
package codegen

func LookupStringConversion1(m map[string]int, bytes []byte) int {
    s := string(bytes)
    return m[s]
}

func LookupStringConversion2(m *map[string]int, bytes []byte) int {
    s := string(bytes)
    return (*m)[s]
}
'''
    issues = _detect_go_safety_issues(source)
    lookup1_issues = [i for i in issues if i.function_name == "LookupStringConversion1"]
    lookup2_issues = [i for i in issues if i.function_name == "LookupStringConversion2"]
    assert not lookup1_issues
    assert all("index" not in i.message.lower() for i in lookup2_issues)


def test_rust_const_array_usize_cast_index_suppressed() -> None:
    """``(param - N) as usize`` indexing a ``const`` array is a caller-contract pattern."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """const LAST_DAYS: [u32; 12] = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];

fn last_day_of_month(month: i32) -> u32 {
    let idx = (month - 1) as usize;
    LAST_DAYS[idx]
}
"""
    issues = _detect_safety_issues(source, "rust")
    assert not any("LAST_DAYS" in i.message for i in issues)


def test_rust_contract_inference_falls_back_bool_ensures() -> None:
    """Complex boolean return expressions cannot be lowered to Mumei ``ensures``."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = """fn is_leap_year(year: i32) -> bool {
    year % 400 == 0 || (year % 4 == 0 && year % 100 != 0)
}
"""
    atoms = _infer_rust_contracts(source)
    assert len(atoms) == 1
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "true"


def test_go_safety_suppresses_interface_method_nil_receiver() -> None:
    """Pointer-receiver methods implementing standard interfaces are caller-contract."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package authorizer

import (
    "context"
    "k8s.io/apiserver/pkg/authorization/authorizer"
)

type GrafanaAuthorizer struct{ auth authorizer.Authorizer }

func (a *GrafanaAuthorizer) Authorize(ctx context.Context, attr authorizer.Attributes) (authorizer.Decision, string, error) {
    return a.auth.Authorize(ctx, attr)
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("GrafanaAuthorizer" in i.message for i in issues)


def test_go_safety_suppresses_stringer_nil_receiver() -> None:
    """``String() string`` implements ``fmt.Stringer`` and is caller-contract."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package access

import "strings"

type DynamicPartitionAccessObject struct {
    Partitions []string
    Err        string
}

func (d *DynamicPartitionAccessObject) String() string {
    if len(d.Err) > 0 {
        return d.Err
    }
    return "partition:" + strings.Join(d.Partitions, ",")
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_safety_suppresses_package_interface_method_nil_receiver(tmp_path) -> None:
    """Interfaces are package-scoped, so sibling-file declarations count."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    (tmp_path / "iface.go").write_text(
        """package extsort

type Iterator interface {
    Seek(key []byte) bool
    Valid() bool
}
""",
        encoding="utf-8",
    )
    impl = tmp_path / "impl.go"
    source = """package extsort

type sstIter struct {
    iter *sstIterator
    err  error
}

func (si *sstIter) Seek(key []byte) bool {
    return si.iter.SeekGE(key)
}

func (si *sstIter) Valid() bool {
    return si.err == nil
}
"""
    impl.write_text(source, encoding="utf-8")
    issues = _detect_safety_issues(source, "go", str(impl))
    assert not any("si" == (i.required_contracts or [""])[0].split(" ")[0] for i in issues)


def test_go_safety_sibling_interface_name_collision_still_flags(tmp_path) -> None:
    """A sibling interface reusing a method name but not its signature must not
    suppress the nil receiver check."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    (tmp_path / "iface.go").write_text(
        """package pkg

type Flusher interface {
    Reset()
}
""",
        encoding="utf-8",
    )
    impl = tmp_path / "impl.go"
    source = """package pkg

type Cache struct {
    entries map[string]int
}

func (c *Cache) Reset(key string) int {
    return c.entries[key]
}
"""
    impl.write_text(source, encoding="utf-8")
    issues = _detect_safety_issues(source, "go", str(impl))
    assert any("c" == (i.required_contracts or [""])[0].split(" ")[0] for i in issues)


def test_go_safety_suppresses_json_marshaler_nil_receiver() -> None:
    """``MarshalJSON`` / ``UnmarshalJSON`` pointer-receiver methods are caller-contract."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package iface

type BeaconCommitteeSelection struct {
    SelectionProof []byte
}

func (b *BeaconCommitteeSelection) MarshalJSON() ([]byte, error) {
    return []byte(b.SelectionProof), nil
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_safety_suppresses_top_level_callback_first_param_nil() -> None:
    """Top-level functions stored as struct/map callbacks are invoked with non-nil first arg."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package asmgen

type Asm struct{}
type Reg int
type Carry int

func amd64Add(a *Asm, src1, src2 Reg, dst Reg, carry Carry) bool {
    return a.Enabled(0)
}

var arch = struct{ addF func(*Asm, Reg, Reg, Reg, Carry) bool }{addF: amd64Add}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("amd64Add" in i.message for i in issues)


def test_go_safety_suppresses_io_read_write_close_receivers() -> None:
    """io.Reader/Writer/Closer pointer-receiver methods are caller-contract."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package rwc

type Buffer struct{ data []byte }

func (b *Buffer) Read(p []byte) (n int, err error) {
    return b.readInto(p)
}

func (b *Buffer) Write(p []byte) (int, error) {
    return b.append(p)
}

func (b *Buffer) Close() error {
    return nil
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("Buffer" in i.message for i in issues)


def test_go_safety_suppresses_local_interface_method_receivers() -> None:
    """Methods implementing a source-local interface are caller-contract."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package http2

type writeFramer interface {
    writeFrame(writeContext) error
    staysWithinBuffer(int) bool
}

type writeData struct{ streamID uint32; p []byte; endStream bool }

func (w *writeData) writeFrame(ctx writeContext) error {
    return ctx.Framer().WriteData(w.streamID, w.endStream, w.p)
}

func (w *writeData) staysWithinBuffer(max int) bool {
    return frameHeaderLen+len(w.p) <= max
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("writeData" in i.message for i in issues)


def test_solidity_guaranteed_nonzero_from_min_constant() -> None:
    """MIN_* constants imply matching parameters are non-zero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """library TickMath {
    int24 internal constant MIN_TICK_SPACING = 1;

    function maxUsableTick(int24 tickSpacing) internal pure returns (int24) {
        return (887272 / tickSpacing) * tickSpacing;
    }
}
"""
    issues = _detect_safety_issues(source, "solidity")
    assert not any("tickSpacing" in i.message for i in issues)


def test_go_safety_suppresses_range_index_into_parallel_slice() -> None:
    """``range`` loop variables and parallel ``make([]T, len(domain))`` slices are safe."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package evaluators

func compareChainHeads(chainHeads []*ChainHead) error {
    headEpochs := make([]uint64, len(chainHeads))
    for i, ch := range chainHeads {
        headEpochs[i] = ch.HeadEpoch
    }
    for i := range chainHeads {
        if headEpochs[0] != headEpochs[i] {
            return fmt.Errorf("mismatch %d %d", chainHeads[i].HeadEpoch, headEpochs[i])
        }
    }
    return nil
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in i.message for i in issues)


def test_go_safety_suppresses_guarded_index_in_len_check() -> None:
    """``if k >= 0 && int(k) < len(arr) { return arr[k] }`` is a bounds-safe guard."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package slog

var kindStrings = []string{"Any", "Bool"}

type Kind int

func (k Kind) String() string {
    if k >= 0 && int(k) < len(kindStrings) {
        return kindStrings[k]
    }
    return "<unknown>"
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in i.message for i in issues)


def test_go_safety_suppresses_unsigned_index_guarded_by_len_minus_one() -> None:
    """``const m = len(arr) - 1; if n <= m { arr[n] }`` guards an unsigned index."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package big

var pow5tab = [...]uint64{1, 5}

func (z *Float) pow5(n uint64) *Float {
    const m = uint64(len(pow5tab) - 1)
    if n <= m {
        return z.SetUint64(pow5tab[n])
    }
    z.SetUint64(pow5tab[m])
    return z
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in i.message for i in issues)


def test_go_constant_slice_index_requires_nonempty_length() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func first(s []int) int {
    return s[0]
}

func firstAfterLengthGuard(s []int) int {
    if len(s) == 0 { return 0 }
    return s[0]
}
"""
    issues = _detect_safety_issues(source, "go")

    assert [
        issue.message for issue in issues
        if issue.function_name == "first" and "can index" in issue.message
    ] == [
        "Go function `first` can index `s[0]` without a bounds contract "
        "(Z3 counterexample: len_s=0)"
    ]
    assert not any(
        issue.function_name == "firstAfterLengthGuard" and "can index" in issue.message
        for issue in issues
    )


def test_go_constant_slice_indices_use_length_lower_bound_facts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func secondAfterLengthGuard(s []int) int {
    if len(s) < 2 { return 0 }
    return s[1]
}

func thirdAfterLengthGuard(s []int) int {
    if len(s) < 2 { return 0 }
    return s[2]
}
"""
    issues = _detect_safety_issues(source, "go")

    assert not any(
        issue.function_name == "secondAfterLengthGuard" and "can index" in issue.message
        for issue in issues
    )
    assert [
        issue.message for issue in issues
        if issue.function_name == "thirdAfterLengthGuard" and "can index" in issue.message
    ] == [
        "Go function `thirdAfterLengthGuard` can index `s[2]` without a bounds "
        "contract (Z3 counterexample: len_s=2)"
    ]


def test_go_constant_slice_index_len_minus_one_is_reported_when_unguarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func last(s []int) int {
    return s[len(s)-1]
}
"""
    issues = _detect_safety_issues(source, "go")

    assert [
        issue.message for issue in issues if "can index" in issue.message
    ] == [
        "Go function `last` can index `s[len(s)-1]` without a bounds contract "
        "(Z3 counterexample: len_s=0)"
    ]


def test_go_constant_indices_skip_maps_and_fixed_array_parameters() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func mapValue(m map[int]int) int {
    return m[0]
}

func arrayValue(a [4]int) int {
    return a[0]
}
"""
    issues = _detect_safety_issues(source, "go")

    assert not any("can index" in issue.message for issue in issues)


def test_go_constant_indices_skip_package_level_containers() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

var table = []int{1, 2, 3}
const digits = "0123456789"

func firstTableEntry() int {
    return table[0]
}

func lastTableEntry() int {
    return table[len(table)-1]
}

func firstDigit() byte {
    return digits[0]
}
"""
    issues = _detect_safety_issues(source, "go")

    assert not any(
        issue.function_name in {"firstTableEntry", "lastTableEntry", "firstDigit"}
        and "can index" in issue.message
        for issue in issues
    )


def test_go_constant_index_on_string_parameter_is_reported() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func first(s string) byte {
    return s[0]
}
"""
    issues = _detect_safety_issues(source, "go")

    assert [
        issue.message for issue in issues if "can index" in issue.message
    ] == [
        "Go function `first` can index `s[0]` without a bounds contract "
        "(Z3 counterexample: len_s=0)"
    ]


def test_go_constant_index_nested_in_another_access_is_reported() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

var lookup = []int{1}

func nested(s []int) int {
    return lookup[s[0]]
}
"""
    issues = _detect_safety_issues(source, "go")

    assert [
        issue.message for issue in issues if "can index" in issue.message
    ] == [
        "Go function `nested` can index `s[0]` without a bounds contract "
        "(Z3 counterexample: len_s=0)"
    ]


def test_go_constant_indices_respect_same_expression_length_guards() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func guardedZero(s []int) bool {
    return len(s) > 0 && s[0] == 1
}

func guardedOne(s []int) bool {
    return len(s) > 1 && s[1] == 1
}

func insufficientGuard(s []int) bool {
    return len(s) > 0 && s[1] == 1
}

func disjunctionDoesNotGuard(s []int) bool {
    return len(s) > 0 || s[0] == 1
}

func guardAfterAccessDoesNotGuard(s []int) bool {
    return s[0] == 1 && len(s) > 0
}
"""
    issues = _detect_safety_issues(source, "go")

    assert [
        (issue.function_name, issue.message)
        for issue in issues
        if "can index" in issue.message
    ] == [
        (
            "insufficientGuard",
            "Go function `insufficientGuard` can index `s[1]` without a bounds "
            "contract (Z3 counterexample: len_s=1)",
        ),
        (
            "disjunctionDoesNotGuard",
            "Go function `disjunctionDoesNotGuard` can index `s[0]` without a "
            "bounds contract (Z3 counterexample: len_s=0)",
        ),
        (
            "guardAfterAccessDoesNotGuard",
            "Go function `guardAfterAccessDoesNotGuard` can index `s[0]` without "
            "a bounds contract (Z3 counterexample: len_s=0)",
        ),
    ]


def test_go_safety_suppresses_actor_act_builder_param_nil() -> None:
    """``Actor.Act`` implementations receive non-nil ``*Builder`` and ``*Action``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package work

type Builder struct{}
type Action struct{}

type Actor interface {
    Act(*Builder, context.Context, *Action) error
}

type buildActor struct{}

func (ba *buildActor) Act(b *Builder, ctx context.Context, a *Action) error {
    return b.build(ctx, a)
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_safety_suppresses_component_runner_receiver_nil() -> None:
    """Pointer receivers embedding ``ComponentRunner`` are non-nil in e2e runners."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package eth1

type ComponentRunner interface { Started() <-chan struct{} }

type ProxySet struct {
    ComponentRunner
    proxies []ComponentRunner
}

func (s *ProxySet) PauseAtIndex(i int) error {
    if i >= len(s.proxies) {
        return nil
    }
    return s.proxies[i].Pause()
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_crypto_key_equal_methods_are_non_nil() -> None:
    """``crypto.PublicKey``/``crypto.PrivateKey`` ``Equal`` methods are called on non-nil keys."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package rsa

import "crypto"

type PublicKey struct{ N, E int }

func (pub *PublicKey) Equal(x crypto.PublicKey) bool {
    xx, ok := x.(*PublicKey)
    if !ok { return false }
    return pub.N == xx.N && pub.E == xx.E
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_param_types_handles_grouped_params() -> None:
    """Grouped parameter declarations ``a, b *T`` map the type to all identifiers."""
    from agent.cross_validation_foreign import _go_param_types

    assert _go_param_types("a, b *big.Int") == {"a": "*big.Int", "b": "*big.Int"}


def test_go_guarded_indices_from_error_checked_index_call() -> None:
    """``idx, err := BeaconProposerIndex(...); if err != nil { return }`` bounds ``idx``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package helpers

type ReadOnlyBeaconState struct{}
type SecretKey struct{}

func BeaconProposerIndex(ctx interface{}, st ReadOnlyBeaconState) (int, error) { return 0, nil }

func RandaoReveal(beaconState ReadOnlyBeaconState, privKeys []SecretKey) ([]byte, error) {
    proposerIdx, err := BeaconProposerIndex(nil, beaconState)
    if err != nil {
        return nil, err
    }
    return privKeys[proposerIdx].Sign(nil), nil
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in i.message for i in issues)


def test_go_mod_divisor_is_nonzero() -> None:
    """A Go method named ``Mod`` with an integer parameter implies a non-zero divisor."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package primitives

type ValidatorIndex uint64

func (v ValidatorIndex) Mod(x uint64) ValidatorIndex {
    return ValidatorIndex(uint64(v) % x)
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in i.message for i in issues)


def test_rust_size_variable_sums_do_not_overflow() -> None:
    """Sums of memory-size/length variables are not i64 overflow false positives."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """pub struct Schema;
impl Schema {
    pub fn estimate_size(&self) -> usize {
        let size_self = std::mem::size_of_val(self);
        let size_inner = std::mem::size_of_val(&self);
        size_self + size_inner
    }
}
"""
    issues = _detect_safety_issues(source, "rust")
    assert not any("overflow" in i.message for i in issues)


def test_go_ssz_interface_methods_are_non_nil() -> None:
    """SSZ marshaler/unmarshaler/hash-root/size methods are invoked on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package primitives

type Hasher struct{}

func (v *ValidatorIndex) UnmarshalSSZ(buf []byte) error {
    *v = ValidatorIndex(0)
    return nil
}

func (v *ValidatorIndex) SizeSSZ() int {
    return 8
}

func (v *ValidatorIndex) HashTreeRootWith(hh *Hasher) error {
    hh.PutUint64(uint64(*v))
    return nil
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_runtime_page_constants_are_nonzero() -> None:
    """Go runtime page-size constants are non-zero across per-file analysis."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package runtime

const pallocChunkPages = 1 << logPallocChunkPages
const logPallocChunkPages = 9
var pallocChunkBytes = pallocChunkPages * pageSize

func chunkPageIndex(p uintptr) uint {
    return uint(p % pallocChunkBytes / pageSize)
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in i.message for i in issues)


def test_go_runtime_level_index_is_guarded() -> None:
    """Go runtime ``level`` parameter indexing ``levelShift`` is bounds-safe."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package runtime

var levelShift [5]uint

func offAddrToLevelIndex(level int, addr offAddr) int {
    return int((addr.a - arenaBaseOffset) >> levelShift[level])
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in i.message for i in issues)


def test_rust_modulo_len_index_is_guarded() -> None:
    """Rust ``let index = ... % container.len();`` bounds ``container[index]``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """pub fn get_spinner_frame() -> char {
    let frames = ["_", "_", "_", "-", "`", "`", "'", "´", "-", "_", "_", "_"];
    let time = 0usize;
    let index = (time / 70) % frames.len();
    frames[index].chars().next().unwrap()
}
"""
    issues = _detect_safety_issues(source, "rust")
    assert not any("can index" in i.message for i in issues)


def test_go_http2_container_types_are_non_nil() -> None:
    """Go standard-library container types (Transport, ClientConn, etc.) are non-nil."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package http2

type Transport struct{ t int }
type ClientConn struct{ t int }
type clientStream struct{ cc *ClientConn }
type ClientRequest struct{ URL string }

func (t *Transport) RoundTrip(req *ClientRequest) int {
    return t.t + req.URL
}

func (cc *ClientConn) RoundTrip(req *ClientRequest) int {
    return cc.t + req.URL
}

func (cs *clientStream) writeRequest(req *ClientRequest) int {
    return cs.cc.t + req.URL
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_fake_receivers_are_non_nil() -> None:
    """Generated ``Fake*`` test-double receivers are non-nil."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package pluginfakes

type FakePluginInstaller struct{ AddFunc func() }

func (i *FakePluginInstaller) Add() {
    if i.AddFunc != nil {
        i.AddFunc()
    }
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)


def test_go_named_string_return_type_inferred_from_literal() -> None:
    """A Go function returning a string literal gets a string Mumei return type."""
    from agent.cross_validation import _infer_go_contracts

    source = """package p

type Target string

func (t *Target) Target() Target {
    return "test-target"
}
"""
    atoms = _infer_go_contracts(source)
    target_atom = next(a for a in atoms if a.name == "Target")
    assert target_atom.return_type == "Str"
    assert target_atom.ensures == "true"


def test_go_named_bool_return_type_is_recognized() -> None:
    """A Go named return value ``(b bool)`` maps to the Mumei ``bool`` type."""
    from agent.cross_validation import _infer_go_contracts

    source = """package slog_test

func panics(f func()) (b bool) {
    defer func() { recover() }()
    f()
    return false
}
"""
    atoms = _infer_go_contracts(source)
    panics_atom = next(a for a in atoms if a.name == "panics")
    assert panics_atom.return_type == "bool"


def test_go_compiler_run_tests_are_skipped() -> None:
    """Go compiler test files marked ``// run`` are not runnable user code."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """// run

package main

var A, B int

func divZero() int {
    return A / B
}
"""
    issues = _detect_safety_issues(source, "go")
    assert issues == []


def test_go_div_integer_parameter_is_nonzero() -> None:
    """A function named ``Div`` with an integer parameter implies a non-zero divisor."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package image

type Point struct{ X, Y int }

// Div returns the vector p/k.
func (p Point) Div(k int) Point {
    return Point{p.X / k, p.Y / k}
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in i.message for i in issues)


def test_go_zero_guarded_divisor_is_nonzero() -> None:
    """A parameter checked with ``if x == 0 { return }`` before division is non-zero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package runtime_test

import "testing"

func iterCount(b *testing.B, n int) int {
    if n == 0 {
        return b.N
    }
    return b.N / n
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in i.message for i in issues)


def test_solidity_named_bool_return_ensures_is_safe() -> None:
    """Named Solidity return values (``returns (bool flag)``) must not produce an i64-typed boolean expression."""
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    source = """contract C {
    function isZero(uint256, uint256 y) internal pure returns (bool flag) {
        return (y == 0);
    }
}
"""
    specs = ForeignCodeExtractor().extract_solidity(source)
    assert len(specs) == 1
    assert specs[0].return_type == "bool"
    assert "result ==" not in specs[0].postconditions


def test_go_human_language_precondition_is_sanitized() -> None:
    """Human-language ``Preconditions: X returns true`` should not be emitted as a Mumei requires clause."""
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    source = """package runtime

// printOneCgoTraceback prints the traceback of a single cgo caller.
//
// Preconditions: cgoSymbolizerAvailable returns true.
func printOneCgoTraceback(pc uintptr, commitFrame func() (pr, stop bool), arg *cgoSymbolizerArg) bool {
    return true
}
"""
    specs = ForeignCodeExtractor().extract_go(source)
    spec = next(s for s in specs if s.function_name == "printOneCgoTraceback")
    assert "returns" not in " && ".join(spec.preconditions)


def test_infer_solidity_named_bool_return_ensures_is_safe() -> None:
    """Named Solidity return values must produce a bool return type and a safe ensures clause."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """contract C {
    function isZero(uint256, uint256 y) internal pure returns (bool flag) {
        return (y == 0);
    }
}
"""
    atoms = _infer_solidity_contracts(source)
    atom = next(a for a in atoms if a.name == "isZero")
    assert atom.return_type == "bool"
    assert "result ==" not in atom.ensures


def test_infer_solidity_bytes_memory_return_type_is_string() -> None:
    """A Solidity ``bytes memory`` return with an empty string literal maps to Mumei ``string``."""
    from agent.cross_validation_foreign import _infer_solidity_contracts

    source = """contract C {
    function _defaultParams() internal view virtual returns (bytes memory) {
        return "";
    }
}
"""
    atoms = _infer_solidity_contracts(source)
    atom = next(a for a in atoms if a.name == "defaultParams")
    assert atom.return_type == "i64"


def test_expression_lowerable_rejects_unknown_function_calls() -> None:
    """Unknown function calls in a return expression cannot be lowered to Mumei ensures."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    expr = 'query(ctx, netdir + "/cs", net + "!" + host + "!" + service, 128)'
    assert not _is_expression_lowerable(expr, {"ctx", "net", "host", "service"}, {}, None)


def test_expression_lowerable_rejects_string_concat_with_literals() -> None:
    """String concatenation with literal operands is not arithmetic and cannot be lowered."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert not _is_expression_lowerable('netdir + "/cs"', {"netdir"}, {}, None)
    assert not _is_expression_lowerable('net + "!" + host', {"net", "host"}, {}, None)


def test_expression_lowerable_rejects_unknown_array_index() -> None:
    """Array indexing on an unknown state variable cannot be lowered into ensures."""
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert not _is_expression_lowerable("_allTokens[index]", {"index"}, {}, None)
    assert _is_expression_lowerable("ids[i]", {"ids", "i"}, {}, None)


def test_solidity_require_bounds_suppresses_index_safety_issue() -> None:
    """A Solidity ``require(index < ...)`` guard should suppress the index-bounds false positive."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_block_safety_issues

    source = """// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

contract C {
    uint256[] private _allTokens;

    function totalSupply() public view returns (uint256) {
        return _allTokens.length;
    }

    function tokenByIndex(uint256 index) public view returns (uint256) {
        require(index < totalSupply(), "out of bounds");
        return _allTokens[index];
    }
}
"""
    issues = _detect_block_safety_issues(source, [("tokenByIndex", "tokenByIndex")], "Solidity")
    assert not any(i.function_name == "tokenByIndex" for i in issues)


def test_solidity_mapping_key_access_skips_index_safety_issue() -> None:
    """Nested Solidity mapping key access should not produce an index-bounds issue."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_block_safety_issues

    source = """// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

contract C {
    mapping(address => mapping(uint256 => uint256)) private _ownedTokens;

    function tokenOfOwnerByIndex(address owner, uint256 index) public view returns (uint256) {
        return _ownedTokens[owner][index];
    }
}
"""
    blocks = [("tokenOfOwnerByIndex", "tokenOfOwnerByIndex")]
    issues = _detect_block_safety_issues(source, blocks, "Solidity")
    assert not any("_ownedTokens[owner]" in i.message for i in issues)


def test_solidity_sqrt_ratio_params_treated_as_nonzero() -> None:
    """Uniswap-V3-style sqrtRatio*X96 parameters are never zero in the protocol."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_block_safety_issues,
        _solidity_guaranteed_nonzero_params,
    )

    source = """// SPDX-License-Identifier: MIT
pragma solidity >=0.5.0;

library L {
    function getAmount0(uint160 sqrtRatioAX96, uint160 sqrtRatioBX96, uint128 liquidity)
        internal pure returns (uint256 amount0)
    {
        if (sqrtRatioAX96 > sqrtRatioBX96) (sqrtRatioAX96, sqrtRatioBX96) = (sqrtRatioBX96, sqrtRatioAX96);
        return (uint256(liquidity) << 96) / sqrtRatioAX96;
    }
}
"""
    blocks = [("getAmount0", "getAmount0")]
    issues = _detect_block_safety_issues(source, blocks, "Solidity")
    assert not any(i.function_name == "getAmount0" for i in issues)
    assert "sqrtRatioAX96" in _solidity_guaranteed_nonzero_params(source)


def test_solidity_sqrtpx96_params_treated_as_nonzero() -> None:
    """Uniswap-V3-style ``sqrtPX96`` parameters are never zero in the protocol."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_block_safety_issues,
        _solidity_guaranteed_nonzero_params,
    )

    source = """// SPDX-License-Identifier: MIT
pragma solidity >=0.5.0;

library SqrtPriceMath {
    function getNextSqrtPriceFromAmount0RoundingUp(uint160 sqrtPX96, uint128 liquidity, uint256 amountIn)
        internal pure returns (uint160)
    {
        return (liquidity << 96) / sqrtPX96;
    }
}
"""
    blocks = [("getNextSqrtPriceFromAmount0RoundingUp", "getNextSqrtPriceFromAmount0RoundingUp")]
    issues = _detect_block_safety_issues(source, blocks, "Solidity")
    assert not any(i.function_name == "getNextSqrtPriceFromAmount0RoundingUp" for i in issues)
    assert "sqrtPX96" in _solidity_guaranteed_nonzero_params(source)


def test_go_sort_interface_methods_suppress_nil_receiver() -> None:
    """sort.Interface implementers (Len/Less/Swap) are called on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = """package sort_test

type testingData struct {
    data []int
}

func (d *testingData) Len() int { return len(d.data) }
func (d *testingData) Less(i, j int) bool { return d.data[i] < d.data[j] }
func (d *testingData) Swap(i, j int) { d.data[i], d.data[j] = d.data[j], d.data[i] }
"""
    issues = _detect_go_safety_issues(source)
    assert not any("testingData" in i.message for i in issues)


def test_go_float_variables_detects_float_cast() -> None:
    """Local variables initialized with ``float64`` casts are tracked as float."""
    from agent.strategies.foreign_code_strategy_helpers import _go_float_variables

    body = """topicWeight := attestationTotalWeight / float64(subnetCount)
return topicWeight"""
    assert "topicWeight" in _go_float_variables(body)


def test_detect_go_safety_issues_skips_float_division() -> None:
    """Dividing by a float64 local variable does not panic in Go."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package demo

func maxScore() float64 { return 1.0 }
func f() float64 {
    topicWeight := 1.0 / float64(2)
    return -maxScore() / topicWeight
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("topicWeight" in i.message for i in issues)


def test_detect_solidity_contract_issues_skips_named_return_assignment() -> None:
    """Assigning to a named return parameter is a local write, not a state write."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """library L {
    function deploy(bytes32 salt) internal returns (address reservesLens) {
        (bool success, bytes memory ret) = F.call(abi.encodePacked(salt));
        require(success);
        reservesLens = address(uint160(bytes20(ret)));
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert not any("reentrancy" in i.message for i in issues)


def test_infer_rust_contracts_skips_tokio_test_attribute() -> None:
    """Functions annotated with ``#[tokio::test]`` are not audited as contracts."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = """#[tokio::test]
async fn v1_password_parameter() {
    let x = ("db", "foo");
}
"""
    atoms = _infer_rust_contracts(source)
    assert not any(a.name == "v1_password_parameter" for a in atoms)


def test_infer_rust_contracts_cfg_test_not_skipped() -> None:
    """Functions annotated with ``#[cfg(test)]`` are still audited."""
    from agent.cross_validation_foreign import _infer_rust_contracts

    source = """#[cfg(test)]
fn real_func() {}
"""
    atoms = _infer_rust_contracts(source)
    assert any(a.name == "real_func" for a in atoms)
def test_detect_go_safety_issues_skips_nonnil_container_receiver() -> None:
    """Methods on *Service and *Node receivers are not flagged for nil dereference."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues
    source = """package expr
type baseNode struct{ refID string }
func (b *baseNode) String() string { return b.refID }
type CMDNode struct{ Command *CMDNode }
func (gn *CMDNode) NeedsVars() []string { return gn.Command.NeedsVars() }
type Service struct{ tracer int }
func Execute(gn *CMDNode, s *Service) int { return s.tracer }
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in i.message for i in issues)
def test_detect_go_safety_issues_skips_string_concatenation() -> None:
    """Go ``+`` between string variables is concatenation, not arithmetic."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues
    source = """package setting
var AppUrl string
func ToAbsUrl(relativeUrl string) string {
    return AppUrl + relativeUrl
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("overflow" in i.message for i in issues)


def test_detect_go_safety_issues_skips_string_concatenation_literal_initialized() -> None:
    """Go ``+`` between string variables is concatenation even without explicit type."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package setting

var AppUrl = "https://example.com"

func ToAbsUrl(relativeUrl string) string {
    return AppUrl + relativeUrl
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("overflow" in i.message for i in issues)


def test_detect_go_safety_issues_skips_bounds_with_assumed_valid_comment() -> None:
    """A comment that says the index is assumed valid suppresses bounds checks."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues
    source = """package syntax
var _token_index []int
// tokStrFast is faster, which assumes that tok is one of the valid tokens -
// and can thus skip bounds checks.
func tokStrFast(tok int) string {
    return _token_index[tok-1:_token_index[tok]]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_skips_global_lookup_table_index() -> None:
    """Exported constant indexing an exported package-level table is a valid lookup."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package types2

func expandRHS(n *Named) Type {
    return Typ[Invalid]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_global_array_keys_all_entries() -> None:
    """All keyed entries of a package-level array literal are recognized."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package types2

var Typ = [...]*Basic{
    Invalid: {Invalid, 0, "invalid"},
    Bool:    {Bool, IsBoolean, "bool"},
    Int:     {Int, IsInteger, "int"},
}

func expandRHS(n *Named) Type {
    return Typ[Int]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in i.message for i in issues)

def test_detect_go_safety_issues_skips_roundup_alignment_pattern() -> None:
    """The idiomatic ``(x + align - 1) &^ (align - 1)`` roundup is trusted."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues
    source = """package routebsd
var kernelAlign int
func roundup(l int) int {
    if l == 0 {
        return kernelAlign
    }
    return (l + kernelAlign - 1) &^ (kernelAlign - 1)
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("overflow" in i.message for i in issues)
def test_detect_go_safety_issues_skips_math_float_division() -> None:
    """Division by a local variable assigned a ``math`` float function is float."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues
    source = """package math
func cosh(x float64) float64 {
    x = Abs(x)
    if x > 21 {
        return Exp(x) * 0.5
    }
    ex := Exp(x)
    return (ex + 1/ex) * 0.5
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in i.message for i in issues)
def test_detect_go_safety_issues_skips_generic_instantiation_index() -> None:
    """``container[Type](args)`` is a generic call, not an array index."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues
    source = """package alerting
func DeleteSilence(t *testing.T, id string) (any, int, string) {
    type dynamic struct {
        Message string `json:"message"`
    }
    return sendRequestJSON[dynamic](t, nil, 200)
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in i.message for i in issues)


def test_detect_go_safety_issues_scale_param_nonzero() -> None:
    """Scaling functions treat an integer ``scale`` parameter as non-zero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package riscv
func isScaledImmI(imm int64, nbits uint, scale int64) bool {
    return imm%scale == 0
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("scale" in i.message and "non-zero" in i.message for i in issues)


def test_detect_rust_safety_issues_skips_float_division() -> None:
    """Dividing by a Rust local assigned a float literal is float division, not panic."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """mod store {
fn round_to_decimal_places<T: Float>(avg: T, num_places: u8) -> T {
    let factor = if num_places == 4 { 10_000.0 } else { 100.0 };
    let factor_as_float = num::cast(factor).unwrap();
    (avg * factor_as_float).round() / factor_as_float
}
}
"""
    issues = _detect_safety_issues(source, "rust")
    assert not any("factor_as_float" in i.message for i in issues)


def test_detect_rust_safety_issues_doc_comment_nonzero_param() -> None:
    """Doc comments that state a parameter must be non-zero avoid false positives."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''/// If `num_buckets` is zero, this will panic.
#[inline(always)]
pub fn bucket_for_tag_value(tag_value: &str, num_buckets: u32) -> u32 {
    let hash = 0u32;
    (hash & i32::MAX as u32) % num_buckets
}
'''
    issues = _detect_safety_issues(source, "rust")
    assert not any("num_buckets" in i.message for i in issues)


def test_detect_go_safety_issues_interval_param_nonzero() -> None:
    """Interval-math functions treat a ``seconds`` parameter as non-zero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package backfill
import \"time\"
func intervalNumber(t time.Time, seconds int64) int64 {
    return t.Unix() / seconds
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("seconds" in i.message for i in issues)


def test_detect_go_safety_issues_generic_builtin_type_instantiation() -> None:
    """Generic instantiation with a builtin type (``rangeNum[int]``) is not an index."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package reflect
func Seq() { return rangeNum[int](0, nil) }
func rangeNum[T int, N int64](num N, t int) int { return 0 }
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("rangeNum" in i.message and "bounds" in i.message for i in issues)


def test_detect_go_safety_issues_float_param_division() -> None:
    """Dividing by a ``float64`` parameter is float division, not a panic."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package big
func fdiv(a, b float64) float64 { return a / b }
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("b" in i.message and "non-zero" in i.message for i in issues)


def test_source_has_function_declarations_rust_async_test_skipped() -> None:
    """Async test functions are not considered non-test declarations."""
    from agent.strategies.foreign_code_strategy import _production_coverage_rows, _source_has_function_declarations

    assert _source_has_function_declarations("#[tokio::test]\nasync fn foo() {}", "rust") is False
    assert _source_has_function_declarations("#[tokio::test]\nasync fn foo() {}\nfn bar() {}", "rust") is True


def test_strip_go_rust_comments_mask_slashes() -> None:
    """Comment slashes are fully masked so they are not confused with division."""
    from agent.cross_validation_foreign import _strip_go_rust_literals_and_comments

    source = "let x = a / b; // s is not a divisor\nlet y = c / d;"
    stripped = _strip_go_rust_literals_and_comments(source)
    assert stripped.count("/") == 2


def test_strip_go_rust_literals_preserve_quotes() -> None:
    """String literal quote delimiters are preserved to keep source parseable."""
    from agent.cross_validation_foreign import _strip_go_rust_literals_and_comments

    assert _strip_go_rust_literals_and_comments('foo("", x)') == 'foo("", x)'
    assert _strip_go_rust_literals_and_comments('foo("ab", x)') == 'foo("  ", x)'


def test_detect_go_safety_issues_skips_compile_compiler_tests() -> None:
    """Go compiler tests marked ``// compile`` are not runnable user code."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''// compile

package p

type S struct {
\tn int
\ta [2]int
}

func f(i int) int {
\tvar arr [0]S
\treturn arr[i].n
}
'''
    assert _detect_safety_issues(source, "go") == []


def test_detect_go_safety_issues_float_cast_division() -> None:
    """``float64(x) / float64(y)`` is floating-point division and cannot panic."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package p

import "fmt"

type byteCount int64

func (b byteCount) String() string {
\tvar divisor int64 = 1024
\treturn fmt.Sprintf("%.1f", float64(b)/float64(divisor))
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("divide by" in issue.message for issue in issues)


def test_detect_go_safety_issues_upload_interface_non_nil() -> None:
    """``Upload`` methods implementing uploader/client interfaces are invoked on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package p

import "context"

type s3ClientWrapper struct {
\tuploader int
}

func (w *s3ClientWrapper) Upload(ctx context.Context, input int) (int, error) {
\treturn w.uploader, nil
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in issue.message for issue in issues)


def test_detect_rust_safety_issues_float_cast_division() -> None:
    """Rust ``x as f64`` and ``100f64`` divisors are floating-point."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''pub fn percent(percentage: u64, total: u64) -> usize {
    (percentage as f64 / 100f64 * total as f64).round() as usize
}

pub fn ratio(reserved: usize, detected: usize) -> bool {
    detected > 0 && reserved as f64 / detected as f64 >= 0.9
}
'''
    issues = _detect_safety_issues(source, "rust")
    assert not any("divide by" in issue.message for issue in issues)


def test_detect_rust_safety_issues_nonzero_numeric_literal_divisor() -> None:
    """Non-zero numeric literals (e.g. ``8``) are safe divisors."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''pub fn block(len: usize) -> usize {
    len / 8
}
'''
    issues = _detect_safety_issues(source, "rust")
    assert not any("divide by" in issue.message for issue in issues)


def test_detect_go_safety_issues_text_unmarshaler_non_nil() -> None:
    """``encoding.TextUnmarshaler`` methods are invoked on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package p

type Level int

func (l *Level) UnmarshalText(data []byte) error {
    *l = Level(0)
    return nil
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in issue.message for issue in issues)


def test_detect_go_safety_issues_uintn_offset_width_overflow() -> None:
    """Go compiler object-writer ``UintN`` offset/width additions are trusted."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package objw

import "cmd/internal/obj"

func UintN(s *obj.LSym, off int, v uint64, wid int) int {
    return off + wid
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("overflow" in issue.message for issue in issues)


def test_detect_solidity_safety_issues_constant_power_divisor() -> None:
    """Solidity constant exponentiation ``2**32`` is a non-zero divisor."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''library Oracle {
    function currentCumulativePrices() internal pure returns (uint32) {
        return uint32(block.timestamp % (2 ** 32));
    }
}
'''
    issues = _detect_safety_issues(source, "solidity")
    assert not any("divide by" in issue.message for issue in issues)


def test_detect_go_safety_issues_equal_length_slice_index() -> None:
    """Index into a parallel slice is safe when lengths are checked equal."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package p

func shorterThan(s, t []string) bool {
    if len(s) != len(t) {
        return len(s) < len(t)
    }
    for i := range s {
        if s[i] != t[i] {
            return s[i] < t[i]
        }
    }
    return false
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("index" in issue.message.lower() for issue in issues)


def test_detect_go_safety_issues_error_interface_method_non_nil() -> None:
    """``error`` interface ``Error``/``Unwrap`` methods are invoked on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package p

type PackageError struct{ Pos string; Err error }

func (p *PackageError) Error() string {
    return p.Pos + ": " + p.Err.Error()
}

func (p *PackageError) Unwrap() error {
    return p.Err
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in issue.message for issue in issues)


def test_detect_solidity_contract_issues_skips_mocks() -> None:
    """OpenZeppelin-style test mocks under ``mocks/`` are test-only artifacts."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_solidity_contract_issues,
    )

    source = '''abstract contract BaseRelayMock {
    address internal _currentSender;
    function relayAs(address target, bytes calldata data, address sender) external virtual {
        _currentSender = sender;
        (bool success, bytes memory returndata) = target.call(data);
        _currentSender = address(0);
    }
}
'''
    assert _detect_solidity_contract_issues(source) == []
    assert _detect_solidity_contract_issues(
        source, source_file="/contracts/mocks/crosschain/bridges.sol"
    ) == []


def test_detect_solidity_safety_issues_constant_expression_divisor() -> None:
    """Composite constant expressions such as ``ADDR_SIZE + FEE_SIZE`` are non-zero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''library Path {
    uint256 private constant ADDR_SIZE = 20;
    uint256 private constant FEE_SIZE = 3;
    uint256 private constant NEXT_OFFSET = ADDR_SIZE + FEE_SIZE;

    function numPools(bytes memory path) internal pure returns (uint256) {
        return ((path.length - ADDR_SIZE) / NEXT_OFFSET);
    }
}
'''
    issues = _detect_safety_issues(source, "solidity")
    assert not any("divide by" in issue.message for issue in issues)


def test_extract_go_mumei_reserved_param_call() -> None:
    """Go parameters named ``call`` are renamed so Mumei treats them as variables."""
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_safety_issues,
        _filter_covered_safety_issues,
    )

    source = '''package types

import "go/ast"

func hasDots(call *ast.CallExpr) bool { return call.Ellipsis.IsValid() }
'''
    specs = ForeignCodeExtractor().extract(source, "go")
    issues = _filter_covered_safety_issues(
        _detect_safety_issues(source, "go"), specs
    )
    assert not any("dereference" in issue.message for issue in issues)
    atom = next((s for s in specs if s.function_name == "hasDots"), None)
    assert atom is not None
    assert any("call_" in req for req in atom.preconditions)


def test_solidity_declared_constants_pow_bounded() -> None:
    """Exponentiation in Solidity constant expressions is bounded to avoid OOM."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _evaluate_solidity_constant_expression,
    )

    assert _evaluate_solidity_constant_expression("2 ** 1024", {}) is not None
    assert _evaluate_solidity_constant_expression("2 ** 1025", {}) is None
    assert _evaluate_solidity_constant_expression("2 ** -1", {}) is None


def test_source_has_function_declarations_rust_trait_signatures_no_body() -> None:
    """Rust trait method signatures without bodies are not verifiable functions."""
    from agent.strategies.foreign_code_strategy import _production_coverage_rows, _source_has_function_declarations

    source = '''pub trait CatalogResource: Clone {
    type Identifier;
    const CATEGORY: &'static str;
    fn id(&self) -> Self::Identifier;
    fn name(&self) -> Arc<str>;
}
'''
    assert _source_has_function_declarations(source, "rust") is False


def test_detect_go_safety_issues_float_array_divisor() -> None:
    """Go float64 array elements are floats; division by zero is not a panic."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package math

var pow10tab = [...]float64{
    1e00, 1e01, 1e02,
}

func Pow10(n int) float64 {
    return 1.0 / pow10tab[uint(-n)%3]
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in issue.message for issue in issues)


def test_ensures_for_return_expression_bool_literal_non_bool_return() -> None:
    """Boolean literals in a non-bool tail expression must not produce ``result == true``."""
    from agent.cross_validation_foreign import _ensures_for_return_expression

    assert _ensures_for_return_expression("true", "i64") == "true"
    assert _ensures_for_return_expression("true,", "i64") == "true"
    assert _ensures_for_return_expression("false", "bool") == "result == false"


def test_last_expression_strips_trailing_comma_comments() -> None:
    """Trailing commas hidden by line comments do not make an argument a tail expression."""
    from agent.cross_validation_foreign import _last_expression

    body = '''{
    Sort::new(
        self.as_expr(),
        true, // Sort ASCENDING
        true,
    )
}'''
    last = _last_expression(body)
    # It should not return a bare boolean literal from inside the call.
    assert last not in {"true", "true,"}


def test_ensures_for_return_expression_string_literal_non_string_return() -> None:
    """A string literal tail expression in a non-string function is not the real result."""
    from agent.cross_validation_foreign import _ensures_for_return_expression

    assert _ensures_for_return_expression('"Invalid CREATE statement"', "i64") == "true"


def test_divroundup_expression_suppresses_division_by_zero() -> None:
    """The ``(x + y - 1) / y`` ceiling-division idiom should not require ``y != 0``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package pbkdf2

func divRoundUp(x, y int) int {
    return int((int64(x) + int64(y) - 1) / int64(y))
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in issue.message for issue in issues)


def test_go_float_variables_propagates_from_float_params() -> None:
    """Local float variables derived from float64 parameters are recognized."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package math

func erf(x float64) float64 {
    s := x - 1
    P := 1.0 + s*2.0
    Q := 1 + s*(2.0)
    return P / Q
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in issue.message for issue in issues)


def test_go_guarded_indices_int_cast_upper_bound() -> None:
    """Go upper-bound guard ``int(idx) < len(arr)`` is recognized when the index is unsigned."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package version

func EventName(typ uint8, s []T) string {
    if int(typ) < len(s) && s[typ].Name != "" {
        return s[typ].Name
    }
    return ""
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_make_plus_one_index_is_safe() -> None:
    """A slice allocated with ``make([]T, n+1)`` can be indexed at ``n``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssz

func Depth(v uint64) uint8 { return 0 }

func Merkleize(count, limit uint64) [32]byte {
    limitDepth := Depth(limit)
    tmp := make([][32]byte, limitDepth+1)
    return tmp[limitDepth]
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_reverse_loop_guarded_index() -> None:
    """A reverse ``for i := len(arr)-1; i >= 0; i--`` loop bounds ``arr[i]``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package types2

type Stmt interface{}
type EmptyStmt struct{}

func isTerminatingList(list []Stmt) bool {
    for i := len(list) - 1; i >= 0; i-- {
        if _, ok := list[i].(*EmptyStmt); !ok {
            return true
        }
    }
    return false
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)



def test_go_unsigned_variable_guarded_index() -> None:
    """Unsigned variables with ``x < len(arr)`` are fully bounds-guarded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssa

type relation uint

var relationStrings = []string{"lt", "eq", "gt"}

func (r relation) String() string {
    if r < relation(len(relationStrings)) {
        return relationStrings[r]
    }
    return "unknown"
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_unsigned_addition_no_overflow() -> None:
    """Unsigned parameter addition wraps and should not trigger i64 overflow."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssa

func unsignedAddOverflows(a, b uint) bool {
    return a+b < a
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("overflow" in issue.message for issue in issues)


def test_go_local_map_key_access_not_bounds() -> None:
    """Short variable map declarations are not array index accesses."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package fsm

type stateID uint8

func (s stateID) String() string {
    states := map[stateID]string{0: "new"}
    return states[s]
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_atomic_pointer_receiver_non_nil() -> None:
    """Atomic wrapper pointer-receiver methods are called on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package atomic

type Uint32 struct { v uint32 }

func Loadint32(addr *uint32) uint32 { return 0 }

func (u *Uint32) Load() uint32 {
    return Loadint32(&u.v)
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in issue.message for issue in issues)


def test_go_machine_migrator_non_nil_receiver() -> None:
    """Prysm state machines and Grafana migrators are non-nil in callers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package initialsync

type stateMachine struct{ start int }

func (m *stateMachine) String() string {
    return "ok"
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in issue.message for issue in issues)


def test_go_plan9obj_section_receiver_non_nil() -> None:
    """debug/plan9obj.Section pointer-receiver methods are called on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package plan9obj

type Section struct { sr *int; Size int }

func (s *Section) Open() int { return *s.sr }
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in issue.message for issue in issues)


def test_go_net_dialer_non_nil_receiver() -> None:
    """net.Dialer pointer-receiver methods are called on non-nil values."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package net

type Dialer struct{ mptcpStatus int }

type mptcpStatus int

func (s *mptcpStatus) get() bool { return false }

func (d *Dialer) MultipathTCP() bool {
    return d.mptcpStatus.get()
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("dereference" in issue.message for issue in issues)

def test_go_op_enum_index_guarded() -> None:
    """A variable assigned from ``v.Op`` and used as ``opcodeTable[op]`` is safe."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package ssa

type Op int32
type regInfo struct{}

var opcodeTable []regInfo

func regspec(v *Value) regInfo {
    op := v.Op
    return opcodeTable[op]
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_range_index_alias_guarded() -> None:
    """A variable assigned from a ``range`` index and used as ``arr[idx]`` is safe."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package runtime

func concatstrings(buf *int, a []string) string {
    idx := 0
    for i, x := range a {
        _ = x
        idx = i
    }
    return a[idx]
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_rounded_factor_nonzero() -> None:
    """A ``math.Round(score*K)/K`` factor constant is treated as non-zero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package scorers

import "math"

const ScoreRoundingFactor = 10000

func scoreNoLock(score float64) float64 {
    return math.Round(score*ScoreRoundingFactor) / ScoreRoundingFactor
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("can divide" in issue.message for issue in issues)

def test_go_array_len_nonzero_divisor() -> None:
    """``len`` of a package-level array with positive size is a non-zero divisor."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package atomic

type spinlock struct{ v uint32 }

var locktab [57]struct {
    l   spinlock
    pad [64]byte
}

func addrLock(addr *uint64) *spinlock {
    return &locktab[(uintptr(addr)>>3)%uintptr(len(locktab))].l
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("can divide" in issue.message for issue in issues)


def test_go_beacon_config_count_nonzero_divisor() -> None:
    """Local variables assigned from ``params.BeaconConfig().*Count`` are nonzero divisors."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package peerdas

import "github.com/OffchainLabs/prysm/v7/config/params"

func ComputeSubnetForDataColumnSidecar(columnIndex uint64) uint64 {
    dataColumnSidecarSubnetCount := params.BeaconConfig().DataColumnSidecarSubnetCount
    return columnIndex % dataColumnSidecarSubnetCount
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("divide" in issue.message for issue in issues)


def test_go_flattened_2d_range_index_guard() -> None:
    """Flattened ``row*cols + col`` indices inside nested ``range`` loops are guarded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package kzg

func VerifyCellKZGProofBatchFromBlobData(blobs [][]byte, commitments [][]byte, cellProofs [][]byte, numberOfColumns uint64) error {
    blobCount := uint64(len(blobs))
    expectedCellProofs := blobCount * numberOfColumns
    if uint64(len(cellProofs)) != expectedCellProofs {
        return errors.New("mismatch")
    }

    for blobIndex := range blobs {
        for columnIndex := range numberOfColumns {
            cellProofIndex := uint64(blobIndex)*numberOfColumns + columnIndex
            if len(cellProofs[cellProofIndex]) != 0 {
                return nil
            }
        }
    }
    return nil
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_inverted_len_guard_index() -> None:
    """``if idx >= len(arr) { return }`` before ``arr[idx]`` is a valid guard."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package runtime

var sigtable []struct{ name string }

func signame(sig uint32) string {
    if sig >= uint32(len(sigtable)) {
        return ""
    }
    return sigtable[sig].name
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_inverted_len_guard_signed_index_reports_bounds() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i int) int {
    if i >= len(s) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert any("can index" in issue.message for issue in issues)


def test_go_lower_only_early_exit_preserves_upper_bound_counterexample() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package lists

func nth(values []int, idx int) int {
    if idx < 0 {
        return 0
    }
    return values[idx]
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    issue = issues[0]
    assert issue.counterexample is not None
    assert issue.counterexample["idx"] >= 0
    assert issue.counterexample["idx"] >= issue.counterexample["len_values"]
    assert issue.required_contracts == ("idx < len_values",)


def test_go_upper_only_early_exit_preserves_lower_bound_counterexample() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package lists

func nth(values []int, idx int) int {
    if idx >= len(values) {
        return 0
    }
    return values[idx]
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    issue = issues[0]
    assert issue.counterexample is not None
    assert issue.counterexample["idx"] < 0
    assert issue.required_contracts == ("idx >= 0",)


def test_go_partial_early_exit_bounds_fallback_reports_original_contracts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _index_safety_issue

    issue = _index_safety_issue(
        function_name="nth",
        container="values",
        index="idx",
        label="Go",
        known_constants={},
        lower_guarded_indices={"idx"},
        upper_guarded_indices={("values", "idx")},
    )

    assert issue is not None
    assert issue.counterexample == {"idx": -1, "len_values": 0}
    assert issue.required_contracts == ("idx >= 0", "idx < len_values")


@pytest.mark.parametrize(
    "source",
    [
        """package lists

func nth(values []int, idx int) int {
    v := values[idx]
    return v
}
""",
        """package lists

func nth(values []int, idx int) int {
    v := values[idx]
    if idx < 0 || idx >= len(values) {
        return 0
    }
    return v
}
""",
        """package lists

func nth(values []int, idx int) int {
    r := values[idx] + 1
    if idx < 0 || idx >= len(values) {
        return 0
    }
    return r + values[idx]
}
""",
        """package lists

func nth(values []int, idx int, flag bool) int {
    if flag {
        return values[idx]
    }
    if idx < 0 || idx >= len(values) {
        return 0
    }
    return values[idx]
}
""",
        """package lists

func nth(values []int, idx int, flag bool) int {
    if flag {
        return values[idx]
    }
    if idx >= 0 && idx < len(values) {
        return values[idx]
    }
    return 0
}
""",
    ],
    ids=["assignment", "assignment-before-invalid-guard", "assignment-and-return", "order-or", "order-and"],
)
def test_go_assignment_and_ordered_index_accesses_report_bounds(source: str) -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert issues
    assert issues[0].counterexample == {"idx": -1, "len_values": 0}
    assert issues[0].required_contracts == ("idx >= 0", "idx < len_values")


def test_go_assignment_index_findings_are_deduplicated_by_message() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package lists

func nth(values []int, idx int) int {
    v := values[idx]
    return values[idx] + v
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    assert issues[0].counterexample == {"idx": -1, "len_values": 0}
    assert issues[0].required_contracts == ("idx >= 0", "idx < len_values")


def test_go_assignment_index_scanner_skips_closures_and_constant_indices() -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _go_assignment_index_expressions,
    )

    assert _go_assignment_index_expressions(
        "f := func() int { return values[idx] }\n_ = f"
    ) == ()
    assert _go_assignment_index_expressions(
        "v := values[0]\nreturn v"
    ) == ()


def test_go_nested_lower_guard_does_not_change_upper_only_issue() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package lists

func nth(values []int, idx int, flag bool) int {
    if flag {
        if idx < 0 {
            return 0
        }
    }
    if idx >= len(values) {
        return 0
    }
    return values[idx]
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    assert issues[0].counterexample == {"idx": -1, "len_values": 0}
    assert issues[0].required_contracts == ("idx >= 0",)


def test_go_early_exit_guard_with_and_keeps_both_index_contracts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package lists

func nth(values []int, idx int, flag bool) int {
    if flag && (idx < 0 || idx >= len(values)) {
        return 0
    }
    return values[idx]
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    assert issues[0].counterexample == {"idx": -1, "len_values": 0}
    assert issues[0].required_contracts == ("idx >= 0", "idx < len_values")


def test_go_nested_lower_only_guard_keeps_both_index_contracts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package lists

func nth(values []int, idx int, flag bool) int {
    if flag {
        if idx < 0 {
            return 0
        }
    }
    return values[idx]
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    assert issues[0].counterexample == {"idx": -1, "len_values": 0}
    assert issues[0].required_contracts == ("idx >= 0", "idx < len_values")


@pytest.mark.parametrize(
    ("condition", "expected_lower", "expected_upper"),
    [
        ("idx < 0", {"idx"}, set()),
        ("0 > idx", {"idx"}, set()),
        ("idx <= -1", {"idx"}, set()),
        ("idx >= len(values)", set(), {("values", "idx")}),
        ("len(values) <= idx", set(), {("values", "idx")}),
        ("idx > len(values) - 1", set(), {("values", "idx")}),
    ],
)
def test_go_early_exit_index_bound_guard_forms(
    condition: str,
    expected_lower: set[str],
    expected_upper: set[tuple[str, str]],
) -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _go_early_exit_index_bound_guards,
    )

    lower, upper = _go_early_exit_index_bound_guards(
        f"if {condition} {{ return 0 }}"
    )

    assert lower == expected_lower
    assert upper == expected_upper


def test_go_panic_early_exit_counts_as_index_bound_guard() -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _go_early_exit_index_bound_guards,
    )

    assert _go_early_exit_index_bound_guards(
        'if idx < 0 { panic("negative index") }'
    ) == ({"idx"}, set())


def test_go_early_exit_index_bound_guard_handles_wrapped_body_and_complex_conditions() -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _go_early_exit_index_bound_guards,
    )

    assert _go_early_exit_index_bound_guards(
        "{ if idx < 0 { return 0 } }"
    ) == ({"idx"}, set())
    assert _go_early_exit_index_bound_guards(
        "if flag && (idx < 0 || idx >= len(values)) { return 0 }"
    ) == (set(), set())
    assert _go_early_exit_index_bound_guards(
        "if !flag || idx < 0 { return 0 }"
    ) == (set(), set())


@pytest.mark.parametrize(
    "prefix",
    ["{ x := 1; _ = x }", "func() { }()"],
    ids=["bare-block", "iife"],
)
def test_go_top_level_index_guard_after_leading_block_is_preserved(
    prefix: str,
) -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = f"""package lists

func nth(values []int, idx int) int {{
    {prefix}
    if idx < 0 {{
        return 0
    }}
    return values[idx]
}}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    assert issues[0].counterexample == {"idx": 0, "len_values": 0}
    assert issues[0].required_contracts == ("idx < len_values",)


@pytest.mark.parametrize(
    "body",
    [
        "if idx < 0 || idx >= len(values) { return 0 }",
        "if idx < 0 { return 0 }; if idx >= len(values) { return 0 }",
    ],
)
def test_go_separate_early_exit_guards_cover_both_index_bounds(body: str) -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_safety_issues,
        _go_early_exit_index_bound_guards,
    )

    lower, upper = _go_early_exit_index_bound_guards(body)
    assert lower == {"idx"}
    assert upper == {("values", "idx")}

    source = f"""package lists

func nth(values []int, idx int) int {{
    {body}
    return values[idx]
}}
"""
    assert not any(
        issue.function_name == "nth" and "can index" in issue.message
        for issue in _detect_safety_issues(source, "go")
    )


def test_go_non_exit_index_guard_does_not_bound_index() -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_safety_issues,
        _go_early_exit_index_bound_guards,
    )

    body = "if idx < 0 { noop(); return 0 }"
    assert _go_early_exit_index_bound_guards(body) == (set(), set())

    source = """package lists

func noop() {}

func nth(values []int, idx int) int {
    if idx < 0 {
        noop()
        return 0
    }
    return values[idx]
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if issue.function_name == "nth" and "can index" in issue.message
    ]

    assert len(issues) == 1
    assert issues[0].message.endswith(
        "(Z3 counterexample: idx=-1, len_values=0)"
    )
    assert issues[0].required_contracts == ("idx >= 0", "idx < len_values")


def test_go_unguarded_nth_and_last_counterexamples_remain_stable() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package lists

func nth(values []int, idx int) int {
    return values[idx]
}

func last(values []int) int {
    return values[len(values)-1]
}
"""
    issues = [
        issue.message
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert issues == [
        "Go function `nth` can index `values[idx]` without a bounds contract "
        "(Z3 counterexample: idx=-1, len_values=0)",
        "Go function `last` can index `values[len(values)-1]` without a bounds "
        "contract (Z3 counterexample: len_values=0)",
    ]


def test_go_inverted_len_guard_unsigned_index_is_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i uint) int {
    if i >= uint(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_unsigned_inverted_guard_is_order_aware() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    after_access = """package p

func nth(values []int, i uint) int {
    v := values[i]
    if i >= uint(len(values)) { return 0 }
    return v
}
"""
    guard_first = """package p

func nth(values []int, i uint) int {
    if i >= uint(len(values)) { return 0 }
    return values[i]
}
"""

    issues = [
        issue
        for issue in _detect_safety_issues(after_access, "go")
        if "can index" in issue.message
    ]
    assert len(issues) == 1
    assert issues[0].counterexample == {"i": 0, "len_values": 0}
    assert issues[0].required_contracts == ("i < len_values",)

    guard_first_issues = [
        issue
        for issue in _detect_safety_issues(guard_first, "go")
        if "can index" in issue.message
    ]
    assert not guard_first_issues


def test_go_int64_cast_of_unsigned_index_does_not_prove_bounds() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func nth(values []int, i uint64) int {
    if int64(i) < int64(len(values)) {
        return values[i]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert issues


def test_go_converted_length_with_subtraction_does_not_prove_bounds() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func nth(values []int, i uint8) int {
    if i <= uint8(len(values)-1) {
        return values[i]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert issues


def test_go_mirrored_converted_length_guard_is_safe() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    for index_type in ("int", "uint"):
        source = f"""package p

func nth(values []int, i {index_type}) int {{
    if uint(len(values)) <= uint(i) {{
        return 0
    }}
    return values[i]
}}
"""
        issues = [
            issue
            for issue in _detect_safety_issues(source, "go")
            if "can index" in issue.message
        ]

        assert not issues


def test_go_nonzero_truncated_length_conversion_proves_nonempty() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func first(values []int) int {
    if 0 < uint8(len(values)) {
        return values[0]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert not issues


def test_go_nonliteral_truncated_length_comparand_does_not_prove_nonempty() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func first(values []int) int {
    k := 256
    if uint8(k) == uint8(len(values)) {
        return values[0]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert issues
    assert issues[0].counterexample == {"len_values": 0}


def test_go_top_level_short_declaration_preserves_parameter_index_type() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func normalize(i uint32) (uint32, bool) {
    return i, true
}

func nth(values []int, i uint32) int {
    i, ok := normalize(i)
    if !ok {
        return 0
    }
    if i < 0 {
        return 0
    }
    if uint32(i) >= uint32(len(values)) {
        return 0
    }
    return values[i]
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert not issues


def test_go_named_integer_aliases_and_chains_resolve_length_casts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

type Size = int

type (
    Grouped int64
    GroupedAlias = Grouped
)

type Chained GroupedAlias

func withAlias(values []int, i int) int {
    if i >= 0 && i < Size(len(values)) {
        return values[i]
    }
    return 0
}

func withChain(values []int, i int) int {
    if i >= 0 && i < Chained(len(values)) {
        return values[i]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert not issues


def test_go_named_narrow_length_conversion_proves_upper_bound() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

type Slot uint8
type WideIndex uint64

func nth(values []int, i Slot) int {
    if i < Slot(len(values)) {
        return values[i]
    }
    return 0
}

func widened(values []int, i uint32) int {
    if WideIndex(i) < uint64(len(values)) {
        return values[i]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert not issues


def test_go_function_local_integer_type_shadows_package_type() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

type Slot uint64
type GroupedSlot uint64

func single(values []int, i uint64) int {
    type Slot uint8
    if Slot(i) < Slot(len(values)) {
        return values[i]
    }
    return 0
}

func grouped(values []int, i uint64) int {
    type (
        GroupedSlot uint8
    )
    if GroupedSlot(i) < GroupedSlot(len(values)) {
        return values[i]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert {issue.function_name for issue in issues} == {"single", "grouped"}


def test_go_length_conversion_type_shadowed_by_parameter_or_local_is_not_used() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    parameter_shadow = """package p

type size int

func nth(values []int, i int, size func(int) int) int {
    if i >= 0 && i < size(len(values)) {
        return values[i]
    }
    return 0
}
"""
    local_shadow = """package p

type size int

func nth(values []int, i int) int {
    size := func(int) int { return -1 }
    if i >= 0 && i < size(len(values)) {
        return values[i]
    }
    return 0
}
"""
    for source in (parameter_shadow, local_shadow):
        issues = [
            issue
            for issue in _detect_safety_issues(source, "go")
            if "can index" in issue.message
        ]
        assert issues


def test_go_redeclared_index_parameter_drops_its_original_type_fact() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    for declaration in (
        "var i uint16 = raw",
        "i := uint16(raw)",
    ):
        source = f"""package p

func nth(values []int, i uint8, raw uint16) int {{
    {{
        {declaration}
        if int(uint8(i)) < int(len(values)) {{
            return values[i]
        }}
    }}
    return 0
}}
"""
        issues = [
            issue
            for issue in _detect_safety_issues(source, "go")
            if "can index" in issue.message
        ]

        assert issues


def test_go_single_braced_body_block_drops_shadowed_parameter_type() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func nth(values []int, i uint32, raw uint64) int {
    {
        i := raw
        if uint32(i) < uint32(len(values)) {
            return values[i]
        }
        return 0
    }
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert [issue.function_name for issue in issues] == ["nth"]


def test_go_value_preserving_int64_cast_of_uint32_index_is_safe() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func nth(values []int, i uint32) int {
    if int64(i) < int64(len(values)) {
        return values[i]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert not issues


def test_go_signed_int64_converted_len_minus_one_guard_is_safe() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func nth(values []int, i int64) int {
    if i >= 0 && i <= int64(len(values)-1) {
        return values[i]
    }
    return 0
}
"""
    issues = [
        issue
        for issue in _detect_safety_issues(source, "go")
        if "can index" in issue.message
    ]

    assert not issues


def test_go_inverted_len_guard_unsigned_conversion_is_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i int) int {
    if uint(i) >= uint(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_inverted_len_guard_int_conversion_of_unsigned_index_is_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i uint16) int {
    if int(i) >= len(s) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_inverted_len_guard_narrow_conversion_reports_bounds() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i int) int {
    if uint8(i) >= uint8(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert any("can index" in issue.message for issue in issues)


def test_go_inverted_len_guard_uint64_conversion_is_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i int) int {
    if uint64(i) >= uint64(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_inverted_len_guard_same_typed_uint32_conversion_is_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i uint32) int {
    if uint32(i) >= uint32(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_inverted_len_guard_narrower_than_unsigned_index_reports_bounds() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i uint64) int {
    if uint32(i) >= uint32(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert any("can index" in issue.message for issue in issues)


def test_go_inverted_len_guard_unsigned_short_copy_is_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, offset uint) int {
    i := offset
    if i >= uint(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_inverted_len_guard_unsigned_var_copy_is_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, offset uint) int {
    var i = offset
    if i >= uint(len(s)) { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_inverted_len_le_signed_index_reports_bounds() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i int) int {
    if len(s) <= i { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert any("can index" in issue.message for issue in issues)


def test_go_lower_and_mirrored_upper_guards_suppress_bounds_issue() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """package p

func index(s []int, i int) int {
    if i < 0 { return 0 }
    if len(s) <= i { return 0 }
    return s[i]
}
"""
    issues = _detect_safety_issues(source, "go")
    assert not any("can index" in issue.message for issue in issues)


def test_go_enum_param_index_num_fields_array() -> None:
    """Enum parameters of type ``Field`` indexing ``[numFields]`` arrays are guarded."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package pkgbits

type Version uint32
type Field int

const (
    Flags Field = iota
    HasInit
    numFields = iota
)

var introduced = [numFields]Version{}
var removed = [numFields]Version{}

func (v Version) Has(f Field) bool {
    return introduced[f] <= v && (v < removed[f] || removed[f] == 0)
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_record_receiver_nonnil() -> None:
    """`*StackRecord` / `*MemProfileRecord` pointer-receiver methods are non-nil in callers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package runtime

type StackRecord struct { Stack0 [32]uintptr }

func (r *StackRecord) Stack() []uintptr {
    for i, v := range r.Stack0 {
        if v == 0 {
            return r.Stack0[0:i]
        }
    }
    return r.Stack0[0:]
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("nil" in issue.message for issue in issues)



def test_go_syscall_timeval_timespec_nonnil_receiver() -> None:
    """``syscall.Timeval``/``Timespec`` pointer receivers are non-nil in use."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package syscall

type timestamp uint64

type Timespec struct {
    Sec  int64
    Nsec int64
}

func (ts *Timespec) timestamp() timestamp {
    return timestamp(ts.Sec*1e9) + timestamp(ts.Nsec)
}

type Timeval struct {
    Sec  int64
    Usec int64
}

func (tv *Timeval) timestamp() timestamp {
    return timestamp(tv.Sec*1e9) + timestamp(tv.Usec*1e3)
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("nil" in issue.message for issue in issues)


def test_xorm_core_receiver_nonnil_and_idx_guard() -> None:
    """XORM core pointer receivers and ``arr != nil && idx < len(arr)`` guards."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package core

import "database/sql"

type Column struct{ Name string }

type DB struct {
    *sql.DB
    Mapper IMapper
}

type Rows struct {
    *sql.Rows
    db *DB
}

type Base struct {
    db *DB
}

type Table struct {
    Name       string
    columnsMap map[string][]*Column
}

func (db *DB) Query() (*Rows, error) {
    return db.QueryContext(nil, "")
}

func (table *Table) columnsByName(name string) []*Column {
    return table.columnsMap[name]
}

func (table *Table) GetColumnIdx(name string, idx int) *Column {
    cols := table.columnsByName(name)
    if cols != nil && idx < len(cols) {
        return cols[idx]
    }
    return nil
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("nil" in issue.message or "bounds" in issue.message for issue in issues)


def test_rust_contract_inference_skips_assert_macro_string_argument() -> None:
    """A multi-line ``assert!`` macro must not be mistaken for the tail expression."""
    from agent.cross_validation_foreign import _infer_rust_contracts_tree_sitter

    source = '''pub struct Backoff;

impl Backoff {
    pub fn new_with_rng(config: &Config) -> Self {
        assert!(
            config.base >= 1.0,
            "Backoff base ({}) must be greater or equal than 1.",
            config.base,
        );

        Self {
            base: config.base,
        }
    }
}
'''
    atoms = _infer_rust_contracts_tree_sitter(source)
    assert atoms is not None
    atom = next(a for a in atoms if a.name == "new_with_rng")
    assert atom.ensures == "true"


def test_go_op_int_cast_enum_index_guarded() -> None:
    """``op := int(x.Op)`` indexing an ``op2str`` table is guarded by the enum."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package syntax

type Operator uint
type Operation struct { Op Operator }

func opName(x interface{}) string {
    if e, _ := x.(*Operation); e != nil {
        op := int(e.Op)
        if op < len(op2str1) {
            return op2str1[op]
        }
        if op < len(op2str2) {
            return op2str2[op]
        }
    }
    return ""
}

var op2str1 = [...]string{
    Xor: "bitwise complement",
}

var op2str2 = [...]string{
    Add: "addition",
    Sub: "subtraction",
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)



def test_typescript_generic_call_ensures_true() -> None:
    """Generic function call return expressions fall back to ``ensures: true``."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = '''export const createAsyncThunk = <Returned, ThunkArg = void, ThunkApiConfig extends {} = {}>(
  typePrefix: string,
  payloadCreator: any,
  options?: any
): any => createAsyncThunkUntyped<Returned, ThunkArg, ThunkApiConfig>(typePrefix, payloadCreator, options);
'''
    atoms = _infer_typescript_contracts(source)
    assert atoms is not None
    atom = next(a for a in atoms if a.name == "createAsyncThunk")
    assert atom.ensures == "true"


def test_go_blank_identifier_functions_not_counted() -> None:
    """Go type-checker testdata with only blank-identifier functions is not a source file."""
    from agent.strategies.foreign_code_strategy import _production_coverage_rows, _source_has_function_declarations

    source = '''package builtins

func _[T any](x T) {
    clear(x)
}
'''
    assert _source_has_function_declarations(source, "go") is False


def test_go_isnil_pointer_receiver_not_nil_deref() -> None:
    """Pointer-receiver ``IsNil`` methods guard nil themselves and need no non-nil contract."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package blocks

type BeaconBlock struct { body *BeaconBlockBody }
type BeaconBlockBody struct{}

func (b *BeaconBlockBody) IsNil() bool {
    return b == nil
}

func (b *BeaconBlock) IsNil() bool {
    return b == nil || b.body.IsNil()
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("IsNil" in issue.message and "dereference" in issue.message for issue in issues)


def test_rust_trait_object_plus_not_arithmetic() -> None:
    """Trait object / existential bounds ``dyn Trait + Send`` are not ``+`` addition."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''#[async_trait::async_trait]
impl ObjectDeleter for MockObjectDeleter {
    async fn delete_database(
        &self,
        db_id: DbId,
    ) -> std::result::Result<(), Box<dyn std::error::Error + Send + Sync + 'static>> {
        self.db_sender
            .send(db_id)
            .map_err(|e| Box::new(e) as Box<dyn std::error::Error + Send + Sync + 'static>)
    }
}
'''
    issues = _detect_safety_issues(source, "rust")
    assert not any("overflow" in issue.message and "Error + Send" in issue.message for issue in issues)


def test_go_constructor_return_pointer_receiver_non_nil() -> None:
    """Types returned by ``New()`` constructors are used through non-nil pointers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package queue

import "sync"

func New() *PriorityQueue {
    return &PriorityQueue{dataMap: make(map[string]*Item)}
}

type PriorityQueue struct {
    dataMap map[string]*Item
    lock sync.RWMutex
}

type Item struct{ Key string }

func (pq *PriorityQueue) Len() int {
    pq.lock.RLock()
    defer pq.lock.RUnlock()
    return len(pq.dataMap)
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("PriorityQueue" in issue.message and "dereference" in issue.message for issue in issues)


def test_typescript_nested_function_param_length_access() -> None:
    """Nested function-type parameters do not cause spurious non-null findings on locals."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''
export function useScopesRow(onApply: () => void) {
  const { selectedScopes } = useScopeServicesState();
  const isDirty =
    selectedScopes.map((s) => s.id).sort().join('') !==
    appliedScopes.map((s) => s.id).sort().join('');
  return {
    scopesRow: isDirty || selectedScopes.length ? selectedScopes.map((s) => s.id) : null,
  };
}
'''
    issues = _detect_safety_issues(source, "typescript")
    assert not any("selectedScopes" in issue.message and "non-null" in issue.message for issue in issues)


def test_go_const_iota_repeated_value_nonzero() -> None:
    """Go constants that repeat a ``1 << iota`` expression are non-zero divisors."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package obj

const (
    AttrFoo Attribute = 1 << iota
    AttrBar
    AttrBaz
    attrBase
)

type Attribute uint32

func (a *Attribute) Value() uint32 { return uint32(a.load() / attrBase) }
func (a Attribute) load() Attribute { return a }
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("attrBase" in issue.message and "non-zero" in issue.message for issue in issues)


def test_go_value_transformer_methods_non_nil() -> None:
    """``value.Transformer`` implementation methods are invoked on non-nil receivers."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package testing

type Context struct{}

type Transformer interface {
    TransformFromStorage(ctx Context, data []byte, dataCtx Context) ([]byte, bool, error)
    TransformToStorage(ctx Context, data []byte, dataCtx Context) ([]byte, error)
}

type reproducingTransformer struct {
    wrapped Transformer
    store   interface{ Create(ctx Context, key string, obj, out interface{}) error }
}

func (rt *reproducingTransformer) TransformFromStorage(ctx Context, data []byte, dataCtx Context) ([]byte, bool, error) {
    if err := rt.store.Create(ctx, "", nil, nil); err != nil {
        return nil, false, err
    }
    return rt.wrapped.TransformFromStorage(ctx, data, dataCtx)
}

func (rt *reproducingTransformer) TransformToStorage(ctx Context, data []byte, dataCtx Context) ([]byte, error) {
    return rt.wrapped.TransformToStorage(ctx, data, dataCtx)
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("reproducingTransformer" in issue.message and "dereference" in issue.message for issue in issues)


def test_go_sql_container_receivers_non_nil() -> None:
    """database/sql DB/Tx/Rows/Stmt pointers are non-nil when their methods are called."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package sql

type DB struct{}
type Tx struct{}
type Rows struct{}

func (db *DB) Ping() error { return db.ping() }
func (db *DB) Query(query string) (*Rows, error) { return nil, nil }
func (tx *Tx) Exec(query string) error { return tx.exec(query) }
func (rs *Rows) Err() error { return rs.err }
'''
    issues = _detect_safety_issues(source, "go")
    assert not any(msg in issue.message and "dereference" in issue.message for msg in ("DB", "Tx", "Rows") for issue in issues)


def test_typescript_memo_component_extracted() -> None:
    """React components exported as ``memo(...)`` are extracted and audited."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''
import { memo } from 'react';

export const Component = memo(({ items }: { items: string[] }) => {
  return items.map((s) => s.length);
});
'''
    issues = _detect_safety_issues(source, "typescript")
    assert not any("Component" in issue.message and "non-null" in issue.message for issue in issues)


def test_go_uint8_index_fits_array() -> None:
    """A ``uint8`` parameter indexing a ``[256]T`` package-level array is in bounds."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package flate

var lengthCodes = [256]uint8{0}

func lengthCode(len uint8) uint8 { return lengthCodes[len] }
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("lengthCode" in issue.message and "bounds" in issue.message for issue in issues)


def test_go_local_nonzero_variable_divisor() -> None:
    """A local variable assigned only nonzero literals is a safe divisor/modulus."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package arm64

func addrComponent(a *Addr, acl AClass, index int) uint32 {
    prefix := a.Offset >> 32 & 0b11
    sum := 32
    if prefix == 2 {
        sum = 16
    }
    return uint32((index / 2) % sum)
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("addrComponent" in issue.message and "non-zero" in issue.message for issue in issues)


def test_go_align_helper_nonzero_modulus() -> None:
    """The standard ``align`` round-up helper uses a positive alignment parameter."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package maligned

func align(x, a int64) int64 {
    y := x + a - 1
    return y - y%a
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("align" in issue.message and "non-zero" in issue.message for issue in issues)


def test_go_zero_guarded_positive_params() -> None:
    """An ``if x <= 0 { return }`` guard makes the parameter positive after the return."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package kv

func batches(rowCount, maxRows int) int {
    if rowCount == 0 || maxRows <= 0 {
        return 0
    }
    return (rowCount + maxRows - 1) / maxRows
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("batches" in issue.message and "non-zero" in issue.message for issue in issues)
    assert not any("batches" in issue.message and "overflow" in issue.message for issue in issues)


def test_go_math_big_nat_scan_loop_index_guarded() -> None:
    """``math/big`` ``nat`` methods scan with ``for x[i] == 0 { i++ }``."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package big

type nat []Word

func (x nat) trailingZeroBits() uint {
    if len(x) == 0 {
        return 0
    }
    var i uint
    for x[i] == 0 {
        i++
    }
    return i*_W + uint(bits.TrailingZeros(uint(x[i])))
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("trailingZeroBits" in issue.message and "bounds" in issue.message for issue in issues)

def test_go_beacon_config_nonzero_local_divisor() -> None:
    """Local variables assigned from ``params.BeaconConfig().*`` are protocol constants."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package sync

import "github.com/prysmaticlabs/prysm/v5/config/params"

func blobBatchLimit(slot uint64) uint64 {
    maxBlobsPerBlock := params.BeaconConfig().MaxBlobsPerBlock(slot)
    maxPossibleBlobs := uint64(1000)
    return maxPossibleBlobs / maxBlobsPerBlock
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("blobBatchLimit" in issue.message and "non-zero" in issue.message for issue in issues)



def test_go_enum_string_method_guarded_local_array() -> None:
    """An enum ``String`` method with a range guard and local string array is safe."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package instrumentationutils

type RequestStatus int

const (
    RequestStatusOK RequestStatus = iota
    RequestStatusCancelled
    RequestStatusError
)

func (status RequestStatus) String() string {
    names := [...]string{"ok", "cancelled", "error"}
    if status < RequestStatusOK || status > RequestStatusError {
        return ""
    }
    return names[status]
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("String" in issue.message and "bounds" in issue.message for issue in issues)


def test_go_uint64_cast_len_guarded_index() -> None:
    """A ``uint64(len(arr)) <= uint64(idx)`` guard with return makes ``arr[idx]`` safe."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package verification

import "github.com/OffchainLabs/prysm/v7/config/params"

type state struct{}

func (s *state) ProposerLookahead() ([]uint64, error) { return nil, nil }

type primitives struct{ Slot uint64 }

func (v *Verifier) VerifyValidProposalSlot(st state) error {
    lookahead, err := st.ProposerLookahead()
    if err != nil {
        return err
    }
    slotIndex := primitives.Slot(1)*params.BeaconConfig().SlotsPerEpoch + primitives.Slot(2)
    if uint64(len(lookahead)) <= uint64(slotIndex) {
        return err
    }
    if lookahead[slotIndex] != 0 {
        return nil
    }
    return nil
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("VerifyValidProposalSlot" in issue.message and "bounds" in issue.message for issue in issues)


def test_go_math_package_constants_and_denom_s_nonzero() -> None:
    """``math`` package constants and ``s := 1 + z*P(z)`` denominators are nonzero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package math

func y1(x float64) float64 {
    return (2 / Pi) / x
}

func qone(x float64) float64 {
    z := 1 / (x * x)
    r := p[0] + z*(p[1]+z*p[2])
    s := 1 + z*(q[0]+z*q[1])
    return (0.375 + r/s) / x
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("y1" in issue.message and "non-zero" in issue.message for issue in issues)
    assert not any("qone" in issue.message and "non-zero" in issue.message for issue in issues)


def test_go_generic_pointer_receiver_is_non_nil() -> None:
    """Generic pointer receivers on container types are non-nil in practice."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package mvslice

type Slice[V comparable] struct {
    lock sync.RWMutex
}

func (s *Slice[V]) Len() int {
    s.lock.RLock()
    defer s.lock.RUnlock()
    return 0
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("Len" in issue.message and "non-nil" in issue.message for issue in issues)


def test_go_prysm_validator_index_into_deterministic_privkeys() -> None:
    """Prysm end-to-end validator indices are valid indices into deterministic privKeys."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package evaluators

func submitWithdrawal() error {
    exitedIndices := make([]primitives.ValidatorIndex, 0)
    _, privKeys, err := util.DeterministicDepositsAndKeys(100)
    if err != nil {
        return err
    }
    for _, idx := range exitedIndices {
        if !bytes.Equal(pubkey, privKeys[idx].PublicKey().Marshal()) {
            return nil
        }
    }
    return nil
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("submitWithdrawal" in issue.message and "bounds" in issue.message for issue in issues)


def test_go_testdata_directory_is_skipped() -> None:
    """Files inside ``testdata`` directories are treated as test data and skipped."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package main

func div(x, y uint32) uint32 {
    return x / y
}

func main() {}
'''
    issues = _detect_safety_issues(source, "go", source_file="/home/ubuntu/repos/go/src/cmd/cgo/internal/testshared/testdata/division/division.go")
    assert issues == []


def test_go_math_bits_uint8_lookup_table_indexing() -> None:
    """``math/bits`` 256-byte lookup tables are safely indexed by ``uint8`` params."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package bits

func TrailingZeros8(x uint8) int { return int(ntz8tab[x]) }
func OnesCount8(x uint8) int     { return int(pop8tab[x]) }
func Reverse8(x uint8) uint8      { return rev8tab[x] }
func Len8(x uint8) int           { return int(len8tab[x]) }
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("bounds" in issue.message for issue in issues)


def test_go_math_bits_rem_divisor_nonzero() -> None:
    """``math/bits`` Rem*/Div* divisor parameters are non-zero by contract."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package bits

func Rem32(hi, lo, y uint32) uint32 {
    return uint32((uint64(hi)<<32 | uint64(lo)) % uint64(y))
}

func Div64(hi, lo, y uint64) uint64 {
    return (uint64(hi)<<64 | uint64(lo)) / y
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("Rem32" in issue.message and "non-zero" in issue.message for issue in issues)
    assert not any("Div64" in issue.message and "non-zero" in issue.message for issue in issues)


def test_go_switch_assigned_nonzero_local() -> None:
    """A local assigned only positive constants across switch cases is non-zero."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''package mips

type As int
const AVMOVB As = 0
const AVMOVH As = 1

func lsoffset(a As, o int32) int32 {
    var mod int32
    switch a {
    case AVMOVB:
        mod = 1
    case AVMOVH:
        mod = 2
    }
    if o%mod != 0 {
        return 0
    }
    return o / mod
}
'''
    issues = _detect_safety_issues(source, "go")
    assert not any("lsoffset" in issue.message and "non-zero" in issue.message for issue in issues)


def test_rust_fixed_array_param_binds_length() -> None:
    """``v: &mut [u32; 16]`` binds ``len(v) = 16`` for index checks."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''fn g_fn(v: &mut [u32; 16], a: usize, b: usize) {
    v[a] = v[a].wrapping_add(v[b]);
}
'''
    issues = _detect_safety_issues(source, "rust")
    bounds = [i for i in issues if "v[b]" in i.message]
    assert bounds
    assert all(i.counterexample.get("len_v") == 16 for i in bounds)
    # usize index: no negative lower bound is required or modelled.
    assert all(i.counterexample.get("b", 0) >= 0 for i in bounds)
    assert all("b >= 0" not in i.required_contracts for i in bounds)


def test_rust_fixed_array_param_named_length() -> None:
    """``h: &[u32; N]`` resolves a declared constant length."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''const N: usize = 8;
fn head(h: &[u32; N], i: usize) -> u32 {
    h[i]
}
'''
    issues = _detect_safety_issues(source, "rust")
    bounds = [i for i in issues if "h[i]" in i.message]
    assert bounds
    assert all(i.counterexample.get("len_h") == 8 for i in bounds)


def test_rust_fixed_array_param_length_dropped_on_let_shadow() -> None:
    """A ``let v = ...`` rebinding drops the parameter's fixed length."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''fn shrink(v: &[u32; 16], i: usize) -> u32 {
    let v = &[0u32; 2];
    v[i]
}
'''
    issues = _detect_safety_issues(source, "rust")
    bounds = [i for i in issues if "v[i]" in i.message]
    assert bounds
    assert all(i.counterexample.get("len_v") != 16 for i in bounds)


def test_rust_same_named_methods_keep_own_lengths() -> None:
    """Same-named Rust methods keep fixed-array lengths by declaration position."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''impl First {
    fn get(&self, v: &[u8; 8], i: usize) -> u8 {
        v[i]
    }
}

impl Second {
    fn get(&self, v: &[u8; 16], i: usize) -> u8 {
        v[i]
    }
}
'''
    issues = _detect_safety_issues(source, "rust")
    bounds = [i for i in issues if "v[i]" in i.message]
    assert bounds
    assert {issue.counterexample.get("len_v") for issue in bounds} >= {8, 16}


def test_rust_tuple_param_does_not_truncate_signature() -> None:
    """A tuple-typed parameter does not hide later fixed-array parameters."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''fn f(p: (u32, u32), v: &[u32; 4], i: usize) -> u32 {
    v[i]
}
'''
    issues = _detect_safety_issues(source, "rust")
    bounds = [i for i in issues if "v[i]" in i.message]
    assert bounds
    assert all(issue.counterexample.get("len_v") == 4 for issue in bounds)


def test_rust_duplicate_const_name_leaves_length_unbound() -> None:
    """Ambiguous same-named constants do not bind an array length."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''mod first {
    const N: usize = 8;
}
mod second {
    const N: usize = 16;
}
fn f(v: &[u8; N], i: usize) -> u8 {
    v[i]
}
'''
    issues = _detect_safety_issues(source, "rust")
    bounds = [i for i in issues if "v[i]" in i.message]
    assert bounds
    assert all(issue.counterexample.get("len_v") not in {8, 16} for issue in bounds)


def test_rust_underscore_and_suffixed_array_lengths() -> None:
    """Rust integer separators, suffixes, and bases resolve in array lengths."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''fn decimal(v: &[u8; 1_024], i: usize) -> u8 { v[i] }
fn suffixed(v: &[u8; 16usize], i: usize) -> u8 { v[i] }
fn hexadecimal(v: &[u8; 0x10], i: usize) -> u8 { v[i] }
'''
    issues = _detect_safety_issues(source, "rust")
    lengths = {
        issue.function_name: issue.counterexample.get("len_v")
        for issue in issues
        if "v[i]" in issue.message
    }
    assert lengths == {"decimal": 1024, "suffixed": 16, "hexadecimal": 16}


def test_rust_qualified_usize_is_unsigned() -> None:
    """Qualified primitive paths normalize to their primitive type."""
    from agent.strategies.foreign_code_strategy_helpers import _rust_type

    assert _rust_type("std::primitive::usize") == _rust_type("usize")


def test_rust_nested_let_shadow_keeps_outer_constant() -> None:
    """A nested let binding does not erase an outer constant declaration."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''const D: i32 = 2;
fn f(x: i32) -> i32 {
    {
        let D = x;
        let _ = D;
    }
    x / D
}
'''
    issues = _detect_safety_issues(source, "rust")
    assert not any("non-zero" in issue.message and "D" in issue.message for issue in issues)


def test_rust_slice_param_has_no_fixed_length() -> None:
    """``v: &[u32]`` keeps a free length, not a fabricated bound."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = '''fn at(v: &[u32], i: usize) -> u32 {
    v[i]
}
'''
    issues = _detect_safety_issues(source, "rust")
    bounds = [i for i in issues if "v[i]" in i.message]
    assert bounds


def test_go_cross_package_constant_resolves_via_module(tmp_path) -> None:
    """An imported package's exported const seeds known_constants (#583 item 5)."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _detect_safety_issues,
        _go_imported_package_constants,
    )

    (tmp_path / "go.mod").write_text("module example.com/m\n", encoding="utf-8")
    pkg = tmp_path / "sizes"
    pkg.mkdir()
    (pkg / "consts.go").write_text(
        "package sizes\nconst Width = 16\nconst hidden = 3\n", encoding="utf-8"
    )
    src = tmp_path / "use" / "use.go"
    src.parent.mkdir()
    src.write_text(
        'package use\nimport "example.com/m/sizes"\n'
        "func f(x int) int { return x / sizes.Width }\n",
        encoding="utf-8",
    )
    text = src.read_text(encoding="utf-8")
    assert _go_imported_package_constants(text, str(src)) == {"sizes.Width": 16}
    issues = _detect_safety_issues(text, "go", source_file=str(src))
    assert not any("non-zero" in i.message and "sizes.Width" in i.message for i in issues)


def test_go_sibling_guard_asymmetry_flagged() -> None:
    """A param bounds-guarded in one func but indexed unchecked in a sibling is flagged."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = (
        "package opt\n"
        "var props = []string{\"a\", \"b\"}\n"
        "func Get(key int) string {\n"
        "    if key < 0 || key >= len(props) { return \"\" }\n"
        "    return props[key]\n"
        "}\n"
        "func Contains(key int) bool { return props[key] != \"\" }\n"
    )
    issues = _detect_go_safety_issues(source)
    assert any("sibling-guard asymmetry" in i.message for i in issues)
    assert any("Contains" in i.message and "Get" in i.message for i in issues)


def test_go_sibling_guard_asymmetry_not_flagged_when_all_guarded() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_go_safety_issues

    source = (
        "package opt\n"
        "var props = []string{\"a\", \"b\"}\n"
        "func Get(key int) string {\n"
        "    if key < 0 || key >= len(props) { return \"\" }\n"
        "    return props[key]\n"
        "}\n"
        "func Contains(key int) bool {\n"
        "    if key < 0 || key >= len(props) { return false }\n"
        "    return props[key] != \"\"\n"
        "}\n"
    )
    issues = _detect_go_safety_issues(source)
    assert not any("sibling-guard asymmetry" in i.message for i in issues)


def test_go_unreachable_counterexample_suppressed(tmp_path) -> None:
    """All-visible-callers-satisfy: index into ops[o] with const arg is noise."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = tmp_path / "p" / "p.go"
    src.parent.mkdir()
    src.write_text(
        "package p\n"
        "var ops = []int{1, 2, 3}\n"
        "func apply(o int) int { return ops[o] }\n"
        "func run() int { return apply(1) + apply(2) }\n",
        encoding="utf-8",
    )
    issues = _detect_safety_issues(src.read_text(encoding="utf-8"), "go", source_file=str(src))
    assert not any(
        "apply" in i.function_name and "bounds" in i.message for i in issues
    )


def test_go_unreachable_counterexample_kept_when_unsatisfying_caller(tmp_path) -> None:
    """A caller passing an out-of-range literal keeps the finding reachable."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = tmp_path / "p" / "p.go"
    src.parent.mkdir()
    src.write_text(
        "package p\n"
        "var ops = []int{1, 2, 3}\n"
        "func apply(o int) int { return ops[o] }\n"
        "func run() int { return apply(99) }\n",
        encoding="utf-8",
    )
    issues = _detect_safety_issues(src.read_text(encoding="utf-8"), "go", source_file=str(src))
    assert any("apply" in i.function_name for i in issues)


def test_go_unreachable_counterexample_kept_for_exported(tmp_path) -> None:
    """Exported functions may have external callers — never suppressed."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = tmp_path / "p" / "p.go"
    src.parent.mkdir()
    src.write_text(
        "package p\n"
        "var ops = []int{1, 2, 3}\n"
        "func Apply(o int) int { return ops[o] }\n"
        "func run() int { return Apply(1) }\n",
        encoding="utf-8",
    )
    issues = _detect_safety_issues(src.read_text(encoding="utf-8"), "go", source_file=str(src))
    assert any("Apply" in i.function_name for i in issues)


def test_go_unreachable_counterexample_nil_arg_kept(tmp_path) -> None:
    """A caller passing a maybe-nil identifier keeps the non-nil finding."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = tmp_path / "p" / "p.go"
    src.parent.mkdir()
    src.write_text(
        "package p\n"
        "func apply(p *int) int { return *p }\n"
        "var q *int\n"
        "func run() int { return apply(q) }\n",
        encoding="utf-8",
    )
    issues = _detect_safety_issues(src.read_text(encoding="utf-8"), "go", source_file=str(src))
    assert any("apply" in i.function_name for i in issues)


def test_go_unreachable_counterexample_nonnil_literal_suppressed(tmp_path) -> None:
    """A caller passing &literal satisfies `p != nil` provably."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    src = tmp_path / "p" / "p.go"
    src.parent.mkdir()
    src.write_text(
        "package p\n"
        "type T struct{ v int }\n"
        "func apply(p *T) int { return p.v }\n"
        "func run() int { return apply(&T{v: 1}) }\n",
        encoding="utf-8",
    )
    issues = _detect_safety_issues(src.read_text(encoding="utf-8"), "go", source_file=str(src))
    assert not any("apply" in i.function_name and "non-nil" in i.message for i in issues)


def test_go_unreachable_counterexample_nested_literal_len(tmp_path) -> None:
    """Composite literals with nested braces count only top-level elements."""
    from agent.strategies.foreign_code_strategy_helpers import (
        _go_package_slice_literal_lens,
    )

    lens = _go_package_slice_literal_lens(
        "package p\n"
        "type Pt struct{ x, y int }\n"
        "var pts = []Pt{{0, 0}, {1, 1}, {2, 2}}\n"
        "var empty = []int{}\n"
        "var trailing = []int{1, 2,}\n"
    )
    assert lens == {"pts": 3, "empty": 0, "trailing": 2}


def test_solidity_access_control_skips_functions_scoped_to_the_caller() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Token {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    address public feeRecipient;
    uint256 public pool;
    event Changed(address who, address to);

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }
    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        allowance[from][msg.sender] -= amount;
        _move(from, to, amount);
        return true;
    }
    function fund() external payable {
        pool += msg.value;
    }
    function setFeeRecipient(address who) external {
        feeRecipient = who;
        emit Changed(msg.sender, who);
    }
    function _move(address from, address to, uint256 amount) internal {
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
    }
}
"""
    flagged = {
        issue.function_name
        for issue in _detect_solidity_contract_issues(source)
        if "no access-control guard" in issue.message
    }
    assert flagged == {"setFeeRecipient"}


def test_division_guarded_by_an_early_return_is_not_flagged() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    guarded = (
        "def share(part: int, whole: int) -> float:\n"
        "    if whole == 0:\n        return 0.0\n    return part / whole\n"
        "def per_day(total: int, days: int) -> int:\n"
        "    if not days or total < 0:\n        raise ValueError\n    return total // days\n"
    )
    assert not [i for i in _detect_python_safety_issues(guarded) if "divide" in i.message]

    unguarded = (
        "def share(part: int, whole: int) -> float:\n"
        "    if whole == 1:\n        return 0.0\n    return part / whole\n"
        "def late(part: int, whole: int) -> float:\n"
        "    return part / whole\n    if whole == 0:\n        return 0.0\n"
    )
    flagged = {i.function_name for i in _detect_python_safety_issues(unguarded) if "divide" in i.message}
    assert flagged == {"share", "late"}


def test_python_floor_division_requires_nonzero_contract() -> None:
    unguarded = (
        "def per_day(total_cents: int, days: int) -> int:\n"
        "    return total_cents // days\n"
    )
    flagged = [i for i in _detect_python_safety_issues(unguarded) if "divide" in i.message]
    assert len(flagged) == 1
    assert "enforced non-zero precondition" in flagged[0].message
    assert "days=0" in flagged[0].message

    safe_shapes = (
        "def exact_one(x: int) -> int:\n"
        "    return x // 1\n"
        "def exact_const(x: int) -> int:\n"
        "    return x // 7\n"
        "def guarded(total: int, days: int) -> int:\n"
        "    if not days:\n"
        "        raise ValueError\n"
        "    return total // days\n"
    )
    assert not [i for i in _detect_python_safety_issues(safe_shapes) if "divide" in i.message]


def test_go_division_by_a_cast_length_respects_the_length_guard() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "ok"}, "stdout": "{}", "stderr": ""}
    guarded = (
        "package main\n\nfunc reorderPoint(total int32, locations []string) int32 {\n"
        "\tif len(locations) == 0 {\n\t\treturn 0\n\t}\n\treturn total / int32(len(locations))\n}\n"
    )
    unguarded = "package main\n\nfunc reorderPoint(total int32, locations []string) int32 {\n\treturn total / int32(len(locations))\n}\n"
    errors = lambda src: [  # noqa: E731
        e for e in ForeignCodeVerifier(mumei_client=mumei).verify(src, "go")["errors"] if "divide" in e
    ]
    assert errors(guarded) == []
    assert errors(unguarded)


def test_go_narrow_named_length_conversion_keeps_division_finding() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    for declaration, length_conversion in (
        ("", "uint8(len(records))"),
        ("type Count uint8\n\n", "Count(len(records))"),
    ):
        source = f"""package main

{declaration}func average(records []int) int {{
    count := {length_conversion}
    if len(records) > 0 {{
        return 1 / int(count)
    }}
    return 0
}}
"""
        issues = [
            issue
            for issue in _detect_safety_issues(source, "go")
            if "can divide by" in issue.message
        ]

        assert issues
        assert "int(count)" in issues[0].message


def test_go_division_in_assignment_uses_collection_length_guard_facts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    unguarded = """package main
func average(total int64, records []int64) int64 {
    average := total / int64(len(records))
    return average
}
"""
    guarded = """package main
func average(total int64, records []int64) int64 {
    if len(records) == 0 {
        return 0
    }
    average := total / int64(len(records))
    return average
}
"""
    unguarded_issues = [i for i in _detect_safety_issues(unguarded, "go") if "divide" in i.message]
    guarded_issues = [i for i in _detect_safety_issues(guarded, "go") if "divide" in i.message]
    assert any("int64(len(records))" in i.message for i in unguarded_issues)
    assert guarded_issues == []

    non_length = """package main
func average(total int64, divisor int64) int64 {
    average := total / divisor
    return average
}
"""
    non_length_issues = [i for i in _detect_safety_issues(non_length, "go") if "divide" in i.message]
    assert [i.required_contracts for i in non_length_issues] == [("divisor != 0",)]

    mixed = """package main
func mixed(total int, xs []int, d int) int {
    if len(xs) == 0 { return 0 }
    q := total/len(xs) + total/d
    return q
}
"""
    fixed_array = """package main
func fixed(total int, xs [4]int) int {
    q := total / len(xs)
    return q
}
"""
    fixed_minus = """package main
func fixedminus(total int, xs [4]int, skip int) int {
    q := total / (len(xs) - skip)
    return q
}
"""
    fixed_shadowed = """package main
func fixedshadow(total int, xs [4]int, cond bool) int {
    if cond { xs := []int{}; q := total / len(xs); return q }
    return 0
}
"""
    mixed_issues = [i for i in _detect_safety_issues(mixed, "go") if "divide" in i.message]
    assert [i.required_contracts for i in mixed_issues] == [("d != 0",)]
    assert not [i for i in _detect_safety_issues(fixed_array, "go") if "divide" in i.message]
    fixed_minus_one = """package main
func fixedminusone(total int, xs [4]int) int {
    q := total / (len(xs) - 1)
    return q
}
"""
    fixed_double_paren = """package main
func fixeddoubleparen(total int, xs [4]int) int {
    q := total / ((len(xs)))
    return q
}
"""
    closed_block_shadow = """package main
func closedblockshadow(total int, xs [4]int, cond bool) int {
    if cond { xs := []int{}; _ = xs }
    q := total / len(xs)
    return q
}
"""
    assert [i for i in _detect_safety_issues(fixed_minus, "go") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(fixed_shadowed, "go") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(fixed_minus_one, "go") if "divide" in i.message]
    range_shadow = """package main
func rangeshadow(total int, xs [4]int) int {
    for _, xs := range [][]int{{}} { q := total / len(xs); return q }
    return 0
}
"""
    switch_shadow = """package main
func switchshadow(total int, xs [4]int) int {
    switch xs := []int{}; true { case true: q := total / len(xs); return q }
    return 0
}
"""
    assert not [i for i in _detect_safety_issues(fixed_double_paren, "go") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(closed_block_shadow, "go") if "divide" in i.message]
    range_assign_same_array = """package main
func rangereassign(total int, xs [4]int, arrays [][4]int) int {
    for _, xs = range arrays { q := total / len(xs); return q }
    return 0
}
"""
    assert [i for i in _detect_safety_issues(range_shadow, "go") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(switch_shadow, "go") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(range_assign_same_array, "go") if "divide" in i.message]


def test_go_assignment_division_broadened_guard_and_scope_facts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    modulo = """package main
func remainder(total int64, divisor int64) int64 {
    remainder := total % divisor
    return remainder
}
"""
    guarded = """package main
func quotient(total int64, divisor int64) int64 {
    if divisor == 0 { return 0 }
    quotient := total / divisor
    return quotient
}
"""
    late_guard = """package main
func quotient(total int64, divisor int64) int64 {
    quotient := total / divisor
    if divisor == 0 { return 0 }
    return quotient
}
"""
    assert [i.required_contracts for i in _detect_safety_issues(modulo, "go") if "divide" in i.message] == [("divisor != 0",)]
    assert not [i for i in _detect_safety_issues(guarded, "go") if "divide" in i.message]
    assert [i.required_contracts for i in _detect_safety_issues(late_guard, "go") if "divide" in i.message] == [("divisor != 0",)]

    multi = """package main
func pair(total int, d int, e int) int {
    q, r := total/d, total%e
    return q+r
}
"""
    compound = """package main
func compound(total int, d int, e int) int {
    x := total
    y := total
    x /= d
    y %= e
    return x+y
}
"""
    compound_guarded = """package main
func compound(total int, d int) int {
    if d == 0 { return 0 }
    x := total
    x /= d
    return x
}
"""
    assert [i.required_contracts for i in _detect_safety_issues(multi, "go") if "divide" in i.message] == [("d != 0",), ("e != 0",)]
    assert [i.required_contracts for i in _detect_safety_issues(compound, "go") if "divide" in i.message] == [("d != 0",), ("e != 0",)]
    assert not [i for i in _detect_safety_issues(compound_guarded, "go") if "divide" in i.message]

    branch_guarded = """package main
func branch(total int, d int) int {
    q := 0
    if d != 0 { q = total / d }
    return q
}
"""
    branch_wrong = """package main
func branch(total int, d int) int {
    q := 0
    if d == 0 { q = total / d }
    return q
}
"""
    index_compound = """package main
func indexcompound(xs []int, i int, d int) int {
    xs[i] /= d
    return xs[i]
}
"""
    field_compound = """package main
type T struct{ x int }
func fieldcompound(t *T, d int) int {
    t.x %= d
    return t.x
}
"""
    assert not [i for i in _detect_safety_issues(branch_guarded, "go") if "divide" in i.message]
    assert [i.required_contracts for i in _detect_safety_issues(branch_wrong, "go") if "divide" in i.message] == [("d != 0",)]
    assert [i.required_contracts for i in _detect_safety_issues(index_compound, "go") if "divide" in i.message] == [("d != 0",)]
    assert [i.required_contracts for i in _detect_safety_issues(field_compound, "go") if "divide" in i.message] == [("d != 0",)]


def test_go_assignment_division_positive_loop_counter_facts() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    positive = """package main
func total(a int, n int) int {
    total := 0
    for i := 1; i <= n; i++ {
        total += a / i
    }
    return total
}
"""
    positive_step = """package main
func total(a int, n int) int {
    total := 0
    for i := 1; i <= n; i += 2 {
        total += a / i
    }
    return total
}
"""
    zero_start = """package main
func total(a int, n int) int {
    total := 0
    for i := 0; i <= n; i++ {
        total += a / i
    }
    return total
}
"""
    negative_start = """package main
func total(a int, n int) int {
    total := 0
    for i := -1; i <= n; i++ {
        total += a / i
    }
    return total
}
"""
    negative_step = """package main
func total(a int, n int) int {
    total := 0
    for i := 1; i <= n; i += -1 {
        total += a / i
    }
    return total
}
"""
    body_reassigned = """package main
func total(a int, n int) int {
    total := 0
    for i := 1; i <= n; i++ {
        i = 0
        total += a / i
    }
    return total
}
"""
    assert not [i for i in _detect_safety_issues(positive, "go") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(positive_step, "go") if "divide" in i.message]
    for source in (zero_start, negative_start, negative_step, body_reassigned):
        assert [i.required_contracts for i in _detect_safety_issues(source, "go") if "divide" in i.message] == [("i != 0",)]


def test_go_assignment_division_skips_closure_bodies() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    closure = """package main
func f(total int, d int) int {
    closure := func() int { q := total / d; return q }
    _ = closure
    return 0
}
"""
    assert not [i for i in _detect_safety_issues(closure, "go") if "divide" in i.message]


def test_go_assignment_division_does_not_use_circular_return_divisor_fact() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    circular = """package main
func randInt() int
func f(n int) int {
    x := randInt() % n
    return x % n
}
"""
    assert [i.required_contracts for i in _detect_safety_issues(circular, "go") if "divide" in i.message] == [("n != 0",)]


def test_go_assignment_division_nested_shadow_does_not_leak_nonzero_fact() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    outer_zero_inner_nonzero = """package main
func f(total int, cond bool) int {
    var d int
    if cond { d := 2; _ = d }
    q := total / d
    return q
}
"""
    outer_nonzero_inner_shadow = """package main
func f(total int, cond bool) int {
    d := 2
    if cond { d := 3; _ = d }
    q := total / d
    return q
}
"""
    closure_shadow = """package main
func f(total int) int {
    var d int
    fn := func() {
        d := 2
        _ = d
    }
    _ = fn
    q := total / d
    return q
}
"""
    assert [i.required_contracts for i in _detect_safety_issues(outer_zero_inner_nonzero, "go") if "divide" in i.message] == [("d != 0",)]
    assert not [i for i in _detect_safety_issues(outer_nonzero_inner_shadow, "go") if "divide" in i.message]
    assert [i.required_contracts for i in _detect_safety_issues(closure_shadow, "go") if "divide" in i.message] == [("d != 0",)]


def test_rust_collection_len_divisor_detected_only_without_empty_guard() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    unguarded = """pub fn split_payment(amount_cents: i64, recipients: &[String]) -> i64 {
    amount_cents / recipients.len() as i64
}
"""
    guarded = """pub fn split_payment(amount_cents: i64, recipients: &[String]) -> i64 {
    if recipients.is_empty() {
        return 0;
    }
    amount_cents / recipients.len() as i64
}
"""
    unguarded_issues = [i for i in _detect_safety_issues(unguarded, "rust") if "divide" in i.message]
    guarded_issues = [i for i in _detect_safety_issues(guarded, "rust") if "divide" in i.message]
    assert any("recipients.len()" in i.message for i in unguarded_issues)
    assert guarded_issues == []



def test_rust_collection_len_division_respects_guard_position_and_shadowing() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    division_before_guard = """pub fn split(amount: i64, recipients: &[String]) -> i64 {
    let first = amount / recipients.len() as i64;
    if recipients.is_empty() { return 0; }
    let _len = recipients.len();
    first
}
"""
    shadowed_receiver = """pub fn split(amount: i64, recipients: &[String]) -> i64 {
    if recipients.is_empty() { return 0; }
    let recipients = &[];
    amount / recipients.len() as i64
}
"""
    for source in (division_before_guard, shadowed_receiver):
        assert [i for i in _detect_safety_issues(source, "rust") if "divide" in i.message]


def test_rust_collection_len_guard_must_dominate_and_receiver_stays_immutable() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    nested_guard = """pub fn split(amount: i64, recipients: &[String], cond: bool) -> i64 {
    if cond {
        if recipients.is_empty() { return 0; }
    }
    amount / recipients.len() as i64
}
"""
    mutable_receiver = """pub fn split(amount: i64, recipients: &mut Vec<String>) -> i64 {
    if recipients.is_empty() { return 0; }
    recipients.clear();
    amount / recipients.len() as i64
}
"""
    for source in (nested_guard, mutable_receiver):
        assert [i for i in _detect_safety_issues(source, "rust") if "divide" in i.message]


def test_rust_collection_len_division_requires_primitive_integer_numerator() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    operator_overloaded = """struct Amount;
impl std::ops::Div<usize> for Amount {
    type Output = Amount;
    fn div(self, _rhs: usize) -> Amount { Amount }
}
fn f(amount: Amount, recipients: &[String]) -> Amount {
    amount / recipients.len()
}
"""
    primitive_parameter = """fn f(amount: i64, recipients: &[String]) -> i64 {
    amount / recipients.len() as i64
}
"""
    nested_shadowing = """struct Amount;
impl std::ops::Div<usize> for Amount {
    type Output = Amount;
    fn div(self, _rhs: usize) -> Amount { Amount }
}
fn f(recipients: &[String], cond: bool) -> Amount {
    let x = Amount;
    if cond {
        let x = 1i64;
    }
    x / recipients.len()
}
"""
    assert not [i for i in _detect_safety_issues(operator_overloaded, "rust") if "divide" in i.message]
    nested_custom_shadow = """fn f(recipients: &[String], cond: bool) {
    let x = 1i64;
    if cond {
        let x = Amount;
        x / recipients.len()
    }
}
"""
    tuple_numerator_shadow = """struct Amount;
impl std::ops::Div<usize> for Amount {
    type Output = Amount;
    fn div(self, _rhs: usize) -> Amount { Amount }
}
fn f(amount: i64, xs: &[i64]) -> Amount {
    let (amount,) = (Amount,);
    amount / xs.len()
}
"""
    assert not [i for i in _detect_safety_issues(nested_shadowing, "rust") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(nested_custom_shadow, "rust") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(tuple_numerator_shadow, "rust") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(primitive_parameter, "rust") if "divide" in i.message]


def test_rust_collection_len_division_syntax_and_guard_edge_cases() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    parenthesized = """fn f(total: i64, xs: &[i64]) -> i64 {
    total / (xs.len() as i64)
}
"""
    tail_return_guard = """fn f(total: i64, xs: &[i64]) -> i64 {
    if xs.is_empty() { return 0 }
    total / xs.len() as i64
}
"""
    loop_reassigned = """fn f(total: i64, mut xs: &[i64]) -> i64 {
    if xs.is_empty() { return 0 }
    loop {
        let y = total / xs.len() as i64;
        xs = &[];
        return y
    }
}
"""
    fixed_array = """fn f(total: i64, xs: &[i64; 4]) -> i64 {
    total / xs.len() as i64
}
"""
    tuple_shadow = """fn f(total: i64, xs: &[i64]) -> i64 {
    if xs.is_empty() { return 0 }
    let (xs,) = (&[],);
    total / xs.len() as i64
}
"""
    assert [i for i in _detect_safety_issues(parenthesized, "rust") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(tail_return_guard, "rust") if "divide" in i.message]
    write_after_division = """fn f(total: i64, mut xs: &[i64]) -> i64 {
    if xs.is_empty() { return 0 }
    let y = total / xs.len() as i64;
    xs = &[];
    y
}
"""
    struct_field_not_binding = """struct Config { xs: Vec<i64> }
fn f(total: i64, xs: &[i64], config: Config) -> i64 {
    if xs.is_empty() { return 0 }
    let Config { xs: labels } = config;
    let _ = labels;
    total / xs.len() as i64
}
"""
    assert [i for i in _detect_safety_issues(loop_reassigned, "rust") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(fixed_array, "rust") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(tuple_shadow, "rust") if "divide" in i.message]
    mutable_reborrow = """fn f(total: i64, mut xs: &[i64]) -> i64 {
    if xs.is_empty() { return 0 }
    std::mem::replace(&mut xs, &[]);
    total / xs.len() as i64
}
"""
    struct_shorthand_shadow = """struct Config { xs: Vec<i64> }
fn f(total: i64, xs: &[i64], config: Config) -> i64 {
    if xs.is_empty() { return 0 }
    let Config { xs } = config;
    total / xs.len() as i64
}
"""
    closure_reexecution = """fn f(total: i64, mut xs: &[i64]) -> impl FnMut() -> i64 {
    if xs.is_empty() { panic!() }
    move || {
        let y = total / xs.len() as i64;
        xs = &[];
        y
    }
}
"""
    assert not [i for i in _detect_safety_issues(write_after_division, "rust") if "divide" in i.message]
    assert not [i for i in _detect_safety_issues(struct_field_not_binding, "rust") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(mutable_reborrow, "rust") if "divide" in i.message]
    exiting_branch_reborrow = """fn f(total: i64, mut xs: &[i64], cond: bool) -> i64 {
    if xs.is_empty() { return 0 }
    if cond { std::mem::replace(&mut xs, &[]); return 0 }
    total / xs.len() as i64
}
"""
    parenthesized_reborrow = """fn f(total: i64, mut xs: &[i64]) -> i64 {
    if xs.is_empty() { return 0 }
    std::mem::replace(&mut (xs), &[]);
    total / xs.len() as i64
}
"""
    assert [i for i in _detect_safety_issues(struct_shorthand_shadow, "rust") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(closure_reexecution, "rust") if "divide" in i.message]
    closed_scope_shadow = """fn f(total: i64, xs: &[i64], cond: bool) -> i64 {
    if xs.is_empty() { return 0 }
    if cond { let xs = &[]; let _ = xs; }
    total / xs.len() as i64
}
"""
    active_scope_shadow = """fn f(total: i64, xs: &[i64], cond: bool) -> i64 {
    if xs.is_empty() { return 0 }
    if cond { let xs = &[]; return total / xs.len() as i64 }
    0
}
"""
    assert not [i for i in _detect_safety_issues(exiting_branch_reborrow, "rust") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(parenthesized_reborrow, "rust") if "divide" in i.message]
    if_let_shadow = """fn f(amount: i64, xs: &[i64], opt: Option<&[i64]>) -> i64 {
    if xs.is_empty() { return 0 }
    if let Some(xs) = opt { return amount / xs.len() as i64 }
    0
}
"""
    assert not [i for i in _detect_safety_issues(closed_scope_shadow, "rust") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(active_scope_shadow, "rust") if "divide" in i.message]
    exiting_branch_write_before_return = """fn f(amount: i64, mut xs: &[i64], cond: bool) -> i64 {
    if xs.is_empty() { return 0 }
    if cond { xs = &[]; return amount / xs.len() as i64 }
    amount / xs.len() as i64
}
"""
    match_guard_not_binding = """fn f(amount: i64, mut xs: &[i64], n: usize) -> i64 {
    if xs.is_empty() { return 0 }
    match n {
        m if xs.len() == m => { xs = &[]; amount / xs.len() as i64 }
        _ => 0
    }
}
"""
    assert [i for i in _detect_safety_issues(if_let_shadow, "rust") if "divide" in i.message]
    assignment_rhs_before_write = """fn f(amount: i64, mut xs: &[i64], cond: bool) -> i64 {
    if xs.is_empty() { return 0 }
    if cond {
        xs = &xs[..amount as usize / xs.len()];
        return amount / xs.len() as i64
    }
    amount / xs.len() as i64
}
"""
    rhs_divisions = [
        i
        for i in _detect_safety_issues(assignment_rhs_before_write, "rust")
        if "divide" in i.message
    ]
    assert [i for i in _detect_safety_issues(exiting_branch_write_before_return, "rust") if "divide" in i.message]
    assert [i for i in _detect_safety_issues(match_guard_not_binding, "rust") if "divide" in i.message]
    assert len(rhs_divisions) == 1
    rhs_only = """fn f(amount: i64, mut xs: &[i64]) -> i64 {
    if xs.is_empty() { return 0 }
    xs = &xs[..amount as usize / xs.len()];
    0
}
"""
    assert not [i for i in _detect_safety_issues(rhs_only, "rust") if "divide" in i.message]
    match_guard_without_write = """fn f(amount: i64, xs: &[i64], n: usize) -> i64 {
    if xs.is_empty() { return 0 }
    match n {
        m if xs.len() == m => amount / xs.len() as i64,
        _ => 0
    }
}
"""
    assert not [i for i in _detect_safety_issues(match_guard_without_write, "rust") if "divide" in i.message]


def test_rust_arbitrary_member_divisor_remains_conservative() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """pub fn ratio(total: i64, stats: Stats) -> i64 {
    total / stats.count
}
"""
    assert not [i for i in _detect_safety_issues(source, "rust") if "divide" in i.message]


def test_go_guard_on_a_length_does_not_cover_an_8_bit_cast_of_it() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "ok"}, "stdout": "{}", "stderr": ""}
    src = (
        "package main\n\nfunc avg(total uint8, xs []string) uint8 {\n"
        "\tif len(xs) == 0 {\n\t\treturn 0\n\t}\n\treturn total / uint8(len(xs))\n}\n"
    )
    errors = [e for e in ForeignCodeVerifier(mumei_client=mumei).verify(src, "go")["errors"] if "divide" in e]
    assert errors


def test_python_zero_guard_covers_only_returns_after_it_until_reassigned() -> None:
    inside = "def f(a, d):\n    if d == 0:\n        return a / d\n    return a / d\n"
    reassigned = "def f(a, d):\n    if d == 0:\n        return 0\n    d = 0\n    return a / d\n"
    guarded = "def f(a, d):\n    if d == 0:\n        return 0\n    return a / d\n"
    zero = lambda src: [i for i in _detect_python_safety_issues(src) if "zero" in i.message.lower()]  # noqa: E731
    assert len(zero(inside)) == 1
    assert zero(reassigned)
    assert zero(guarded) == []


def test_solidity_owner_change_is_flagged_despite_a_caller_scoped_access() -> None:
    src = (
        "pragma solidity ^0.8.0;\ncontract C {\n    address public owner;\n"
        "    mapping(address => uint256) public balances;\n"
        "    function setOwner(address next) external {\n"
        "        balances[msg.sender] += 1;\n        owner = next;\n    }\n}\n"
    )
    assert any("setOwner" == i.function_name for i in _detect_solidity_contract_issues(src))


def test_go_narrow_cast_of_a_nonzero_literal_is_a_safe_divisor() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "ok"}, "stdout": "{}", "stderr": ""}
    src = "package main\n\nfunc half(total uint8) uint8 {\n\treturn total / uint8(1)\n}\n"
    errors = [e for e in ForeignCodeVerifier(mumei_client=mumei).verify(src, "go")["errors"] if "divide" in e]
    assert errors == []


def test_solidity_local_named_owner_keeps_the_caller_scoped_exemption() -> None:
    src = (
        "pragma solidity ^0.8.0;\ncontract C {\n"
        "    mapping(address => uint256) public balances;\n"
        "    function deposit() external payable {\n"
        "        address owner = msg.sender;\n        balances[owner] += msg.value;\n    }\n}\n"
    )
    assert not any("deposit" == i.function_name for i in _detect_solidity_contract_issues(src))


def test_go_call_with_a_nonzero_literal_argument_is_not_a_safe_divisor() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "ok"}, "stdout": "{}", "stderr": ""}
    src = (
        "package main\n\nfunc zero(n int) int {\n\treturn 0\n}\n\n"
        "func f(total int) int {\n\treturn total / zero(1)\n}\n"
    )
    errors = [e for e in ForeignCodeVerifier(mumei_client=mumei).verify(src, "go")["errors"] if "divide" in e]
    assert errors


def test_solidity_inner_block_local_owner_does_not_hide_a_state_owner_write() -> None:
    src = (
        "pragma solidity ^0.8.0;\ncontract C {\n    address public owner;\n"
        "    mapping(address => uint256) public balances;\n"
        "    function take(address next) external {\n"
        "        { address owner = msg.sender; }\n"
        "        balances[msg.sender] += 1;\n        owner = next;\n    }\n}\n"
    )
    assert any("take" == i.function_name for i in _detect_solidity_contract_issues(src))


def test_solidity_local_owner_in_a_block_or_after_a_brace_string_stays_local() -> None:
    def scoped(body: str) -> bool:
        src = (
            "pragma solidity ^0.8.0;\ncontract C {\n    address public owner;\n"
            "    mapping(address => uint256) public balances;\n"
            f"    function deposit() external payable {{\n{body}    }}\n}}\n"
        )
        return not any("deposit" == i.function_name for i in _detect_solidity_contract_issues(src))

    assert scoped("        if (msg.value > 0) { address owner = msg.sender; balances[owner] += msg.value; }\n")
    assert scoped('        string memory tag = "{";\n        address owner = msg.sender;\n'
                  "        balances[owner] += msg.value;\n")


def test_solidity_member_owner_write_is_not_excused_by_a_local_owner() -> None:
    src = (
        "pragma solidity ^0.8.0;\ncontract C {\n    struct S { address owner; }\n    S settings;\n"
        "    mapping(address => uint256) public balances;\n"
        "    function take(address next) external {\n"
        "        address owner = msg.sender;\n        balances[owner] += 1;\n"
        "        settings.owner = next;\n    }\n}\n"
    )
    assert any("take" == i.function_name for i in _detect_solidity_contract_issues(src))


def test_solidity_brace_in_a_single_quoted_string_does_not_keep_a_block_local_live() -> None:
    src = (
        "pragma solidity ^0.8.0;\ncontract C {\n    address public owner;\n"
        "    mapping(address => uint256) public balances;\n"
        "    function take(address next) external {\n"
        "        { address owner = msg.sender; string memory tag = 'a{b'; }\n"
        "        balances[msg.sender] += 1;\n        owner = next;\n    }\n}\n"
    )
    assert any("take" == i.function_name for i in _detect_solidity_contract_issues(src))


def test_solidity_protocol_settlement_entrypoint_is_not_access_control_advisory() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract EnglishAuction {
    address seller;
    bool finalized;
    uint256 highestBid;
    function finalize() external {
        require(!finalized, "already finalized");
        finalized = true;
        (bool ok, ) = seller.call{value: highestBid}("");
        require(ok, "payout failed");
    }
}
"""
    assert not [
        issue for issue in _detect_solidity_contract_issues(source)
        if "no access-control guard" in issue.message
    ]


def test_solidity_parameterless_caller_payout_remains_access_control_advisory() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    uint256 pool;
    function withdrawAll() external {
        uint256 amount = pool;
        pool = 0;
        (bool ok, ) = msg.sender.call{value: amount}("");
        require(ok, "payout failed");
    }
}
"""
    assert any(
        issue.function_name == "withdrawAll" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_solidity_settlement_recipient_setter_remains_access_control_advisory() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    address beneficiary;
    uint256 pool;
    function setBeneficiary(address next) external {
        beneficiary = next;
    }
    function settle() external {
        uint256 amount = pool;
        pool = 0;
        (bool ok, ) = beneficiary.call{value: amount}("");
        require(ok, "payout failed");
    }
}
"""
    assert any(
        issue.function_name == "setBeneficiary" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_solidity_caller_chosen_settlement_amount_remains_access_control_advisory() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    address seller;
    function settle(uint256 amount) external {
        (bool ok, ) = seller.call{value: amount}("");
        require(ok, "payout failed");
    }
}
"""
    assert any(
        issue.function_name == "settle" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_typescript_record_lookup_does_not_generate_array_bounds_requires() -> None:
    """``Record`` key lookup is associative access, not numeric array indexing."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export type Status = "todo" | "done";
export const NEXT_STATUSES: Record<Status, Status[]> = {
  todo: ["done"],
  done: [],
};
export function canMove(from: Status, to: Status): boolean {
  return NEXT_STATUSES[from].includes(to);
}
"""
    atoms = {atom.name: atom for atom in _infer_typescript_contracts(source)}
    assert atoms["canMove"].requires == "true"


def test_typescript_commented_record_declaration_does_not_hide_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
// export const values: Record<string, number> = {};
export function valueAt(values: number[], index: number): number {
  return values[index];
}
"""
    atom = _infer_typescript_contracts(source)[0]
    assert "index < len_values" in atom.requires


def test_typescript_local_record_declaration_does_not_hide_outer_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export function valueAt(values: number[], index: number): number {
  const local: Record<string, number> = {};
  return values[index] + local["x"];
}
"""
    atom = _infer_typescript_contracts(source)[0]
    assert "index < len_values" in atom.requires


def test_typescript_parameter_shadowing_record_keeps_array_bounds() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export const values: Record<string, number> = {};
export function valueAt(values: number[], index: number): number {
  return values[index];
}
"""
    atoms = {atom.name: atom for atom in _infer_typescript_contracts(source)}
    assert "index < len_values" in atoms["valueAt"].requires


def test_typescript_array_lookup_still_generates_bounds_requires() -> None:
    """Ordinary arrays must keep their index bounds contracts."""
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export function valueAt(values: number[], index: number): number {
  return values[index];
}
"""
    atom = _infer_typescript_contracts(source)[0]
    assert "index >= 0" in atom.requires
    assert "index < len_values" in atom.requires


def test_typescript_contract_requires_skip_nonnullable_and_local_length_values() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = """
export function summarize(items: number[]): number {
  return items.length;
}
export function readBody(req: Request): Promise<string> {
  return new Promise((resolve) => {
    req.on('data', (chunk: Buffer) => resolve(chunk.length));
  });
}
"""
    atoms = {atom.name: atom for atom in _infer_typescript_contracts(source)}
    assert atoms["summarize"].requires == "true"
    assert atoms["readBody"].requires == "true"


def test_typescript_contract_requires_keep_nullable_length_param() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = "export function size(items?: number[]): number { return items.length; }\n"
    atom = _infer_typescript_contracts(source)[0]
    assert atom.params[0].name == "items"
    assert "items != null" in atom.requires
    assert "items != undefined" in atom.requires


def test_solidity_aliased_caller_payout_remains_access_control_advisory() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    uint256 pool;
    function withdrawAll() external {
        uint256 amount = pool;
        pool = 0;
        address payable recipient = payable(msg.sender);
        (bool ok, ) = recipient.call{value: amount}("");
        require(ok, "payout failed");
    }
}
"""
    assert any(
        issue.function_name == "withdrawAll" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_typescript_contract_requires_keep_untyped_default_object_param_nullable() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = "export function size(items = { values: [] }): number { return items.length; }\n"
    atom = _infer_typescript_contracts(source)[0]
    assert "items != null" in atom.requires


def test_typescript_contract_requires_skip_nonnullable_default_param() -> None:
    from agent.cross_validation_foreign import _infer_typescript_contracts

    source = "export function size(items: number[] = []): number { return items.length; }\n"
    atom = _infer_typescript_contracts(source)[0]
    assert atom.requires == "true"


def test_solidity_tx_origin_guard_reports_authentication_weakness() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    uint256 fee;
    function setFee(uint256 next) external {
        require(tx.origin == owner, "not owner");
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("tx.origin" in issue.message and issue.function_name == "setFee" for issue in issues)
    assert not any("no access-control guard" in issue.message and issue.function_name == "setFee" for issue in issues)



def test_solidity_tx_origin_reverting_if_reports_authentication_weakness() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    uint256 fee;
    function setFee(uint256 next) external {
        if (tx.origin != owner) revert();
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("tx.origin" in issue.message and issue.function_name == "setFee" for issue in issues)
    assert not any("no access-control guard" in issue.message and issue.function_name == "setFee" for issue in issues)

def test_solidity_tx_origin_reverse_require_reports_authentication_weakness() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    uint256 fee;
    function setFee(uint256 next) external {
        require(owner == tx.origin, "not owner");
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("tx.origin" in issue.message and issue.function_name == "setFee" for issue in issues)
    assert not any("no access-control guard" in issue.message and issue.function_name == "setFee" for issue in issues)


def test_solidity_tx_origin_non_guard_use_does_not_suppress_missing_guard() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    uint256 fee;
    function setFee(uint256 next) external {
        require(tx.origin != address(0), "zero origin");
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("no access-control guard" in issue.message and issue.function_name == "setFee" for issue in issues)
    assert not any("authorizes with `tx.origin`" in issue.message for issue in issues)



def test_solidity_tx_origin_string_literal_is_not_guard_evidence() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    uint256 fee;
    function setFee(uint256 next) external {
        require(next > 0, "require(tx.origin == owner)");
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("no access-control guard" in issue.message and issue.function_name == "setFee" for issue in issues)
    assert not any("authorizes with `tx.origin`" in issue.message for issue in issues)


def test_solidity_tx_origin_non_reverting_if_is_not_guard_evidence() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    uint256 fee;
    function setFee(uint256 next) external {
        if (tx.origin != owner) { fee = 1; }
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("no access-control guard" in issue.message and issue.function_name == "setFee" for issue in issues)
    assert not any("authorizes with `tx.origin`" in issue.message for issue in issues)


def test_solidity_tx_origin_single_quoted_literal_is_not_guard_evidence() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    uint256 fee;
    function setFee(uint256 next) external {
        require(next > 0, 'require(tx.origin == owner)');
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("no access-control guard" in issue.message and issue.function_name == "setFee" for issue in issues)
    assert not any("authorizes with `tx.origin`" in issue.message for issue in issues)


def test_solidity_tx_origin_msg_sender_direct_call_check_is_not_auth_finding() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    uint256 fee;
    function setFee(uint256 next) external {
        require(tx.origin == msg.sender, "direct only");
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert not any("authorizes with `tx.origin`" in issue.message for issue in issues)



def test_solidity_parameter_increment_is_not_storage_mutation() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    function next(uint256 n) external pure returns (uint256) {
        n++;
        return n;
    }
}
"""
    assert not _detect_solidity_contract_issues(source)


def test_solidity_storage_parameter_increment_is_storage_mutation() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    function increment(uint256 storage count) external {
        require(tx.origin == owner, "not owner");
        count++;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("authorizes with `tx.origin`" in issue.message for issue in issues)

def test_solidity_tx_origin_increment_only_mutation_is_scanned() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    uint256 count;
    function increment() external {
        require(tx.origin == owner, "not owner");
        count++;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert any("authorizes with `tx.origin`" in issue.message and issue.function_name == "increment" for issue in issues)


def test_solidity_local_loop_increment_is_not_storage_mutation() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    function loop(uint256 n) external pure {
        for (uint256 i = 0; i < n; i++) {
        }
    }
}
"""
    assert not _detect_solidity_contract_issues(source)

def test_solidity_msg_sender_guard_has_no_tx_origin_warning() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
pragma solidity ^0.8.0;
contract Vault {
    address owner;
    uint256 fee;
    function setFee(uint256 next) external {
        require(msg.sender == owner, "not owner");
        fee = next;
    }
}
"""
    issues = _detect_solidity_contract_issues(source)
    assert not any("tx.origin" in issue.message or "no access-control guard" in issue.message for issue in issues)

def test_solidity_payable_caller_alias_scopes_caller_balance_withdrawal() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    mapping(address => uint256) balances;
    function withdraw() external {
        address payable recipient = payable(msg.sender);
        uint256 amount = balances[recipient];
        balances[recipient] = 0;
        (bool ok, ) = recipient.call{value: amount}("");
        require(ok, "payout failed");
    }
}
"""
    assert not any(
        issue.function_name == "withdraw" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_solidity_settlement_equality_emit_is_not_caller_recipient_assignment() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Auction {
    address seller;
    event Settled(bool callerIsSeller);
    function settle() external {
        (bool ok, ) = seller.call{value: 1 ether}("");
        require(ok, "payout failed");
        emit Settled(seller == msg.sender);
    }
}
"""
    assert not any(
        issue.function_name == "settle" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_solidity_reassigned_caller_alias_does_not_scope_later_balance_access() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    mapping(address => uint256) balances;
    address beneficiary;
    function withdraw() external {
        address payable recipient = payable(msg.sender);
        recipient = payable(beneficiary);
        uint256 amount = balances[recipient];
        balances[recipient] = 0;
        (bool ok, ) = recipient.call{value: amount}("");
        require(ok, "payout failed");
    }
}
"""
    assert any(
        issue.function_name == "withdraw" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_solidity_comment_alias_assignment_does_not_invalidate_caller_scope() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    mapping(address => uint256) balances;
    function withdraw() external {
        address payable recipient = payable(msg.sender);
        // recipient = payable(beneficiary);
        uint256 amount = balances[recipient];
        balances[recipient] = 0;
        (bool ok, ) = recipient.call{value: amount}("");
        require(ok, "payout failed");
    }
}
"""
    assert not any(
        issue.function_name == "withdraw" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_solidity_single_quoted_error_message_does_not_hide_caller_scope() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    mapping(address => uint256) balances;
    function withdraw() external {
        uint256 amount = balances[msg.sender];
        require(amount > 0, 'missing "balance');
        balances[msg.sender] = 0;
    }
}
"""
    assert not any(
        issue.function_name == "withdraw" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_solidity_emit_word_inside_error_message_does_not_hide_updates() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_solidity_contract_issues

    source = """
contract Vault {
    mapping(address => uint256) balances;
    function withdraw() external {
        uint256 amount = 1;
        require(amount > 0, 'cannot emit payout');
        balances[msg.sender] = 0;
    }
}
"""
    assert not any(
        issue.function_name == "withdraw" and "no access-control guard" in issue.message
        for issue in _detect_solidity_contract_issues(source)
    )


def test_hardcoded_secret_direct_literal_positive_languages() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    secret = "unit-test-credential-value"
    cases = [
        (
            "python",
            f'ADMIN_TOKEN = "{secret}"\n',
            "ADMIN_TOKEN",
        ),
        (
            "go",
            f'package main\n\nconst adminToken = "{secret}"\n\nfunc main() {{}}\n',
            "main",
        ),
        (
            "rust",
            f'const ADMIN_TOKEN: &str = "{secret}";\nfn handle() {{ let _token = ADMIN_TOKEN; }}\n',
            "handle",
        ),
        (
            "typescript",
            f'const ADMIN_TOKEN = "{secret}";\nfunction handleAdminDelete() {{ return ADMIN_TOKEN; }}\n',
            "handleAdminDelete",
        ),
    ]
    for language, source, expected_text in cases:
        issues = [
            issue
            for issue in _detect_safety_issues(source, language)
            if "hardcoded credential" in issue.message
        ]
        assert issues, language
        assert expected_text in issues[0].message
        assert secret not in issues[0].message
        assert not issues[0].counterexample


def test_hardcoded_secret_name_boundaries() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _is_hardcoded_secret_name

    assert _is_hardcoded_secret_name("ADMIN_TOKEN")
    assert _is_hardcoded_secret_name("adminToken")
    assert _is_hardcoded_secret_name("apiKey")
    assert _is_hardcoded_secret_name("PRIVATE_KEY")
    assert _is_hardcoded_secret_name("passwordHash")
    assert not _is_hardcoded_secret_name("tokenize")
    assert not _is_hardcoded_secret_name("secretary")
    assert _is_hardcoded_secret_name("authToken")
    assert not _is_hardcoded_secret_name("author")
    assert not _is_hardcoded_secret_name("keyboard")
    assert not _is_hardcoded_secret_name("AUTH")
    assert not _is_hardcoded_secret_name("AUTHENTICATION")
    assert not _is_hardcoded_secret_name("CSRF_TOKEN_HEADER")
    assert not _is_hardcoded_secret_name("TOKEN_TYPE")


def test_hardcoded_secret_negative_rhs_forms() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    cases = [
        ("python", 'AUTH = "Bearer"\n'),
        ("python", 'CSRF_TOKEN_HEADER = "X-CSRF-Token"\n'),
        ("python", 'TOKEN_TYPE = "Bearer"\n'),
        ("python", 'ADMIN_TOKEN = ""\n'),
        ("python", 'ADMIN_TOKEN = "example-value"\n'),
        ("python", 'ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")\n'),
        ("python", 'ADMIN_TOKEN = "a" + "b"\n'),
        ("python", 'ADMIN_TOKEN = "a" "b"\n'),
        ("go", 'package main\nconst adminToken = ""\nfunc main() {}\n'),
        ("go", 'package main\nconst adminToken = "a" + "b"\nfunc main() {}\n'),
        ("rust", 'const ADMIN_TOKEN: &str = "";\nfn handle() {}\n'),
        ("rust", 'const ADMIN_TOKEN: &str = concat!("a", "b");\nfn handle() {}\n'),
        ("typescript", 'const AUTHENTICATION = "basic";\nfunction f() {}\n'),
        ("typescript", 'const ADMIN_TOKEN = "";\nfunction f() {}\n'),
        ("typescript", 'const ADMIN_TOKEN = process.env.ADMIN_TOKEN ?? "";\nfunction f() {}\n'),
        ("typescript", 'const ADMIN_TOKEN = "a" + "b";\nfunction f() {}\n'),
    ]
    for language, source in cases:
        assert not any(
            "hardcoded credential" in issue.message
            for issue in _detect_safety_issues(source, language)
        ), (language, source)


def test_hardcoded_secret_sentinel_not_in_verifier_result_output_or_written_spec(capsys) -> None:
    secret = "unit-test-credential-sentinel"
    written: list[str] = []

    def fake_verify(path: str, **kwargs) -> dict:
        written.append(Path(path).read_text(encoding="utf-8"))
        return {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}

    mumei = MagicMock()
    mumei.verify.side_effect = fake_verify
    source = (
        f'ADMIN_TOKEN = "{secret}"\n'
        "def read() -> int:\n"
        "    return 1\n"
    )

    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")

    assert result["success"] is False
    assert any("hardcoded credential" in error for error in result["errors"])
    mumei.verify.assert_called_once()
    assert written
    assert secret not in json.dumps(result, sort_keys=True)
    assert all(secret not in text for text in written)
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_hardcoded_secret_python_unicode_annotation_positions() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    positive = 'ADMIN_TOKEN: 文字列 = "unicode-position-value"\n'
    assert any(
        "hardcoded credential" in issue.message
        for issue in _detect_safety_issues(positive, "python")
    )
    negative = 'ADMIN_TOKEN: 文字列 = "unicode-" "value"\n'
    assert not any(
        "hardcoded credential" in issue.message
        for issue in _detect_safety_issues(negative, "python")
    )


def test_timing_credential_comparison_positive_controls() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    go = """package main
func tokenMatches(presented, stored string) bool {
    return presented == stored
}
"""
    go_with_comment = """package main
func tokenMatches(presented, stored string) bool {
    return presented == stored // direct comparison
}
"""
    go_independent_credential = """package main
func secretTokenTypeMatches(presented, stored string) bool {
    return presented == stored
}
"""
    python = """def token_matches(provided, expected):
    if len(provided) != len(expected):
        return False
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""
    python_independent_credential = """def secret_token_type_matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""
    for language, source, function in (
        ("go", go, "tokenMatches"),
        ("go", go_with_comment, "tokenMatches"),
        ("go", go_independent_credential, "secretTokenTypeMatches"),
        ("python", python, "token_matches"),
        ("python", python_independent_credential, "secret_token_type_matches"),
    ):
        issues = [
            issue for issue in _detect_safety_issues(source, language)
            if "timing" in issue.message.lower() and "credential" in issue.message.lower()
        ]
        assert len(issues) == 1, (language, [issue.message for issue in _detect_safety_issues(source, language)])
        assert issues[0].function_name == function
        assert not issues[0].counterexample


def test_timing_credential_comparison_negative_controls() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    cases = [
        ("go", """package main
import "crypto/subtle"
func tokenMatches(presented, stored string) bool {
    return subtle.ConstantTimeCompare([]byte(presented), []byte(stored)) == 1
}
"""),
        ("go", """package main
func matches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func tokenizeMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func authMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func authenticationMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func secretaryMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func tokenTypeMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func apiKeyTypeMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func tokenHeaderMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func tokenEnvVarMatches(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func matchTokenHTTPHeaderName(presented, stored string) bool {
    return presented == stored
}
"""),
        ("go", """package main
func tokenMatches(presented, stored string) bool {
    return len(presented) == len(stored)
}
"""),
        ("go", """package main
func tokenMatches(presented, stored string) bool {
    if presented == "" {
        return false
    }
    return presented == stored
}
"""),
        ("python", """import hmac
def token_matches(provided, expected):
    return hmac.compare_digest(provided.encode(), expected.encode())
"""),
        ("python", """import hmac
def can_read(doc, api_key, token):
    return hmac.compare_digest(doc["owner"].encode(), api_key.encode())
"""),
        ("python", """def matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def tokenize_values(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def auth_matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def secretary_matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def token_type_matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def api_key_type_matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def token_header_matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def token_env_var_matches(provided, expected):
    for a, b in zip(provided, expected):
        if a != b:
            return False
    return True
"""),
        ("python", """def token_matches(provided, expected):
    for a, b in zip(provided, expected):
        if len(a) != len(b):
            return False
    return True
"""),
        ("python", """import hmac
def token_matches(provided, expected):
    if not hmac.compare_digest(provided, expected):
        return False
    for a, b in zip(provided, expected):
        if a != separator:
            return False
    return True
"""),
        ("python", """def token_matches(provided, expected):
    left = provided
    right = expected
    for a, b in zip(left, right):
        if a != b:
            return False
    return True
"""),
    ]
    for language, source in cases:
        assert not any(
            "timing" in issue.message.lower() and "credential" in issue.message.lower()
            for issue in _detect_safety_issues(source, language)
        ), (language, source)


def test_timing_credential_comparison_same_method_names_have_distinct_messages() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """class First:
    def token_matches(self, provided, expected):
        for a, b in zip(provided, expected):
            if a != b:
                return False
        return True


class Second:
    def token_matches(self, provided, expected):
        for a, b in zip(provided, expected):
            if a != b:
                return False
        return True
"""
    issues = [
        issue for issue in _detect_safety_issues(source, "python")
        if "timing" in issue.message.lower() and "credential" in issue.message.lower()
    ]
    assert len(issues) == 2
    assert {issue.function_name for issue in issues} == {"First.token_matches", "Second.token_matches"}
    assert len({issue.message for issue in issues}) == 2


def test_timing_credential_comparison_same_local_function_names_have_distinct_messages() -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    source = """def first_outer():
    def token_matches(provided, expected):
        for a, b in zip(provided, expected):
            if a != b:
                return False
        return True
    return token_matches


def second_outer():
    def token_matches(provided, expected):
        for a, b in zip(provided, expected):
            if a != b:
                return False
        return True
    return token_matches
"""
    issues = [
        issue for issue in _detect_safety_issues(source, "python")
        if "timing" in issue.message.lower() and "credential" in issue.message.lower()
    ]
    assert len(issues) == 2
    assert {issue.function_name for issue in issues} == {
        "first_outer.token_matches",
        "second_outer.token_matches",
    }
    assert len({issue.message for issue in issues}) == 2


def test_timing_credential_comparison_never_outputs_secret_values(capsys, tmp_path, monkeypatch) -> None:
    from agent.strategies.foreign_code_strategy_helpers import _detect_safety_issues

    monkeypatch.chdir(tmp_path)
    secret = "unit-test-timing-secret-sentinel"
    source = f'''package main
const probe = "{secret}"
func tokenMatches(presented, stored string) bool {{
    return presented == stored
}}
'''
    issues = [
        issue for issue in _detect_safety_issues(source, "go")
        if "timing" in issue.message.lower() and "credential" in issue.message.lower()
    ]
    captured = capsys.readouterr()
    assert len(issues) == 1
    assert secret not in issues[0].message
    assert not issues[0].counterexample
    assert secret not in captured.out
    assert secret not in captured.err
    assert not list(tmp_path.iterdir())


def test_solidity_unchecked_call_positive_controls() -> None:
    source = '''
interface IERC20Like {
    function transfer(address to, uint256 amount) external returns (bool);
}
contract Pool {
    IERC20Like public rewardToken;
    function payFee(uint256 fee) internal {
        payable(feeRecipient).call{value: fee}("");
    }
    function getReward() public {
        rewardToken.transfer(msg.sender, amount);
    }
}
'''
    issues = [i for i in _detect_solidity_contract_issues(source) if "discards" in i.message]
    messages = {i.message for i in issues}
    assert any(m.startswith("Solidity function `payFee` discards the success flag of a low-level value call at line ") for m in messages)
    assert any(m.startswith("Solidity function `getReward` discards the boolean return of an ERC20-like token transfer at line ") for m in messages)
    assert all(not i.counterexample for i in issues)


def test_solidity_unchecked_call_negative_controls() -> None:
    source = '''
interface IERC20Like {
    function transfer(address to, uint256 amount) external returns (bool);
}
interface IERC20NoBool {
    function transfer(address to, uint256 amount) external returns (uint256);
}
contract Token { function transfer(address to, uint256 amount) external returns (uint256) { return 1; } }
contract CustomCaller {
    function call(bytes memory data) external payable returns (uint256) { return 0; }
}
contract Pool {
    CustomCaller public custom;
    IERC20Like public rewardToken;
    IERC20NoBool public noBoolToken;
    Token public token;
    UnknownToken public unknownToken;
    function payFee(uint256 fee) internal {
        (bool ok, ) = payable(feeRecipient).call{value: fee}("");
        require(ok);
        noValue.call("");
        payable(feeRecipient).send(fee);
        target.delegatecall("");
        custom.call{value: fee}("x");
    }
    function getReward() public {
        require(rewardToken.transfer(msg.sender, amount));
        bool ok2 = rewardToken.transfer(msg.sender, amount);
        if (rewardToken.transfer(msg.sender, amount)) { revert(); }
        token.transfer(msg.sender, amount);
        noBoolToken.transfer(msg.sender, amount);
        unknownToken.transfer(msg.sender, amount);
    }
    function parameterShadow(Token rewardToken, uint256 amount) public {
        rewardToken.transfer(msg.sender, amount);
    }
    function localShadow(uint256 amount) public {
        Token rewardToken;
        rewardToken.transfer(msg.sender, amount);
    }
}
'''
    assert not [i for i in _detect_solidity_contract_issues(source) if "discards" in i.message]




def test_solidity_unchecked_call_distinguishes_sites_and_scans_constructors() -> None:
    source = '''
contract Pool {
    constructor(uint256 fee) {
        payable(feeRecipient).call{value: fee}("");
    }
    function payFees(uint256 fee) internal {
        payable(feeRecipient).call{value: fee}("");
        payable(otherRecipient).call{value: fee}("");
    }
}
'''
    messages = [i.message for i in _detect_solidity_contract_issues(source) if "discards" in i.message]
    low_level = [m for m in messages if "low-level value call" in m]
    assert any(m.startswith("Solidity function `constructor`") for m in low_level)
    pay_fee_messages = [m for m in low_level if "`payFees`" in m]
    assert len(pay_fee_messages) == 2
    assert len(set(pay_fee_messages)) == 2


def test_solidity_unchecked_call_never_outputs_call_values(capsys) -> None:
    sentinel = "unit-test-unchecked-call-sentinel"
    source = f'''
contract Pool {{
    function payFee(uint256 fee) internal {{
        payable(feeRecipient).call{{value: fee}}("{sentinel}");
    }}
}}
'''
    issues = [i for i in _detect_solidity_contract_issues(source) if "discards" in i.message]
    captured = capsys.readouterr()
    assert len(issues) == 1
    assert sentinel not in issues[0].message
    assert sentinel not in str(issues[0].counterexample)
    assert sentinel not in captured.out
    assert sentinel not in captured.err


def test_python_insecure_randomness_detects_direct_weak_credential_generation() -> None:
    source = '''
import random

def make_share_token() -> str:
    return "%012x" % int(random.random() * (1 << 48))
'''
    issues = [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "make_share_token"
    assert issues[0].message == "Python function `make_share_token` generates credential material with direct weak randomness at line 5"
    assert issues[0].line == 5
    assert not issues[0].counterexample


def test_python_insecure_randomness_negative_controls() -> None:
    sources = [
        '''
import secrets

def make_share_token() -> str:
    return secrets.token_hex(16)
''',
        '''
import random

def make_share_token() -> str:
    return "%012x" % int(random.SystemRandom().random() * (1 << 48))
''',
        '''
import random

def make_noise() -> float:
    return random.random()
''',
        '''
import random

def make_share_token(random) -> str:
    return "%012x" % int(random.random() * (1 << 48))
''',
        '''
import random

def make_share_token() -> str:
    random = object()
    return "%012x" % int(random.random() * (1 << 48))
''',
    ]

    for source in sources:
        assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_go_insecure_randomness_detects_timestamp_credential_generation() -> None:
    source = '''package auth

import (
    "fmt"
    "time"
)

func loginHandler() string {
    token := fmt.Sprintf("%d", time.Now().UnixNano())
    return token
}
'''
    issues = [i for i in _detect_safety_issues(source, "go") if "timestamp" in i.message and "credential material" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "loginHandler"
    assert issues[0].message == "Go function `loginHandler` generates credential material from a timestamp at line 9"
    assert issues[0].line == 9
    assert not issues[0].counterexample


def test_go_insecure_randomness_negative_controls() -> None:
    non_credential = '''package auth
import (
    "fmt"
    "time"
)
func logID() string {
    id := fmt.Sprintf("%d", time.Now().UnixNano())
    return id
}
'''
    crypto_rand = '''package auth
import "crypto/rand"
func loginHandler() string {
    token := randomHex(32)
    return token
}
'''
    parameter_shadow = '''package auth
import (
    "fmt"
    "time"
)
func loginHandler(time clock) string {
    token := fmt.Sprintf("%d", time.Now().UnixNano())
    return token
}
'''
    local_shadow = '''package auth
import (
    "fmt"
    "time"
)
func loginHandler() string {
    time := clock{}
    token := fmt.Sprintf("%d", time.Now().UnixNano())
    return token
}
'''
    missing_import = '''package auth
import "fmt"
func loginHandler() string {
    token := fmt.Sprintf("%d", time.Now().UnixNano())
    return token
}
'''

    for source in (non_credential, crypto_rand, parameter_shadow, local_shadow, missing_import):
        assert not [i for i in _detect_safety_issues(source, "go") if "credential material" in i.message]


def test_typescript_insecure_randomness_detects_capability_key_generation() -> None:
    source = '''
export function generateCode(): string {
  return Math.random().toString(36).slice(2, 9);
}
export function createLink(links: Map<string, object>): object {
  const code = generateCode();
  const link = { code };
  links.set(code, link);
  return link;
}
export function resolveLink(links: Map<string, object>, code: string): object | undefined {
  return links.get(code);
}
'''
    issues = [i for i in _detect_safety_issues(source, "typescript") if "weak randomness" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "generateCode"
    assert issues[0].message == "TypeScript function `generateCode` generates a lookup capability with direct weak randomness at line 3"
    assert issues[0].confidence == "medium"
    assert issues[0].line == 3


def test_typescript_insecure_randomness_negative_controls() -> None:
    secure = '''
import { randomInt } from "node:crypto";
export function generateCode(): string {
  return String(randomInt(1000000));
}
'''
    no_capability = '''
export function generateCode(): string {
  return Math.random().toString(36).slice(2, 9);
}
'''
    set_without_get = '''
export function generateCode(): string {
  return Math.random().toString(36).slice(2, 9);
}
export function createLink(links: Map<string, object>): object {
  const code = generateCode();
  links.set(code, { code });
  return { code };
}
'''
    math_shadow = '''
const Math = { random: () => 0.5 };
export function generateCode(): string {
  return Math.random().toString(36).slice(2, 9);
}
export function createLink(links: Map<string, object>): object {
  const code = generateCode();
  links.set(code, { code });
  return { code };
}
export function resolveLink(links: Map<string, object>, code: string): object | undefined {
  return links.get(code);
}
'''

    for source in (secure, no_capability, set_without_get, math_shadow):
        assert not [i for i in _detect_safety_issues(source, "typescript") if "weak randomness" in i.message]


def test_solidity_insecure_randomness_detects_block_entropy_winner_selection() -> None:
    source = '''
contract Auction {
    address[] players;
    function drawWinner() public {
        uint256 n = players.length;
        uint256 idx = uint256(keccak256(abi.encodePacked(block.timestamp, block.prevrandao, n))) % n;
        address winner = players[idx];
    }
}
'''
    issues = [i for i in _detect_solidity_contract_issues(source) if "block entropy" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "drawWinner"
    assert issues[0].message == "Solidity function `drawWinner` derives random winner selection from predictable block entropy at line 6"
    assert issues[0].line == 6
    assert not issues[0].counterexample


def test_solidity_mutable_state_division_without_zero_guard_is_error_evidence() -> None:
    source = '''
contract Vault {
    uint256 public totalShares;
    function sharePrice(uint256 assets) external view returns (uint256) {
        return assets * 1e18 / totalShares;
    }
}
'''
    issues = [i for i in _detect_solidity_contract_issues(source) if "mutable state variable" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "sharePrice"
    assert "totalShares" in issues[0].message
    assert "division" in issues[0].message or "divide" in issues[0].message
    assert "zero" in issues[0].message


def test_solidity_state_division_negative_controls() -> None:
    required = '''
contract Vault {
    uint256 public totalShares;
    function sharePrice(uint256 assets) external view returns (uint256) {
        require(totalShares != 0, "empty");
        return assets * 1e18 / totalShares;
    }
}
'''
    zero_branch = '''
contract Vault {
    uint256 public totalShares;
    function sharePrice(uint256 assets) external view returns (uint256) {
        if (totalShares == 0) { return 0; }
        return assets * 1e18 / totalShares;
    }
}
'''
    shadowed = '''
contract Vault {
    uint256 public totalShares;
    function ratio(uint256 totalShares) external pure returns (uint256) {
        return 100 / totalShares;
    }
}
'''
    compound_zero_branch = '''
contract Vault {
    uint256 public totalSupply;
    uint256 public rewardRate;
    function rewardPerToken() external view returns (uint256) {
        if (rewardRate == 0 || totalSupply == 0) { return 0; }
        return rewardRate * 1e18 / totalSupply;
    }
}
'''
    constant = '''
contract Vault {
    uint256 public constant TOTAL = 2;
    function ratio(uint256 assets) external pure returns (uint256) {
        return assets / TOTAL;
    }
}
'''
    for source in (required, zero_branch, compound_zero_branch, shadowed, constant):
        assert not [i for i in _detect_solidity_contract_issues(source) if "mutable state variable" in i.message]


def test_solidity_state_division_scoping_and_expression_negative_controls() -> None:
    other_contract = '''
contract Other {
    uint256 public totalShares;
}
contract Vault {
    uint256 public constant TOTAL = 2;
    function ratio(uint256 assets) external pure returns (uint256) {
        return assets / TOTAL;
    }
}
'''
    nonzero_expression = '''
contract Vault {
    uint256 public totalShares;
    function sharePrice(uint256 assets) external view returns (uint256) {
        return assets / (totalShares + 1);
    }
}
'''
    semicolon_message = '''
contract Vault {
    uint256 public totalShares;
    function sharePrice(uint256 assets) external view returns (uint256) {
        require(totalShares != 0, 'bad;message');
        return assets / totalShares;
    }
}
'''
    for source in (other_contract, nonzero_expression, semicolon_message):
        assert not [i for i in _detect_solidity_contract_issues(source) if "mutable state variable" in i.message]


def test_solidity_state_division_disjunctive_guard_does_not_suppress() -> None:
    source = '''
contract Vault {
    uint256 public totalShares;
    function sharePrice(uint256 assets, bool allowed) external view returns (uint256) {
        require(totalShares != 0 || allowed, "conditional");
        return assets / totalShares;
    }
}
'''
    assert [i.function_name for i in _detect_solidity_contract_issues(source) if "mutable state variable" in i.message] == ["sharePrice"]


def test_solidity_state_division_message_comparison_does_not_suppress() -> None:
    source = '''
contract Vault {
    uint256 public totalShares;
    function sharePrice(uint256 assets) external view returns (uint256) {
        require(assets > 0, 'totalShares != 0; required');
        return assets / totalShares;
    }
}
'''
    assert [i.function_name for i in _detect_solidity_contract_issues(source) if "mutable state variable" in i.message] == ["sharePrice"]


def test_solidity_insecure_randomness_negative_controls() -> None:
    deadline = '''
contract Auction {
    uint256 endTime;
    function drawWinner() public view {
        require(block.timestamp > endTime, "open");
    }
}
'''
    lockup = '''
contract Vault {
    mapping(address => uint256) lockEnd;
    function drawWinner(address user) public view {
        require(block.timestamp >= lockEnd[user], "locked");
    }
}
'''
    no_selection = '''
contract Helper {
    function mix(uint256 n) public view returns (uint256) {
        return uint256(keccak256(abi.encodePacked(block.timestamp, n))) % n;
    }
}
'''

    for source in (deadline, lockup, no_selection):
        assert not [i for i in _detect_solidity_contract_issues(source) if "block entropy" in i.message]


def test_insecure_randomness_never_outputs_source_values(capsys) -> None:
    sentinel = "unit-test-randomness-sentinel"
    python_source = f'''
import random

def make_share_token() -> str:
    return "{sentinel}" % int(random.random() * 100)
'''
    go_source = '''package auth
import (
    "fmt"
    "time"
)
func loginHandler() string {
    token := fmt.Sprintf("''' + sentinel + '''", time.Now().UnixNano())
    return token
}
'''
    python_issues = [i for i in _detect_safety_issues(python_source, "python") if "weak randomness" in i.message]
    go_issues = [i for i in _detect_safety_issues(go_source, "go") if "credential material" in i.message]
    captured = capsys.readouterr()

    assert len(python_issues) == 1
    assert len(go_issues) == 1
    for issue in [*python_issues, *go_issues]:
        assert sentinel not in issue.message
        assert sentinel not in str(issue.counterexample)
    assert sentinel not in captured.out
    assert sentinel not in captured.err


def test_python_insecure_randomness_function_or_class_shadow_is_suppressed() -> None:
    for shadow in ("def random():\n    pass\n", "class random:\n    pass\n"):
        source = f'''
import random

{shadow}

def make_share_token() -> str:
    return "%012x" % int(random.random() * (1 << 48))
'''
        assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_typescript_insecure_randomness_import_and_parameter_shadows_are_suppressed() -> None:
    capability_tail = '''
export function createLink(links: Map<string, object>): object {
  const code = generateCode();
  links.set(code, { code });
  return { code };
}
export function resolveLink(links: Map<string, object>, code: string): object | undefined {
  return links.get(code);
}
'''
    import_shadow = 'import Math from "./math";\nexport function generateCode(): string {\n  return Math.random().toString(36);\n}\n' + capability_tail
    parameter_shadow = 'export function generateCode(Math: { random(): number }): string {\n  return Math.random().toString(36);\n}\n' + capability_tail

    for source in (import_shadow, parameter_shadow):
        assert not [i for i in _detect_safety_issues(source, "typescript") if "weak randomness" in i.message]


def test_insecure_randomness_sentinel_not_in_verifier_result_or_written_spec(capsys) -> None:
    secret = "unit-test-randomness-verifier-sentinel"
    written: list[str] = []

    def fake_verify(path: str, **kwargs) -> dict:
        written.append(Path(path).read_text(encoding="utf-8"))
        return {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}

    mumei = MagicMock()
    mumei.verify.side_effect = fake_verify
    source = f'''
import random

def make_share_token() -> str:
    return "{secret}" % int(random.random() * 100)
'''

    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")

    assert result["success"] is False
    assert any("weak randomness" in error for error in result["errors"])
    assert secret not in json.dumps(result, sort_keys=True)
    assert all(secret not in text for text in written)
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_solidity_generic_random_name_alone_is_not_strong_selection_witness() -> None:
    source = '''
contract Helper {
    function pickRandom(uint256 n) public view returns (uint256) {
        return uint256(keccak256(abi.encodePacked(block.timestamp, n))) % n;
    }
}
'''
    assert not [i for i in _detect_solidity_contract_issues(source) if "block entropy" in i.message]


def test_python_insecure_randomness_does_not_attribute_nested_helper_to_outer_function() -> None:
    source = '''
import random

def make_share_token() -> str:
    def weak_random():
        return random.random()
    return "deterministic"
'''
    assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_go_insecure_randomness_does_not_attribute_nested_closure_to_outer_function() -> None:
    source = '''package auth
import (
    "fmt"
    "time"
)
func loginHandler() {
    helper := func() {
        token := fmt.Sprintf("%d", time.Now().UnixNano())
        _ = token
    }
    _ = helper
}
'''
    assert not [i for i in _detect_safety_issues(source, "go") if "credential material" in i.message]


def test_typescript_insecure_randomness_destructured_math_shadow_is_suppressed() -> None:
    source = '''
export function generateCode({Math}: { Math: { random(): number } }): string {
  return Math.random().toString(36);
}
export function createLink(links: Map<string, object>): object {
  const code = generateCode({ Math });
  links.set(code, { code });
  return { code };
}
export function resolveLink(links: Map<string, object>, code: string): object | undefined {
  return links.get(code);
}
'''
    assert not [i for i in _detect_safety_issues(source, "typescript") if "weak randomness" in i.message]


def test_python_insecure_randomness_does_not_attribute_lambda_to_outer_function() -> None:
    source = '''
import random

def make_share_token() -> str:
    weak = lambda: random.random()
    return "deterministic"
'''
    assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_go_insecure_randomness_mixed_entropy_is_negative_control() -> None:
    source = '''package auth
import (
    "fmt"
    "time"
)
func loginHandler() string {
    token := fmt.Sprintf("%d-%s", time.Now().UnixNano(), secureRandom())
    return token
}
'''
    assert not [i for i in _detect_safety_issues(source, "go") if "credential material" in i.message]


def test_python_insecure_randomness_except_and_walrus_shadows_are_suppressed() -> None:
    except_shadow = '''
import random

def make_share_token() -> str:
    try:
        pass
    except Exception as random:
        pass
    return "%012x" % int(random.random() * (1 << 48))
'''
    walrus_shadow = '''
import random

def make_share_token() -> str:
    if (random := object()):
        pass
    return "%012x" % int(random.random() * (1 << 48))
'''
    for source in (except_shadow, walrus_shadow):
        assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_typescript_insecure_randomness_reports_only_witnessed_weak_function() -> None:
    source = '''
export function generateCode(): string {
  return Math.random().toString(36).slice(2, 9);
}
export function makeNoise(): number {
  return Math.random();
}
export function createLink(links: Map<string, object>): object {
  const code = generateCode();
  links.set(code, { code });
  return { code };
}
export function resolveLink(links: Map<string, object>, code: string): object | undefined {
  return links.get(code);
}
'''
    issues = [i for i in _detect_safety_issues(source, "typescript") if "weak randomness" in i.message]

    assert [issue.function_name for issue in issues] == ["generateCode"]


def test_typescript_insecure_randomness_requires_matching_capability_receiver() -> None:
    source = '''
export function generateCode(): string {
  return Math.random().toString(36).slice(2, 9);
}
export function createLink(links: Map<string, object>): object {
  const code = generateCode();
  links.set(code, { code });
  return { code };
}
export function resolveLink(otherLinks: Map<string, object>, code: string): object | undefined {
  return otherLinks.get(code);
}
'''
    assert not [i for i in _detect_safety_issues(source, "typescript") if "weak randomness" in i.message]


def test_python_insecure_randomness_jitter_in_credential_function_is_negative_control() -> None:
    source = '''
import random
import secrets

def make_share_token() -> str:
    delay = random.random()
    token = secrets.token_hex(16)
    return token
'''
    assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_python_insecure_randomness_collection_return_and_unpacking_precision() -> None:
    negative_sources = [
        '''
import random
import secrets

def make_share_token():
    return secrets.token_hex(16), random.random()
''',
        '''
import random
import secrets

def make_share_token():
    return {"token": secrets.token_hex(16), "retry_after": random.random()}
''',
        '''
import random
import secrets

def make_share_token():
    token, delay = secrets.token_hex(16), random.random()
    return token
''',
        '''
import random
import secrets

def make_share_token():
    token = secrets.token_hex(16)
    return token + str(random.random())
''',
    ]
    positive_sources = [
        '''
import random

def make_share_token():
    return {"token": "%012x" % int(random.random() * (1 << 48)), "retry_after": 1}
''',
        '''
import random

def make_share_token():
    token, delay = "%012x" % int(random.random() * (1 << 48)), 1
    return token
''',
        '''
import random

def make_share_token():
    token = delay = random.random()
    return token
''',
    ]

    for source in negative_sources:
        assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]
    for source in positive_sources:
        assert [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_python_insecure_randomness_weak_only_expression_precision() -> None:
    negative_sources = [
        '''
import random
import secrets

def make_share_token():
    token = secrets.token_hex(16)
    return {"token": token + str(random.random())}
''',
        '''
import random
import secrets

def make_share_token():
    secure = secrets.token_hex(16)
    token, delay = secure + str(random.random()), 1
    return token
''',
        '''
import random
import secrets

def make_share_token():
    secure = secrets.token_hex(16)
    token = secure + str(random.random())
    return token
''',
        '''
import random
import secrets

def make_share_token():
    secure = secrets.token_hex(16)
    token: str = secure + str(random.random())
    return token
''',
        '''
import random
import secrets

def make_share_token():
    (token, delay), status = (secrets.token_hex(16), random.random()), 200
    return token
''',
        '''
import random
import secrets

def make_share_token():
    return {"session": {"token": secrets.token_hex(16), "session_retry_after": random.random()}}
''',
        '''
import random
import secrets

def make_share_token():
    return {"session": {"token": secrets.token_hex(16), "session_retry_seconds": random.random()}}
''',
        '''
import random
import secrets

def make_share_token():
    return {"session": {"token": secrets.token_hex(16), "session_retry_window": random.random()}}
''',
        '''
import random

def make_share_token():
    return {
        "token_backoff": random.random(),
        "token_timeout": random.random(),
        "secret_interval": random.random(),
        "token_expiry": random.random(),
        "token_ttl": random.random(),
        "session_expires_in": random.random(),
        "token_duration": random.random(),
        "token_lifetime": random.random(),
        "session_time": random.random(),
        "time_until_token_refresh": random.random(),
        "retry_token": random.random(),
        "retry_wait_for_session": random.random(),
    }
''',
        '''
import hashlib
import random

def make_share_token():
    return hashlib.sha256(random.SystemRandom().randbytes(32) + str(random.random()).encode()).hexdigest()
''',
    ]
    positive_sources = [
        '''
import random

def make_share_token():
    return format(random.random(), ".12f")
''',
        '''
import random

def make_share_token():
    return repr(random.random())
''',
        '''
import random

def make_share_token():
    (token, delay), status = (random.random(), 1), 200
    return token
''',
        '''
import hashlib
import random

def make_share_token():
    return hashlib.sha256(str(random.random()).encode()).hexdigest()
''',
        '''
import random

def make_share_token():
    return {"session": {"token": "%012x" % int(random.random() * (1 << 48))}}
''',
        '''
import random

def make_share_token():
    return {"second_factor_token": "%012x" % int(random.random() * (1 << 48))}
''',
        '''
import random

def make_share_token():
    return {"token_second_factor": "%012x" % int(random.random() * (1 << 48))}
''',
        '''
import random

def make_share_token():
    return {"one_time_token": "%012x" % int(random.random() * (1 << 48))}
''',
        '''
import random

def make_share_token():
    return {"oneTimePassword": "%012x" % int(random.random() * (1 << 48))}
''',
        '''
import random

def make_share_token():
    return {"time_based_one_time_password": "%012x" % int(random.random() * (1 << 48))}
''',
    ]

    for source in negative_sources:
        assert not [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]
    for source in positive_sources:
        assert [i for i in _detect_safety_issues(source, "python") if "weak randomness" in i.message]


def test_go_insecure_randomness_parallel_assignment_pairs_lhs_and_rhs() -> None:
    mixed_parallel = '''package auth
import (
    "fmt"
    "time"
)
func loginHandler() string {
    token, logID := secureRandom(), fmt.Sprintf("%d", time.Now().UnixNano())
    return token + logID
}
'''
    weak_parallel = '''package auth
import (
    "fmt"
    "time"
)
func loginHandler() string {
    logID, token := fmt.Sprintf("%d", time.Now().UnixNano()), fmt.Sprintf("%d", time.Now().UnixNano())
    return token + logID
}
'''
    assert not [i for i in _detect_safety_issues(mixed_parallel, "go") if "credential material" in i.message]
    assert [i for i in _detect_safety_issues(weak_parallel, "go") if "credential material" in i.message]


def test_solidity_draw_time_calculation_is_negative_control() -> None:
    source = '''
contract Auction {
    function getDrawTime(uint256 n) public view returns (uint256) {
        return uint256(keccak256(abi.encodePacked(block.timestamp, n))) % n;
    }
}
'''
    assert not [i for i in _detect_solidity_contract_issues(source) if "block entropy" in i.message]


def test_typescript_type_asserted_map_get_dereference_is_medium_witness() -> None:
    source = '''
export function linkStats(links: Map<string, object>, code: string): object {
  const link = links.get(code) as object;
  return { code: link.code, target: link.target };
}
'''
    issues = [i for i in _detect_safety_issues(source, "typescript") if "type-asserted `Map.get(...)`" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "linkStats"
    assert issues[0].confidence == "medium"
    assert "undefined" in issues[0].message
    assert "links" not in issues[0].message
    assert "code" not in issues[0].message.split("`link`", 1)[-1]
    assert not issues[0].counterexample


def test_typescript_type_asserted_map_get_negative_controls() -> None:
    prefix = "export function f(links: Map<string, object>, code: string): object {\n  %s\n}\n"
    negatives = {
        "plain_get": "const link = links.get(code); return link.x;",
        "union_assertion": "const link = links.get(code) as object | undefined; return link.x;",
        "undefined_guard": "const link = links.get(code) as object; if (link === undefined) return {}; return link.x;",
        "null_guard": "const link = links.get(code) as object; if (link != null) { return link.x; } return {};",
        "truthy_guard": "const link = links.get(code) as object; if (!link) return {}; return link.x;",
        "optional_chain": "const link = links.get(code) as object; return { x: link?.x };",
        "fallback": "const link = (links.get(code) ?? {}) as object; return link.x;",
        "reassigned": "let link = links.get(code) as object; link = {}; return link.x;",
        "no_deref": "const link = links.get(code) as object; return {};",
    }
    for name, body in negatives.items():
        assert not [i for i in _detect_safety_issues(prefix % body, "typescript") if "type-asserted `Map.get(...)`" in i.message], name


def test_typescript_find_sentinel_regression_and_guard_reuse() -> None:
    positive = '''
export function f(items: object[], id: string): object {
  const item = items.find((x) => x.id === id);
  return item.id;
}
'''
    guarded = '''
export function f(items: object[], id: string): object {
  const item = items.find((x) => x.id === id);
  if (!item) return {};
  return item.id;
}
'''
    assert [i for i in _detect_safety_issues(positive, "typescript") if "from `.find(...)`" in i.message]
    assert not [i for i in _detect_safety_issues(guarded, "typescript") if "from `.find(...)`" in i.message]


def test_typescript_map_get_message_omits_lookup_details() -> None:
    sentinel = "unit-test-map-key-sentinel"
    source = f'''
export function f(secretMap: Map<string, object>): object {{
  const link = secretMap.get("{sentinel}") as object;
  return link.x;
}}
'''
    issues = [i for i in _detect_safety_issues(source, "typescript") if "type-asserted `Map.get(...)`" in i.message]

    assert len(issues) == 1
    assert sentinel not in issues[0].message
    assert "secretMap" not in issues[0].message
    assert not issues[0].counterexample


def _go_map_lookup_source(body: str, declaration: str = "var users = map[string]*user{}") -> str:
    return f'''package main
{declaration}
type user struct{{ PasswordHash [20]byte }}
var input struct{{ User string }}
var hash [20]byte
func loginHandler() bool {{
{body}
}}
'''


def test_go_pointer_valued_map_lookup_dereference_is_medium_witness() -> None:
    source = _go_map_lookup_source('''    account := users[input.User]
    return account.PasswordHash != hash
''')
    issues = [i for i in _detect_safety_issues(source, "go") if "missing pointer-valued map lookup" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "loginHandler"
    assert issues[0].confidence == "medium"
    assert "nil" in issues[0].message
    assert "users" not in issues[0].message
    assert "input.User" not in issues[0].message
    assert not issues[0].counterexample


def test_go_pointer_valued_map_lookup_negative_controls() -> None:
    bodies = {
        "comma_ok": '''    account, ok := users[input.User]
    _ = ok
    return account.PasswordHash != hash
''',
        "nil_guard": '''    account := users[input.User]
    if account == nil { return false }
    return account.PasswordHash != hash
''',
        "non_nil_guard": '''    account := users[input.User]
    if account != nil { return account.PasswordHash != hash }
    return false
''',
        "fallback": '''    account := users[input.User]
    if account == nil { account = &user{} }
    return account.PasswordHash != hash
''',
        "no_deref": '''    account := users[input.User]
    _ = account
    return true
''',
        "reassigned": '''    account := users[input.User]
    account = &user{}
    return account.PasswordHash != hash
''',
    }
    for name, body in bodies.items():
        assert not [i for i in _detect_safety_issues(_go_map_lookup_source(body), "go") if "missing pointer-valued map lookup" in i.message], name

    non_pointer = _go_map_lookup_source('''    account := users[input.User]
    return account.PasswordHash != hash
''', "var users = map[string]user{}")
    unknown = _go_map_lookup_source('''    account := users[input.User]
    return account.PasswordHash != hash
''', "")
    assert not [i for i in _detect_safety_issues(non_pointer, "go") if "missing pointer-valued map lookup" in i.message]
    assert not [i for i in _detect_safety_issues(unknown, "go") if "missing pointer-valued map lookup" in i.message]


def _go_struct_chain_source(body: str, extra: str = "") -> str:
    return f'''package main
type Supplier struct{{ Name string }}
type Item struct{{ Supplier *Supplier }}
type Plain struct{{ Supplier Supplier }}
{extra}
func viewItem(item *Item) string {{
{body}
}}
'''


def test_go_pointer_struct_field_chain_is_medium_witness() -> None:
    source = _go_struct_chain_source("    return item.Supplier.Name\n")
    issues = [i for i in _detect_safety_issues(source, "go") if "pointer struct field chain" in i.message]

    assert len(issues) == 1
    assert issues[0].function_name == "viewItem"
    assert issues[0].confidence == "medium"
    assert "nil" in issues[0].message
    assert "Supplier" not in issues[0].message
    assert not issues[0].counterexample


def test_go_pointer_struct_field_chain_negative_controls() -> None:
    negatives = {
        "nil_guard": '''    if item.Supplier == nil { return "" }
    return item.Supplier.Name
''',
        "non_nil_guard": '''    if item.Supplier != nil { return item.Supplier.Name }
    return ""
''',
        "fallback": '''    supplierName := ""
    if item.Supplier != nil { supplierName = item.Supplier.Name }
    return supplierName
''',
        "no_chain_deref": "    return item.SKU\n",
    }
    for name, body in negatives.items():
        assert not [i for i in _detect_safety_issues(_go_struct_chain_source(body), "go") if "pointer struct field chain" in i.message], name

    non_pointer = '''package main
type Supplier struct{ Name string }
type Plain struct{ Supplier Supplier }
func viewItem(item *Plain) string { return item.Supplier.Name }
'''
    unknown = '''package main
func viewItem(item *Other) string { return item.Supplier.Name }
'''
    assert not [i for i in _detect_safety_issues(non_pointer, "go") if "pointer struct field chain" in i.message]
    assert not [i for i in _detect_safety_issues(unknown, "go") if "pointer struct field chain" in i.message]


def test_null_dereference_fixed_specimen_shapes_are_negative_controls() -> None:
    ts_fixed = '''
export function linkStats(links: Map<string, object>, code: string): object {
  const link = links.get(code.toLowerCase());
  if (link === undefined) throw new Error("not found");
  return { code: link.code };
}
'''
    go_map_fixed = '''package main
var users = seedUsers()
type user struct{ PasswordHash [20]byte }
func seedUsers() map[string]*user { return nil }
func loginHandler() bool {
    account := users[input.User]
    if account == nil { return false }
    return account.PasswordHash != hash
}
'''
    go_struct_fixed = '''package main
type Supplier struct{ Name string }
type Item struct{ Supplier *Supplier }
func viewItem(item *Item) string {
    supplierName := ""
    if item.Supplier != nil { supplierName = item.Supplier.Name }
    return supplierName
}
'''
    assert not [i for i in _detect_safety_issues(ts_fixed, "typescript") if "type-asserted `Map.get(...)`" in i.message]
    assert not [i for i in _detect_safety_issues(go_map_fixed, "go") if "missing pointer-valued map lookup" in i.message]
    assert not [i for i in _detect_safety_issues(go_struct_fixed, "go") if "pointer struct field chain" in i.message]


def test_null_dereference_medium_witnesses_reach_verifier_errors_without_lookup_details() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    cases = [
        ("typescript", '''
export function linkStats(links: Map<string, object>, code: string): object {
  const link = links.get(code) as object;
  return { code: link.code };
}
''', "type-asserted `Map.get(...)`", ("links", "code")),
        ("go", '''package main
var users = map[string]*user{}
type user struct{ PasswordHash [20]byte }
var input struct{ User string }
var hash [20]byte
func loginHandler() bool {
    account := users[input.User]
    return account.PasswordHash != hash
}
''', "missing pointer-valued map lookup", ("users", "input.User")),
        ("go", '''package main
type Supplier struct{ Name string }
type Item struct{ Supplier *Supplier }
func viewItem(item *Item) string {
    return item.Supplier.Name
}
''', "pointer struct field chain", ("Supplier",)),
    ]
    for language, source, fragment, forbidden in cases:
        result = ForeignCodeVerifier(mumei_client=mumei).verify(source, language)
        hits = [error for error in result["errors"] if fragment in error]
        assert len(hits) == 1, (language, result["errors"])
        from agent.audit_findings import _violation_confidence
        assert _violation_confidence(hits[0]) == "medium"
        for value in forbidden:
            assert value not in hits[0]



def _python_index_hits(source: str):
    return [i for i in _detect_python_safety_issues(source) if "without a bounds contract" in i.message]


def test_python_index_negative_exit_guards_suppress_exact_pair() -> None:
    cases = {
        "bounds_raise": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    return items[i]\n',
        "bounds_return": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        return None\n    return items[i]\n',
        "membership_raise": 'def f(mapping, key):\n    if key not in mapping:\n        raise KeyError()\n    return mapping[key]\n',
        "membership_return": 'def f(mapping, key):\n    if key not in mapping:\n        return None\n    return mapping[key]\n',
    }
    for name, source in cases.items():
        assert not _python_index_hits(source), name


def test_python_index_positive_membership_suppresses_only_controlled_return() -> None:
    direct = 'def f(mapping, key):\n    if key in mapping:\n        return mapping[key]\n    return None\n'
    nested_inside = 'def f(mapping, key, cond):\n    if key in mapping:\n        if cond:\n            return mapping[key]\n    return None\n'
    local_assignment = 'def f(key):\n    mapping = {"a": 1}\n    if key in mapping:\n        return mapping[key]\n    return None\n'
    assert not _python_index_hits(direct)
    assert not _python_index_hits(nested_inside)
    assert not _python_index_hits(local_assignment)

    sibling_else = 'def f(mapping, key):\n    if key in mapping:\n        pass\n    else:\n        return mapping[key]\n    return None\n'
    after_if = 'def f(mapping, key):\n    if key in mapping:\n        pass\n    return mapping[key]\n'
    assert _python_index_hits(sibling_else)
    assert _python_index_hits(after_if)


def test_python_index_guard_negative_controls_remain_visible() -> None:
    cases = {
        "unguarded": 'def f(items, i):\n    return items[i]\n',
        "no_annotation_unguarded": 'def f(data, key):\n    return data[key]\n',
        "wrong_container": 'def f(items, other, i):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    return other[i]\n',
        "wrong_index": 'def f(items, i, j):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    return items[j]\n',
        "reassigned_index": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    i = 0\n    return items[i]\n',
        "reassigned_container": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    items = []\n    return items[i]\n',
        "nested_negative_exit_not_dominating": 'def f(mapping, key, cond):\n    if cond:\n        if key not in mapping:\n            return None\n    return mapping[key]\n',
        "non_exiting_bounds_guard": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        print("bad")\n    return items[i]\n',
        "try_except_unrelated_exception_not_suppressed": 'def f(items, i):\n    try:\n        return items[i]\n    except TypeError:\n        return None\n',
        "positive_reassignment_inside_guard": 'def f(mapping, key, other):\n    if key in mapping:\n        key = other\n        return mapping[key]\n    return None\n',
        "non_immediate_attribute_shape_not_normalized": 'def f(self, key):\n    if key in self.mapping:\n        pass\n        return self.mapping[key]\n    return None\n',
        "tuple_reassignment_inside_guard": 'def f(mapping, key, other):\n    if key in mapping:\n        key, _ = other, None\n        return mapping[key]\n    return None\n',
        "for_reassignment_inside_guard": 'def f(mapping, key, values):\n    if key in mapping:\n        for key in values:\n            pass\n        return mapping[key]\n    return None\n',
        "container_mutated_after_bounds_guard": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    items.clear()\n    return items[i]\n',
        "container_key_deleted_inside_membership_guard": 'def f(mapping, key):\n    if key in mapping:\n        del mapping[key]\n        return mapping[key]\n    return None\n',
        "container_slice_reassigned_after_bounds_guard": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    items[:] = []\n    return items[i]\n',
        "def_rebinds_index_inside_guard": 'def f(mapping, key):\n    if key in mapping:\n        def key():\n            return 0\n        return mapping[key]\n    return None\n',
        "delete_index_inside_guard": 'def f(mapping, key):\n    if key in mapping:\n        del key\n        return mapping[key]\n    return None\n',
        "import_rebinds_container_inside_guard": 'def f(mapping, key):\n    if key in mapping:\n        import mapping\n        return mapping[key]\n    return None\n',
        "nested_function_use_not_controlled_by_outer_guard": 'def outer(mapping, key):\n    if key in mapping:\n        def inner():\n            return mapping[key]\n    return None\n',
        "lambda_return_not_controlled_by_guard": 'def outer(mapping, key):\n    if key in mapping:\n        return lambda: mapping[key]\n    return None\n',
    }
    for name, source in cases.items():
        assert _python_index_hits(source), name


def test_python_index_guard_matrix_controls() -> None:
    suppressed = {
        "immediate_attribute_membership": 'def f(self, key):\n    if key in self.mapping:\n        return self.mapping[key]\n    return None\n',
        "C1": 'def f(environment, key):\n    if key in environment:\n        return environment[key]\n    return ""\n',
        "C2": 'def f(data, key):\n    if key in data:\n        return data[key]\n    return ""\n',
        "F5": 'def f(items, i):\n    if i < 0 or i >= len(items):\n        raise IndexError()\n    return items[i]\n',
    }
    for name, source in suppressed.items():
        assert not _python_index_hits(source), name

    retained = {
        "B1": 'def f(items: list[int], i: int):\n    return items[i]\n',
        "B2": 'def f(items, i):\n    return items[i]\n',
        "E2": 'def f(items, i):\n    return items[i]\n',
    }
    for name, source in retained.items():
        assert _python_index_hits(source), name

def test_python_split_positive_literal_index_is_medium_witness() -> None:
    inline = '''
def subcategory(label: str) -> str:
    return label.split(":")[1]
'''
    assigned = '''
def subcategory(label: str) -> str:
    parts = label.split(":")
    return parts[2]
'''
    for source in (inline, assigned):
        issues = [i for i in _detect_safety_issues(source, "python") if "positive literal index" in i.message]
        assert len(issues) == 1
        assert issues[0].function_name == "subcategory"
        assert issues[0].confidence == "medium"
        assert "`1`" not in issues[0].message
        assert "`2`" not in issues[0].message
        assert "label" not in issues[0].message
        assert "parts" not in issues[0].message
        assert not issues[0].counterexample


def test_python_split_index_negative_controls() -> None:
    sources = {
        "zero_index": 'def f(label):\n    return label.split(":")[0]\n',
        "negative_index": 'def f(label):\n    return label.split(":")[-1]\n',
        "computed_index": 'def f(label):\n    return label.split(":")[0 + 1]\n',
        "slice": 'def f(label):\n    return label.split(":")[1:]\n',
        "fixed_literal": 'def f():\n    parts = ["group", "name"]\n    return parts[1]\n',
        "non_split_receiver": 'def f(label):\n    parts = label.partition(":")\n    return parts[1]\n',
        "reassigned": 'def f(label):\n    parts = label.split(":")\n    parts = label.split(":")\n    return parts[1]\n',
        "exiting_len_guard": 'def f(label):\n    parts = label.split(":")\n    if len(parts) <= 1:\n        raise ValueError("short")\n    return parts[1]\n',
        "else_len_guard": 'def f(label):\n    parts = label.split(":")\n    if len(parts) <= 1:\n        raise ValueError("short")\n    else:\n        return parts[1]\n',
        "elif_len_guard": 'def f(label, cond):\n    parts = label.split(":")\n    if len(parts) <= 1:\n        raise ValueError("short")\n    elif cond:\n        return parts[1]\n    return ""\n',
        "outer_guard_nested_use": 'def f(label, cond):\n    parts = label.split(":")\n    if len(parts) <= 1:\n        raise ValueError("short")\n    if cond:\n        return parts[1]\n    return ""\n',
        "continue_len_guard": 'def f(lines):\n    for line in lines:\n        parts = line.split(":")\n        if len(parts) <= 1:\n            continue\n        return parts[1]\n    return ""\n',
    }
    for name, source in sources.items():
        assert not [i for i in _detect_safety_issues(source, "python") if "positive literal index" in i.message], name

    non_exiting_guard = 'def f(label):\n    parts = label.split(":")\n    if len(parts) <= 1:\n        print("short")\n    return parts[1]\n'
    other_variable_guard = 'def f(label, other):\n    parts = label.split(":")\n    if len(other) <= 1:\n        raise ValueError("short")\n    return parts[1]\n'
    positive_len_guard = 'def f(label):\n    parts = label.split(":")\n    if len(parts) > 1:\n        return parts[1]\n    return ""\n'
    insufficient_guard = 'def f(label):\n    parts = label.split(":")\n    if len(parts) <= 1:\n        raise ValueError("short")\n    return parts[2]\n'
    guard_body_use = 'def f(label):\n    parts = label.split(":")\n    if len(parts) <= 1:\n        return parts[1]\n    return ""\n'
    nondominant_guard = 'def f(label, cond):\n    parts = label.split(":")\n    if cond:\n        if len(parts) <= 1:\n            raise ValueError("short")\n    return parts[1]\n'
    for source in (non_exiting_guard, other_variable_guard, positive_len_guard, insufficient_guard, guard_body_use, nondominant_guard):
        assert [i for i in _detect_safety_issues(source, "python") if "positive literal index" in i.message]


def test_go_split_positive_literal_index_is_medium_witness() -> None:
    split_source = '''package main
func itemHandler() string {
    pathParts := strings.Split("/"+path, "/")
    sku := pathParts[3]
    return sku
}
'''
    fields_source = '''package main
func firstArgs(line string) string {
    parts := strings.Fields(line)
    return parts[1]
}
'''
    inline_source = '''package main
func inlinePart() string {
    return strings.Split(path, "/")[3]
}
'''
    var_source = '''package main
func varPart() string {
    var parts []string = strings.Split(path, "/")
    return parts[1]
}
'''
    for source, function_name in ((split_source, "itemHandler"), (fields_source, "firstArgs"), (inline_source, "inlinePart"), (var_source, "varPart")):
        issues = [i for i in _detect_safety_issues(source, "go") if "positive literal index" in i.message]
        assert len(issues) == 1
        assert issues[0].function_name == function_name
        assert issues[0].confidence == "medium"
        assert "pathParts" not in issues[0].message
        assert "parts" not in issues[0].message
        assert "path" not in issues[0].message
        assert "`3`" not in issues[0].message
        assert not issues[0].counterexample


def test_go_split_index_negative_controls() -> None:
    template = '''package main
func f() string {
%s
}
'''
    bodies = {
        "zero_index": '    parts := strings.Split(path, "/")\n    return parts[0]\n',
        "computed_index": '    parts := strings.Split(path, "/")\n    return parts[1+0]\n',
        "slice": '    parts := strings.Split(path, "/")\n    return parts[1:]\n',
        "fixed_literal": '    parts := []string{"a", "b"}\n    return parts[1]\n',
        "non_split_receiver": '    parts := strings.SplitAfter(path, "/")\n    return parts[1]\n',
        "reassigned": '    parts := strings.Split(path, "/")\n    parts = strings.Split(path, "/")\n    return parts[1]\n',
        "exiting_len_guard": '    parts := strings.Split(path, "/")\n    if len(parts) < 4 {\n        return ""\n    }\n    return parts[3]\n',
        "nested_after_len_guard": '    parts := strings.Split(path, "/")\n    if len(parts) < 2 {\n        return ""\n    }\n    if ok {\n        return parts[1]\n    }\n    return ""\n',
        "own_else_len_guard": '    parts := strings.Split(path, "/")\n    if len(parts) < 2 {\n        return ""\n    } else {\n        return parts[1]\n    }\n    return ""\n',
        "continue_len_guard": '    for _, line := range lines {\n        parts := strings.Fields(line)\n        if len(parts) < 5 {\n            continue\n        }\n        return parts[4]\n    }\n    return ""\n',
        "same_case_len_guard": '    parts := strings.Split(path, "/")\n    switch kind {\n    case 1:\n        if len(parts) < 2 {\n            return ""\n        }\n        return parts[1]\n    }\n    return ""\n',
        "continue_len_guard_composite_literal": '    for _, line := range lines {\n        fields := strings.Fields(line)\n        if len(fields) < 5 {\n            continue\n        }\n        entries = append(entries, record{path: fields[2], latency: fields[4]})\n    }\n    return ""\n',
    }
    for name, body in bodies.items():
        assert not [i for i in _detect_safety_issues(template % body, "go") if "positive literal index" in i.message], name

    non_exiting_guard = '    parts := strings.Split(path, "/")\n    if len(parts) < 4 {\n        println("short")\n    }\n    return parts[3]\n'
    other_variable_guard = '    parts := strings.Split(path, "/")\n    if len(other) < 4 {\n        return ""\n    }\n    return parts[3]\n'
    insufficient_guard = '    parts := strings.Split(path, "/")\n    if len(parts) < 2 {\n        return ""\n    }\n    return parts[3]\n'
    guard_body_use = '    parts := strings.Split(path, "/")\n    if len(parts) < 2 {\n        return parts[1]\n    }\n    return ""\n'
    nondominant_guard = '    parts := strings.Split(path, "/")\n    if cond {\n        if len(parts) < 2 {\n            return ""\n        }\n    }\n    return parts[1]\n'
    outer_sibling_else = '    parts := strings.Split(path, "/")\n    if cond {\n        if len(parts) < 2 {\n            return ""\n        }\n    } else {\n        return parts[1]\n    }\n    return ""\n'
    switch_sibling = '    parts := strings.Split(path, "/")\n    switch kind {\n    case 1:\n        if len(parts) < 2 {\n            return ""\n        }\n    case 2:\n        return parts[1]\n    }\n    return ""\n'
    select_sibling = '    parts := strings.Split(path, "/")\n    select {\n    case <-ready:\n        if len(parts) < 2 {\n            return ""\n        }\n    default:\n        return parts[1]\n    }\n    return ""\n'
    for body in (non_exiting_guard, other_variable_guard, insufficient_guard, guard_body_use, nondominant_guard, outer_sibling_else, switch_sibling, select_sibling):
        assert [i for i in _detect_safety_issues(template % body, "go") if "positive literal index" in i.message]


def test_rust_split_positive_literal_index_is_medium_witness() -> None:
    whitespace_source = '''fn read_request() -> String {
    let parts: Vec<&str> = request_line.split_whitespace().collect();
    let method = parts[0].to_string();
    let target = parts[1].to_string();
    target
}
'''
    split_source = '''fn parse() -> String {
    let parts = line.split(':').collect::<Vec<_>>();
    parts[2].to_string()
}
'''
    inline_source = '''fn direct_part() -> String {
    line.split(':').collect::<Vec<_>>()[1].to_string()
}
'''
    for source, function_name in ((whitespace_source, "read_request"), (split_source, "parse"), (inline_source, "direct_part")):
        issues = [i for i in _detect_safety_issues(source, "rust") if "positive literal index" in i.message]
        assert len(issues) == 1
        assert issues[0].function_name == function_name
        assert issues[0].confidence == "medium"
        assert "parts" not in issues[0].message
        assert "request_line" not in issues[0].message
        assert "line" not in issues[0].message
        assert "`1`" not in issues[0].message
        assert not issues[0].counterexample


def test_rust_split_index_negative_controls() -> None:
    template = '''fn f() -> String {
%s
}
'''
    bodies = {
        "zero_index": '    let parts: Vec<&str> = line.split(\',\').collect();\n    parts[0].to_string()\n',
        "computed_index": '    let parts: Vec<&str> = line.split(\',\').collect();\n    parts[0 + 1].to_string()\n',
        "slice": '    let parts: Vec<&str> = line.split(\',\').collect();\n    parts[1..].join(",")\n',
        "fixed_literal": '    let parts = vec!["a", "b"];\n    parts[1].to_string()\n',
        "non_split_receiver": '    let parts: Vec<&str> = line.split_terminator(\',\').collect();\n    parts[1].to_string()\n',
        "not_vec_collect": '    let parts = line.split(\',\').collect();\n    parts[1].to_string()\n',
        "vecdeque_annotation": '    let parts: VecDeque<&str> = line.split(\',\').collect();\n    parts[1].to_string()\n',
        "custom_annotation": '    let parts: Parts = line.split(\',\').collect();\n    parts[1].to_string()\n',
        "reassigned": '    let parts: Vec<&str> = line.split(\',\').collect();\n    let parts = line.split(\',\').collect::<Vec<_>>();\n    parts[1].to_string()\n',
        "exiting_len_guard": '    let parts: Vec<&str> = line.split(\',\').collect();\n    if parts.len() < 2 {\n        return String::new();\n    }\n    parts[1].to_string()\n',
        "nested_after_len_guard": '    let parts: Vec<&str> = line.split(\',\').collect();\n    if parts.len() < 2 {\n        return String::new();\n    }\n    if ok {\n        return parts[1].to_string();\n    }\n    String::new()\n',
        "own_else_len_guard": '    let parts: Vec<&str> = line.split(\',\').collect();\n    if parts.len() < 2 {\n        return String::new();\n    } else {\n        return parts[1].to_string();\n    }\n    String::new()\n',
        "same_arm_len_guard": '    let parts: Vec<&str> = line.split(\',\').collect();\n    match kind {\n        1 => {\n            if parts.len() < 2 {\n                return String::new();\n            }\n            return parts[1].to_string();\n        }\n        _ => String::new(),\n    }\n',
    }
    for name, body in bodies.items():
        assert not [i for i in _detect_safety_issues(template % body, "rust") if "positive literal index" in i.message], name

    non_exiting_guard = '    let parts: Vec<&str> = line.split(\',\').collect();\n    if parts.len() < 2 {\n        println!("short");\n    }\n    parts[1].to_string()\n'
    other_variable_guard = '    let parts: Vec<&str> = line.split(\',\').collect();\n    if other.len() < 2 {\n        return String::new();\n    }\n    parts[1].to_string()\n'
    insufficient_guard = '    let parts: Vec<&str> = line.split(\',\').collect();\n    if parts.len() < 2 {\n        return String::new();\n    }\n    parts[2].to_string()\n'
    guard_body_use = '    let parts: Vec<&str> = line.split(\',\').collect();\n    if parts.len() < 2 {\n        return parts[1].to_string();\n    }\n    String::new()\n'
    nondominant_guard = '    let parts: Vec<&str> = line.split(\',\').collect();\n    if cond {\n        if parts.len() < 2 {\n            return String::new();\n        }\n    }\n    parts[1].to_string()\n'
    outer_sibling_else = '    let parts: Vec<&str> = line.split(\',\').collect();\n    if cond {\n        if parts.len() < 2 {\n            return String::new();\n        }\n    } else {\n        return parts[1].to_string();\n    }\n    String::new()\n'
    match_sibling = '    let parts: Vec<&str> = line.split(\',\').collect();\n    match kind {\n        1 => {\n            if parts.len() < 2 {\n                return String::new();\n            }\n        }\n        2 => parts[1].to_string(),\n        _ => String::new(),\n    }\n'
    for body in (non_exiting_guard, other_variable_guard, insufficient_guard, guard_body_use, nondominant_guard, outer_sibling_else, match_sibling):
        assert [i for i in _detect_safety_issues(template % body, "rust") if "positive literal index" in i.message]

    continue_guard = '    for line in lines {\n        let parts: Vec<&str> = line.split(\',\').collect();\n        if parts.len() < 2 {\n            continue;\n        }\n        return parts[1].to_string();\n    }\n    String::new()\n'
    assert not [i for i in _detect_safety_issues(template % continue_guard, "rust") if "positive literal index" in i.message]


def test_split_index_fixed_specimen_shapes_are_negative_controls() -> None:
    python_fixed = '''
def subcategory(label: str) -> str:
    _, sep, rest = label.partition(":")
    return rest if sep else label
'''
    go_fixed = '''package main
func itemHandler() string {
    sku := strings.TrimPrefix(path, "/items/")
    if sku == "" || sku == path || strings.Contains(sku, "/") {
        return ""
    }
    return sku
}
'''
    rust_fixed = '''fn read_request() -> Result<String, String> {
    let parts: Vec<&str> = request_line.split_whitespace().collect();
    if parts.len() < 2 {
        return Err("malformed".into());
    }
    let target = parts[1].to_string();
    Ok(target)
}
'''
    assert not [i for i in _detect_safety_issues(python_fixed, "python") if "positive literal index" in i.message]
    assert not [i for i in _detect_safety_issues(go_fixed, "go") if "positive literal index" in i.message]
    assert not [i for i in _detect_safety_issues(rust_fixed, "rust") if "positive literal index" in i.message]


def test_split_index_medium_witnesses_reach_verifier_errors_without_index_details() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    cases = [
        ("python", 'def subcategory(label):\n    return label.split(":")[1]\n', ("label", "1")),
        ("go", 'package main\nfunc itemHandler() string {\n    pathParts := strings.Split("/"+path, "/")\n    return pathParts[3]\n}\n', ("pathParts", "path", "3")),
        ("rust", 'fn read_request() -> String {\n    let parts: Vec<&str> = request_line.split_whitespace().collect();\n    parts[1].to_string()\n}\n', ("parts", "request_line", "1")),
    ]
    for language, source, forbidden in cases:
        result = ForeignCodeVerifier(mumei_client=mumei).verify(source, language)
        hits = [error for error in result["errors"] if "positive literal index" in error]
        assert len(hits) == 1, (language, result["errors"])
        from agent.audit_findings import _violation_confidence
        assert _violation_confidence(hits[0]) == "medium"
        for value in forbidden:
            assert value not in hits[0]


def test_split_index_guard_close_matches_balanced_brace_position() -> None:
    from agent.strategies.foreign_code_strategy_helpers import (
        _balanced_brace_body,
        _control_depths,
    )

    guard = 'if len(parts) < 2 {\n    if ok {\n        return ""\n    }\n    return ""\n}\n'
    opening = guard.index("{")
    block = _balanced_brace_body(guard, opening)
    close_pos = opening + 1 + len(block)
    assert guard[close_pos] == "}"
    assert close_pos == len(guard) - 2
    depths = _control_depths(guard)
    assert depths[close_pos + 1] == depths[guard.index("if")]


def test_split_index_guard_body_with_nested_braces_still_dominates_later_use() -> None:
    go_nested_guard = '    parts := strings.Split(path, "/")\n    if len(parts) < 2 {\n        if ok {\n            return ""\n        }\n        return ""\n    }\n    return parts[1]\n'
    rust_nested_guard = '    let parts: Vec<&str> = line.split(\',\').collect();\n    if parts.len() < 2 {\n        if ok {\n            return String::new();\n        }\n        return String::new();\n    }\n    parts[1].to_string()\n'
    for language, body in (("go", go_nested_guard), ("rust", rust_nested_guard)):
        hits = [i for i in _detect_safety_issues(body, language) if "positive literal index" in i.message]
        assert not hits, (language, hits)


def test_solidity_unchecked_arithmetic_positive_controls() -> None:
    transfer_from = '''
pragma solidity ^0.8.0;
contract VaultToken {
    mapping(address => mapping(address => uint256)) allowance;
    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        unchecked {
            allowance[from][msg.sender] -= amount;
        }
        return true;
    }
}
'''
    init = '''
pragma solidity ^0.8.0;
contract EnglishAuction {
    uint64 public endTime;
    function init(uint64 duration_) external {
        unchecked {
            endTime = uint64(block.timestamp + duration_);
        }
    }
}
'''
    earned = '''
pragma solidity ^0.8.0;
contract StakingRewards {
    mapping(address => uint256) userRewardPerTokenPaid;
    function rewardPerToken() public view returns (uint256) { return 0; }
    function earned(address account) public view returns (uint256) {
        uint256 rpt;
        unchecked {
            rpt = rewardPerToken() - userRewardPerTokenPaid[account];
        }
        return rpt;
    }
}
'''
    for source, function_name in ((transfer_from, "transferFrom"), (init, "init"), (earned, "earned")):
        hits = [i for i in _detect_safety_issues(source, "solidity") if "unchecked arithmetic bounds invariant" in i.message]
        assert len(hits) == 1, (function_name, hits)
        assert hits[0].function_name == function_name
        assert hits[0].confidence == "medium"
        assert not hits[0].counterexample


def test_solidity_unchecked_arithmetic_negative_controls() -> None:
    fixed_transfer_from = '''
pragma solidity ^0.8.0;
contract VaultToken {
    mapping(address => mapping(address => uint256)) allowance;
    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        uint256 allowed = allowance[from][msg.sender];
        require(allowed >= amount, "insufficient allowance");
        allowance[from][msg.sender] = allowed - amount;
        return true;
    }
}
'''
    increment_only = '''
pragma solidity ^0.8.0;
contract Loop {
    function sum(uint256 n) external pure returns (uint256) {
        uint256 total;
        for (uint256 i = 0; i < n; ) {
            total += i;
            unchecked { ++i; }
        }
        return total;
    }
    function dec(uint256 n) external pure {
        unchecked { --n; }
    }
}
'''
    no_arithmetic = '''
pragma solidity ^0.8.0;
contract Store {
    mapping(address => uint256) bal;
    function put(uint256 x) external {
        unchecked {
            bal[msg.sender] = x;
        }
    }
}
'''
    checked_arithmetic = '''
pragma solidity ^0.8.0;
contract Math {
    function sub(uint256 a, uint256 b) external pure returns (uint256) {
        return a - b + 1;
    }
}
'''
    require_guarded_subtraction = '''
pragma solidity ^0.8.0;
contract Vault {
    function sub(uint256 a, uint256 b) external pure returns (uint256) {
        require(a >= b);
        unchecked { return a - b; }
    }
}
'''
    require_guarded_compound = '''
pragma solidity ^0.8.0;
contract Vault {
    function sub(uint256 a, uint256 b) external pure returns (uint256) {
        require(a >= b);
        unchecked { a -= b; }
        return a;
    }
}
'''
    require_guarded_addition = '''
pragma solidity ^0.8.0;
contract Vault {
    function add(uint256 a, uint256 b) external pure returns (uint256) {
        require(a <= type(uint256).max - b);
        unchecked { return a + b; }
    }
}
'''
    for name, source in (("fixed_transfer_from", fixed_transfer_from), ("increment_only", increment_only), ("no_arithmetic", no_arithmetic), ("checked_arithmetic", checked_arithmetic), ("require_guarded_subtraction", require_guarded_subtraction), ("require_guarded_compound", require_guarded_compound), ("require_guarded_addition", require_guarded_addition)):
        assert not [i for i in _detect_safety_issues(source, "solidity") if "unchecked arithmetic bounds invariant" in i.message], name

    nondominant_require_addition = '''
pragma solidity ^0.8.0;
contract Vault {
    function add(uint256 a, uint256 b, bool ok) external pure returns (uint256) {
        if (ok) {
            require(a <= type(uint256).max - b);
        }
        unchecked { return a + b; }
    }
}
'''
    assert [i for i in _detect_safety_issues(nondominant_require_addition, "solidity") if "unchecked arithmetic bounds invariant" in i.message]


def test_solidity_unchecked_arithmetic_message_redacts_operands() -> None:
    source = '''
pragma solidity ^0.8.0;
contract VaultToken {
    mapping(address => mapping(address => uint256)) allowance;
    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        unchecked {
            allowance[from][msg.sender] -= amount;
        }
        return true;
    }
}
'''
    hits = [i for i in _detect_safety_issues(source, "solidity") if "unchecked arithmetic bounds invariant" in i.message]
    assert len(hits) == 1
    for forbidden in ("allowance", "amount", "from", "msg.sender", "-=", "without a bounds invariant"):
        assert forbidden not in hits[0].message


def test_constants_only_python_with_credential_omits_extraction_artifact() -> None:
    """Constants-only sources must not emit the extraction artifact even when a
    real safety issue keeps the verdict fail-closed."""
    source = 'ADMIN_TOKEN = "exp-admin-7f3d92a1"\nDEFAULT_DB = "expenses.db"\n'
    result = ForeignCodeVerifier(mumei_bin="mumei").verify(source, "python")
    assert result["success"] is False
    assert not any("No function signatures were extracted" in e for e in result["errors"])
    assert any("hardcoded credential" in e for e in result["errors"])


def test_extraction_failure_with_real_functions_stays_fail_closed(monkeypatch) -> None:
    """When parsing finds function declarations but extraction still yields no
    specs, the extraction error must remain."""
    verifier = ForeignCodeVerifier(mumei_bin="mumei")
    monkeypatch.setattr(verifier.extractor, "extract", lambda *a, **k: [])
    result = verifier.verify("def mean(a, b):\n    return (a + b) / 2\n", "python")
    assert result["success"] is False
    assert "No function signatures were extracted." in result["errors"]


def test_python_immediate_attribute_membership_suppresses_index_finding() -> None:
    source = (
        "class R:\n"
        "    def f(self, group):\n"
        "        if group in self.cache:\n"
        "            return self.cache[group]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert not any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_non_immediate_attribute_membership_still_flags() -> None:
    source = (
        "class R:\n"
        "    def f(self, group):\n"
        "        if group in self.cache:\n"
        "            pass\n"
        "            return self.cache[group]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("self.cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_mismatched_attribute_paths_still_flag() -> None:
    source = (
        "class R:\n"
        "    def f(self, group):\n"
        "        if group in self.a:\n"
        "            return self.b[group]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("self.b" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_negative_exit_guard_does_not_extend_to_attributes() -> None:
    source = (
        "class R:\n"
        "    def f(self, group):\n"
        "        if group not in self.cache:\n"
        "            raise KeyError(group)\n"
        "        return self.cache[group]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("self.cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_simple_name_membership_still_suppresses() -> None:
    source = "def f(env, key):\n    if key in env:\n        return env[key]\n"
    issues = _detect_python_safety_issues(source)
    assert not any("env" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_mismatched_index_still_flags_with_attribute_container() -> None:
    source = (
        "class R:\n"
        "    def f(self, group, other):\n"
        "        if group in self.cache:\n"
        "            return self.cache[other]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("self.cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_attribute_index_finding_text_is_dotted() -> None:
    # One-time wording/fingerprint change: unsuppressed attribute-shaped index
    # findings now report the full dotted path instead of the bare leaf name.
    source = (
        "class R:\n"
        "    def f(self, group):\n"
        "        return self.cache[group]\n"
    )
    issues = _detect_python_safety_issues(source)
    messages = [str(getattr(issue, "message", "")) for issue in issues]
    assert any("self.cache[group]" in message for message in messages)


def test_python_populate_on_miss_suppresses_index_finding() -> None:
    source = (
        "class R:\n"
        "    def f(self, group):\n"
        "        if group not in self.cache:\n"
        "            self.cache[group] = 1\n"
        "        return self.cache[group]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert not any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_on_miss_simple_names_suppresses() -> None:
    source = (
        "def f(cache, key):\n"
        "    if key not in cache:\n"
        "        cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert not any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_write_not_last_still_flags() -> None:
    source = (
        "def f(cache, key):\n"
        "    if key not in cache:\n"
        "        cache[key] = 1\n"
        "        print(cache)\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_key_mismatch_still_flags() -> None:
    source = (
        "def f(cache, key, other):\n"
        "    if key not in cache:\n"
        "        cache[other] = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_container_mismatch_still_flags() -> None:
    source = (
        "class R:\n"
        "    def f(self, key):\n"
        "        if key not in self.a:\n"
        "            self.b[key] = 1\n"
        "        return self.a[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("self.a" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_read_not_immediate_still_flags() -> None:
    source = (
        "def f(cache, key):\n"
        "    if key not in cache:\n"
        "        cache[key] = 1\n"
        "    x = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_without_write_still_flags() -> None:
    source = (
        "def f(cache, key):\n"
        "    if key not in cache:\n"
        "        pass\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_conditional_write_still_flags() -> None:
    source = (
        "def f(cache, key, cond):\n"
        "    if key not in cache:\n"
        "        if cond:\n"
        "            cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_multi_target_write_still_flags() -> None:
    source = (
        "def f(cache, key):\n"
        "    if key not in cache:\n"
        "        a = cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_with_else_clause_still_flags() -> None:
    # An else clause runs when the key was already present and could remove or
    # mutate it, so the pattern is not a guard.
    source = (
        "def f(cache, key):\n"
        "    if key not in cache:\n"
        "        cache[key] = 1\n"
        "    else:\n"
        "        pass\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_key_rebinding_still_flags() -> None:
    # Strengthened negative control: rebinding the key inside the body diverges
    # the membership test binding from the write/read binding.
    source = (
        "def f(cache, key, transform):\n"
        "    if key not in cache:\n"
        "        key = transform(key)\n"
        "        cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_populate_loop_in_body_still_suppresses() -> None:
    # break/continue inside a loop cannot skip the trailing top-level write, so
    # the guard still holds without any loop control-flow analysis.
    source = (
        "def f(cache, key, items):\n"
        "    if key not in cache:\n"
        "        for it in items:\n"
        "            if it:\n"
        "                break\n"
        "        cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert not any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_eafp_try_except_reclassifies_index_noise() -> None:
    source = (
        "def f(env, key):\n"
        "    try:\n"
        "        return env[key]\n"
        "    except KeyError:\n"
        "        raise ValueError(key)\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "env" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_eafp_exception_flow"
    assert issues[0].confidence == "low"
    assert issues[0].line == 3


def test_python_eafp_handler_matrix() -> None:
    handled = {
        "tuple": "except (KeyError, IndexError):",
        "attribute": "except builtins.KeyError:",
        "index": "except IndexError:",
        "attribute_error": "except AttributeError:",
    }
    for name, handler in handled.items():
        source = (
            "def f(env, key):\n"
            "    try:\n"
            "        return env[key]\n"
            f"    {handler}\n"
            "        return None\n"
        )
        issues = [issue for issue in _detect_python_safety_issues(source) if "env" in issue.message]
        assert len(issues) == 1, name
        assert issues[0].handled_pattern == "python_eafp_exception_flow", name


def test_python_eafp_unprotected_regions_remain_defects() -> None:
    cases = {
        "else": "def f(env, key):\n    try:\n        pass\n    except KeyError:\n        pass\n    else:\n        return env[key]\n",
        "finally": "def f(env, key):\n    try:\n        pass\n    except KeyError:\n        pass\n    finally:\n        return env[key]\n",
        "handler": "def f(env, key):\n    try:\n        pass\n    except KeyError:\n        return env[key]\n",
        "wrong_exception": "def f(env, key):\n    try:\n        return env[key]\n    except TypeError:\n        return None\n",
        "nested_function": "def f(env, key):\n    try:\n        def inner():\n            return env[key]\n    except KeyError:\n        pass\n    return inner()\n",
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "env" in issue.message]
        assert issues, name
        assert all(issue.handled_pattern is None for issue in issues), name


def test_python_eafp_non_index_issue_not_reclassified() -> None:
    source = (
        "def f(x, y):\n"
        "    try:\n"
        "        return x / y\n"
        "    except IndexError:\n"
        "        return 0\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "divide" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern is None


def test_python_eafp_split_result_reclassified() -> None:
    source = (
        "def name_from_string(s):\n"
        "    try:\n"
        "        return s.split(' ')[3]\n"
        "    except IndexError:\n"
        "        raise ValueError('Malformed timezone string.')\n"
    )
    issues = _python_split_index_issues(source)
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_eafp_exception_flow"
    assert issues[0].confidence == "low"


def test_python_eafp_split_mixed_unhandled_use_remains_defect() -> None:
    source = (
        "def f(s):\n"
        "    try:\n"
        "        first = s.split('/')[1]\n"
        "    except IndexError:\n"
        "        first = ''\n"
        "    return s.split('/')[2]\n"
    )
    issues = _python_split_index_issues(source)
    assert len(issues) == 1
    assert issues[0].handled_pattern is None
    assert issues[0].confidence == "medium"


def test_foreign_verifier_eafp_noise_is_report_only_coverage_row() -> None:
    source = (
        "def _lookup_environment(environment, key):\n"
        "    try:\n"
        "        return environment[key]\n"
        "    except KeyError:\n"
        "        raise ValueError(key)\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["success"] is True
    assert result["errors"] == []
    rows = result["coverage_limitations"]
    assert len(rows) == 3
    generic, dynamic, handled = rows
    assert generic["pattern"] == "python_eafp_exception_flow"
    assert generic["line"] == 2
    assert "exception paths are outside" in generic["detail"]
    assert dynamic["pattern"] == "python_mapping_dynamic_keys"
    assert dynamic["line"] == 3
    assert handled["pattern"] == "python_eafp_exception_flow"
    assert handled["line"] == 3
    assert "reclassified as handled-pattern coverage evidence" in handled["detail"]
    from agent.audit_findings import _coverage_row_valid

    assert all(_coverage_row_valid(row) for row in rows)


def test_foreign_verifier_eafp_wrong_exception_stays_defect() -> None:
    source = (
        "def f(environment, key):\n"
        "    try:\n"
        "        return environment[key]\n"
        "    except TypeError:\n"
        "        return None\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["success"] is False
    assert any("without a bounds contract" in error for error in result["errors"])
    rows = result["coverage_limitations"]
    assert [row["pattern"] for row in rows] == [
        "python_eafp_exception_flow",
        "python_mapping_dynamic_keys",
    ]
    assert rows[0]["line"] == 2
    assert rows[1]["line"] == 3


def test_python_populate_container_base_rebinding_still_flags() -> None:
    source = (
        "class R:\n"
        "    def f(self, key):\n"
        "        if key not in self.cache:\n"
        "            self = type(self)()\n"
        "            self.cache[key] = 1\n"
        "        return self.cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert any("cache" in str(getattr(issue, "message", "")) for issue in issues)


def test_python_count_guard_suppresses_split_index() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_guard_suppresses_try_nested_use() -> None:
    # Real-world requests shape: use nested in try inside the guard body.
    source = (
        "def is_valid_cidr(string_network):\n"
        "    if string_network.count(\"/\") == 1:\n"
        "        try:\n"
        "            mask = int(string_network.split(\"/\")[1])\n"
        "        except ValueError:\n"
        "            return False\n"
        "    return True\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_guard_index_beyond_count_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        return s.split(\"/\")[2]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_separator_mismatch_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\":\") == 1:\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_receiver_mismatch_still_flags() -> None:
    source = (
        "def f(s, t):\n"
        "    if t.count(\"/\") == 1:\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_variable_comparison_still_flags() -> None:
    source = (
        "def f(s, n):\n"
        "    if s.count(\"/\") == n:\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_not_equal_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") != 1:\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_maxsplit_suppresses_in_bounds_index() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        return s.split(\"/\", 1)[1]\n"
        "    return \"\"\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_guard_maxsplit_zero_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        return s.split(\"/\", 0)[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_negative_maxsplit_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 2:\n"
        "        return s.split(\"/\", -1)[2]\n"
        "    return \"\"\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_guard_keyword_maxsplit_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        return s.split(\"/\", maxsplit=1)[1]\n"
        "    return \"\"\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_guard_literal_maxsplit_beyond_bound_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 2:\n"
        "        return s.split(\"/\", 1)[2]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_not_in_exit_guard_parse_wheel_shape() -> None:
    # packaging.utils.parse_wheel_filename shape: exactly four or five dashes,
    # then split with ``dashes - 2`` as maxsplit. The minimum count proves
    # indexes 1 and 2 in bounds.
    source = (
        "def parse_wheel_filename(filename):\n"
        "    filename = filename[:-4]\n"
        "    dashes = filename.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise InvalidWheelFilename()\n"
        "    parts = filename.split(\"-\", dashes - 2)\n"
        "    version = Version(parts[1])\n"
        "    if dashes == 5:\n"
        "        build_part = parts[2]\n"
        "    tag_str = parts[-1]\n"
        "    return version, tag_str\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_alias_maxsplit_direct_subscript_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes - 2)[2]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_alias_maxsplit_beyond_minimum_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes - 2)[3]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_not_equal_exit_guard_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes != 4:\n"
        "        raise ValueError()\n"
        "    parts = s.split(\"-\", dashes - 2)\n"
        "    return parts[2]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_alias_positive_in_guard_suppresses_in_body() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes in (4, 5):\n"
        "        parts = s.split(\"-\", dashes - 2)\n"
        "        return parts[2]\n"
        "    return \"\"\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_alias_not_in_body_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        parts = s.split(\"-\", dashes - 2)\n"
        "        return parts[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_no_guard_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_wrong_separator_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"/\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_wrong_receiver_still_flags() -> None:
    source = (
        "def f(s, t):\n"
        "    dashes = t.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_reassigned_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    dashes = 4\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_receiver_reassigned_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    s = s.strip()\n"
        "    return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_unknown_maxsplit_expression_still_flags() -> None:
    source = (
        "def f(s, offset):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes - offset)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_add_expression_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes + 1)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_nonexit_negative_guard_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        print(dashes)\n"
        "    return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_negative_guard_else_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        return \"\"\n"
        "    else:\n"
        "        return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_alias_keyword_maxsplit_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", maxsplit=dashes - 2)[2]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_alias_loop_rebinding_still_flags() -> None:
    source = (
        "def f(s, values):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    for dashes in values:\n"
        "        pass\n"
        "    return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_walrus_rebinding_still_flags() -> None:
    source = (
        "def f(s, values):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    if (dashes := 3):\n"
        "        pass\n"
        "    return s.split(\"-\", dashes - 2)[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_alias_as_maxsplit_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes)[1]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_direct_count_not_in_exit_guard_suppresses() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") not in (1, 2):\n"
        "        raise ValueError()\n"
        "    return s.split(\"/\", 1)[1]\n"
    )
    assert _python_split_index_issues(source) == []


def test_foreign_verifier_parse_wheel_count_maxsplit_no_defect() -> None:
    source = (
        "def parse_wheel_filename(filename):\n"
        "    filename = filename[:-4]\n"
        "    dashes = filename.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise InvalidWheelFilename()\n"
        "    parts = filename.split(\"-\", dashes - 2)\n"
        "    version = Version(parts[1])\n"
        "    if dashes == 5:\n"
        "        build_part = parts[2]\n"
        "    return version\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["success"] is True
    assert result["errors"] == []


def test_foreign_verifier_count_maxsplit_beyond_bound_stays_defect() -> None:
    source = (
        "def f(s):\n"
        "    dashes = s.count(\"-\")\n"
        "    if dashes not in (4, 5):\n"
        "        raise ValueError()\n"
        "    return s.split(\"-\", dashes - 2)[3]\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["success"] is False
    assert any("positive literal index" in error for error in result["errors"])


def test_python_count_guard_rebinding_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        s = transform(s)\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_use_outside_body_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        pass\n"
        "    return s.split(\"/\")[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_use_in_else_branch_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1:\n"
        "        pass\n"
        "    else:\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_boolop_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 1 and len(s) > 1:\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_reversed_comparison_still_flags() -> None:
    source = (
        "def f(s):\n"
        "    if 1 == s.count(\"/\"):\n"
        "        return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_dotted_receiver_suppresses() -> None:
    source = (
        "def f(self):\n"
        "    if self.text.count(\"/\") == 1:\n"
        "        return self.text.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_count_guard_zero_index_allowed() -> None:
    source = (
        "def f(s):\n"
        "    if s.count(\"/\") == 2:\n"
        "        return s.split(\"/\")[2]\n"
        "    return \"\"\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_unguarded_split_positive_control() -> None:
    source = (
        "def f(s):\n"
        "    return s.split(\"/\")[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_count_guard_walrus_rebinding_still_flags() -> None:
    source = (
        "def f(s, transform):\n"
        "    if s.count(\"/\") == 1:\n"
        "        if (s := transform(s)):\n"
        "            return s.split(\"/\")[1]\n"
        "    return \"\"\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_string_literal_division_not_flagged() -> None:
    source = (
        "def get_app_dir(app_name):\n"
        "    if sys.platform == 'darwin':\n"
        "        return os.path.join(os.path.expanduser('~/Library/Application Support'), app_name)\n"
        "    return ''\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_string_literal_subscript_not_flagged() -> None:
    source = (
        "def shell_complete(self, ctx, incomplete):\n"
        "    if ctx:\n"
        "        return t.cast('list[CompletionItem]', results)\n"
        "    return []\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_real_division_still_flagged() -> None:
    source = "def f(x, y):\n    return x / y\n"
    assert any("divide" in i.message for i in _detect_python_safety_issues(source))


def test_python_real_index_still_flagged() -> None:
    source = "def f(c, i):\n    return c[i]\n"
    assert any("index" in i.message for i in _detect_python_safety_issues(source))


def test_python_fstring_expression_division_still_flagged() -> None:
    source = 'def f(a, b):\n    return f"{a/b}"\n'
    assert any("divide" in i.message for i in _detect_python_safety_issues(source))


def test_python_fstring_literal_text_not_flagged() -> None:
    source = 'def f(a):\n    return f"ratio a/b is {a}"\n'
    assert _detect_python_safety_issues(source) == []


def test_python_unicode_raw_triple_strings_not_flagged() -> None:
    source = (
        'def f(p):\n'
        '    s = r"""x/y/z"""\n'
        '    t = "uni/y"\n'
        '    u = b"bytes/x"\n'
        '    return os.path.join(p, "a/b")\n'
    )
    assert _detect_python_safety_issues(source) == []


def test_python_docstring_division_not_flagged() -> None:
    source = (
        'def f(x):\n'
        '    """Computes a/b ratios."""\n'
        '    return x\n'
    )
    assert _detect_python_safety_issues(source) == []


def test_python_concatenated_string_not_flagged() -> None:
    source = 'def f(p):\n    return p + "a/" "b/c"\n'
    assert _detect_python_safety_issues(source) == []


def test_python_boolop_and_membership_suppresses() -> None:
    source = (
        "def f(color):\n"
        "    if isinstance(color, str) and color in _ansi_colors:\n"
        "        return str(_ansi_colors[color])\n"
        "    return ''\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_boolop_or_membership_still_flags() -> None:
    source = (
        "def f(color):\n"
        "    if color is None or color in _ansi_colors:\n"
        "        return str(_ansi_colors[color])\n"
        "    return ''\n"
    )
    assert len(_detect_python_safety_issues(source)) == 1


def test_python_boolop_and_mismatched_container_still_flags() -> None:
    source = (
        "def f(color):\n"
        "    if isinstance(color, str) and color in _ansi_colors:\n"
        "        return str(other[color])\n"
        "    return ''\n"
    )
    assert len(_detect_python_safety_issues(source)) == 1


def test_python_boolop_and_mismatched_index_still_flags() -> None:
    source = (
        "def f(color, key):\n"
        "    if isinstance(color, str) and color in _ansi_colors:\n"
        "        return str(_ansi_colors[key])\n"
        "    return ''\n"
    )
    assert len(_detect_python_safety_issues(source)) == 1


def test_python_boolop_and_dotted_immediate_suppresses() -> None:
    source = (
        "def f(self, key):\n"
        "    if isinstance(key, str) and key in self.cache:\n"
        "        return self.cache[key]\n"
        "    return ''\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_boolop_and_dotted_nonimmediate_still_flags() -> None:
    source = (
        "def f(self, key):\n"
        "    if isinstance(key, str) and key in self.cache:\n"
        "        x = 1\n"
        "        return self.cache[key]\n"
        "    return ''\n"
    )
    assert len(_detect_python_safety_issues(source)) == 1


def test_python_boolop_nested_and_membership_suppresses() -> None:
    source = (
        "def f(color):\n"
        "    if isinstance(color, str) and len(color) > 0 and color in _ansi_colors:\n"
        "        return str(_ansi_colors[color])\n"
        "    return ''\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_boolop_or_inside_and_membership_suppresses() -> None:
    # (a or b) and c in C: the membership operand itself is a direct And
    # operand and holds when the body runs.
    source = (
        "def f(color, strict):\n"
        "    if (strict or color) and color in _ansi_colors:\n"
        "        return str(_ansi_colors[color])\n"
        "    return ''\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_boolop_membership_in_else_still_flags() -> None:
    source = (
        "def f(color):\n"
        "    if isinstance(color, str) and color in _ansi_colors:\n"
        "        pass\n"
        "    else:\n"
        "        return str(_ansi_colors[color])\n"
        "    return ''\n"
    )
    assert len(_detect_python_safety_issues(source)) == 1


def test_python_boolop_or_len_guard_suppresses_in_test() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) < 2 or not parts[1]:\n"
        "        raise SystemError('x')\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_boolop_or_exit_guard_covers_fallthrough() -> None:
    # packaging _generic_abi shape: exiting or-test means every operand was
    # falsy on the fall-through, so len(parts) >= 2 holds after the block.
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) < 2 or not parts[1]:\n"
        "        raise SystemError('x')\n"
        "    abi = 'cp' + parts[1]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_boolop_or_exit_guard_nonexit_body_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) < 2 or not parts[1]:\n"
        "        pass\n"
        "    abi = 'cp' + parts[1]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_or_exit_guard_index_beyond_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) < 2 or not parts[1]:\n"
        "        raise SystemError('x')\n"
        "    abi = 'cp' + parts[2]\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_reversed_operand_order_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if not parts[1] or len(parts) < 2:\n"
        "        raise SystemError('x')\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_or_good_direction_comparison_still_flags() -> None:
    # len(parts) >= 2 being falsy means len < 2: no guarantee for later operands.
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) >= 2 or not parts[1]:\n"
        "        raise SystemError('x')\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_receiver_mismatch_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    other = t.split('-')\n"
        "    if len(parts) < 2 or not other[1]:\n"
        "        raise SystemError('x')\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_and_len_guard_suppresses_in_test() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) >= 2 and parts[1]:\n"
        "        pass\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_boolop_and_index_beyond_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) > 1 and parts[2]:\n"
        "        pass\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_walrus_rebinding_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) < 2 or (parts := x) or not parts[1]:\n"
        "        raise SystemError('x')\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_variable_bound_still_flags() -> None:
    source = (
        "def f(n):\n"
        "    parts = s.split('-')\n"
        "    if len(parts) < n or not parts[1]:\n"
        "        raise SystemError('x')\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_nested_boolop_conservative_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if (a or len(parts) < 2) or not parts[1]:\n"
        "        raise SystemError('x')\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_boolop_reversed_comparison_still_flags() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if 2 > len(parts) or not parts[1]:\n"
        "        raise SystemError('x')\n"
    )
    assert len(_python_split_index_issues(source)) == 1


def test_python_separated_two_statement_len_guard_unchanged() -> None:
    source = (
        "def f():\n"
        "    parts = s.split('-')\n"
        "    if len(parts) < 2:\n"
        "        raise SystemError('x')\n"
        "    if not parts[1]:\n"
        "        raise SystemError('y')\n"
        "    abi = parts[1]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_nested_function_guarded_return_not_double_scanned() -> None:
    source = (
        "def outer(fobj):\n"
        "    def inner(key):\n"
        "        if key in d:\n"
        "            return d[key]\n"
        "        return None\n"
        "    return inner\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_nested_populate_on_miss_not_double_scanned() -> None:
    source = (
        "def outer(fobj):\n"
        "    def get_abbr(idx):\n"
        "        if idx not in abbr_vals:\n"
        "            abbr_vals[idx] = compute()\n"
        "        return abbr_vals[idx]\n"
        "    return tuple(get_abbr(idx) for idx in abbrind)\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_nested_unguarded_return_flags_once_under_nested_name() -> None:
    source = (
        "def outer(fobj):\n"
        "    def inner(key):\n"
        "        return d[key]\n"
        "    return inner\n"
    )
    issues = _detect_python_safety_issues(source)
    assert len(issues) == 1
    assert issues[0].function_name == "inner"


def test_python_outer_unguarded_return_unchanged() -> None:
    source = "def outer(key):\n    return d[key]\n"
    issues = _detect_python_safety_issues(source)
    assert len(issues) == 1
    assert issues[0].function_name == "outer"


def test_python_nested_sentinel_not_double_reported() -> None:
    source = (
        "def outer(fobj):\n"
        "    def get_abbr(idx):\n"
        "        if idx not in abbr_vals:\n"
        "            span_end = abbr_chars.find(b'x', idx)\n"
        "            abbr_vals[idx] = abbr_chars[idx:span_end].decode()\n"
        "        return abbr_vals[idx]\n"
        "    return tuple(get_abbr(idx) for idx in abbrind)\n"
    )
    issues = [i for i in _detect_python_safety_issues(source) if "span_end" in i.message]
    assert len(issues) == 1
    assert issues[0].function_name == "get_abbr"


def test_python_outer_own_sentinel_still_detected() -> None:
    source = (
        "def outer(fobj):\n"
        "    span_end = fobj.find(b'x', 0)\n"
        "    return fobj[0:span_end]\n"
    )
    issues = [i for i in _detect_python_safety_issues(source) if "span_end" in i.message]
    assert len(issues) == 1
    assert issues[0].function_name == "outer"


def test_python_deep_nesting_guarded_not_flagged() -> None:
    source = (
        "def a():\n"
        "    def b():\n"
        "        def c(key):\n"
        "            if key in d:\n"
        "                return d[key]\n"
        "            return None\n"
        "        return c\n"
        "    return b\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_lambda_inside_own_return_still_scanned() -> None:
    source = (
        "def outer(key):\n"
        "    if key in d:\n"
        "        return lambda: d[key]\n"
        "    return None\n"
    )
    assert len(_detect_python_safety_issues(source)) == 1


def test_python_async_nested_guarded_not_double_scanned() -> None:
    source = (
        "def outer():\n"
        "    async def inner(key):\n"
        "        if key in d:\n"
        "            return d[key]\n"
        "        return None\n"
        "    return inner\n"
    )
    assert _detect_python_safety_issues(source) == []


def test_python_membership_split_guard_variable_shape_suppressed():
    # dateutil `_handle_BYWEEKDAY` shape: split assigned inside the membership
    # guard body, index exactly 1.
    source = (
        "def handle(value):\n"
        "    for wday in value.split(','):\n"
        "        if '(' in wday:\n"
        "            splt = wday.split('(')\n"
        "            n = int(splt[1][:-1])\n"
        "    return n\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_membership_split_guard_inline_suppressed():
    source = 'def f(w):\n    if "(" in w:\n        return w.split("(")[1]\n'
    assert _python_split_index_issues(source) == []


def test_python_membership_split_guard_index_two_fires():
    # `sep in recv` only guarantees two parts; index 2 is out of scope.
    source = 'def f(w):\n    if "(" in w:\n        splt = w.split("(")\n        return splt[2]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_sep_mismatch_fires():
    source = 'def f(w):\n    if "(" in w:\n        splt = w.split(")")\n        return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_receiver_mismatch_fires():
    source = 'def f(w, x):\n    if "(" in x:\n        splt = w.split("(")\n        return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_notin_fires():
    source = 'def f(w):\n    if "(" not in w:\n        splt = w.split("(")\n        return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_receiver_rebound_in_body_fires():
    source = 'def f(w):\n    if "(" in w:\n        w = w.strip()\n        splt = w.split("(")\n        return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_use_after_block_fires():
    source = 'def f(w):\n    splt = w.split("(")\n    if "(" in w:\n        pass\n    return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_inline_after_block_fires():
    source = 'def f(w):\n    if "(" in w:\n        pass\n    return w.split("(")[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_or_test_fires():
    source = 'def f(w):\n    if "(" in w or len(w) > 3:\n        splt = w.split("(")\n        return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_and_joined_suppressed():
    source = 'def f(w):\n    if isinstance(w, str) and "(" in w:\n        splt = w.split("(")\n        return splt[1]\n'
    assert _python_split_index_issues(source) == []


def test_python_membership_split_guard_maxsplit_fires():
    source = 'def f(w):\n    if "(" in w:\n        splt = w.split("(", 1)\n        return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_variable_sep_fires():
    source = 'def f(w, sep):\n    if sep in w:\n        splt = w.split(sep)\n        return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_membership_split_guard_nested_if_in_loop_suppressed():
    source = (
        "def f(value):\n"
        "    for w in value.split(','):\n"
        "        if len(w) > 0:\n"
        "            if '(' in w:\n"
        "                splt = w.split('(')\n"
        "                return splt[1]\n"
    )
    assert _python_split_index_issues(source) == []


def test_python_membership_split_guard_unguarded_positive_control():
    source = 'def f(w):\n    splt = w.split("(")\n    return splt[1]\n'
    assert len(_python_split_index_issues(source)) == 1


def test_python_divisor_requires_inferred_for_direct_param():
    specs = ForeignCodeExtractor().extract_python(
        "def split_cents(total, recipient_count):\n    return total // recipient_count\n"
    )
    assert specs[0].inferred_preconditions == ["recipient_count != 0"]


def test_python_divisor_requires_modulo_and_int_annotated():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a: int, b: int) -> int:\n    return a % b\n"
    )
    assert specs[0].inferred_preconditions == ["b != 0"]


def test_python_divisor_requires_variable_divisor_not_inferred():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a, b):\n    c = b\n    return a / c\n"
    )
    assert specs[0].inferred_preconditions == []


def test_python_divisor_requires_attribute_divisor_not_inferred():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a, o):\n    return a / o.b\n"
    )
    assert specs[0].inferred_preconditions == []


def test_python_divisor_requires_float_param_not_inferred():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a: int, b: float) -> float:\n    return a / b\n"
    )
    assert specs[0].inferred_preconditions == []


def test_python_divisor_requires_nested_function_not_inferred():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a, b):\n    def g():\n        return a / b\n    return a\n"
    )
    assert specs[0].inferred_preconditions == []


def test_python_divisor_requires_lambda_not_inferred():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a, b):\n    return lambda: a / b\n"
    )
    assert specs[0].inferred_preconditions == []


def test_python_divisor_requires_contradicting_marker_suppresses_inference():
    specs = ForeignCodeExtractor().extract_python(
        'def f(a, b):\n    """requires: b == 0 or whatever"""\n    return a / b\n'
    )
    assert specs[0].preconditions == ["b == 0 or whatever"]
    assert specs[0].inferred_preconditions == []


def test_python_divisor_requires_merges_with_marker_contracts():
    specs = ForeignCodeExtractor().extract_python(
        'def f(a, b):\n    """requires: a > 0"""\n    return a % b\n'
    )
    assert specs[0].preconditions == ["a > 0"]
    assert specs[0].inferred_preconditions == ["b != 0"]


def test_python_divisor_requires_single_clause_per_param():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a, b):\n    x = a / b\n    return a // b\n"
    )
    assert specs[0].inferred_preconditions == ["b != 0"]


def test_python_divisor_requires_multiple_params():
    specs = ForeignCodeExtractor().extract_python(
        "def f(a, b, c):\n    return a / b + a / c\n"
    )
    assert specs[0].inferred_preconditions == ["b != 0", "c != 0"]


def test_python_inferred_divisor_skeleton_verifies():
    from agent.mm_migration_advisor import suggest_migration

    source = "def split_cents(total, recipient_count):\n    return total // recipient_count\n"
    specs = ForeignCodeExtractor().extract_python(source)
    # The audit-facing spec carries the inference only in the provenance
    # channel; the migration draft merges it into the skeleton contract.
    assert specs[0].preconditions == []
    assert specs[0].inferred_preconditions == ["recipient_count != 0"]
    hint = suggest_migration("split_cents", source, "python", [])
    assert "requires: recipient_count != 0;" in hint.skeleton


def test_python_divisor_requires_string_format_modulo_not_inferred():
    specs = ForeignCodeExtractor().extract_python(
        'def f(value):\n    return "%d" % value\n'
    )
    assert specs[0].inferred_preconditions == []


def test_python_inferred_preconditions_not_in_audit_spec_channel():
    # Circular-evidence guard: the divisor inference must not appear in the
    # marker-authored preconditions consumed by audit lanes.
    specs = ForeignCodeExtractor().extract_python(
        "def split_cents(total, recipient_count):\n    return total // recipient_count\n"
    )
    assert specs[0].preconditions == []
    assert specs[0].inferred_preconditions == ["recipient_count != 0"]


def test_python_marker_preconditions_still_in_audit_channel():
    specs = ForeignCodeExtractor().extract_python(
        'def f(a, b):\n    """requires: b != 0"""\n    return a / b\n'
    )
    assert specs[0].preconditions == ["b != 0"]
    assert specs[0].inferred_preconditions == []


def test_mumei_type_maps_one_dimensional_lists_to_arrays():
    from agent.strategies.foreign_code_strategy_helpers import _mumei_type

    assert _mumei_type("list[int]") == "[i64]"
    assert _mumei_type("List[int]") == "[i64]"
    assert _mumei_type("typing.List[int]") == "[i64]"
    assert _mumei_type("list[str]") == "[Str]"
    assert _mumei_type("Sequence[str]") == "[Str]"
    assert _mumei_type("list[float]") == "[f64]"
    # Java-style array suffix keeps the array dimension instead of stripping it.
    assert _mumei_type("int[]") == "[i64]"
    assert _mumei_type("str[]") == "[Str]"


def test_mumei_type_unrepresentable_containers_stay_scalar():
    from agent.strategies.foreign_code_strategy_helpers import _mumei_type

    # Bare containers, nested containers, unknown/higher-order element types
    # and non-sequence containers stay unrepresentable (i64 fallthrough).
    for type_name in ["list", "list[dict]", "list[list[int]]", "dict[str, int]", "tuple[int, int]", "set[int]", "Iterable[int]"]:
        assert _mumei_type(type_name) == "i64", type_name


def test_python_extraction_list_param_maps_to_array_type():
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor
    from agent.strategies.foreign_code_strategy_helpers import _mumei_type

    spec = ForeignCodeExtractor().extract_python(
        "def average_expense(amounts: list[int]) -> int:\n    return round(sum(amounts) / len(amounts))\n"
    )
    assert _mumei_type(spec[0].params["amounts"]) == "[i64]"


def test_index_guard_inference_for_guarded_list_param_access():
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    spec = ForeignCodeExtractor().extract_python(
        "def get_item(items: list[int], i: int) -> int:\n"
        "    if i < len(items):\n"
        "        return items[i]\n"
        "    return -1\n"
    )
    assert spec[0].inferred_preconditions == ["0 <= i && i < len(items)"]


def test_index_guard_inference_reversed_guard_spelling():
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    spec = ForeignCodeExtractor().extract_python(
        "def get_item(items: list[int], i: int) -> int:\n"
        "    if len(items) > i:\n"
        "        return items[i]\n"
        "    return -1\n"
    )
    assert spec[0].inferred_preconditions == ["0 <= i && i < len(items)"]


def test_index_guard_inference_negative_controls():
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    # Unguarded access: no positional-intent evidence, no inference.
    unguarded = ForeignCodeExtractor().extract_python(
        "def get_item(items: list[int], i: int) -> int:\n    return items[i]\n"
    )
    assert unguarded[0].inferred_preconditions == []
    # Non-list param container: no inference.
    untyped = ForeignCodeExtractor().extract_python(
        "def get_item(items, i) -> int:\n"
        "    if i < len(items):\n"
        "        return items[i]\n"
        "    return -1\n"
    )
    assert untyped[0].inferred_preconditions == []
    # Nested-function-only access stays out of the outer contract.
    nested = ForeignCodeExtractor().extract_python(
        "def outer(items: list[int], i: int) -> int:\n"
        "    def inner():\n"
        "        if i < len(items):\n"
        "            return items[i]\n"
        "    return 0\n"
    )
    assert nested[0].inferred_preconditions == []
    # Literal-index access is not a param-index contract.
    literal = ForeignCodeExtractor().extract_python(
        "def head(items: list[int]) -> int:\n"
        "    if len(items) > 0:\n"
        "        return items[0]\n"
        "    return -1\n"
    )
    assert literal[0].inferred_preconditions == []


def test_index_guard_inference_marker_contradiction_wins():
    from agent.strategies.foreign_code_strategy import ForeignCodeExtractor

    spec = ForeignCodeExtractor().extract_python(
        'def get_item(items: list[int], i: int) -> int:\n'
        '    """requires: i < 0"""\n'
        "    if i < len(items):\n"
        "        return items[i]\n"
        "    return -1\n"
    )
    assert spec[0].inferred_preconditions == []


def test_mumei_type_str_maps_to_capital_str_spelling():
    """Mumei's string type is spelled ``Str``; lowercase ``string`` is not a
    known type and silently falls through to the integer sort in verification."""
    from agent.strategies.foreign_code_strategy_helpers import _mumei_type

    assert _mumei_type("str") == "Str"
    assert _mumei_type("string") == "Str"
    assert _mumei_type("&str") == "Str"
    # Byte-like types have no faithful mumei representation and fall back to
    # i64 rather than emitting the invalid lowercase ``string`` spelling.
    assert _mumei_type("[]byte") == "i64"


def test_python_nullable_dereference_detected_when_unguarded(monkeypatch):
    monkeypatch.setenv("ENABLE_NULLABLE_DEREFERENCE_DETECTION", "1")
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    issues = [
        i
        for i in _detect_python_safety_issues(
            "def f(user: Optional[int] = None) -> int:\n    return user.value\n"
        )
        if "non-None" in i.message
    ]
    assert len(issues) == 1
    assert issues[0].required_contracts == ("user is not None",)


def test_python_nullable_dereference_suppression_lanes(monkeypatch):
    monkeypatch.setenv("ENABLE_NULLABLE_DEREFERENCE_DETECTION", "1")
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    suppressed = {
        "positive if guard": "def f(u: Optional[int]) -> int:\n    if u is not None:\n        return u.value\n    return 0\n",
        "truthy if guard": "def f(u: Optional[int]) -> int:\n    if u:\n        return u.value\n    return 0\n",
        "early exit is-None": "def f(u: int | None) -> int:\n    if u is None:\n        return 0\n    return u.value\n",
        "early exit not-truthy": "def f(u=None) -> int:\n    if not u:\n        raise ValueError()\n    return u.value\n",
        "and-chain narrowing": "def f(u: Optional[int]) -> bool:\n    return u is not None and u.bit_length() > 0\n",
        "ternary guard": "def f(u: Optional[int]) -> int:\n    return u.value if u is not None else 0\n",
        "non-nullable param": "def f(u: int) -> int:\n    return u.bit_length()\n",
        "nested function excluded": "def f(u: Optional[int]) -> int:\n    def inner():\n        return u\n    return 0\n",
    }
    for label, src in suppressed.items():
        hits = [i for i in _detect_python_safety_issues(src) if "non-None" in i.message]
        assert hits == [], f"{label} should suppress but fired: {hits[0].message if hits else ''}"


def test_python_nullable_dereference_negative_controls(monkeypatch):
    monkeypatch.setenv("ENABLE_NULLABLE_DEREFERENCE_DETECTION", "1")
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    fires = {
        "else-branch access not covered by positive guard": "def f(u: Optional[int]) -> int:\n    if u is not None:\n        return 0\n    return u.value\n",
        "or-default idiom not suppression evidence": "def f(u: Optional[int]) -> int:\n    v = u or 0\n    return u.value\n",
        "guard on different param": "def f(u: Optional[int], v: int) -> int:\n    if v is not None:\n        return u.value\n    return 0\n",
        "access before early exit": "def f(u: Optional[int]) -> int:\n    a = u.value\n    if u is None:\n        return 0\n    return a\n",
    }
    for label, src in fires.items():
        hits = [i for i in _detect_python_safety_issues(src) if "non-None" in i.message]
        assert len(hits) >= 1, f"{label} should fire but did not"


def test_python_nullable_precision_suppression_lanes(monkeypatch):
    monkeypatch.setenv("ENABLE_NULLABLE_DEREFERENCE_DETECTION", "1")
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    suppressed = {
        "ternary reassign": "def f(x: Optional[dict]) -> int:\n    x = x if x is not None else {}\n    return len(x.keys())\n",
        "inverted ternary reassign": "def f(x: Optional[dict]) -> int:\n    x = {} if x is None else x\n    return len(x.keys())\n",
        "or-default reassign": "def f(x: Optional[dict]) -> int:\n    x = x or {}\n    return len(x.keys())\n",
        "none-branch reassign": "def f(x: Optional[dict]) -> int:\n    if x is None:\n        x = {}\n    return len(x.keys())\n",
        "isinstance coercion": "def f(x: Optional[int]) -> int:\n    if not isinstance(x, int):\n        x = int(x)\n    return x.bit_length()\n",
        "classmethod coercion": "def f(x: Optional[int]) -> int:\n    if not isinstance(x, int):\n        x = int.from_bytes(b'0')\n    return x.bit_length()\n",
        "compound-or exit": "def f(x: Optional[int], y: bool) -> int:\n    if x is None or y:\n        return 0\n    return x.bit_length()\n",
        "negative-test else branch": "def f(x: Optional[int]) -> int:\n    if x is None:\n        return 0\n    else:\n        return x.bit_length()\n",
        "decorator not a deref": "class R:\n    @property\n    def url(self):\n        return self._u\n    @url.setter\n    def url(self, url: str | None) -> None:\n        self._u = url\n",
        "default expr not a deref": "def f(box: Optional[list] = list()) -> int:\n    return 0\n",
    }
    for label, src in suppressed.items():
        hits = [i for i in _detect_python_safety_issues(src) if "non-None" in i.message]
        assert hits == [], f"{label} should suppress but fired: {hits[0].message if hits else ''}"


def test_python_nullable_precision_negative_controls(monkeypatch):
    monkeypatch.setenv("ENABLE_NULLABLE_DEREFERENCE_DETECTION", "1")
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    fires = {
        "click isolation pattern (unguarded iteration)": "def f(env: Optional[dict] = None) -> None:\n    for k, v in env.items():\n        pass\n",
        "assignment of arbitrary call not evidence": "def f(x: Optional[int]) -> int:\n    x = make_something()\n    return x.bit_length()\n",
        "conditional assignment under unrelated guard": "def f(x: Optional[int], y: bool) -> int:\n    if y:\n        x = int(0)\n    return x.bit_length()\n",
        "access before narrowing": "def f(x: Optional[dict]) -> int:\n    a = len(x.keys())\n    x = x or {}\n    return a\n",
        "positive-test else branch still fires": "def f(x: Optional[int]) -> int:\n    if x is not None:\n        return 0\n    return x.bit_length()\n",
    }
    for label, src in fires.items():
        hits = [i for i in _detect_python_safety_issues(src) if "non-None" in i.message]
        assert len(hits) >= 1, f"{label} should fire but did not"


def test_python_nullable_detection_default_off():
    """Default-off: 94% FP ratio on real-world code trained consumers to
    ignore findings, so the detector ships opt-in."""
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    src = "def f(env: Optional[dict] = None) -> None:\n    for k, v in env.items():\n        pass\n"
    assert [i for i in _detect_python_safety_issues(src) if "non-None" in i.message] == []


def test_python_nullable_detection_optin_detects_click_isolation_pattern(monkeypatch):
    """The TP candidate from the 5-repo triage stays detectable when opted in."""
    monkeypatch.setenv("ENABLE_NULLABLE_DEREFERENCE_DETECTION", "1")
    from agent.strategies.foreign_code_strategy_helpers import _detect_python_safety_issues

    src = "def f(env: Optional[dict] = None) -> None:\n    for k, v in env.items():\n        pass\n"
    hits = [i for i in _detect_python_safety_issues(src) if "non-None" in i.message]
    assert len(hits) == 1
    assert hits[0].required_contracts == ("env is not None",)


def test_unit_returning_atoms_emit_empty_body_not_unit_literal():
    """`_default_literal` must not emit `()` — mumei has no unit literal and
    the parse error kills verification for the whole file."""
    from agent.strategies.foreign_code_strategy import ForeignCodeSpec
    from agent.strategies.foreign_code_strategy_helpers import (
        _default_literal,
        to_mumei_atom,
    )

    assert _default_literal("()") == ""
    spec = ForeignCodeSpec(
        function_name="log_message",
        params={},
        return_type="None",
        preconditions=[],
        postconditions=[],
    )
    text = to_mumei_atom(spec)
    assert "        ()" not in text
    assert "    body: {\n    }" in text


def test_string_literal_postcondition_return_type_is_spelled_str():
    """Post-mumei#1521 lowercase ``string`` is an unknown type and fails
    lowering; the emission must use ``Str``."""
    from agent.strategies.foreign_code_strategy import ForeignCodeSpec
    from agent.strategies.foreign_code_strategy_helpers import to_mumei_atom

    spec = ForeignCodeSpec(
        function_name="backend_name",
        params={},
        return_type="i64",
        preconditions=[],
        postconditions=['result == "backendplugin"'],
    )
    text = to_mumei_atom(spec)
    assert "-> Str {" in text
    assert "string" not in text.split("->")[1].split("{")[0]

def test_python_protocol_stub_files_have_no_verifiable_declarations():
    stub = (
        "class C(Protocol):\n"
        "    def connect(self) -> None:\n"
        "        ...\n"
        "    def close(self) -> None:\n"
        "        pass\n"
    )
    assert _source_has_function_declarations(stub, "python") is False


def test_python_docstring_only_function_is_not_a_verifiable_declaration():
    assert _source_has_function_declarations('def f(x):\n    """doc"""\n', "python") is False


def test_python_real_implementations_still_count_as_declarations():
    assert _source_has_function_declarations("def f(x):\n    return x + 1\n", "python") is True
    assert _source_has_function_declarations('def f(x):\n    """doc"""\n    return x\n', "python") is True
    assert _source_has_function_declarations("def f(x):\n    raise NotImplementedError\n", "python") is True


def test_python_mixed_stub_and_implementation_counts_as_declarations():
    mixed = "def stub(x):\n    ...\n\ndef real(x):\n    return x\n"
    assert _source_has_function_declarations(mixed, "python") is True


def test_python_literal_boolean_annotation_maps_to_bool() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts
    from agent.strategies.foreign_code_strategy_helpers import _mumei_type

    assert _mumei_type("t.Literal[True]") == "bool"
    assert _mumei_type("typing.Literal[False]") == "bool"

    atoms = _infer_python_contracts(
        "import typing as t\n"
        "def isatty() -> t.Literal[True]:\n"
        "    return True\n"
    )
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "result == true"


def test_python_literal_boolean_false_annotation_maps_to_bool() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "import typing as t\n"
        "def missing() -> t.Literal[False]:\n"
        "    return False\n"
    )
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "result == false"


def test_python_bool_return_assigned_local_does_not_fabricate_contract_input() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def probe(host: str) -> bool:\n"
        "    available = False\n"
        "    if host:\n"
        "        available = True\n"
        "    return available\n"
    )
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "true"


def test_python_bool_return_reassigned_param_does_not_fabricate_input_equality() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def normalize(flag: bool) -> bool:\n"
        "    flag = bool(flag)\n"
        "    return flag\n"
    )
    assert atoms[0].ensures == "true"


def test_python_nonbool_return_assigned_local_does_not_fabricate_contract_input() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def count_items(items: list) -> int:\n"
        "    count = 0\n"
        "    for item in items:\n"
        "        count = count + 1\n"
        "    return count\n"
    )
    assert atoms[0].ensures == "true"


@pytest.mark.parametrize(
    "source",
    [
        (
            "def __exit__(self, exc_type, exc_value, tb) -> bool | None:\n"
            "    exit_result = None\n"
            "    if exc_type:\n"
            "        exit_result = False\n"
            "    return exit_result\n"
        ),
        (
            "def confirm(text: str) -> bool:\n"
            "    rv = False\n"
            "    while text:\n"
            "        rv = True\n"
            "        break\n"
            "    return rv\n"
        ),
        (
            "def convert(value: str) -> bool:\n"
            "    normalized = bool(value)\n"
            "    return normalized\n"
        ),
        (
            "def reliable(openssl_version: str) -> bool:\n"
            "    is_openssl = openssl_version.startswith('OpenSSL ')\n"
            "    return is_openssl\n"
        ),
    ],
)
def test_python_mutable_or_rebound_boolean_result_shapes_stay_vacuous(source: str) -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(source)
    assert atoms[0].ensures == "true"


def test_python_typing_literal_false_annotation_maps_to_bool() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "import typing\n"
        "def __exit__(self, exc_type, exc_value, tb) -> typing.Literal[False]:\n"
        "    return False\n"
    )
    assert atoms[0].return_type == "bool"
    assert atoms[0].ensures == "result == false"


def test_python_bool_return_unassigned_param_keeps_exact_equality() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts("def identity(flag: bool) -> bool:\n    return flag\n")
    assert atoms[0].ensures == "result == flag"


def test_python_string_key_subscript_does_not_emit_integer_bounds() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def lookup(env, key: str):\n"
        "    return env[key]\n"
    )
    assert atoms[0].requires == "true"


def test_python_int_index_subscript_keeps_integer_bounds() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def lookup(values, index: int):\n"
        "    return values[index]\n"
    )
    assert atoms[0].requires == "index >= -len_values && index < len_values"


def test_python_unannotated_index_subscript_keeps_integer_bounds_for_recall() -> None:
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def lookup(values, index):\n"
        "    return values[index]\n"
    )
    assert atoms[0].requires == "index >= -len_values && index < len_values"


def test_python_negative_bound_exit_guard_suppresses_index_finding() -> None:
    source = (
        "def f(items, i):\n"
        "    if i < -len(items) or i >= len(items):\n"
        "        raise IndexError()\n"
        "    return items[i]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "items[i]" in issue.message]


@pytest.mark.parametrize(
    "source",
    [
        "def lookup(cache, key: bytes):\n    return cache[key]\n",
        "def lookup(cache: dict[int, str], key: int):\n    return cache[key]\n",
        "from collections.abc import Mapping as Map\n"
        "def lookup(cache: 'Map[int, str]', key):\n    return cache[key]\n",
        "def lookup(key):\n    cache = {}\n    return cache[key]\n",
        "def lookup(cache, value):\n    key: str = value\n    return cache[key]\n",
        "from collections.abc import Mapping\n"
        "def lookup(cache: Mapping[str, int], keys):\n    return [(cache[key], cache[other]) for key, other in keys]\n",
        "import collections\nimport collections.abc\n"
        "def lookup(cache: collections.abc.Mapping[int, str], key: int):\n    return cache[key]\n",
    ],
    ids=[
        "bytes", "dict-int-key", "mapping-alias", "dict-literal", "local-key", "mapping-comprehension",
        "collections-and-abc",
    ],
)
def test_python_static_index_ignores_nonpositional_lookups(source: str) -> None:
    assert not _detect_python_safety_issues(source)


@pytest.mark.parametrize(
    "source",
    [
        "def lookup(items: list[int], key: int):\n    return items[key]\n",
        "def lookup(items: list[int], key: float):\n    return items[key]\n",
        "def lookup(items: list[int], key: complex):\n    if isinstance(key, int):\n        return items[key]\n",
        "def lookup(items: list[int], key: str):\n    if isinstance(key, (str, int)):\n        return items[key]\n",
        "def lookup(items, key):\n    return items[key]\n",
        "def lookup(items, key: str):\n    key = 0\n    return items[key]\n",
        "def lookup(items: dict, key):\n    items = []\n    return items[key]\n",
        "def lookup(items, key: str | int):\n    return items[key]\n",
        "Mapping = list\ndef lookup(items: Mapping, key):\n    return items[key]\n",
        "def lookup(items, key: str):\n    match 0:\n        case key:\n            return items[key]\n",
        "from collections.abc import Mapping\n"
        "def lookup(items: Mapping[int, int], arrays, key):\n    return [(items[key],) for items in arrays]\n",
        "import collections\nimport collections.abc\ncollections = custom_types\n"
        "def lookup(items: collections.abc.Mapping[int, int], key):\n    return items[key]\n",
    ],
    ids=[
        "list-int", "numeric-tower-float", "numeric-tower-complex-narrowed", "runtime-int-check",
        "unknown", "key-rebound", "receiver-rebound", "union", "custom-type", "key-shadowed",
        "mapping-shadowed-in-comprehension", "collections-rebound",
    ],
)
def test_python_static_index_keeps_bounds_without_nonpositional_type_evidence(source: str) -> None:
    issues = _detect_python_safety_issues(source)
    assert len(issues) == 1
    assert "without a bounds contract" in issues[0].message
    assert issues[0].counterexample["len_items"] == 0


def test_python_starlette_mapping_lookup_has_no_counterexample_or_refinement_candidate() -> None:
    from agent.audit_models import AuditResult
    from agent.audit_reporting import (
        _counterexample_value_dicts,
        _finalize_audit_result,
        _verification_issue_strings,
    )

    source = (
        "from collections.abc import Mapping, MutableMapping\n"
        "from typing import Any\n"
        "Scope = MutableMapping[str, Any]\n"
        "class HTTPConnection(Mapping[str, Any]):\n"
        "    def __init__(self, scope: Scope):\n"
        "        assert scope[\"type\"] in (\"http\", \"websocket\")\n"
        "        self.scope = scope\n"
        "    def __getitem__(self, key: str) -> Any:\n"
        "        return self.scope[key]\n"
        "def positional(items: list[int], index: int):\n"
        "    return items[index]\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}}
    verification = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    values = _counterexample_value_dicts(verification)
    violations = _verification_issue_strings(verification)
    assert [entry["function_name"] for entry in values] == ["positional"]
    assert len(violations) == 1 and "positional" in violations[0]

    result = AuditResult(
        success=False,
        source_file="requests_shape.py",
        language="python",
        spec_extracted=True,
        verification_status="refuted",
        verification_violations=violations,
        counterexample_values=values,
    )
    _finalize_audit_result(result)
    candidates = [row for row in result.findings if row["verification_basis"] == "refinement-counterexample"]
    assert len(candidates) == 1
    assert candidates[0]["message"].endswith(": positional")


def test_python_isinstance_branches_keep_bounds_on_both_indexable_paths() -> None:
    source = (
        "def lookup(strings, items, key: str):\n"
        "    if isinstance(key, int):\n"
        "        return items[key]\n"
        "    else:\n"
        "        return strings[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    assert len(issues) == 2
    assert any("items[key]" in issue.message for issue in issues)
    assert any("strings[key]" in issue.message for issue in issues)


@pytest.mark.parametrize(
    ("annotation", "guard", "after", "expected"),
    [
        (": str", "if isinstance(key, int):", "", True),
        (": bytes", "if not isinstance(key, bytes):", "", False),
        ("", "if isinstance(key, int):", "", True),
        (": str", "if isinstance(key, int):", "    key = 0\n", True),
        ("", "if not isinstance(key, bytes):", "", True),
    ],
    ids=["annotated-int-exit", "annotated-by-exit", "unknown-not-int", "rebound-after-guard", "subclass-may-index"],
)
def test_python_isinstance_exit_facts(annotation: str, guard: str, after: str, expected: bool) -> None:
    source = f"def lookup(items, key{annotation}):\n    {guard}\n        raise ValueError\n{after}    return items[key]\n"
    assert bool(_detect_python_safety_issues(source)) is expected


def test_python_shadowed_isinstance_does_not_refine_index_type() -> None:
    source = (
        "def lookup(items, key, isinstance):\n"
        "    if isinstance(key, bytes):\n"
        "        return items[key]\n"
    )
    assert _detect_python_safety_issues(source)


def test_python_constructor_mapping_state_is_distinct_from_key_error_review() -> None:
    from agent.audit_findings import build_file_findings
    from agent.audit_models import AuditResult

    source = (
        "from collections.abc import MutableMapping\n"
        "Scope = MutableMapping[str, object]\n"
        "class HTTPConnection:\n"
        "    def __init__(self, scope: Scope):\n"
        "        assert scope['type'] in ('http', 'websocket')\n"
        "        self.scope = scope\n"
        "    def __getitem__(self, key: str):\n"
        "        return self.scope[key]\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}}
    verified = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert not verified["errors"]
    assert "counterexample" not in verified
    result = AuditResult(
        success=True, source_file="connection.py", language="python", spec_extracted=True,
        coverage_limitations=verified["coverage_limitations"],
    )
    findings = build_file_findings(result)
    constructor = next(row for row in findings if "(python_mapping_constructor_state)" in row["message"])
    key_error = next(row for row in findings if "(python_mapping_key_error)" in row["message"])
    assert constructor["line"] == 5
    assert "with assertions enabled" in constructor["message"]
    assert "does not constrain later state" in constructor["message"]
    assert key_error["line"] == 8
    assert "may raise KeyError" in key_error["message"]
    assert {constructor["evidence_tier"], key_error["evidence_tier"]} == {"unsupported_extraction"}


def test_python_constructor_mapping_state_is_not_inferred_past_unknown_mutation() -> None:
    source = (
        "class Connection:\n"
        "    def __init__(self, scope: dict):\n"
        "        assert scope['type'] == 'http'\n"
        "        self.scope = scope\n"
        "        scope.clear()\n"
        "    def lookup(self, key):\n"
        "        return self.scope[key]\n"
    )
    rows = _production_coverage_rows(source, "python", [])
    assert not any(row["pattern"] in {"python_mapping_constructor_state", "python_mapping_key_error"} for row in rows)
    assert any("without a bounds contract" in issue.message for issue in _detect_python_safety_issues(source))


def test_python_mapping_key_error_observation_excludes_integer_sequences() -> None:
    source = (
        "def mapping(table: dict[int, str], index):\n"
        "    return table[index]\n"
        "def sequence(items: list[str], index: int):\n"
        "    return items[index]\n"
    )
    observed = [
        row for row in _production_coverage_rows(source, "python", [])
        if row["pattern"] == "python_mapping_key_error"
    ]
    assert [row["line"] for row in observed] == [2]
    issues = _detect_python_safety_issues(source)
    assert [issue.function_name for issue in issues] == ["sequence"]


@pytest.mark.parametrize("method_kind", ["def", "async def"])
def test_python_mapping_key_error_observation_excludes_replaced_field(method_kind: str) -> None:
    source = (
        "class Connection:\n"
        "    def __init__(self, scope: dict):\n"
        "        scope['type']\n"
        "        self.scope = scope\n"
        f"    {method_kind} reset(connection):\n"
        "        connection.scope = []\n"
        "    def lookup(self, key):\n"
        "        return self.scope[key]\n"
    )
    rows = _production_coverage_rows(source, "python", [])
    assert any(row["pattern"] == "python_mapping_constructor_state" for row in rows)
    assert not any(row["pattern"] == "python_mapping_key_error" for row in rows)
    assert any("without a bounds contract" in issue.message for issue in _detect_python_safety_issues(source))


@pytest.mark.parametrize(
    "method",
    [
        "    @staticmethod\n    def change(other):\n        other.scope = []\n",
        "    @classmethod\n    def change(cls):\n        cls.scope = []\n",
        "    def change(self):\n        self.scope: list\n",
    ],
    ids=["staticmethod", "classmethod", "annotation-only"],
)
def test_python_mapping_key_error_observation_keeps_unrebound_field(method: str) -> None:
    source = (
        "class Connection:\n"
        "    def __init__(self, scope: dict):\n"
        "        scope['type']\n"
        "        self.scope = scope\n"
        "    def lookup(self, key):\n"
        "        return self.scope[key]\n"
    ) + method
    rows = _production_coverage_rows(source, "python", [])
    assert [row["line"] for row in rows if row["pattern"] == "python_mapping_key_error"] == [6]


@pytest.mark.parametrize("decorator", ["classmethod", "staticmethod"])
def test_python_mapping_key_error_observation_requires_instance_receiver(decorator: str) -> None:
    source = (
        "class Connection:\n"
        "    def __init__(self, scope: dict):\n"
        "        scope['type']\n"
        "        self.scope = scope\n"
        "    def lookup(connection, key):\n"
        "        return connection.scope[key]\n"
        f"    @{decorator}\n"
        "    def other_lookup(receiver, key, table: dict):\n"
        "        receiver.scope = [0]\n"
        "        return receiver.scope[key], table[key]\n"
    )
    observed = [
        row for row in _production_coverage_rows(source, "python", [])
        if row["pattern"] == "python_mapping_key_error"
    ]
    assert [row["line"] for row in observed] == [6, 10]
    assert "key in connection.scope;" in observed[0]["detail"]
    assert "key in table;" in observed[1]["detail"]


def test_python_mapping_key_error_observation_covers_async_returns() -> None:
    source = (
        "async def lookup(scope: dict, key):\n"
        "    return scope[key]\n"
        "class Connection:\n"
        "    def __init__(self, scope: dict):\n"
        "        scope['type']\n"
        "        self.scope = scope\n"
        "    async def lookup(self, key):\n"
        "        return self.scope[key]\n"
    )
    observed = [
        row for row in _production_coverage_rows(source, "python", [])
        if row["pattern"] == "python_mapping_key_error"
    ]
    assert [row["line"] for row in observed] == [2, 8]


def test_python_negative_bound_guard_wrong_container_still_flags() -> None:
    source = (
        "def f(items, other, i):\n"
        "    if i < -len(other) or i >= len(other):\n"
        "        raise IndexError()\n"
        "    return items[i]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "items[i]" in issue.message]
    assert len(issues) == 1


def test_python_negative_index_empty_container_shape_remains_defect_review() -> None:
    source = "def f(items, i):\n    return items[i]\n"
    issues = [issue for issue in _detect_python_safety_issues(source) if "items[i]" in issue.message]
    assert len(issues) == 1
    assert issues[0].counterexample["len_items"] == 0
    assert issues[0].required_contracts == ("i >= -len_items", "i < len_items")
    assert issues[0].handled_pattern is None


def test_python_negative_index_contract_extraction_uses_python_lower_bound() -> None:
    from agent.cross_validation_foreign import _safety_requires_for_expression

    assert _safety_requires_for_expression("items[i]", "python") == (
        "i >= -len_items && i < len_items"
    )
    assert _safety_requires_for_expression("items[i]", "go") == (
        "i >= 0 && i < len_items"
    )


def test_python_sequence_protocol_context_row_is_additive_not_suppression() -> None:
    source = (
        "class C:\n"
        "    def __getitem__(self, i):\n"
        "        return self.items[i]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "self.items" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern is None

    rows = scan_python_source(source)
    context = [row for row in rows if row["pattern"] == "python_sequence_protocol_index_error_intent"]
    assert len(context) == 1
    assert "not suppressed" in context[0]["detail"] or "suppresses no finding" in context[0]["never"]


def test_python_explicit_index_error_context_row_without_getitem() -> None:
    source = (
        "def f(items, i):\n"
        "    if i >= len(items):\n"
        "        raise IndexError()\n"
        "    return items[i]\n"
    )
    rows = scan_python_source(source)
    assert any(row["pattern"] == "python_sequence_protocol_index_error_intent" for row in rows)


def test_python_non_sequence_lookup_has_no_api_intent_context_row() -> None:
    source = "def f(items, i):\n    return items[i]\n"
    rows = scan_python_source(source)
    assert not any(row["pattern"] == "python_sequence_protocol_index_error_intent" for row in rows)


def test_foreign_verifier_sequence_protocol_context_row_is_visible_in_production_result() -> None:
    source = (
        "class C:\n"
        "    def __getitem__(self, i):\n"
        "        return self.items[i]\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    rows = result["coverage_limitations"]
    assert any(row["pattern"] == "python_sequence_protocol_index_error_intent" for row in rows)
    assert any("without a bounds contract" in error for error in result["errors"])
    assert result["success"] is False


def test_foreign_verifier_exact_duplicate_coverage_rows_are_collapsed() -> None:
    source = "def f(items, i):\n    return items[i]\n"
    direct = scan_source(source, "python")
    merged = _production_coverage_rows(source, "python", list(direct))
    assert len(merged) == len(direct)


def test_python_get_default_sentinel_exit_guard_suppresses_index_finding() -> None:
    source = (
        "def f(cache, key, default):\n"
        "    value = cache.get(key, default)\n"
        "    if value is default:\n"
        "        raise KeyError(key)\n"
        "    return cache[key]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]


def test_python_get_default_equality_exit_guard_suppresses_index_finding() -> None:
    source = (
        "def f(cache, key):\n"
        "    value = cache.get(key, None)\n"
        "    if value == None:\n"
        "        return None\n"
        "    return cache[key]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]


def test_python_get_default_attribute_container_stays_visible() -> None:
    source = (
        "class R:\n"
        "    def f(self, key, default):\n"
        "        value = self.cache.get(key, default)\n"
        "        if value is default:\n"
        "            raise KeyError(key)\n"
        "        return self.cache[key]\n"
    )
    # Attribute-path containers need invalidation tracking for rebinding and
    # mutation; the narrow `.get` guard deliberately does not claim them.
    assert [issue for issue in _detect_python_safety_issues(source) if "self.cache[key]" in issue.message]


def test_python_get_default_keyword_exit_guard_suppresses() -> None:
    source = (
        "def f(cache, key, default):\n"
        "    value = cache.get(key, default=default)\n"
        "    if value is default:\n"
        "        raise KeyError(key)\n"
        "    return cache[key]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]


def test_python_get_default_negative_controls_remain_visible() -> None:
    cases = {
        "wrong_default": 'def f(cache, key, default, other):\n    value = cache.get(key, default)\n    if value is other:\n        raise KeyError(key)\n    return cache[key]\n',
        "wrong_key": 'def f(cache, key, other, default):\n    value = cache.get(key, default)\n    if value is default:\n        raise KeyError(key)\n    return cache[other]\n',
        "wrong_container": 'def f(cache, other, key, default):\n    value = cache.get(key, default)\n    if value is default:\n        raise KeyError(key)\n    return other[key]\n',
        "inequality_exit": 'def f(cache, key, default):\n    value = cache.get(key, default)\n    if value is not default:\n        raise KeyError(key)\n    return cache[key]\n',
        "no_default": 'def f(cache, key, default):\n    value = cache.get(key)\n    if value is default:\n        raise KeyError(key)\n    return cache[key]\n',
        "variable_equality": 'def f(cache, key, default):\n    value = cache.get(key, default)\n    if value == default:\n        raise KeyError(key)\n    return cache[key]\n',
        "else_clause": 'def f(cache, key, default):\n    value = cache.get(key, default)\n    if value is default:\n        raise KeyError(key)\n    else:\n        pass\n    return cache[key]\n',
        "container_mutated": 'def f(cache, key, default):\n    value = cache.get(key, default)\n    if value is default:\n        raise KeyError(key)\n    cache.clear()\n    return cache[key]\n',
        "intervening_statement": 'def f(cache, key, default):\n    value = cache.get(key, default)\n    print(value)\n    if value is default:\n        raise KeyError(key)\n    return cache[key]\n',
        "result_reassigned": 'def f(cache, key, default, other):\n    value = cache.get(key, default)\n    value = other\n    if value is default:\n        raise KeyError(key)\n    return cache[key]\n',
        "key_reassigned": 'def f(cache, key, default, other):\n    value = cache.get(key, default)\n    if value is default:\n        raise KeyError(key)\n    key = other\n    return cache[key]\n',
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "can index" in issue.message]
        assert issues, name


def test_python_mapping_receiver_state_write_classifies_lookup_as_visible_coverage() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"
    assert issues[0].confidence == "low"
    assert "dominating write or exact branch join at line 2" in issues[0].message
    assert "return line 3" in issues[0].message


def test_python_mapping_receiver_state_fresh_local_dict_classifies_lookup() -> None:
    source = (
        "def f(key):\n"
        "    cache = {}\n"
        "    cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"


def test_python_mapping_receiver_state_abstract_mapping_has_no_integer_bounds() -> None:
    source = (
        "from collections.abc import MutableMapping\n"
        "def f(cache: MutableMapping, key):\n"
        "    cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert not issues


def test_python_mapping_receiver_state_setdefault_classifies_lookup() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    cache.setdefault(key, 1)\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"


def test_python_mapping_receiver_state_exact_local_alias_classifies_lookup() -> None:
    cases = {
        "unused_alias": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    return cache[key]\n",
        "lookup_through_alias": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    return other[key]\n",
        "write_through_alias": "def f(cache: dict, key):\n    other = cache\n    other[key] = 1\n    return cache[key]\n",
        "setdefault_through_alias": "def f(cache: dict, key):\n    other = cache\n    other.setdefault(key, 1)\n    return cache[key]\n",
        "alias_rebound_without_mutation": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    other = {}\n    return cache[key]\n",
        "lookup_value_passed_to_call": "def f(cache: dict, key):\n    cache[key] = 1\n    print(cache[key])\n    return cache[key]\n",
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "can index" in issue.message]
        assert len(issues) == 1, name
        assert issues[0].handled_pattern == "python_mapping_receiver_state", name
        assert issues[0].confidence == "low", name


def test_python_mapping_receiver_state_alias_negative_controls_do_not_claim_key_presence() -> None:
    cases = {
        "alias_container_capture": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    box = [other]\n    return cache[key]\n",
        "root_container_capture": "def f(cache: dict, key):\n    cache[key] = 1\n    box = [cache]\n    return cache[key]\n",
        "transitive_alias_mutation": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    transitive = other\n    transitive.clear()\n    return cache[key]\n",
        "alias_opaque_call": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    publish(other)\n    return cache[key]\n",
        "alias_clear_after_write": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    other.clear()\n    return cache[key]\n",
        "tuple_destructured_alias_capture": "def f(cache: dict, key):\n    cache[key] = 1\n    other, _ = cache, 1\n    return cache[key]\n",
        "post_control_alias_mutation": "def f(cache: dict, key, flag):\n    other = cache\n    if flag:\n        pass\n    cache[key] = 1\n    other.clear()\n    return cache[key]\n",
        "alias_key_mismatch": "def f(cache: dict, key, other_key):\n    cache[key] = 1\n    other = cache\n    return other[other_key]\n",
        "control_flow_after_alias_write": "def f(cache: dict, key, flag):\n    other = cache\n    other[key] = 1\n    if flag:\n        pass\n    return cache[key]\n",
        "lambda_alias_capture": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    callback = lambda: other.clear()\n    return cache[key]\n",
        "lambda_root_capture": "def f(cache: dict, key):\n    cache[key] = 1\n    callback = lambda: cache.clear()\n    cache[key] = 2\n    callback()\n    return cache[key]\n",
        "generator_alias_capture": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    pending = (other.clear() for _ in [0])\n    return cache[key]\n",
        "branch_created_alias_mutation": "def f(cache: dict, key, flag):\n    if flag:\n        other = cache\n    cache[key] = 1\n    other.clear()\n    return cache[key]\n",
        "receiver_self_capture": "def f(cache: dict, key, slot):\n    cache[key] = 1\n    cache[slot] = cache\n    return cache[key]\n",
        "same_line_alias_escape": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache; box = [other]\n    return cache[key]\n",
        "nested_function_receiver_capture": "def f(cache: dict, key):\n    def inner():\n        cache.clear()\n    cache[key] = 1\n    inner()\n    return cache[key]\n",
        "return_expression_clears_before_lookup": "def f(cache: dict, key):\n    other = cache\n    other[key] = 1\n    return other.clear(), cache[key]\n",
        "return_expression_exposes_receiver": "def f(cache: dict, key):\n    cache[key] = 1\n    return publish(cache), cache[key]\n",
        "conditional_alias_setdefault": "def f(cache: dict, key, flag):\n    other = cache\n    flag and other.setdefault(key, 1)\n    return cache[key]\n",
        "conditional_receiver_setdefault": "def f(cache: dict, key, flag):\n    flag and cache.setdefault(key, 1)\n    return cache[key]\n",
        "comprehension_receiver_setdefault": "def f(cache: dict, key, items):\n    [cache.setdefault(key, 1) for _ in items]\n    return cache[key]\n",
        "delete_through_equal_valued_key_name": "def f(cache: dict, key, slot):\n    other = cache\n    other[key] = 1\n    del other[slot]\n    return cache[key]\n",
        "delete_other_key_invalidates_conservatively": "def f(cache: dict, key, slot):\n    cache[key] = 1\n    del cache[slot]\n    return cache[key]\n",
        "cross_receiver_clear_may_alias": "def f(cache: dict, other: dict, key):\n    cache[key] = 1\n    other.clear()\n    return cache[key]\n",
        "cross_receiver_delete_may_alias": "def f(cache: dict, other: dict, key, slot):\n    cache[key] = 1\n    del other[slot]\n    return cache[key]\n",
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "can index" in issue.message]
        assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues), name


def test_python_mapping_receiver_state_negative_controls_do_not_claim_key_presence() -> None:
    cases = {
        "clear_after_write": "def f(cache: dict, key):\n    cache[key] = 1\n    cache.clear()\n    return cache[key]\n",
        "popitem_after_write": "def f(cache: dict, key):\n    cache[key] = 1\n    cache.popitem()\n    return cache[key]\n",
        "delete_same_key": "def f(cache: dict, key):\n    cache[key] = 1\n    del cache[key]\n    return cache[key]\n",
        "key_rebound": "def f(cache: dict, key, other):\n    cache[key] = 1\n    key = other\n    return cache[key]\n",
        "receiver_rebound": "def f(cache: dict, key, other):\n    cache[key] = 1\n    cache = other\n    return cache[key]\n",
        "escaped_alias_created": "def f(cache: dict, key):\n    cache[key] = 1\n    other = cache\n    box = [other]\n    return cache[key]\n",
        "opaque_call": "def f(cache: dict, key):\n    cache[key] = 1\n    publish(cache)\n    return cache[key]\n",
        "unannotated_param": "def f(cache, key):\n    cache[key] = 1\n    return cache[key]\n",
        "attribute_receiver": "class R:\n    def f(self, key):\n        self.cache = {}\n        self.cache[key] = 1\n        return self.cache[key]\n",
        "control_flow_boundary": "def f(cache: dict, key, flag):\n    cache[key] = 1\n    if flag:\n        pass\n    return cache[key]\n",
        "mismatched_key": "def f(cache: dict, key, other):\n    cache[key] = 1\n    return cache[other]\n",
        "mismatched_receiver": "def f(cache: dict, other: dict, key):\n    cache[key] = 1\n    return other[key]\n",
        "tuple_key_rebound": "def f(cache: dict, key, other):\n    cache[key] = 1\n    key, _ = other, key\n    return cache[key]\n",
        "tuple_receiver_rebound": "def f(cache: dict, other: dict, key):\n    cache[key] = 1\n    cache, _ = other, cache\n    return cache[key]\n",
    }
    for name, source in cases.items():
        issues = [
            issue
            for issue in _detect_python_safety_issues(source)
            if "can index" in issue.message
        ]
        if name in {"receiver_rebound", "unannotated_param", "attribute_receiver", "tuple_receiver_rebound"}:
            assert issues, name
        assert all(issue.handled_pattern is None for issue in issues), name


def test_python_mapping_receiver_state_non_lossy_mutation_preserves_other_key_fact() -> None:
    source = (
        "def f(cache: dict, key, other):\n"
        "    cache[key] = 1\n"
        "    cache[other] = 2\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"


def test_python_mapping_receiver_state_foreign_verifier_emits_coverage_row() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    cache[key] = 1\n"
        "    return cache[key]\n"
    )
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["errors"] == []
    rows = result["coverage_limitations"]
    row = next(row for row in rows if row["pattern"] == "python_mapping_receiver_state")
    assert row["line"] == 3
    assert "dominating write or exact branch join at line 2" in row["detail"]
    assert "reclassified as handled-pattern coverage evidence" in row["detail"]


def test_python_mapping_receiver_state_production_coverage_rows_forwarded() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = _detect_python_safety_issues(source)
    handled_rows = _handled_pattern_coverage_rows(issues)
    merged = _production_coverage_rows(source, "python", handled_rows)
    assert any(row["pattern"] == "python_mapping_receiver_state" for row in merged)


def test_python_mapping_receiver_state_write_after_control_flow_boundary_is_fresh_fact() -> None:
    source = (
        "def f(cache: dict, key, flag):\n"
        "    if flag:\n"
        "        cache.clear()\n"
        "    cache[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"


def test_python_direct_get_default_identity_exit_guard_suppresses_index_finding() -> None:
    source = (
        "def f(cache, key, default):\n"
        "    if cache.get(key, default) is default:\n"
        "        raise KeyError(key)\n"
        "    return cache[key]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]


def test_python_direct_get_default_constant_equality_exit_guard_suppresses() -> None:
    source = (
        "def f(cache, key):\n"
        "    if cache.get(key, None) == None:\n"
        "        return None\n"
        "    return cache[key]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]


def test_python_direct_get_default_keyword_exit_guard_suppresses() -> None:
    source = (
        "def f(cache, key, default):\n"
        "    if cache.get(key, default=default) is default:\n"
        "        raise KeyError(key)\n"
        "    return cache[key]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]


def test_python_direct_get_default_negative_controls_remain_visible() -> None:
    cases = {
        "wrong_default": 'def f(cache, key, default, other):\n    if cache.get(key, default) is other:\n        raise KeyError(key)\n    return cache[key]\n',
        "wrong_key": 'def f(cache, key, other, default):\n    if cache.get(key, default) is default:\n        raise KeyError(key)\n    return cache[other]\n',
        "wrong_container": 'def f(cache, other, key, default):\n    if cache.get(key, default) is default:\n        raise KeyError(key)\n    return other[key]\n',
        "inequality_exit": 'def f(cache, key, default):\n    if cache.get(key, default) is not default:\n        raise KeyError(key)\n    return cache[key]\n',
        "no_default": 'def f(cache, key, default):\n    if cache.get(key) is default:\n        raise KeyError(key)\n    return cache[key]\n',
        "variable_equality": 'def f(cache, key, default):\n    if cache.get(key, default) == default:\n        raise KeyError(key)\n    return cache[key]\n',
        "else_clause": 'def f(cache, key, default):\n    if cache.get(key, default) is default:\n        raise KeyError(key)\n    else:\n        pass\n    return cache[key]\n',
        "attribute_container": 'def f(obj, key, default):\n    if obj.cache.get(key, default) is default:\n        raise KeyError(key)\n    return obj.cache[key]\n',
        "container_mutated": 'def f(cache, key, default):\n    if cache.get(key, default) is default:\n        raise KeyError(key)\n    cache.clear()\n    return cache[key]\n',
        "key_reassigned": 'def f(cache, key, default, other):\n    if cache.get(key, default) is default:\n        raise KeyError(key)\n    key = other\n    return cache[key]\n',
        "fresh_object_identity": 'def f(cache, key):\n    if cache.get(key, object()) is object():\n        raise KeyError(key)\n    return cache[key]\n',
        "fresh_call_identity": 'def f(cache, key, make_default):\n    if cache.get(key, make_default()) is make_default():\n        raise KeyError(key)\n    return cache[key]\n',
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "can index" in issue.message]
        assert issues, name


def test_python_direct_get_default_none_identity_exit_guard_suppresses() -> None:
    source = (
        "def f(cache, key):\n"
        "    if cache.get(key, None) is None:\n"
        "        return None\n"
        "    return cache[key]\n"
    )
    assert not [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]


def test_python_mapping_receiver_state_single_write_if_else_join_classifies_lookup() -> None:
    source = (
        "def f(cache: dict, key, flag):\n"
        "    if flag:\n"
        "        cache[key] = 1\n"
        "    else:\n"
        "        cache[key] = 2\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"
    assert issues[0].confidence == "low"
    assert "dominating write or exact branch join at line 5" in issues[0].message


def test_python_mapping_receiver_state_if_else_join_negative_controls() -> None:
    cases = {
        "no_else": 'def f(cache: dict, key, flag):\n    if flag:\n        cache[key] = 1\n    return cache[key]\n',
        "missing_else_write": 'def f(cache: dict, key, flag):\n    if flag:\n        cache[key] = 1\n    else:\n        pass\n    return cache[key]\n',
        "mismatched_key": 'def f(cache: dict, key, other, flag):\n    if flag:\n        cache[key] = 1\n    else:\n        cache[other] = 2\n    return cache[key]\n',
        "mismatched_receiver": 'def f(cache: dict, other: dict, key, flag):\n    if flag:\n        cache[key] = 1\n    else:\n        other[key] = 2\n    return cache[key]\n',
        "extra_branch_statement": 'def f(cache: dict, key, flag):\n    if flag:\n        print(flag)\n        cache[key] = 1\n    else:\n        cache[key] = 2\n    return cache[key]\n',
        "key_rebound_after_join": 'def f(cache: dict, key, other, flag):\n    if flag:\n        cache[key] = 1\n    else:\n        cache[key] = 2\n    key = other\n    return cache[key]\n',
        "cache_cleared_after_join": 'def f(cache: dict, key, flag):\n    if flag:\n        cache[key] = 1\n    else:\n        cache[key] = 2\n    cache.clear()\n    return cache[key]\n',
        "unannotated_receiver": 'def f(cache, key, flag):\n    if flag:\n        cache[key] = 1\n    else:\n        cache[key] = 2\n    return cache[key]\n',
        "pre_branch_alias": 'def f(cache: dict, key, flag):\n    alias = cache\n    if flag:\n        cache[key] = 1\n    else:\n        cache[key] = 2\n    return cache[key]\n',
        "call_in_condition": 'def f(cache: dict, key, flag):\n    if bool(flag):\n        cache[key] = 1\n    else:\n        cache[key] = 2\n    return cache[key]\n',
        "call_in_rhs": 'def f(cache: dict, key, flag, make):\n    if flag:\n        cache[key] = make()\n    else:\n        cache[key] = 2\n    return cache[key]\n',
        "walrus_in_condition": 'def f(cache: dict, key, flag):\n    if alias := cache:\n        cache[key] = 1\n    else:\n        cache[key] = 2\n    return cache[key]\n',
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "can index" in issue.message]
        assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues), name


def test_python_mapping_receiver_state_if_else_join_does_not_preserve_prior_facts() -> None:
    source = (
        "def f(cache: dict, key, other_key, flag):\n"
        "    cache[other_key] = 0\n"
        "    if flag:\n"
        "        cache[key] = 1\n"
        "    else:\n"
        "        cache[key] = 2\n"
        "    return cache[other_key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[other_key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_single_write_try_except_join_classifies_lookup() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    try:\n"
        "        cache[key] = 1\n"
        "    except Exception:\n"
        "        cache[key] = 2\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"
    assert issues[0].confidence == "low"
    assert "dominating write or exact branch join at line 5" in issues[0].message


def test_python_mapping_receiver_state_try_except_join_negative_controls() -> None:
    cases = {
        "missing_handler_write": 'def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except Exception:\n        pass\n    return cache[key]\n',
        "extra_try_statement": 'def f(cache: dict, key):\n    try:\n        cache[key] = 1\n        cache[key] = 2\n    except Exception:\n        cache[key] = 3\n    return cache[key]\n',
        "extra_handler_statement": 'def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except Exception:\n        cache[key] = 2\n        cache[key] = 3\n    return cache[key]\n',
        "mismatched_key": 'def f(cache: dict, key, other):\n    try:\n        cache[key] = 1\n    except Exception:\n        cache[other] = 2\n    return cache[key]\n',
        "mismatched_receiver": 'def f(cache: dict, other: dict, key):\n    try:\n        cache[key] = 1\n    except Exception:\n        other[key] = 2\n    return cache[key]\n',
        "finally_rejected": 'def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except Exception:\n        cache[key] = 2\n    finally:\n        pass\n    return cache[key]\n',
        "else_rejected": 'def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except Exception:\n        cache[key] = 2\n    else:\n        pass\n    return cache[key]\n',
        "call_in_rhs": 'def f(cache: dict, key, make):\n    try:\n        cache[key] = make()\n    except Exception:\n        cache[key] = 2\n    return cache[key]\n',
        "one_handler_misses_write": 'def f(cache: dict, key, exc):\n    try:\n        cache[key] = 1\n    except KeyError:\n        cache[key] = 2\n    except Exception:\n        pass\n    return cache[key]\n',
        "handler_binds_key": 'def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except Exception as key:\n        cache[key] = 2\n    return cache[key]\n',
        "handler_binds_receiver": 'def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except Exception as cache:\n        cache[key] = 2\n    return cache[key]\n',
        "unannotated_receiver": 'def f(cache, key):\n    try:\n        cache[key] = 1\n    except Exception:\n        cache[key] = 2\n    return cache[key]\n',
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "can index" in issue.message]
        assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues), name


def test_python_mapping_receiver_state_try_except_join_does_not_preserve_prior_facts() -> None:
    source = (
        "def f(cache: dict, key, other_key):\n"
        "    cache[other_key] = 0\n"
        "    try:\n"
        "        cache[key] = 1\n"
        "    except Exception:\n"
        "        cache[key] = 2\n"
        "    return cache[other_key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[other_key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_try_except_join_multiple_exact_handlers() -> None:
    sources = {
        "bare_except": "def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except:\n        cache[key] = 2\n    return cache[key]\n",
        "multiple_handlers": "def f(cache: dict, key):\n    try:\n        cache[key] = 1\n    except KeyError:\n        cache[key] = 2\n    except Exception:\n        cache[key] = 3\n    return cache[key]\n",
    }
    for name, source in sources.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
        assert len(issues) == 1, name
        assert issues[0].handled_pattern == "python_mapping_receiver_state", name


def test_python_mapping_receiver_state_fresh_receiver_distinctness_preserves_fact() -> None:
    sources = {
        "fresh_mutated_other_preserves_parameter": "def f(cache: dict, key):\n    cache[key] = 1\n    fresh = {}\n    fresh.clear()\n    return cache[key]\n",
        "parameter_mutated_preserves_fresh": "def f(cache: dict, fresh_key):\n    fresh = {}\n    fresh[fresh_key] = 1\n    cache.clear()\n    return fresh[fresh_key]\n",
        "unknown_mutated_preserves_fresh": "def f(foo, fresh_key):\n    fresh = {}\n    fresh[fresh_key] = 1\n    foo.clear()\n    return fresh[fresh_key]\n",
    }
    for name, source in sources.items():
        lookup = "cache[key]" if name == "fresh_mutated_other_preserves_parameter" else "fresh[fresh_key]"
        issues = [issue for issue in _detect_python_safety_issues(source) if lookup in issue.message]
        assert len(issues) == 1, name
        assert issues[0].handled_pattern == "python_mapping_receiver_state", name


def test_python_mapping_receiver_state_unknown_lossy_receiver_may_alias_parameter() -> None:
    cases = {
        "unknown_clear": "def f(cache: dict, foo, key):\n    cache[key] = 1\n    foo.clear()\n    return cache[key]\n",
        "unknown_pop": "def f(cache: dict, foo, key, slot):\n    cache[key] = 1\n    foo.pop(slot)\n    return cache[key]\n",
        "unknown_delete": "def f(cache: dict, foo, key, slot):\n    cache[key] = 1\n    del foo[slot]\n    return cache[key]\n",
        "attribute_clear": "def f(cache: dict, box, key):\n    cache[key] = 1\n    box.value.clear()\n    return cache[key]\n",
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
        assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues), name


def test_python_mapping_receiver_state_fresh_distinctness_lost_after_escape_or_alias() -> None:
    cases = {
        "fresh_exposed_then_unknown_clear": "def f(foo, fresh_key, publish):\n    fresh = {}\n    publish(fresh)\n    fresh[fresh_key] = 1\n    foo.clear()\n    return fresh[fresh_key]\n",
        "fresh_unmodeled_alias_then_unknown_clear": "def f(foo, fresh_key):\n    fresh = {}\n    other = fresh\n    box = [other]\n    fresh[fresh_key] = 1\n    foo.clear()\n    return fresh[fresh_key]\n",
        "fresh_modelled_alias_clear": "def f(foo, fresh_key):\n    fresh = {}\n    other = fresh\n    fresh[fresh_key] = 1\n    other.clear()\n    return fresh[fresh_key]\n",
    }
    for name, source in cases.items():
        issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[fresh_key]" in issue.message]
        assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues), name


def test_python_mapping_receiver_state_return_unknown_lossy_mutation_may_alias() -> None:
    source = (
        "def f(cache: dict, foo, key):\n"
        "    cache[key] = 1\n"
        "    return foo.clear(), cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_distinctness_rebinding_negative_controls() -> None:
    cases = {
        "chained_fresh_assignment_aliases": "def f(key):\n    fresh = other = {}\n    fresh[key] = 1\n    other.clear()\n    return fresh[key]\n",
        "branch_rebinds_fresh_to_parameter": "def f(cache: dict, key, flag):\n    fresh = {}\n    fresh[key] = 1\n    if flag:\n        fresh = cache\n    cache.clear()\n    return fresh[key]\n",
        "walrus_rebinds_fresh_to_parameter": "def f(cache: dict, key):\n    fresh = {}\n    fresh[key] = 1\n    if (fresh := cache):\n        pass\n    cache.clear()\n    return fresh[key]\n",
        "statement_walrus_rebinds_fresh_to_parameter": "def f(cache: dict, key):\n    fresh = {}\n    fresh[key] = 1\n    x = (fresh := cache)\n    cache.clear()\n    return fresh[key]\n",
        "ior_update_parameter_is_not_fresh": "def f(cache: dict, other: dict, key):\n    cache |= {'x': 2}\n    cache[key] = 1\n    other.clear()\n    return cache[key]\n",
    }
    for name, source in cases.items():
        lookup = "cache[key]" if name == "ior_update_parameter_is_not_fresh" else "fresh[key]"
        issues = [issue for issue in _detect_python_safety_issues(source) if lookup in issue.message]
        assert len(issues) == 1, name
        assert issues[0].handled_pattern != "python_mapping_receiver_state", name


def test_python_mapping_receiver_state_lambda_walrus_does_not_rebind_outer_key() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    cache[key] = 1\n"
        "    callback = lambda: (key := 2)\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"


def test_python_mapping_receiver_state_key_augassign_invalidates_key_fact() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    cache[key] = 1\n"
        "    key |= 2\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_alias_inplace_update_may_rebind() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    other = fresh\n"
        "    fresh[key] = 1\n"
        "    other |= {'x': 2}\n"
        "    other.clear()\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_lambda_default_walrus_rebinds_outer_key() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    cache[key] = 1\n"
        "    callback = lambda x=(key := 2): x\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)



def test_python_mapping_receiver_state_conditional_lambda_alias_rebind_drops_freshness() -> None:
    source = (
        "def f(flag, key):\n"
        "    fresh = {}\n"
        "    other = fresh\n"
        "    fresh[key] = 1\n"
        "    callback = flag and (lambda x=(other := {}): x)\n"
        "    other.clear()\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_inplace_update_may_rebind_alias() -> None:
    source = (
        "def f(cache: dict, key):\n"
        "    other = cache\n"
        "    other |= {'x': 2}\n"
        "    other[key] = 1\n"
        "    return cache[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "cache[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)



def test_python_mapping_receiver_state_definite_alias_rebind_preserves_freshness() -> None:
    source = (
        "def f(key, unrelated):\n"
        "    fresh = {}\n"
        "    other = fresh\n"
        "    fresh[key] = 1\n"
        "    other = None\n"
        "    unrelated.clear()\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"



def test_python_mapping_receiver_state_annotation_only_does_not_rebind_alias() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    other = fresh\n"
        "    fresh[key] = 1\n"
        "    other: dict\n"
        "    other.clear()\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_walrus_value_clear_happens_before_rebind() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    other = fresh\n"
        "    fresh[key] = 1\n"
        "    result = (other := other.clear())\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_compare_short_circuit_can_keep_alias() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    other = fresh\n"
        "    fresh[key] = 1\n"
        "    result = 1 > 2 > (other := {})\n"
        "    other.clear()\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)



def test_python_mapping_receiver_state_walrus_rebind_before_setdefault_is_not_joined() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    other = fresh\n"
        "    result = (other := {}) or other.setdefault(key, 1)\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)



def test_python_mapping_receiver_state_setdefault_with_unrelated_walrus_default() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    fresh.setdefault(key, default := 1)\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert len(issues) == 1
    assert issues[0].handled_pattern == "python_mapping_receiver_state"



def test_python_mapping_receiver_state_compare_short_circuited_setdefault_is_not_joined() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    result = 1 > 2 > fresh.setdefault(key, default := 1)\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def test_python_mapping_receiver_state_nested_pop_after_setdefault_is_not_joined() -> None:
    source = (
        "def f(key):\n"
        "    fresh = {}\n"
        "    fresh[key] = 1\n"
        "    fresh.pop(key, fresh.setdefault(key, default := 1))\n"
        "    return fresh[key]\n"
    )
    issues = [issue for issue in _detect_python_safety_issues(source) if "fresh[key]" in issue.message]
    assert all(issue.handled_pattern != "python_mapping_receiver_state" for issue in issues)


def _shell_injection_issues(source: str, language: str):
    return [issue for issue in _detect_safety_issues(source, language) if "command injection" in issue.message]


def test_python_shell_true_interpolated_command_reports_injection() -> None:
    source = "import subprocess\ndef post_process(path):\n    subprocess.run(f'wc -l {path}', shell=True)\n"
    issues = _shell_injection_issues(source, "python")
    assert len(issues) == 1
    assert issues[0].function_name == "post_process"


def test_python_shell_true_concatenated_command_reports_injection() -> None:
    source = "import subprocess as sp\ndef f(path):\n    sp.check_output('cat ' + path, shell=True)\n"
    assert [i.function_name for i in _shell_injection_issues(source, "python")] == ["f"]


def test_python_shell_true_constant_command_is_not_reported() -> None:
    source = "import subprocess\ndef f():\n    subprocess.run('wc -l fixed.txt', shell=True)\n"
    assert _shell_injection_issues(source, "python") == []


def test_python_shell_false_interpolated_command_is_not_reported() -> None:
    source = "import subprocess\ndef f(path):\n    subprocess.run(f'wc -l {path}', shell=False)\n"
    assert _shell_injection_issues(source, "python") == []


def test_python_shell_true_list_command_is_not_reported() -> None:
    source = "import subprocess\ndef f(path):\n    subprocess.run(['wc', '-l', path], shell=True)\n"
    assert _shell_injection_issues(source, "python") == []


def test_python_shell_true_shlex_quote_is_not_reported() -> None:
    source = "import shlex, subprocess\ndef f(path):\n    subprocess.run(f'wc -l {shlex.quote(path)}', shell=True)\n"
    assert _shell_injection_issues(source, "python") == []


def test_python_shell_injection_uses_innermost_function_name() -> None:
    source = "import subprocess\ndef outer():\n    def inner(path):\n        subprocess.run(f'cat {path}', shell=True)\n"
    assert [i.function_name for i in _shell_injection_issues(source, "python")] == ["inner"]


def test_go_shell_concatenated_command_reports_injection() -> None:
    source = 'package main\nimport "os/exec"\nfunc run(out string) { exec.Command("sh", "-c", "gzip "+out).Run() }\n'
    assert [i.function_name for i in _shell_injection_issues(source, "go")] == ["run"]


def test_go_shell_constant_command_is_not_reported() -> None:
    source = 'package main\nimport "os/exec"\nfunc run() { exec.Command("sh", "-c", "gzip fixed.txt").Run() }\n'
    assert _shell_injection_issues(source, "go") == []


def test_go_shell_concat_without_os_exec_import_is_not_reported() -> None:
    source = 'package main\nfunc run(out string) { exec.Command("sh", "-c", "gzip "+out).Run() }\n'
    assert _shell_injection_issues(source, "go") == []


def test_go_shell_shape_in_comment_is_not_reported() -> None:
    source = 'package main\nimport "os/exec"\nfunc run() { // exec.Command("sh", "-c", "gzip "+out)\n }\n'
    assert _shell_injection_issues(source, "go") == []


def test_typescript_exec_string_concat_reports_injection() -> None:
    source = 'import { execSync } from "node:child_process";\nfunction writeInvoice(path: string) { execSync("cat " + path); }\n'
    assert [i.function_name for i in _shell_injection_issues(source, "typescript")] == ["writeInvoice"]


def test_typescript_exec_template_interpolation_reports_injection() -> None:
    source = 'import { exec } from "child_process";\nfunction verify(path: string) { exec(`cat ${path}`); }\n'
    assert [i.function_name for i in _shell_injection_issues(source, "typescript")] == ["verify"]


def test_typescript_exec_constant_command_is_not_reported() -> None:
    source = 'import { execSync } from "node:child_process";\nfunction verify() { execSync("cat fixed.txt"); }\n'
    assert _shell_injection_issues(source, "typescript") == []


def test_typescript_exec_without_child_process_import_is_not_reported() -> None:
    source = 'declare function execSync(command: string): void;\nfunction verify(path: string) { execSync("cat " + path); }\n'
    assert _shell_injection_issues(source, "typescript") == []


def test_rust_shell_format_alias_reports_injection() -> None:
    source = 'use std::process::Command;\nfn append(label: &str) {\n let cmd = format!("echo {} >> out", label);\n Command::new("sh").arg("-c").arg(cmd).status();\n}\n'
    assert [i.function_name for i in _shell_injection_issues(source, "rust")] == ["append"]


def test_rust_shell_direct_format_reports_injection() -> None:
    source = 'use std::process::Command;\nfn append(label: &str) {\n Command::new("sh").arg("-c").arg(format!("echo {}", label)).status();\n}\n'
    assert [i.function_name for i in _shell_injection_issues(source, "rust")] == ["append"]


def test_rust_shell_constant_command_is_not_reported() -> None:
    source = 'use std::process::Command;\nfn append() {\n Command::new("sh").arg("-c").arg("echo fixed").status();\n}\n'
    assert _shell_injection_issues(source, "rust") == []


def test_rust_shell_format_without_process_import_is_not_reported() -> None:
    source = 'fn append(label: &str) {\n let cmd = format!("echo {}", label);\n Command::new("sh").arg("-c").arg(cmd).status();\n}\n'
    assert _shell_injection_issues(source, "rust") == []


def test_rust_shell_format_in_comment_is_not_reported() -> None:
    source = 'use std::process::Command;\nfn append() {\n // let cmd = format!("echo {}", label); Command::new("sh").arg("-c").arg(cmd).status();\n}\n'
    assert _shell_injection_issues(source, "rust") == []


def test_go_commented_os_exec_import_is_not_reported() -> None:
    source = 'package main\n// import "os/exec"\nfunc run(out string) { exec.Command("sh", "-c", "gzip "+out).Run() }\n'
    assert _shell_injection_issues(source, "go") == []


def test_typescript_commented_child_process_import_is_not_reported() -> None:
    source = '// import { execSync } from "node:child_process";\ndeclare function execSync(command: string): void;\nfunction verify(path: string) { execSync("cat " + path); }\n'
    assert _shell_injection_issues(source, "typescript") == []


def test_rust_commented_process_import_is_not_reported() -> None:
    source = '// use std::process::Command;\nfn append(label: &str) {\n let cmd = format!("echo {}", label);\n Command::new("sh").arg("-c").arg(cmd).status();\n}\n'
    assert _shell_injection_issues(source, "rust") == []


def test_go_shell_concat_in_later_argument_is_not_reported() -> None:
    source = 'package main\nimport "os/exec"\nfunc run(out string) { exec.Command("sh", "-c", "gzip fixed.txt", out+"x").Run() }\n'
    assert _shell_injection_issues(source, "go") == []


def test_go_shell_concat_after_nested_call_is_reported() -> None:
    source = 'package main\nimport "os/exec"\nimport "fmt"\nfunc run(out string) { exec.Command("sh", "-c", fmt.Sprintf("gzip %s", out)+" --keep").Run() }\n'
    assert [i.function_name for i in _shell_injection_issues(source, "go")] == ["run"]


def test_go_shell_plus_inside_constant_string_is_not_reported() -> None:
    source = 'package main\nimport "os/exec"\nfunc run() { exec.Command("sh", "-c", "echo a+b").Run() }\n'
    assert _shell_injection_issues(source, "go") == []


def test_rust_shell_positional_argument_after_fixed_command_is_not_reported() -> None:
    source = 'use std::process::Command;\nfn append(label: &str) {\n let cmd = format!("echo {}", label);\n Command::new("sh").arg("-c").arg("echo fixed").arg(cmd).status();\n}\n'
    assert _shell_injection_issues(source, "rust") == []


def test_rust_shell_argument_in_next_statement_is_not_reported() -> None:
    source = 'use std::process::Command;\nfn append(label: &str) {\n Command::new("sh").arg("-c").arg("echo fixed").status();\n let cmd = format!("echo {}", label);\n Command::new("cat").arg(cmd).status();\n}\n'
    assert _shell_injection_issues(source, "rust") == []


def test_shell_injection_sink_is_coverage_not_verification_error() -> None:
    source = "import subprocess\ndef post_process(path):\n    subprocess.run(f'wc -l {path}', shell=True)\n"
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["success"] is True
    assert result["errors"] == []
    row = next(row for row in result["coverage_limitations"] if row["pattern"] == "shell_command_injection_sink")
    assert "possible command injection" in row["detail"]
    assert "caller-controlled reachability not established" in row["detail"]
    assert "reclassified as handled-pattern coverage evidence" in row["detail"]


def test_go_numeric_addition_inside_sprintf_is_not_shell_concat() -> None:
    source = 'package main\nimport "os/exec"\nimport "fmt"\nfunc run(items []string) { exec.Command("sh", "-c", fmt.Sprintf("echo %d", len(items)+1)).Run() }\n'
    assert _shell_injection_issues(source, "go") == []


def test_rust_semicolon_inside_format_string_does_not_truncate_command() -> None:
    source = 'use std::process::Command;\nfn append(label: &str) {\n let cmd = format!("echo {}; true", label);\n Command::new("sh").arg("-c").arg(cmd).status();\n}\n'
    assert [i.function_name for i in _shell_injection_issues(source, "rust")] == ["append"]


def test_rust_double_quote_char_literal_does_not_merge_next_process_args() -> None:
    source = 'use std::process::Command;\nfn append(label: &str) {\n let cmd = format!("echo {}", label);\n Command::new("sh").arg("-c").arg("echo fixed").arg(\'"\').status();\n Command::new("grep").arg("-c").arg(cmd).status();\n}\n'
    assert _shell_injection_issues(source, "rust") == []


def test_rust_dynamic_command_before_quote_char_literal_is_still_reported() -> None:
    source = 'use std::process::Command;\nfn append(label: &str) {\n let cmd = format!("echo {}", label);\n Command::new("sh").arg("-c").arg(cmd).arg(\'"\').status();\n}\n'
    assert [i.function_name for i in _shell_injection_issues(source, "rust")] == ["append"]


def test_typescript_create_hash_md5_reports_weak_hash() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction invoiceId(v: string) {\n  return createHash("md5").update(v).digest("hex");\n}\n'
    issues = [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message]
    assert len(issues) == 1
    assert issues[0].function_name == "invoiceId"
    assert issues[0].handled_pattern == "weak_cryptographic_hash_evidence"
    assert "MD5" in issues[0].message


def test_typescript_create_hash_sha1_reports_weak_hash() -> None:
    source = 'import { createHash } from "crypto";\nconst f = (v: string) => createHash("sha1").update(v).digest("hex");\n'
    issues = [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message]
    assert len(issues) == 1
    assert issues[0].function_name == "f"
    assert "SHA1" in issues[0].message


def test_typescript_create_hash_sha256_is_not_reported() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(v: string) {\n  return createHash("sha256").update(v).digest("hex");\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_create_hash_without_crypto_import_is_not_reported() -> None:
    source = 'function f(v: string) {\n  return createHash("md5").update(v).digest("hex");\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_commented_crypto_import_is_not_reported() -> None:
    source = '// import { createHash } from "node:crypto";\nfunction f(v: string) {\n  return createHash("md5").update(v).digest("hex");\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_commented_weak_hash_is_not_reported() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(v: string) {\n  // return createHash("md5").update(v).digest("hex");\n  return v;\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_go_sha1_sum_reports_weak_hash() -> None:
    source = 'package p\n\nimport "crypto/sha1"\n\nfunc login(password string) [sha1.Size]byte {\n\treturn sha1.Sum([]byte(password))\n}\n'
    issues = [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message]
    assert len(issues) == 1
    assert issues[0].function_name == "login"
    assert issues[0].handled_pattern == "weak_cryptographic_hash_evidence"
    assert "SHA1" in issues[0].message


def test_go_md5_new_reports_weak_hash() -> None:
    source = 'package p\n\nimport "crypto/md5"\n\nfunc digest(data []byte) []byte {\n\th := md5.New()\n\treturn h.Sum(data)\n}\n'
    issues = [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message]
    assert len(issues) == 1
    assert issues[0].function_name == "digest"
    assert "MD5" in issues[0].message


def test_go_sha256_is_not_reported() -> None:
    source = 'package p\n\nimport "crypto/sha256"\n\nfunc digest(data []byte) [sha256.Size]byte {\n\treturn sha256.Sum256(data)\n}\n'
    assert [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == []


def test_go_sha1_without_import_is_not_reported() -> None:
    source = 'package p\n\nfunc login(password string) interface{} {\n\treturn sha1.Sum([]byte(password))\n}\n'
    assert [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == []


def test_go_commented_import_and_use_are_not_reported() -> None:
    source = 'package p\n\n// import "crypto/sha1"\n\nfunc login(password string) string {\n\t// return sha1.Sum([]byte(password))\n\treturn password\n}\n'
    assert [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == []


def test_weak_hash_is_coverage_not_verification_error() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(v: string) {\n  return createHash("md5").update(v).digest("hex");\n}\n'
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "typescript")
    assert result["success"] is True
    assert result["errors"] == []
    row = next(row for row in result["coverage_limitations"] if row["pattern"] == "weak_cryptographic_hash_evidence")
    assert "possible weak-crypto evidence" in row["detail"]
    assert "security context not established" in row["detail"]


def test_typescript_weak_hash_example_inside_string_is_not_reported() -> None:
    source = 'const example = `import { createHash } from "node:crypto";\nfunction f() { createHash("md5"); }`;\nfunction g() { return example; }\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_method_named_create_hash_is_not_reported() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(local: { createHash(v: string): string }) {\n  return local.createHash("md5");\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_shadowed_create_hash_is_not_reported() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f() {\n  const createHash = (v: string) => v;\n  return createHash("md5");\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_later_crypto_import_reports_weak_hash() -> None:
    source = 'import { readFileSync } from "node:fs";\nimport { createHash } from "node:crypto";\nfunction f(v: string) {\n  return createHash("md5").update(v).digest("hex");\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["f"]


def test_go_weak_hash_example_inside_string_is_not_reported() -> None:
    source = 'package p\n\nfunc example() string {\n\treturn `import "crypto/sha1"\nfunc f() { sha1.Sum(nil) }`\n}\n'
    assert [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == []


def test_go_shadowed_sha1_is_not_reported() -> None:
    source = 'package p\n\nimport "crypto/sha1"\n\ntype localHash struct{}\nfunc (localHash) Sum([]byte) [20]byte { return [20]byte{} }\n\nfunc login(password string) [20]byte {\n\tsha1 := localHash{}\n\treturn sha1.Sum([]byte(password))\n}\n'
    assert [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == []


def test_go_selector_containing_sha1_is_not_reported() -> None:
    source = 'package p\n\nimport "crypto/sha1"\n\nfunc login(local struct{ sha1 interface{ Sum([]byte) [20]byte } }, password string) [20]byte {\n\treturn local.sha1.Sum([]byte(password))\n}\n'
    assert [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == []


def test_go_sha1_parameter_shadow_is_not_reported() -> None:
    source = 'package p\n\nimport "crypto/sha1"\n\ntype localHash struct{}\nfunc (localHash) Sum([]byte) [20]byte { return [20]byte{} }\n\nfunc login(sha1 localHash, password string) [20]byte {\n\treturn sha1.Sum([]byte(password))\n}\n'
    assert [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == []


def test_typescript_inner_scope_shadow_does_not_hide_outer_crypto_call() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(x: boolean) {\n  if (x) {\n    const createHash = (v: string) => v;\n    createHash("md5");\n  }\n  return createHash("md5");\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["f"]


def test_typescript_regex_literal_quotes_do_not_hide_later_crypto_call() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(v: string) {\n  const pattern = /["\\\']/;\n  return createHash("md5").update(v).digest("hex");\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["f"]


def test_typescript_escaped_template_backtick_does_not_hide_later_crypto_call() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(v: string) {\n  const text = `escaped \\` tick`;\n  return createHash("md5").update(v).digest("hex");\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["f"]


def test_go_inner_scope_shadow_does_not_hide_outer_crypto_call() -> None:
    source = 'package p\n\nimport "crypto/sha1"\n\ntype localHash struct{}\nfunc (localHash) Sum([]byte) [20]byte { return [20]byte{} }\n\nfunc login(x bool, password string) [20]byte {\n\tif x {\n\t\tsha1 := localHash{}\n\t\t_ = sha1.Sum([]byte(password))\n\t}\n\treturn sha1.Sum([]byte(password))\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == ["login"]


def test_go_prefixed_var_name_does_not_shadow_sha1_package() -> None:
    source = 'package p\n\nimport "crypto/sha1"\n\nfunc login(data []byte) [sha1.Size]byte {\n\tvar sha1Digest = sha1.Sum(data)\n\treturn sha1Digest\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message] == ["login"]


def test_typescript_commented_hash_after_regex_is_not_reported() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f() {\n  const pattern = /["\\\']/;\n  // createHash("md5");\n  return pattern;\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_division_operators_do_not_hide_hash_call() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction f(n: number) {\n  const half = n++ / 2;\n  return createHash("md5").update(String(half)).digest("hex");\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["f"]


def test_go_same_named_methods_are_checked_independently() -> None:
    source = 'package p\n\nimport ("crypto/md5"; "crypto/sha1")\n\ntype A struct{}\ntype B struct{}\n\nfunc (A) digest(data []byte) []byte {\n\tsum := md5.Sum(data)\n\treturn sum[:]\n}\n\nfunc (B) digest(data []byte) []byte {\n\tsum := sha1.Sum(data)\n\treturn sum[:]\n}\n'
    issues = [i for i in _detect_safety_issues(source, "go") if "weak cryptographic hash" in i.message]
    assert len(issues) == 2
    assert {i.function_name for i in issues} == {"digest"}
    assert any("SHA1" in i.message for i in issues)


def test_typescript_tsx_component_hash_call_is_reported() -> None:
    source = 'import { createHash } from "node:crypto";\nexport function Badge(props: { value: string }) {\n  const digest = createHash("md5").update(props.value).digest("hex");\n  return <span>{digest}</span>;\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["Badge"]


def test_typescript_multiple_arrows_in_one_declaration_are_attributed_separately() -> None:
    source = 'import { createHash } from "node:crypto";\nconst first = () => 1, second = () => createHash("md5").digest("hex");\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["second"]


def test_typescript_same_named_methods_are_reported_independently() -> None:
    source = 'import { createHash } from "node:crypto";\nclass A { digest() { return createHash("md5").digest("hex"); } }\nclass B { digest() { return createHash("sha1").digest("hex"); } }\n'
    issues = [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message]
    assert len(issues) == 2
    assert any("MD5" in i.message for i in issues)
    assert any("SHA1" in i.message for i in issues)


def test_typescript_anonymous_callback_hash_is_attributed_to_outer_function() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction render(values: string[]) {\n  return values.map((value) => createHash("md5").update(value).digest("hex"));\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["render"]


def test_typescript_callback_parameter_shadows_imported_create_hash() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction render(values: string[]) {\n  return values.map((createHash) => createHash("md5"));\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def test_typescript_named_variable_function_expression_is_attributed() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction outer() {\n  const helper = function() { return createHash("sha1").digest("hex"); };\n  return helper();\n}\n'
    assert [i.function_name for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == ["helper"]


def test_typescript_callback_parameter_does_not_shadow_outer_hash_import() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction render(values: string[]) {\n  const mapped = values.map((createHash) => createHash("md5"));\n  return createHash("sha1").update(String(mapped)).digest("hex");\n}\n'
    issues = [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message]
    assert len(issues) == 1
    assert "SHA1" in issues[0].message


def test_typescript_local_create_hash_function_shadows_import() -> None:
    source = 'import { createHash } from "node:crypto";\nfunction outer() {\n  function createHash(input: string) { return input; }\n  return createHash("md5");\n}\n'
    assert [i for i in _detect_safety_issues(source, "typescript") if "weak cryptographic hash" in i.message] == []


def _sql_injection_issues(source: str):
    return [issue for issue in _detect_safety_issues(source, "python") if "SQL injection" in issue.message]


def test_python_sql_percent_alias_reports_injection() -> None:
    source = "def list_expenses(conn, user):\n    query = \"SELECT * FROM expenses WHERE user = '%s'\" % user\n    conn.execute(query)\n"
    issues = _sql_injection_issues(source)
    assert len(issues) == 1
    assert issues[0].function_name == "list_expenses"
    assert issues[0].handled_pattern == "sql_injection_construction_sink"


def test_python_sql_concatenated_execute_reports_injection() -> None:
    source = "def f(conn, user):\n    conn.execute('SELECT * FROM users WHERE name = ' + user)\n"
    assert [i.function_name for i in _sql_injection_issues(source)] == ["f"]


def test_python_sql_fstring_execute_reports_injection() -> None:
    source = "def f(conn, user):\n    conn.execute(f'SELECT * FROM users WHERE name = {user}')\n"
    assert [i.function_name for i in _sql_injection_issues(source)] == ["f"]


def test_python_sql_format_execute_reports_injection() -> None:
    source = "def f(conn, user):\n    conn.execute('SELECT * FROM users WHERE name = {}'.format(user))\n"
    assert [i.function_name for i in _sql_injection_issues(source)] == ["f"]


def test_python_parameterized_sql_is_not_reported() -> None:
    source = "def f(conn, user):\n    conn.execute('SELECT * FROM users WHERE name = ?', (user,))\n"
    assert _sql_injection_issues(source) == []


def test_python_static_sql_is_not_reported() -> None:
    source = "def f(conn):\n    conn.execute('SELECT * FROM users')\n"
    assert _sql_injection_issues(source) == []


def test_python_dynamic_non_sql_execute_is_not_reported() -> None:
    source = "def f(conn, value):\n    conn.execute('plain text ' + value)\n"
    assert _sql_injection_issues(source) == []


def test_python_sql_alias_reassigned_static_before_execute_is_not_reported() -> None:
    source = "def f(conn, user):\n    query = 'SELECT * FROM users WHERE name = ' + user\n    query = 'SELECT * FROM users'\n    conn.execute(query)\n"
    assert _sql_injection_issues(source) == []


def test_python_sql_dynamic_alias_after_execute_does_not_apply_backward() -> None:
    source = "def f(conn, user):\n    query = 'SELECT * FROM users'\n    conn.execute(query)\n    query = 'SELECT * FROM users WHERE name = ' + user\n"
    assert _sql_injection_issues(source) == []


def test_python_sql_injection_uses_innermost_function_name() -> None:
    source = "def outer(conn, user):\n    def inner():\n        conn.execute('SELECT * FROM users WHERE name = ' + user)\n"
    assert [i.function_name for i in _sql_injection_issues(source)] == ["inner"]


def test_python_sql_injection_sink_is_coverage_not_verification_error() -> None:
    source = "def f(conn, user):\n    conn.execute('SELECT * FROM users WHERE name = ' + user)\n"
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["success"] is True
    assert result["errors"] == []
    row = next(row for row in result["coverage_limitations"] if row["pattern"] == "sql_injection_construction_sink")
    assert "possible SQL injection" in row["detail"]
    assert "caller-controlled reachability not established" in row["detail"]


def test_python_sql_with_block_assignment_order_is_source_ordered() -> None:
    source = "def f(conn, user, cm):\n    with cm:\n        query = 'SELECT * FROM users WHERE name = ' + user\n    query = 'SELECT * FROM users'\n    conn.execute(query)\n"
    assert _sql_injection_issues(source) == []


def test_python_annotated_dynamic_sql_alias_reports_injection() -> None:
    source = "def f(conn, user):\n    query: str = 'SELECT * FROM users WHERE name = ' + user\n    conn.execute(query)\n"
    assert [i.function_name for i in _sql_injection_issues(source)] == ["f"]


def test_python_annotated_static_sql_reassignment_clears_alias() -> None:
    source = "def f(conn, user):\n    query = 'SELECT * FROM users WHERE name = ' + user\n    query: str = 'SELECT * FROM users'\n    conn.execute(query)\n"
    assert _sql_injection_issues(source) == []


def test_python_sql_execute_in_assignment_rhs_uses_previous_binding() -> None:
    source = "def f(conn, user):\n    query = 'SELECT * FROM users WHERE name = ' + user\n    query = conn.execute(query).fetchone()\n"
    assert [i.function_name for i in _sql_injection_issues(source)] == ["f"]


def test_python_same_named_methods_have_distinct_sql_alias_state() -> None:
    source = (
        "class A:\n"
        "    def run(self, conn, user):\n"
        "        query: str = 'SELECT * FROM users WHERE name = ' + user\n"
        "class B:\n"
        "    def run(self, conn, query):\n"
        "        conn.execute(query)\n"
    )
    assert _sql_injection_issues(source) == []


def test_python_else_branch_does_not_inherit_if_branch_sql_assignment() -> None:
    source = (
        "def f(conn, user, cond):\n"
        "    query = 'SELECT * FROM users'\n"
        "    if cond:\n"
        "        query: str = 'SELECT * FROM users WHERE name = ' + user\n"
        "    else:\n"
        "        conn.execute(query)\n"
    )
    assert _sql_injection_issues(source) == []


def test_python_returning_dynamic_branch_does_not_reach_later_execute() -> None:
    source = (
        "def f(conn, user, cond):\n"
        "    query = 'SELECT * FROM users'\n"
        "    if cond:\n"
        "        query = 'SELECT * FROM users WHERE name = ' + user\n"
        "        return None\n"
        "    conn.execute(query)\n"
    )
    assert _sql_injection_issues(source) == []


def test_python_nonreturning_dynamic_branch_still_reaches_later_execute() -> None:
    source = (
        "def f(conn, user, cond):\n"
        "    query = 'SELECT * FROM users'\n"
        "    if cond:\n"
        "        query = 'SELECT * FROM users WHERE name = ' + user\n"
        "    conn.execute(query)\n"
    )
    assert [i.function_name for i in _sql_injection_issues(source)] == ["f"]


def test_python_returning_dynamic_branch_reaches_finally_execute() -> None:
    source = (
        "def load(conn, user, cond):\n"
        "    query = 'SELECT * FROM users WHERE name = ?'\n"
        "    try:\n"
        "        if cond:\n"
        "            query = 'SELECT * FROM users WHERE name = %s' % user\n"
        "            return\n"
        "    finally:\n"
        "        conn.execute(query)\n"
    )
    assert [i.function_name for i in _sql_injection_issues(source)] == ["load"]


def test_python_raising_dynamic_branch_reaches_except_execute() -> None:
    source = (
        "def load(conn, user, cond):\n"
        "    query = 'SELECT * FROM users WHERE name = ?'\n"
        "    try:\n"
        "        if cond:\n"
        "            query = 'SELECT * FROM users WHERE name = %s' % user\n"
        "            raise ValueError('stop')\n"
        "    except ValueError:\n"
        "        conn.execute(query)\n"
    )
    assert [i.function_name for i in _sql_injection_issues(source)] == ["load"]


def test_python_returning_branch_does_not_reach_except_execute() -> None:
    source = (
        "def load(conn, user, cond):\n"
        "    query = 'SELECT * FROM users WHERE name = ?'\n"
        "    try:\n"
        "        if cond:\n"
        "            query = 'SELECT * FROM users WHERE name = %s' % user\n"
        "            return\n"
        "        raise ValueError('stop')\n"
        "    except Exception:\n"
        "        conn.execute(query)\n"
    )
    assert _sql_injection_issues(source) == []


def test_python_handler_static_reassignment_is_used_in_finally() -> None:
    source = (
        "def load(conn, user):\n"
        "    query = 'SELECT * FROM users WHERE name = ?'\n"
        "    try:\n"
        "        query = 'SELECT * FROM users WHERE name = %s' % user\n"
        "        raise ValueError('stop')\n"
        "    except Exception:\n"
        "        query = 'SELECT * FROM users WHERE name = ?'\n"
        "    finally:\n"
        "        conn.execute(query)\n"
    )
    assert _sql_injection_issues(source) == []


def test_python_returning_branch_does_not_reach_post_try_execute() -> None:
    source = (
        "def load(conn, user, cond):\n"
        "    query = 'SELECT * FROM users WHERE name = ?'\n"
        "    try:\n"
        "        if cond:\n"
        "            query = 'SELECT * FROM users WHERE name = %s' % user\n"
        "            return\n"
        "    except Exception:\n"
        "        pass\n"
        "    conn.execute(query)\n"
    )
    assert _sql_injection_issues(source) == []


def _html_injection_issues(source: str, language: str):
    return [issue for issue in _detect_safety_issues(source, language) if "XSS" in issue.message]


def test_python_unescaped_html_text_interpolation_reports_xss() -> None:
    source = "def render(user):\n    return f'<html><body>{user}</body></html>'\n"
    issues = _html_injection_issues(source, "python")
    assert len(issues) == 1
    assert issues[0].function_name == "render"
    assert issues[0].handled_pattern == "html_text_injection_sink"


def test_python_html_escape_interpolation_is_not_reported() -> None:
    source = "def render(user):\n    return f'<html><body>{html.escape(user)}</body></html>'\n"
    assert _html_injection_issues(source, "python") == []


def test_python_html_attribute_interpolation_is_outside_modeled_text_shape() -> None:
    source = "def render(user):\n    return f'<div class=\"{user}\">safe</div>'\n"
    assert _html_injection_issues(source, "python") == []


def test_python_assigned_html_composition_does_not_mask_inner_escape_fix() -> None:
    source = "def render(docs):\n    items = ''.join(f'<li>{html.escape(d)}</li>' for d in docs)\n    return f'<ul>{items}</ul>'\n"
    assert _html_injection_issues(source, "python") == []


def test_python_unescaped_html_uses_innermost_function_name() -> None:
    source = "def outer(user):\n    def inner():\n        return f'<p>{user}</p>'\n    return inner()\n"
    assert [i.function_name for i in _html_injection_issues(source, "python")] == ["inner"]


def test_typescript_unescaped_html_text_interpolation_reports_xss() -> None:
    source = "function render(title: string) {\n  return `<li class=\"task\">${title}</li>`;\n}\n"
    issues = _html_injection_issues(source, "typescript")
    assert len(issues) == 1
    assert issues[0].function_name == "render"
    assert issues[0].handled_pattern == "html_text_injection_sink"


def test_typescript_escape_html_interpolation_is_not_reported() -> None:
    source = "function render(title: string) {\n  return `<li>${escapeHtml(title)}</li>`;\n}\n"
    assert _html_injection_issues(source, "typescript") == []


def test_typescript_html_attribute_interpolation_is_outside_modeled_text_shape() -> None:
    source = "function render(status: string) {\n  return `<li class=\"${status}\">done</li>`;\n}\n"
    assert _html_injection_issues(source, "typescript") == []


def test_typescript_joined_html_composition_with_escaped_rows_is_not_reported() -> None:
    source = "function render(rows: string[]) {\n  const items = rows.map((row) => `<li>${escapeHtml(row)}</li>`);\n  return `<ul>${items.join(\"\\n\")}</ul>`;\n}\n"
    assert _html_injection_issues(source, "typescript") == []


def test_go_unescaped_html_printf_reports_xss() -> None:
    source = 'package p\n\nimport "fmt"\n\nfunc render(w interface{}, query string) {\n\tfmt.Fprintf(w, "<html><body>%s</body></html>", query)\n}\n'
    issues = _html_injection_issues(source, "go")
    assert len(issues) == 1
    assert issues[0].function_name == "render"
    assert issues[0].handled_pattern == "html_text_injection_sink"


def test_go_html_escape_printf_is_not_reported() -> None:
    source = 'package p\n\nimport ("fmt"; "html")\n\nfunc render(w interface{}, query string) {\n\tfmt.Fprintf(w, "<html><body>%s</body></html>", html.EscapeString(query))\n}\n'
    assert _html_injection_issues(source, "go") == []


def test_go_constant_html_printf_argument_is_not_reported() -> None:
    source = 'package p\n\nimport "fmt"\n\nfunc render(w interface{}) {\n\tfmt.Fprintf(w, "<html><body>%s</body></html>", "constant")\n}\n'
    assert _html_injection_issues(source, "go") == []


def test_go_html_attribute_printf_is_outside_modeled_text_shape() -> None:
    source = 'package p\n\nimport "fmt"\n\nfunc render(w interface{}, cls string) {\n\tfmt.Fprintf(w, "<div class=\"%s\">done</div>", cls)\n}\n'
    assert _html_injection_issues(source, "go") == []


def test_rust_inline_html_format_reports_xss() -> None:
    source = 'fn handle(key: &str) -> String {\n    format!("<html><body><div>key: {key}</div></body></html>")\n}\n'
    issues = _html_injection_issues(source, "rust")
    assert len(issues) == 1
    assert issues[0].function_name == "handle"
    assert issues[0].handled_pattern == "html_text_injection_sink"


def test_rust_positional_html_format_reports_xss() -> None:
    source = 'fn handle(key: &str) -> String {\n    format!("<div>{}</div>", key)\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "rust")] == ["handle"]


def test_rust_escaped_html_format_is_not_reported() -> None:
    source = 'fn handle(key: &str) -> String {\n    format!("<div>{}</div>", html_escape(&key))\n}\n'
    assert _html_injection_issues(source, "rust") == []


def test_rust_constant_placeholder_alone_is_not_reported() -> None:
    source = 'fn handle() -> String {\n    format!("{PAGE}<div>done</div>")\n}\n'
    assert _html_injection_issues(source, "rust") == []


def test_html_injection_sink_is_coverage_not_verification_error() -> None:
    source = "def render(user):\n    return f'<p>{user}</p>'\n"
    mumei = MagicMock()
    mumei.verify.return_value = {"success": True, "report": {"status": "verified"}, "stdout": "{}", "stderr": ""}
    result = ForeignCodeVerifier(mumei_client=mumei).verify(source, "python")
    assert result["success"] is True
    assert result["errors"] == []
    row = next(row for row in result["coverage_limitations"] if row["pattern"] == "html_text_injection_sink")
    assert "possible XSS" in row["detail"]
    assert "caller-controlled reachability not established" in row["detail"]


def test_go_mixed_printf_verbs_use_matching_arguments() -> None:
    source = 'package p\n\nimport "fmt"\n\nfunc render(w interface{}, query string) {\n\tfmt.Fprintf(w, "<p>%d:%s</p>", 1, query)\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "go")] == ["render"]


def test_python_same_named_methods_are_checked_independently_for_html() -> None:
    source = (
        "class A:\n"
        "    def render(self, user):\n"
        "        return f'<p>{user}</p>'\n"
        "class B:\n"
        "    def render(self, user):\n"
        "        return f'<p>{user}</p>'\n"
    )
    assert len(_html_injection_issues(source, "python")) == 2


def test_python_regex_escape_does_not_count_as_html_escape() -> None:
    source = "import re\ndef render(user):\n    return f'<p>{re.escape(user)}</p>'\n"
    assert [i.function_name for i in _html_injection_issues(source, "python")] == ["render"]


def test_typescript_partial_escape_does_not_hide_unescaped_part() -> None:
    source = "function render(user: string, other: string) {\n  return `<p>${user + escapeHtml(other)}</p>`;\n}\n"
    assert [i.function_name for i in _html_injection_issues(source, "typescript")] == ["render"]


def test_typescript_plain_label_join_is_not_treated_as_composed_html() -> None:
    source = "function render(labels: string[]) {\n  return `<div>${labels.join(', ')}</div>`;\n}\n"
    assert [i.function_name for i in _html_injection_issues(source, "typescript")] == ["render"]


def test_go_partial_escape_does_not_hide_unescaped_part() -> None:
    source = 'package p\n\nimport ("fmt"; "html")\n\nfunc render(w interface{}, query string, other string) {\n\tfmt.Fprintf(w, "<p>%s</p>", query + html.EscapeString(other))\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "go")] == ["render"]


def test_rust_escape_helper_must_be_whole_placeholder_expression() -> None:
    source = 'fn handle(key: String, other: &str) -> String {\n    format!("<div>{}</div>", key + &html_escape(other))\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "rust")] == ["handle"]


def test_go_printf_star_width_consumes_width_argument() -> None:
    source = 'package p\n\nimport "fmt"\n\nfunc render(w interface{}, query string) {\n\tfmt.Fprintf(w, "<p>%*d:%s</p>", 4, 1, query)\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "go")] == ["render"]


def test_go_explicit_printf_indexes_use_numbered_arguments() -> None:
    source = 'package p\n\nimport "fmt"\n\nfunc render(w interface{}, query string) {\n\tfmt.Fprintf(w, "<p>%d %[2]d %s</p>", 1, 2, query)\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "go")] == ["render"]


def test_python_direct_html_escape_import_is_recognized() -> None:
    source = "from html import escape\ndef render(user):\n    return f'<p>{escape(user)}</p>'\n"
    assert _html_injection_issues(source, "python") == []


def test_typescript_typed_mapped_rows_join_is_composed_html() -> None:
    source = "function render(rows: string[]) {\n  const items: string[] = rows.map((row) => `<i>${escapeHtml(row)}</i>`);\n  return `<div>${items.join('')}</div>`;\n}\n"
    assert _html_injection_issues(source, "typescript") == []


def test_rust_module_qualified_escape_is_recognized() -> None:
    source = 'fn handle(key: &str) -> String {\n    format!("<div>{}</div>", crate::html::html_escape(key))\n}\n'
    assert _html_injection_issues(source, "rust") == []


def test_go_explicit_star_width_uses_following_string_argument() -> None:
    source = 'package p\n\nimport "fmt"\n\nfunc render(w interface{}, query string) {\n\tfmt.Fprintf(w, "<p>%[1]*s</p>", 8, query)\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "go")] == ["render"]


def test_python_escape_parameter_shadows_direct_import() -> None:
    source = "from html import escape\ndef render(user, escape):\n    return f'<p>{escape(user)}</p>'\n"
    assert [i.function_name for i in _html_injection_issues(source, "python")] == ["render"]


def test_python_relative_html_import_is_not_trusted() -> None:
    source = "from .html import escape\ndef render(user):\n    return f'<p>{escape(user)}</p>'\n"
    assert [i.function_name for i in _html_injection_issues(source, "python")] == ["render"]


def test_typescript_typed_plain_map_join_is_not_composed_html() -> None:
    source = "function render(rows: string[]) {\n  const items: string[] = rows.map((row) => row.trim());\n  return `<div>${items.join('')}</div>`;\n}\n"
    assert [i.function_name for i in _html_injection_issues(source, "typescript")] == ["render"]


def test_rust_unescape_is_not_treated_as_escape() -> None:
    source = 'fn handle(key: &str) -> String {\n    format!("<div>{}</div>", crate::html::unescape_html(key))\n}\n'
    assert [i.function_name for i in _html_injection_issues(source, "rust")] == ["handle"]


def test_typescript_multiline_mapped_html_rows_are_composed_html() -> None:
    source = "function render(rows: string[]) {\n  const items: string[] = rows.map((row) =>\n    `<i>${escapeHtml(row)}</i>`\n  );\n  return `<div>${items.join('')}</div>`;\n}\n"
    assert _html_injection_issues(source, "typescript") == []


def test_python_escape_parameter_defaulted_to_imported_escape_is_trusted() -> None:
    source = "from html import escape\ndef render(user, escape=escape):\n    return f'<p>{escape(user)}</p>'\n"
    assert _html_injection_issues(source, "python") == []


def _swallowed_errors(source: str, language: str):
    return [issue for issue in _detect_safety_issues(source, language) if "malformed input" in issue.message or "malformed entries" in issue.message]


def test_python_broad_exception_parse_loop_is_error_evidence() -> None:
    source = (
        "def load_entries(rows):\n"
        "    entries = []\n"
        "    for row in rows:\n"
        "        try:\n"
        "            entries.append(parse_row(row))\n"
        "        except Exception:\n"
        "            break\n"
        "    return entries\n"
    )
    issues = _swallowed_errors(source, "python")
    assert [issue.function_name for issue in issues] == ["load_entries"]
    assert issues[0].handled_pattern is None


def test_python_bare_except_continue_parse_loop_is_error_evidence() -> None:
    source = (
        "def load(rows):\n"
        "    for row in rows:\n"
        "        try:\n"
        "            yield parse_row(row)\n"
        "        except:\n"
        "            continue\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "python")] == ["load"]


def test_python_specific_parse_exception_is_not_broad_swallow_evidence() -> None:
    source = (
        "def load(rows):\n"
        "    for row in rows:\n"
        "        try:\n"
        "            parse_row(row)\n"
        "        except ValueError:\n"
        "            continue\n"
    )
    assert _swallowed_errors(source, "python") == []


def test_python_broad_exception_outside_loop_is_not_reported() -> None:
    source = (
        "def load(row):\n"
        "    try:\n"
        "        return parse_row(row)\n"
        "    except Exception:\n"
        "        pass\n"
    )
    assert _swallowed_errors(source, "python") == []


def test_python_broad_exception_with_logging_is_not_silent() -> None:
    source = (
        "def load(rows):\n"
        "    for row in rows:\n"
        "        try:\n"
        "            parse_row(row)\n"
        "        except Exception as exc:\n"
        "            print(exc)\n"
        "            continue\n"
    )
    assert _swallowed_errors(source, "python") == []


def test_python_nonparse_broad_exception_is_not_reported() -> None:
    source = (
        "def load(rows):\n"
        "    for row in rows:\n"
        "        try:\n"
        "            row.flush()\n"
        "        except Exception:\n"
        "            continue\n"
    )
    assert _swallowed_errors(source, "python") == []


def test_go_bare_json_unmarshal_is_ignored_error_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func create(body []byte) {\n"
        "\tvar input itemInput\n"
        "\tjson.Unmarshal(body, &input)\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "go")] == ["create"]


def test_go_blank_time_parse_error_is_ignored_error_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"time\"\n\n"
        "func parseLine(field string) {\n"
        "\ttimestamp, _ := time.Parse(time.RFC3339, field)\n"
        "\t_ = timestamp\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "go")] == ["parseLine"]


def test_go_explicit_blank_decode_is_ignored_error_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func create(body []byte) {\n"
        "\tvar input itemInput\n"
        "\t_ = json.Unmarshal(body, &input)\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "go")] == ["create"]


def test_go_chained_decode_without_error_use_is_ignored_error_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func create(dec *json.Decoder) {\n"
        "\tvar input itemInput\n"
        "\tdec.Decode(&input)\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "go")] == ["create"]


def test_go_checked_decode_error_is_not_reported() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func create(dec *json.Decoder) error {\n"
        "\tvar input itemInput\n"
        "\tif err := dec.Decode(&input); err != nil {\n"
        "\t\treturn err\n"
        "\t}\n"
        "\treturn nil\n"
        "}\n"
    )
    assert _swallowed_errors(source, "go") == []


def test_go_checked_time_parse_error_is_not_reported() -> None:
    source = (
        "package p\n\n"
        "import \"time\"\n\n"
        "func parseLine(field string) error {\n"
        "\ttimestamp, err := time.Parse(time.RFC3339, field)\n"
        "\tif err != nil {\n"
        "\t\treturn err\n"
        "\t}\n"
        "\t_ = timestamp\n"
        "\treturn nil\n"
        "}\n"
    )
    assert _swallowed_errors(source, "go") == []


def test_rust_parse_unwrap_is_error_evidence() -> None:
    source = (
        "fn parse_cells(line: &str) -> Vec<i32> {\n"
        "    line.split_whitespace().map(|tok| tok.parse::<i32>().unwrap()).collect()\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "rust")] == ["parse_cells"]


def test_rust_parse_unwrap_or_fallback_is_not_reported() -> None:
    source = "fn parse_cell(tok: &str) -> i32 {\n    tok.parse::<i32>().unwrap_or(0)\n}\n"
    assert _swallowed_errors(source, "rust") == []


def test_rust_non_parse_unwrap_is_not_reported() -> None:
    source = "fn first(values: Vec<i32>) -> i32 {\n    values.into_iter().next().unwrap()\n}\n"
    assert _swallowed_errors(source, "rust") == []


def test_typescript_continue_catch_parse_loop_is_error_evidence() -> None:
    source = (
        "function parseItems(entries: string[]) {\n"
        "  const items = [];\n"
        "  for (const entry of entries) {\n"
        "    try { items.push(parseItem(entry)); } catch { continue; }\n"
        "  }\n"
        "  return items;\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "typescript")] == ["parseItems"]


def test_typescript_empty_catch_parse_loop_is_error_evidence() -> None:
    source = (
        "function parseItems(entries: string[]) {\n"
        "  for (const entry of entries) {\n"
        "    try { parseItem(entry); } catch { }\n"
        "  }\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "typescript")] == ["parseItems"]


def test_typescript_catch_break_parse_loop_is_error_evidence() -> None:
    source = (
        "const parseItems = (entries: string[]) => {\n"
        "  for (const entry of entries) {\n"
        "    try { parseItem(entry); } catch (err) { break; }\n"
        "  }\n"
        "};\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "typescript")] == ["parseItems"]


def test_typescript_rethrown_parse_exception_is_not_reported() -> None:
    source = (
        "function parseItems(entries: string[]) {\n"
        "  for (const entry of entries) {\n"
        "    try { parseItem(entry); } catch (err) { throw err; }\n"
        "  }\n"
        "}\n"
    )
    assert _swallowed_errors(source, "typescript") == []


def test_typescript_catch_outside_loop_is_not_reported() -> None:
    source = "function parseOne(entry: string) {\n  try { return parseItem(entry); } catch { }\n}\n"
    assert _swallowed_errors(source, "typescript") == []


def test_typescript_nonparse_catch_is_not_reported() -> None:
    source = (
        "function flushAll(items: {flush(): void}[]) {\n"
        "  for (const item of items) {\n"
        "    try { item.flush(); } catch { continue; }\n"
        "  }\n"
        "}\n"
    )
    assert _swallowed_errors(source, "typescript") == []


def test_go_existing_variable_blank_parse_error_is_error_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"time\"\n\n"
        "func parseLine(field string) {\n"
        "\tvar timestamp time.Time\n"
        "\ttimestamp, _ = time.Parse(time.RFC3339, field)\n"
        "\t_ = timestamp\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "go")] == ["parseLine"]


def test_go_utf8_decode_rune_blank_width_is_not_error_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"unicode/utf8\"\n\n"
        "func width(s string) {\n"
        "\tr, _ := utf8.DecodeRuneInString(s)\n"
        "\t_ = r\n"
        "}\n"
    )
    assert _swallowed_errors(source, "go") == []


def test_go_inline_decoder_error_check_is_not_reported() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func create(decoderBody interface{}) error {\n"
        "\tvar input itemInput\n"
        "\tif err := json.NewDecoder(decoderBody).Decode(&input); err != nil {\n"
        "\t\treturn err\n"
        "\t}\n"
        "\treturn nil\n"
        "}\n"
    )
    assert _swallowed_errors(source, "go") == []


def test_go_decoder_error_checked_in_if_condition_is_not_reported() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func create(decoderBody interface{}) error {\n"
        "\tvar input itemInput\n"
        "\tif dec := json.NewDecoder(decoderBody); dec.Decode(&input) != nil {\n"
        "\t\treturn errInvalidInput\n"
        "\t}\n"
        "\treturn nil\n"
        "}\n"
    )
    assert _swallowed_errors(source, "go") == []


def test_go_decode_inside_if_body_remains_error_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func parse(dec *json.Decoder) {\n"
        "\tvar input itemInput\n"
        "\tif true {\n"
        "\t\tdec.Decode(&input)\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "go")] == ["parse"]


def test_go_decode_fallback_does_not_report_direct_decode() -> None:
    source = (
        "package p\n\n"
        "import \"encoding/json\"\n\n"
        "func create(dec *json.Decoder) {\n"
        "\tvar input itemInput\n"
        "\tdec.Decode(&input)\n"
        "}\n"
    )
    with (
        patch("agent.strategies.foreign_code_strategy_helpers.tree_sitter_extract.extract_functions", return_value=None),
        patch("agent.strategies.foreign_code_strategy_helpers.tree_sitter_extract.parse", return_value=(None, b"")),
    ):
        assert _swallowed_errors(source, "go") == []


def test_python_match_case_broad_exception_parse_loop_is_error_evidence() -> None:
    source = (
        "def load(rows):\n"
        "    for row in rows:\n"
        "        match row:\n"
        "            case dict():\n"
        "                try:\n"
        "                    parse_row(row)\n"
        "                except Exception:\n"
        "                    continue\n"
        "            case _:\n"
        "                pass\n"
    )
    assert [issue.function_name for issue in _swallowed_errors(source, "python")] == ["load"]


def _resource_leaks(source: str, language: str):
    return [issue for issue in _detect_safety_issues(source, language) if "resource can leak" in issue.message]


def test_python_acquire_return_before_release_is_resource_leak_evidence() -> None:
    source = (
        "def create_expense():\n"
        "    request_id, conn = DB.acquire()\n"
        "    try:\n"
        "        data = read_json()\n"
        "    except Exception:\n"
        "        return\n"
        "    conn.execute('insert')\n"
        "    DB.release(request_id)\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "python")] == ["create_expense"]


def test_python_release_before_return_is_not_resource_leak_evidence() -> None:
    source = (
        "def create_expense():\n"
        "    request_id, conn = DB.acquire()\n"
        "    if invalid():\n"
        "        DB.release(request_id)\n"
        "        return\n"
        "    DB.release(request_id)\n"
    )
    assert _resource_leaks(source, "python") == []


def test_python_finally_release_is_not_resource_leak_evidence() -> None:
    source = (
        "def create_expense():\n"
        "    request_id, conn = DB.acquire()\n"
        "    try:\n"
        "        if invalid():\n"
        "            return\n"
        "    finally:\n"
        "        DB.release(request_id)\n"
    )
    assert _resource_leaks(source, "python") == []


def test_python_nested_function_return_is_not_outer_resource_leak_evidence() -> None:
    source = (
        "def outer():\n"
        "    request_id, conn = DB.acquire()\n"
        "    def nested():\n"
        "        return\n"
        "    nested()\n"
        "    DB.release(request_id)\n"
    )
    assert _resource_leaks(source, "python") == []


def test_go_open_without_close_is_resource_leak_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"os\"\n\n"
        "func audit() {\n"
        "\tfile, _ := os.OpenFile(\"requests.log\", os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)\n"
        "\tif file != nil {\n"
        "\t\t_, _ = file.WriteString(\"x\")\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["audit"]


def test_go_open_close_and_escape_negative_controls() -> None:
    closed = (
        "package p\nfunc read() {\n"
        "\tfile, err := os.Open(\"x\")\n"
        "\tif err == nil { defer file.Close() }\n"
        "}\n"
    )
    returned = (
        "package p\nfunc open() *os.File {\n"
        "\tfile, err := os.Open(\"x\")\n"
        "\tif err != nil { return }\n"
        "\treturn file\n"
        "}\n"
    )
    passed = (
        "package p\nfunc read() {\n"
        "\tfile, err := os.Open(\"x\")\n"
        "\tif err == nil { consume(file) }\n"
        "}\n"
    )
    for source in (closed, returned, passed):
        assert _resource_leaks(source, "go") == []


def test_python_checked_or_returned_acquire_is_not_resource_leak_evidence() -> None:
    checked = (
        "def acquire_lock():\n"
        "    acquired = DB.acquire()\n"
        "    if not acquired:\n"
        "        return\n"
        "    DB.release()\n"
    )
    escaped = (
        "def resource():\n"
        "    resource = DB.acquire()\n"
        "    return resource\n"
    )
    for source in (checked, escaped):
        assert _resource_leaks(source, "python") == []


def test_go_later_file_argument_and_method_result_controls() -> None:
    later_argument = (
        "package p\nfunc read(ctx context.Context) {\n"
        "\tfile, err := os.Open(\"x\")\n"
        "\tif err == nil { consume(context.Background(), file) }\n"
        "}\n"
    )
    assert _resource_leaks(later_argument, "go") == []
    method_value = (
        "package p\nfunc read() error {\n"
        "\tfile, err := os.Open(\"x\")\n"
        "\tif err != nil { return err }\n"
        "\treturn file.Sync()\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(method_value, "go")] == ["read"]


def test_python_failure_or_escape_branch_does_not_hide_other_leak_path() -> None:
    checked_then_leak = (
        "def acquire_lock():\n"
        "    acquired = DB.acquire()\n"
        "    if not acquired:\n"
        "        return\n"
        "    if busy():\n"
        "        return\n"
        "    DB.release()\n"
    )
    escape_then_leak = (
        "def resource():\n"
        "    resource = DB.acquire()\n"
        "    if cached():\n"
        "        return resource\n"
        "    if busy():\n"
        "        return\n"
        "    DB.release()\n"
    )
    for source in (checked_then_leak, escape_then_leak):
        assert len(_resource_leaks(source, "python")) == 1


def test_go_same_line_returned_file_is_not_resource_leak_evidence() -> None:
    source = (
        "package p\nfunc open() *os.File {\n"
        "\tfile, err := os.Open(\"x\")\n"
        "\tif err == nil { return file}\n"
        "\treturn nil\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []

def test_python_success_escape_tail_failure_return_is_not_leak() -> None:
    source = (
        "def resource():\n"
        "    resource = DB.acquire()\n"
        "    if resource:\n"
        "        return resource\n"
        "    return None\n"
    )
    assert _resource_leaks(source, "python") == []


def test_go_composite_literal_file_string_still_leaks() -> None:
    source = (
        "package p\nfunc name() string {\n"
        "\tfile, err := os.Open(\"x\")\n"
        "\tif err != nil { return \"\" }\n"
        "\treturn struct{ string }{file.Name()}.string\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["name"]


def test_go_method_and_address_return_are_not_resource_leaks() -> None:
    method = "package p\nfunc (s server) open() *os.File {\n\tfile, err := os.Open(\"x\")\n\tif err == nil { return file}\n\treturn nil\n}\n"
    address = "package p\nfunc open() **os.File {\n\tfile, err := os.Open(\"x\")\n\tif err == nil { return &file }\n\treturn nil\n}\n"
    assert _resource_leaks(method, "go") == []
    assert _resource_leaks(address, "go") == []


def test_go_loop_deferred_close_is_resource_accumulation_evidence() -> None:
    source = (
        "package p\n\n"
        "import \"os\"\n\n"
        "func readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil {\n"
        "\t\t\tcontinue\n"
        "\t\t}\n"
        "\t\tdefer file.Close()\n"
        "\t\tconsume(file)\n"
        "\t}\n"
        "}\n"
    )
    issues = _resource_leaks(source, "go")
    assert [issue.function_name for issue in issues] == ["readFiles"]
    assert "inside a loop" in issues[0].message


def test_go_loop_direct_close_is_not_resource_accumulation_evidence() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tconsume(file)\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_function_scope_defer_after_open_is_not_loop_accumulation_evidence() -> None:
    source = (
        "package p\nfunc read(path string) {\n"
        "\tfile, err := os.Open(path)\n"
        "\tif err != nil { return }\n"
        "\tdefer file.Close()\n"
        "\tfor _, line := range lines(file) { consume(line) }\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_loop_deferred_close_without_open_is_not_resource_evidence() -> None:
    source = (
        "package p\nfunc closeAll(files []*os.File) {\n"
        "\tfor _, file := range files {\n"
        "\t\tdefer file.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_nested_function_literal_open_does_not_match_outer_loop_defer() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfile, err := os.Open(\"outer\")\n"
        "\tif err != nil { return }\n"
        "\tfor _, path := range paths {\n"
        "\t\tgo func() {\n"
        "\t\t\tfile, err := os.Open(path)\n"
        "\t\t\tif err != nil { return }\n"
        "\t\t\tconsume(file)\n"
        "\t\t}()\n"
        "\t\tdefer file.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_defer_inside_func_literal_is_not_outer_loop_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfunc() {\n"
        "\t\t\tfile, err := os.Open(path)\n"
        "\t\t\tif err != nil { return }\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tconsume(file)\n"
        "\t\t}()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_shadowed_open_in_inner_block_does_not_match_outer_defer() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfile, err := os.Open(\"outer\")\n"
        "\tif err != nil { return }\n"
        "\tfor _, path := range paths {\n"
        "\t\t{\n"
        "\t\t\tfile, err := os.Open(path)\n"
        "\t\t\tif err != nil { continue }\n"
        "\t\t\tconsume(file)\n"
        "\t\t\tfile.Close()\n"
        "\t\t}\n"
        "\t\tdefer file.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_same_named_methods_on_different_types_are_each_reported() -> None:
    source = (
        "package p\n"
        "type a struct{}\ntype b struct{}\n"
        "func (a) read(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t}\n"
        "}\n"
        "func (b) read(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert len(_resource_leaks(source, "go")) == 2


def test_go_loop_defer_inside_error_branch_is_accumulation_evidence() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err == nil {\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tconsume(file)\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_for_init_open_is_not_per_iteration_accumulation_evidence() -> None:
    source = (
        "package p\nfunc read(path string, rows int) {\n"
        "\tfor file, err := os.Open(path); err == nil && rows > 0; rows-- {\n"
        "\t\tdefer file.Close()\n"
        "\t\tconsume(file)\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_worker_literal_loop_defer_is_accumulation_evidence() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tgo func() {\n"
        "\t\tfor _, path := range paths {\n"
        "\t\t\tfile, err := os.Open(path)\n"
        "\t\t\tif err != nil { continue }\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tconsume(file)\n"
        "\t\t}\n"
        "\t}()\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_if_init_open_does_not_match_defer_after_if() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfile, err := os.Open(\"outer\")\n"
        "\tif err != nil { return }\n"
        "\tfor _, path := range paths {\n"
        "\t\tif file, err := os.Open(path); err == nil {\n"
        "\t\t\tconsume(file)\n"
        "\t\t\tfile.Close()\n"
        "\t\t}\n"
        "\t\tdefer file.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_separate_worker_literals_are_each_reported() -> None:
    worker = (
        "\tgo func() {\n"
        "\t\tfor _, path := range paths {\n"
        "\t\t\tfile, err := os.Open(path)\n"
        "\t\t\tif err != nil { continue }\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tconsume(file)\n"
        "\t\t}\n"
        "\t}()\n"
    )
    source = "package p\nfunc readFiles(paths []string) {\n" + worker + worker + "}\n"
    assert len(_resource_leaks(source, "go")) == 2


def test_go_inner_loop_init_open_in_outer_loop_is_accumulation_evidence() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfor file, err := os.Open(path); err == nil; {\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tconsume(file)\n"
        "\t\t\tbreak\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_switch_init_open_in_loop_is_accumulation_evidence() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tswitch file, err := os.Open(path); err {\n"
        "\t\tcase nil:\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tconsume(file)\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_direct_close_and_redundant_defer_is_not_accumulation_evidence() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tconsume(file)\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_continue_bypassing_direct_close_still_reports_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif noisy() { continue }\n"
        "\t\tconsume(file)\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_shadowed_inner_close_does_not_suppress_outer_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\t{\n"
        "\t\t\tfile, err := os.Open(\"other\")\n"
        "\t\t\tif err == nil { file.Close() }\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_if_init_close_suppresses_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif err := file.Close(); err != nil { report(err) }\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_close_after_branch_suppresses_branch_defer_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tif useDeferred() {\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t}\n"
        "\t\tconsume(file)\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_inner_loop_break_does_not_prevent_outer_close_suppression() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tfor {\n"
        "\t\t\tbreak\n"
        "\t\t}\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_short_circuited_close_does_not_suppress_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif keepOpen() || file.Close() != nil { report() }\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_reassigned_error_guard_does_not_validate_close() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\t_, err = file.Stat()\n"
        "\t\tif err != nil { continue }\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go")] == ["readFiles"]


def test_go_same_branch_direct_close_suppresses_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tif enabled() {\n"
        "\t\t\tfile, err := os.Open(path)\n"
        "\t\t\tif err != nil { continue }\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tconsume(file)\n"
        "\t\t\tfile.Close()\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    assert _resource_leaks(source, "go") == []


def test_go_open_after_defer_does_not_count_as_loop_open() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tvar file *os.File\n"
        "\tfor _, path := range paths {\n"
        "\t\tdefer file.Close()\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t}\n"
        "}\n"
    )
    assert [issue for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == []


def test_go_condition_close_suppresses_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif file.Close() != nil { report() }\n"
        "\t}\n"
        "}\n"
    )
    assert [issue for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == []


def test_go_error_log_text_does_not_invalidate_open_guard() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { log.Printf(\"err=%v\", err); continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == []


def test_go_shadowed_if_initializer_close_does_not_suppress_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif file := openOther(); file.Close() != nil { report() }\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == ["readFiles"]


def test_go_func_literal_condition_close_does_not_suppress_accumulation() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif func() error { if skip() { return nil }; return file.Close() }() != nil { report() }\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == ["readFiles"]


def test_go_error_index_write_does_not_invalidate_open_guard() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { pathsByError[err] = path; continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == []


def test_go_inner_scope_file_shadow_does_not_invalidate_outer_close() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif verbose() {\n"
        "\t\t\tfile := openOther()\n"
        "\t\t\tinspect(file)\n"
        "\t\t}\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == []


def test_go_parenthesized_error_assignment_invalidates_open_guard() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif (err) = consume(file); err != nil { continue }\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == ["readFiles"]


def test_go_close_outside_shadow_scope_does_not_suppress_inner_defer() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tdefer file.Close()\n"
        "\t\tif verbose() {\n"
        "\t\t\tfile, err := os.Open(path)\n"
        "\t\t\tif err == nil {\n"
        "\t\t\t\tdefer file.Close()\n"
        "\t\t\t}\n"
        "\t\t}\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == ["readFiles"]


def test_go_success_else_continue_does_not_count_as_open_failure_guard() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil {\n"
        "\t\t\tcontinue\n"
        "\t\t} else {\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tcontinue\n"
        "\t\t}\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == ["readFiles"]


def test_go_error_update_inside_failure_branch_preserves_open_guard() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil {\n"
        "\t\t\t(err) = wrapError(err)\n"
        "\t\t\tcontinue\n"
        "\t\t}\n"
        "\t\tdefer file.Close()\n"
        "\t\tfile.Close()\n"
        "\t}\n"
        "}\n"
    )
    assert [issue for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == []


def test_go_outer_error_reassignment_invalidates_nested_open_guard() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\t_, err = file.Stat()\n"
        "\t\tif nested() {\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tif err != nil { continue }\n"
        "\t\t\tfile.Close()\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    assert [issue.function_name for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == ["readFiles"]


def test_go_exclusive_branch_assignment_does_not_invalidate_else_close() -> None:
    source = (
        "package p\nfunc readFiles(paths []string) {\n"
        "\tfor _, path := range paths {\n"
        "\t\tfile, err := os.Open(path)\n"
        "\t\tif err != nil { continue }\n"
        "\t\tif useOther() {\n"
        "\t\t\tfile = otherFile\n"
        "\t\t\tuse(file)\n"
        "\t\t} else {\n"
        "\t\t\tdefer file.Close()\n"
        "\t\t\tfile.Close()\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    assert [issue for issue in _resource_leaks(source, "go") if "defers closing" in issue.message] == []

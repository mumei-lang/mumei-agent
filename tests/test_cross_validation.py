"""Tests for P14 cross-validation flows."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent.config import AgentConfig
from agent.cross_validation import (
    CrossValidationIssue,
    _with_spec_code_source_lines,
    build_validate_code_to_spec_parser,
    build_validate_code_parser,
    build_validate_spec_to_code_parser,
    build_validate_spec_parser,
    main_validate_spec,
    main_validate_spec_to_code,
    validate_code_to_spec,
    main_validate_code,
    validate_foreign_code,
    validate_nl_spec,
    validate_spec_to_code,
)
from agent.conformance_verifier import verify_conformance
from agent.cross_validation_models import ContractParam, MumeiContractAtom
from agent.cross_validation_report import _suggest_fix
from agent.report_formatter import format_cross_validation_report
from agent.verify_conformance import (
    _emit as emit_conformance_report,
    build_parser as build_verify_conformance_parser,
)
from agent.prompts.conformance_verification import build_conformance_verification_prompt
from agent.prompts.cross_validation_code import build_code_cross_validation_prompt
from agent.prompts.cross_validation_nl import build_nl_cross_validation_prompt


FIXTURES = Path(__file__).parent / "fixtures"


def test_validate_nl_spec_detects_contradiction_ambiguity_and_unsat_contract() -> None:
    spec = (
        "常に残高を更新する、かつ決して残高を更新する。"
        "入力は適切に検証する。"
        "requires: x > 0 && x < 0;\n"
        "ensures: result == x;"
    )

    result = validate_nl_spec(
        spec,
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert result.contradictions
    assert result.ambiguities
    assert result.satisfiable is False
    assert any(issue.kind == "overconstraint" for issue in result.overconstraints)
    issues = [*result.contradictions, *result.ambiguities, *result.overconstraints]
    assert issues
    assert all(issue.fix_suggestion for issue in issues)


def test_validate_foreign_code_infers_python_contract_and_runs_mumei() -> None:
    code = "def add(a: int, b: int) -> int:\n    return a + b\n"
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            code,
            "python",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is True
    assert result.verdict == "verified"
    assert result.language == "python"
    assert result.inferred_atoms[0].name == "add"
    assert result.inferred_atoms[0].ensures == "result == a + b"
    assert "trusted atom add" in result.mumei_source
    mumei.verify.assert_called_once()


def test_validate_foreign_code_adds_division_safety_precondition() -> None:
    code = "def divide(a: int, b: int) -> int:\n    return a // b\n"
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            code,
            "python",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is True
    assert result.verdict == "verified"
    assert result.inferred_atoms[0].requires == "b != 0"


def test_validate_foreign_code_infers_multilanguage_safety_contracts() -> None:
    fixtures = [
        (
            "rust",
            "pub fn add(a: i64, b: i64) -> i64 { a + b }\n",
            "a + b <= 9223372036854775807",
        ),
        (
            "typescript",
            "export function len(name?: string): number { return name!.length; }\n",
            "name != null",
        ),
        (
            "go",
            "package lists\nfunc nth(values []int, idx int) int { return values[idx] }\n",
            "idx < len_values",
        ),
        (
            "go",
            "package calc\nfunc add(a int, b int) int { return a + b }\n",
            "a + b <= 9223372036854775807",
        ),
        (
            "go",
            "package users\nfunc age(user *User) int { return user.Age }\n",
            "user != nil",
        ),
        (
            "solidity",
            "function add(uint256 a, uint256 b) public pure returns (uint256) "
            "{ return a + b; }\n",
            "a + b <= 115792089237316195423570985008687907853269984665640564039457584007913129639935",
        ),
    ]
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    for language, code, expected_requires in fixtures:
        with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
            result = validate_foreign_code(
                code,
                language,
                config=AgentConfig(api_key=""),
                use_llm=False,
                run_mumei=True,
            )

        assert result.success is True
        assert result.verdict == "verified"
        assert result.language == language
        assert result.inferred_atoms
        assert expected_requires in result.inferred_atoms[0].requires


def test_validate_foreign_code_reports_solidity_reentrancy_and_access_control() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            source,
            "solidity",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    messages = [issue.message for issue in result.issues]

    assert result.success is False
    assert result.verdict == "refuted"
    assert any("may be vulnerable to reentrancy" in message for message in messages)
    assert any("Checks-Effects-Interactions" in message for message in messages)
    assert any("no access-control guard" in message for message in messages)
    assert any("withdraw" in message and "reentrancy" in message for message in messages)
    assert any("setOwner" in message and "access-control guard" in message for message in messages)
    assert all("withdrawAll" not in message for message in messages)
    assert all("getBalance" not in message for message in messages)


def test_validate_foreign_code_emits_fix_suggestions_for_violations() -> None:
    """V1-B-3: every validate-code violation carries a concrete fix hint inside
    the existing issue structure (no new top-level keys, no auto-apply)."""
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            source,
            "solidity",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.issues
    assert all(issue.fix_suggestion for issue in result.issues)
    reentrancy = next(
        issue for issue in result.issues if "reentrancy" in issue.message
    )
    assert "nonReentrant" in reentrancy.fix_suggestion
    access = next(
        issue for issue in result.issues if "access-control" in issue.message
    )
    assert "onlyOwner" in access.fix_suggestion
    assert "msg.sender" in access.fix_suggestion


def test_validate_foreign_code_mumei_failure_carries_fix_suggestion(tmp_path: Path) -> None:
    source = tmp_path / "unsat.go"
    source.write_text(
        "package demo\nfunc size(input []byte) int { return len(input) + 1 }\n",
        encoding="utf-8",
    )
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": False,
        "report": {"status": "failed"},
        "stdout": "",
        "stderr": "verification failed",
    }

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            source.read_text(encoding="utf-8"),
            "go",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    verification_issues = [issue for issue in result.issues if issue.kind == "verification"]
    assert verification_issues
    assert all(issue.fix_suggestion for issue in verification_issues)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "Solidity function `withdraw` may be vulnerable to reentrancy",
            "nonReentrant",
        ),
        (
            "function has no access-control guard",
            "onlyOwner",
        ),
        (
            "division may divide by zero",
            "divisor != 0",
        ),
        (
            "addition can overflow the declared type",
            "max_value - b",
        ),
        (
            "index expression without a bounds contract",
            "0 <= index",
        ),
        (
            "withdraw can return a balance that goes negative",
            "amount > 0",
        ),
        (
            "the inferred contract is unsatisfiable",
            "unsatisfiable",
        ),
    ],
)
def test_suggest_fix_verification_templates(message: str, expected: str) -> None:
    suggestion = _suggest_fix("verification", message, "")

    assert expected in suggestion


def test_suggest_fix_unsat_not_shadowed_by_nullish_evidence() -> None:
    """Serialized verify evidence often contains bare `None`/`null` fields; an
    unsat finding must still route to the satisfiability template."""
    suggestion = _suggest_fix(
        "verification",
        "mumei verify reported an unsatisfied or inconsistent inferred contract.",
        "{'status': 'failed', 'counterexample': None, 'certificate': null}",
    )

    assert "unsatisfiable or inconsistent" in suggestion


def test_suggest_fix_verification_keyword_precision() -> None:
    """Left-boundary stems reject embedded-substring false positives."""
    suggestion = _suggest_fix(
        "verification",
        "each individual element is compared on this path",
        "",
    )
    assert "divisor != 0" not in suggestion
    assert "explicit guard" in suggestion

    suggestion = _suggest_fix(
        "verification",
        "the returned value is a vanilla scalar",
        "",
    )
    assert "value != null" not in suggestion


@pytest.mark.parametrize(
    ("language", "message", "line", "expected_condition"),
    [
        (
            "go",
            "Go function `nth` can index `values[idx]` without a bounds contract",
            2,
            "0 <= idx && idx < len(values)",
        ),
        (
            "python",
            "Python function `get` can index `rows[i]` without a bounds contract",
            1,
            "0 <= i && i < len(rows)",
        ),
        (
            "typescript",
            "TypeScript function `first` can index `items[k]` without a bounds contract",
            1,
            "0 <= k && k < items.length",
        ),
        (
            "python",
            "Python function `divide` can divide by `b` without an enforced non-zero precondition",
            1,
            "b != 0",
        ),
        (
            "go",
            "Go function `age` can dereference `user` without a non-nil contract",
            2,
            "user != nil",
        ),
        (
            "python",
            "Python function `age` can dereference `user` without a non-null contract",
            1,
            "user is not None",
        ),
        (
            "typescript",
            "TypeScript function `len` can dereference `name` without a non-null contract",
            1,
            "name != null && name != undefined",
        ),
        (
            "go",
            "Go function `add` can overflow `a + b` without an arithmetic bounds contract",
            2,
            "a + b <= 9223372036854775807",
        ),
        (
            "solidity",
            "Solidity function `add` can overflow `a + b` without a uint256 bounds contract",
            1,
            "115792089237316195423570985008687907853269984665640564039457584007913129639935",
        ),
    ],
)
def test_suggest_fix_renders_anchored_diff(
    language: str, message: str, line: int, expected_condition: str
) -> None:
    signatures = {
        "python": "def f(x):\n",
        "go": "func f(x int) int {\n",
        "typescript": "export function f(x: number): number {\n",
        "solidity": "function f(uint256 x) public {\n",
    }
    code_lines = (["package demo\n"] if language == "go" else []) + [
        signatures[language]
    ] + ["    return x\n"]
    code = "".join(code_lines)

    suggestion = _suggest_fix(
        "verification",
        message,
        "",
        code=code,
        language=language,
        source_line=line,
        location="f",
    )

    assert "Suggested diff" in suggestion
    assert "```diff" in suggestion
    assert "requires:" in suggestion
    assert expected_condition in suggestion
    assert signatures[language].strip() in suggestion


def test_suggest_fix_solidity_advisory_diffs() -> None:
    code = "contract Vault {\n    function withdraw(uint256 amount) public {\n    }\n}\n"
    access = _suggest_fix(
        "verification",
        "Solidity function `withdraw` is an externally callable state-mutating "
        "function with no access-control guard",
        "",
        code=code,
        language="solidity",
        source_line=2,
        location="withdraw",
    )
    assert "Suggested diff" in access
    assert "require(msg.sender == owner" in access

    reentrancy = _suggest_fix(
        "verification",
        "Solidity function `withdraw` may be vulnerable to reentrancy",
        "",
        code=code,
        language="solidity",
        source_line=2,
        location="withdraw",
    )
    assert "```diff" in reentrancy
    assert "nonReentrant {" in reentrancy


def test_suggest_fix_no_diff_without_anchor_or_condition() -> None:
    # No source line -> text hint only.
    suggestion = _suggest_fix(
        "verification",
        "Go function `nth` can index `values[idx]` without a bounds contract",
        "",
        code="func nth() {}",
        language="go",
    )
    assert "Suggested diff" not in suggestion

    # Unrecognizable condition -> text hint only.
    suggestion = _suggest_fix(
        "verification",
        "the inferred contract is unsatisfiable",
        "",
        code="func f() {}",
        language="go",
        source_line=1,
        location="f",
    )
    assert "Suggested diff" not in suggestion


def test_validate_foreign_code_fix_suggestions_include_diff_block() -> None:
    source = (FIXTURES / "sample_solidity_vulnerable.sol").read_text(encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            source,
            "solidity",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    access = next(
        issue for issue in result.issues if "access-control" in issue.message
    )
    assert "Suggested diff" in access.fix_suggestion
    assert "require(msg.sender == owner" in access.fix_suggestion
    assert access.source_line > 0


def test_validate_foreign_code_preserves_typescript_signature_types() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }
    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            "export function isEmpty(name?: string): boolean { return name!.length == 0; }\n",
            "typescript",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is True
    assert result.inferred_atoms[0].params[0].type == "Str"
    assert result.inferred_atoms[0].return_type == "bool"


def test_validate_foreign_code_typescript_const_with_type_annotation() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }
    source = "type Auth = (req: Request) => { username: string; password: string } | undefined\nexport const auth: Auth = (req: Request) => {\n  return { username: 'a', password: 'b' }\n}\n"
    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            source,
            "typescript",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is True
    assert result.inferred_atoms[0].name == "auth"
    assert result.inferred_atoms[0].params[0].type == "i64"
    assert result.inferred_atoms[0].return_type == "i64"


def test_validate_foreign_code_go_ignores_package_selector_for_nil_contract() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }
    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            'package demo\nimport "math"\nfunc abs(x int) int { return math.Abs(x) }\n',
            "go",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is True
    assert result.inferred_atoms[0].requires == "true"
    assert "math != nil" not in result.mumei_source


def test_validate_foreign_code_go_extracts_method_receiver() -> None:
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }
    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            "package users\nfunc (u *User) Age() int { return u.Age }\n",
            "go",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is True
    assert result.inferred_atoms[0].name == "Age"
    assert result.inferred_atoms[0].params[0].name == "u"
    assert result.inferred_atoms[0].requires == "u != nil"


def test_validate_foreign_code_without_mumei_stays_verified(tmp_path: Path) -> None:
    source = tmp_path / "add.py"
    source.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    result = validate_foreign_code(
        source.read_text(encoding="utf-8"),
        "python",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    args = build_validate_code_parser().parse_args(
        ["--input", str(source), "--no-llm", "--no-mumei"]
    )

    cli_result = main_validate_code(args)

    assert result.success is True
    assert result.verdict == "verified"
    assert cli_result.success is True
    assert cli_result.verdict == "verified"


def test_validate_foreign_code_non_skip_z3_warning_keeps_plain_verification_message(tmp_path: Path) -> None:
    source = tmp_path / "unknown.go"
    source.write_text(
        "package demo\nfunc size(input []byte) int { return len(input) + 1 }\n",
        encoding="utf-8",
    )
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": False,
        "report": {"status": "failed"},
        "stdout": "",
        "stderr": "verification failed",
    }

    with patch("agent.cross_validation._check_atoms_with_z3") as z3_mock, patch(
        "agent.cross_validation.create_mumei_client",
        return_value=mumei,
    ):
        z3_mock.return_value = (
            True,
            [],
            ["Z3 returned unknown for expression: len(input) > 1"],
        )
        result = validate_foreign_code(
            source.read_text(encoding="utf-8"),
            "go",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is False
    assert result.verdict == "refuted"
    assert any(
        "mumei verify reported an unsatisfied or inconsistent inferred contract." in issue.message
        for issue in result.issues
    )
    assert all("unsupported Z3 clauses were skipped" not in issue.message for issue in result.issues)


def test_validate_foreign_code_genuine_go_failure_is_refuted_despite_skips(tmp_path: Path) -> None:
    """A genuine mumei refutation (status "failed") stays a real failure even when
    the agent skipped some clauses: skipped clauses are removed from the module, so
    any mumei failure refutes the clauses that *were* checked (#304)."""
    source = tmp_path / "inconclusive.go"
    source.write_text(
        "package demo\nfunc size(input []byte) int { return len(input) }\n",
        encoding="utf-8",
    )
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": False,
        "report": {"status": "failed"},
        "stdout": "",
        "stderr": "verification failed",
    }

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = validate_foreign_code(
            source.read_text(encoding="utf-8"),
            "go",
            config=AgentConfig(api_key=""),
            use_llm=False,
            run_mumei=True,
        )

    assert result.success is False
    assert result.verdict == "refuted"
    assert any("Skipped unsupported Z3 clause" in warning for warning in result.warnings)
    assert any(
        "unsatisfied or inconsistent" in issue.message for issue in result.issues
    )
    assert all("inconclusive" not in issue.message for issue in result.issues)

    args = build_validate_code_parser().parse_args(
        [
            "--input",
            str(source),
            "--language",
            "go",
            "--no-llm",
        ]
    )

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        with pytest.raises(SystemExit) as exc:
            main_validate_code(args)

    assert exc.value.code == 1


def test_clause_split_is_paren_aware_and_balanced() -> None:
    """Top-level && split must not shred parenthesized/|| clauses (#420)."""
    from agent.cross_validation_z3 import _clause_to_z3, _split_top_level_conjuncts

    compound = (
        "(b == nil && result == nil) || "
        "(b != nil && len(result) == len(b) && forall(i, 0, len(b), result[i] == b[i]))"
    )
    # A top-level || clause has no top-level &&: it stays whole.
    assert _split_top_level_conjuncts(compound) == [compound]

    conjunction = "len(result) == l && forall(i, 0, len(slice), result[i] == slice[i])"
    assert _split_top_level_conjuncts(conjunction) == [
        "len(result) == l ",
        " forall(i, 0, len(slice), result[i] == slice[i])",
    ]

    # Any residual skip warnings must reference balanced fragments.
    _, warnings = _clause_to_z3(compound, {})
    for warning in warnings:
        fragment = warning.removeprefix("Skipped unsupported Z3 clause: ")
        assert fragment.count("(") == fragment.count(")"), warning


def test_clause_split_is_string_literal_aware() -> None:
    """Top-level &&/|| split must not shred operators inside string literals."""
    from agent.cross_validation_z3 import (
        _clause_to_z3,
        _has_top_level_disjunction,
        _split_top_level_conjuncts,
    )

    # ' && ' inside a string must not be treated as a conjunction.
    clause_with_and = (
        "result == ' && '.join(_dedupe_strings(requirements)) if requirements else 'true'"
    )
    assert _split_top_level_conjuncts(clause_with_and) == [clause_with_and]

    # ' || ' inside a string must not be treated as a disjunction.
    clause_with_or = "result == ' || '.join(parts)"
    assert _has_top_level_disjunction(clause_with_or) is False
    assert _split_top_level_conjuncts(clause_with_or) == [clause_with_or]

    # Real top-level conjunctions mixed with a string containing && stay split.
    mixed = "result == ' && ' && x > 0"
    assert _split_top_level_conjuncts(mixed) == ["result == ' && ' ", " x > 0"]

    # A clause that was previously split into unbalanced fragments is now skipped
    # as a single unsupported clause.
    exprs, warnings = _clause_to_z3(clause_with_and, {})
    assert exprs == []
    assert len(warnings) == 1
    assert "Skipped unsupported Z3 clause: " in warnings[0]


def test_clause_disjunction_is_lowered_not_skipped() -> None:
    """`||` clauses must lower to z3.Or instead of being silently skipped (#303)."""
    import z3

    from agent.cross_validation_z3 import _clause_to_z3

    syms: dict[str, object] = {
        "result": z3.Int("result"),
        "v": z3.Int("v"),
        "s": z3.Int("s"),
    }
    exprs, warnings = _clause_to_z3("result == v || s == 0", syms)
    assert warnings == []
    assert len(exprs) == 1
    # `&&` remains supported (regression guard on the symmetric path).
    exprs2, warnings2 = _clause_to_z3("result >= 0 && result <= v", syms)
    assert warnings2 == []
    assert len(exprs2) == 2
    # Strict-equality spellings normalize too.
    exprs3, warnings3 = _clause_to_z3("result !== s", syms)
    assert warnings3 == []
    assert len(exprs3) == 1


def test_clause_mixed_and_or_preserves_precedence() -> None:
    """`a && b || c` must lower as `(a && b) || c`, not `a && (b || c)` (#303)."""
    import z3

    from agent.cross_validation_z3 import _clause_to_z3

    syms: dict[str, object] = {
        "x": z3.Int("x"),
        "y": z3.Int("y"),
        "z": z3.Int("z"),
    }
    exprs, warnings = _clause_to_z3("x > 0 && y > 0 || z > 0", syms)
    assert warnings == []
    # A top-level disjunction is lowered whole, not split into conjuncts.
    assert len(exprs) == 1

    # (x=-1, y=-1, z=1) satisfies `(x>0 && y>0) || z>0` but not `x>0 && (y>0 || z>0)`.
    solver = z3.Solver()
    solver.add(exprs[0])
    solver.add(syms["x"] == -1, syms["y"] == -1, syms["z"] == 1)
    assert solver.check() == z3.sat


def test_mumei_safe_clause_normalizes_strict_equality() -> None:
    """TypeScript/JS-style strict equality (``===``/``!==``) must be rewritten to
    the operators mumei parses, while unsupported conjuncts are still dropped."""
    from agent.cross_validation_z3 import _mumei_safe_clause

    assert _mumei_safe_clause("result !== false", {"result"}) == "result != false"
    assert _mumei_safe_clause("result === headers", {"result", "headers"}) == "result == headers"
    assert (
        _mumei_safe_clause(
            "(result => [object Object]) && result !== headers",
            {"result", "headers"},
        )
        == "result != headers"
    )
    assert (
        _mumei_safe_clause(
            "result !== false && x === y",
            {"result", "x", "y"},
        )
        == "result != false && x == y"
    )


def test_clause_boolean_literal_comparison_is_lowered_as_bool() -> None:
    """``result == true`` / ``!= false`` must lower to boolean (not integer) equality.

    Previously the ``true``/``false`` literal was treated as a fabricated integer
    symbol, so ``result == true`` and ``result == false`` were mutually satisfiable.
    They must now contradict each other.
    """
    import z3

    from agent.cross_validation_z3 import _clause_to_z3

    exprs_true, warnings_true = _clause_to_z3("result == true", {})
    assert warnings_true == []
    assert len(exprs_true) == 1

    exprs_false, warnings_false = _clause_to_z3("result == false", {})
    assert warnings_false == []
    assert len(exprs_false) == 1

    solver = z3.Solver()
    solver.add(exprs_true[0])
    solver.add(exprs_false[0])
    assert solver.check() == z3.unsat

    # Capitalized Python ``True``/``False`` and ``!=`` lower the same way.
    exprs_cap, warnings_cap = _clause_to_z3("result == True", {})
    assert warnings_cap == []
    exprs_neq, warnings_neq = _clause_to_z3("result != false", {})
    assert warnings_neq == []
    neq_solver = z3.Solver()
    neq_solver.add(exprs_cap[0])
    neq_solver.add(exprs_neq[0])
    assert neq_solver.check() == z3.sat


def test_clause_string_suffix_predicate_is_lowered_with_string_theory() -> None:
    """``directory_path.endsWith('/std/')`` must lower via Z3 string theory (#audit)."""
    import z3

    from agent.cross_validation_z3 import _clause_to_z3

    exprs, warnings = _clause_to_z3("directory_path.endsWith('/std/')", {})
    assert warnings == []
    assert len(exprs) == 1

    solver = z3.Solver()
    solver.add(exprs[0])
    solver.add(z3.String("directory_path") == z3.StringVal("/repo/std/"))
    assert solver.check() == z3.sat

    unsat_solver = z3.Solver()
    unsat_solver.add(exprs[0])
    unsat_solver.add(z3.String("directory_path") == z3.StringVal("/repo/src/"))
    assert unsat_solver.check() == z3.unsat

    # startsWith / contains variants lower too.
    prefix_exprs, prefix_warnings = _clause_to_z3("path.startsWith('/std')", {})
    assert prefix_warnings == []
    assert len(prefix_exprs) == 1
    contains_exprs, contains_warnings = _clause_to_z3("name.contains('std')", {})
    assert contains_warnings == []
    assert len(contains_exprs) == 1


def test_mumei_safe_clause_drops_string_predicate_but_keeps_bool_literal() -> None:
    """mumei has no string theory, so suffix predicates are dropped before emit.

    Boolean-literal comparisons remain because mumei lowers them natively.
    """
    from agent.cross_validation_z3 import _mumei_safe_clause

    assert (
        _mumei_safe_clause("directory_path.endsWith('/std/')", {"directory_path"})
        == "true"
    )
    assert _mumei_safe_clause("result == true", {"result"}) == "result == true"
    assert (
        _mumei_safe_clause(
            "result == true && directory_path.endsWith('/std/')",
            {"result", "directory_path"},
        )
        == "result == true"
    )


def test_benign_llm_advisory_does_not_flip_verdict_to_refuted() -> None:
    """A generic ``llm`` advisory must not refute code that Z3 finds satisfiable and
    mumei verifies (#309)."""
    from agent.cross_validation import _validate_foreign_code_verdict
    from agent.cross_validation_models import (
        ContractParam,
        CrossValidationIssue,
        MumeiContractAtom,
    )

    atoms = [
        MumeiContractAtom(
            name="f",
            params=[ContractParam(name="x", type="i64")],
            return_type="i64",
            requires="true",
            ensures="result == x",
        )
    ]
    verification = {"success": True, "report": {"status": "trusted", "failed": 0}}
    advisory = CrossValidationIssue(
        kind="llm",
        message="No externally visible functions with safety preconditions found.",
        severity="error",
    )

    # A lone benign llm advisory must not drive `refuted` when sat + verified.
    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[advisory],
            satisfiable=True,
            verification=verification,
            warnings=[],
        )
        == "verified"
    )

    # A substantive issue still refutes.
    substantive = CrossValidationIssue(kind="verification", message="verification failed")
    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[substantive],
            satisfiable=True,
            verification=verification,
            warnings=[],
        )
        == "refuted"
    )

    # An unsatisfiable contract still refutes even if the only issue is an advisory.
    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[advisory],
            satisfiable=False,
            verification=verification,
            warnings=[],
        )
        == "refuted"
    )

    # Non-genuine verify failure + skipped clauses + only a benign llm advisory must
    # stay `unverifiable`, not fall through to `refuted` (the advisory must not block
    # the inconclusive guard, mirroring the refutation-check exclusion above) (#309).
    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[advisory],
            satisfiable=True,
            verification={"success": False, "report": {"status": "trusted", "failed": 0}},
            warnings=["Skipped unsupported Z3 clause: result == foo(x)"],
        )
        == "unverifiable"
    )


def test_validate_code_filters_llm_issues_for_dropped_hallucinated_atoms() -> None:
    """Issues tied to LLM-invented atoms must be discarded when those atoms are dropped."""
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = json.dumps(
        {
            "atoms": [
                {
                    "name": "AlgorithmTypes",
                    "params": [],
                    "return_type": "i64",
                    "requires": "result > x && result < x",
                    "ensures": "result == x",
                }
            ],
            "issues": [
                {
                    "kind": "overconstraint",
                    "message": "The inferred contract for AlgorithmTypes is unsatisfiable.",
                    "evidence": "result > x && result < x",
                    "severity": "error",
                }
            ],
        }
    )
    client = MagicMock()
    client.chat.completions.create.return_value = response
    config = AgentConfig(api_key="test", model="test-model")
    config.create_client = MagicMock(return_value=client)

    result = validate_foreign_code(
        "export const AlgorithmTypes = { RSA: 'RSA' } as const\n",
        "typescript",
        config=config,
        use_llm=True,
        run_mumei=False,
    )

    assert result.verdict == "unverifiable"
    assert not any("AlgorithmTypes" in issue.message for issue in result.issues)


def test_unsubstantiated_unsat_claim_does_not_refute_verified_code() -> None:
    """LLM unsat claims need formal corroboration before refuting (#312)."""
    from agent.cross_validation import _validate_foreign_code_verdict
    from agent.cross_validation_models import ContractParam, MumeiContractAtom

    atoms = [
        MumeiContractAtom(
            name="panic",
            params=[ContractParam(name="code", type="i64")],
            return_type="str",
            requires="true",
            ensures="result == 'x'",
        )
    ]
    issue = CrossValidationIssue(
        kind="overconstraint",
        message="The inferred contract is unsatisfiable.",
    )
    verification = {"success": True, "report": {"status": "trusted", "failed": 0}}
    warnings = ["Skipped unsupported Z3 clause: result == ..."]

    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[issue],
            satisfiable=None,
            verification=verification,
            warnings=warnings,
        )
        == "verified"
    )

    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[issue],
            satisfiable=False,
            verification=verification,
            warnings=warnings,
        )
        == "refuted"
    )

    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[issue],
            satisfiable=None,
            verification={"success": False, "report": {"status": "failed", "failed": 3}},
            warnings=warnings,
        )
        == "refuted"
    )

    satisfiability_issue = CrossValidationIssue(
        kind="satisfiability",
        message="The inferred contract is unsatisfiable.",
    )
    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[satisfiability_issue],
            satisfiable=None,
            verification=verification,
            warnings=warnings,
        )
        == "verified"
    )


def test_unsubstantiated_unsat_claim_does_not_block_inconclusive_guard() -> None:
    """Skipped Z3 clauses keep unsupported LLM unsat claims inconclusive (#312)."""
    from agent.cross_validation import _validate_foreign_code_verdict
    from agent.cross_validation_models import ContractParam, MumeiContractAtom

    atoms = [
        MumeiContractAtom(
            name="panic",
            params=[ContractParam(name="code", type="i64")],
            return_type="str",
            requires="true",
            ensures="result == 'x'",
        )
    ]
    issue = CrossValidationIssue(
        kind="overconstraint",
        message="The inferred contract is unsatisfiable.",
    )
    warnings = ["Skipped unsupported Z3 clause: result == ..."]

    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[issue],
            satisfiable=None,
            verification={"success": False, "report": {"status": "trusted", "failed": 0}},
            warnings=warnings,
        )
        == "unverifiable"
    )

    assert (
        _validate_foreign_code_verdict(
            atoms=atoms,
            errors=[],
            issues=[issue],
            satisfiable=None,
            verification={"success": False, "report": {"status": "failed", "failed": 3}},
            warnings=warnings,
        )
        == "refuted"
    )


def test_genuine_mumei_failure_not_mislabeled_inconclusive() -> None:
    """A real mumei refutation stays a failure even with agent-side skips (#304)."""
    from agent.cross_validation import _verify_atoms_with_mumei
    from agent.cross_validation_models import ContractParam, MumeiContractAtom

    atoms = [
        MumeiContractAtom(
            name="f",
            params=[ContractParam(name="x", type="i64")],
            return_type="i64",
            requires="true",
            ensures="result == x",
        )
    ]
    skips = ["Skipped unsupported Z3 clause: result == x > y || result == false"]

    # mumei genuinely failed (failed=4, skipped=0): must NOT be called inconclusive.
    failing = MagicMock()
    failing.verify.return_value = {
        "success": False,
        "report": {"status": "failed", "failed": 4, "skipped": 0},
        "stdout": "",
        "stderr": "",
    }
    with patch("agent.cross_validation.create_mumei_client", return_value=failing):
        _, issues, _ = _verify_atoms_with_mumei(
            atoms, AgentConfig(api_key=""), skipped_clause_warnings=skips
        )
    assert len(issues) == 1
    assert "inconclusive" not in issues[0].message
    assert "unsatisfied or inconsistent" in issues[0].message

    # No genuine failure recorded: skips make the result truly inconclusive.
    skipped_only = MagicMock()
    skipped_only.verify.return_value = {
        "success": False,
        "report": {"status": "verified", "failed": 0, "skipped": 0},
        "stdout": "",
        "stderr": "",
    }
    with patch("agent.cross_validation.create_mumei_client", return_value=skipped_only):
        _, issues2, _ = _verify_atoms_with_mumei(
            atoms, AgentConfig(api_key=""), skipped_clause_warnings=skips
        )
    assert len(issues2) == 1
    assert "inconclusive" in issues2[0].message


@pytest.mark.parametrize(
    ("language", "filename", "source"),
    [
        ("rust", "impl.rs", "pub fn identity(x: i64) -> i64 { x }\n"),
        (
            "typescript",
            "impl.ts",
            "export function identity(x: number): number { return x; }\n",
        ),
        ("go", "impl.go", "package demo\nfunc identity(x int) int { return x }\n"),
        (
            "solidity",
            "impl.sol",
            "function identity(int256 x) public pure returns (int256) { return x; }\n",
        ),
    ],
)
def test_validate_spec_to_code_detects_multilanguage_missing_requires(
    tmp_path: Path,
    language: str,
    filename: str,
    source: str,
) -> None:
    code_path = tmp_path / filename
    code_path.write_text(source, encoding="utf-8")

    result = validate_spec_to_code(
        "requires: x > 0;\nensures: result == x;",
        str(code_path),
        config=AgentConfig(api_key=""),
        language=language,
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert result.language == language
    assert "x > 0" in result.missing_constraints


def test_validate_nl_spec_keeps_llm_non_category_issues() -> None:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = json.dumps(
        {
            "atoms": [],
            "issues": [
                {
                    "kind": "verification",
                    "message": "The inferred contract needs verifier attention.",
                    "evidence": "unverified temporal claim",
                }
            ],
        }
    )
    client = MagicMock()
    client.chat.completions.create.return_value = response
    config = AgentConfig(api_key="test", model="test-model")
    config.create_client = MagicMock(return_value=client)

    result = validate_nl_spec(
        "The function updates state safely.",
        config=config,
        use_llm=True,
        run_mumei=False,
    )

    assert result.success is False
    assert result.overconstraints[0].kind == "verification"


def test_validate_nl_spec_reports_unsupported_mixed_z3_clauses() -> None:
    result = validate_nl_spec(
        "requires: x > 0;\nensures: result == max(x, 0);",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.satisfiable is True
    assert any("Skipped unsupported Z3 clause" in warning for warning in result.warnings)


def test_validate_code_cli_writes_json_report(tmp_path: Path) -> None:
    source = tmp_path / "code.py"
    output = tmp_path / "report.json"
    source.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }
    args = build_validate_code_parser().parse_args(
        [
            "--input",
            str(source),
            "--language",
            "python",
            "--output",
            str(output),
            "--no-llm",
        ]
    )

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = main_validate_code(args)

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert result.success is True
    assert result.verdict == "verified"
    assert payload["success"] is True
    assert payload["verdict"] == "verified"
    assert payload["inferred_atoms"][0]["name"] == "add"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("body", "verdict", "requires"),
    [
        ("    return balance - amount\n", "refuted", "amount <= balance && amount >= 0"),
        ("    if amount > balance:\n        raise ValueError()\n    return balance - amount\n", "verified", "amount <= balance && amount >= 0"),
        ("    return debit(balance, amount)\n", "unverifiable", "amount <= balance && amount >= 0"),
        ("    return balance - amount\n", "refuted", "true"),
    ],
    ids=["missing-guard", "enforced-guard", "unsupported-body", "unconditional-postcondition"],
)
def test_validate_code_checks_llm_postcondition_without_replacing_deterministic_atom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, verdict: str, requires: str,
) -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    monkeypatch.setenv("LLM_API_KEY", "sentinel-test-only")
    source = tmp_path / "payment.py"
    output = tmp_path / "report.json"
    source.write_text("def withdraw(balance: int, amount: int) -> int:\n" + body, encoding="utf-8")
    llm_atom = MumeiContractAtom(
        "withdraw", [ContractParam("balance"), ContractParam("amount")],
        "i64", requires,
        "result == balance - amount && result >= 0",
    )
    args = build_validate_code_parser().parse_args(["--input", str(source), "--output", str(output)])
    with patch("agent.cross_validation._infer_code_contracts_with_llm", return_value=([llm_atom], [], [])):
        if verdict == "verified":
            main_validate_code(args)
        else:
            with pytest.raises(SystemExit) as exc:
                main_validate_code(args)
            assert exc.value.code == (1 if verdict == "refuted" else 2)
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["verdict"] == verdict
    assert payload["inferred_atoms"][0]["requires"] == "true"
    check, = payload["verification"]["implementation_checks"]
    assert check["status"] == verdict
    assert check["counterexample"] == (
        {"amount": "1", "balance": "0"} if verdict == "refuted" else {}
    )
    assert bool(payload["issues"]) == (verdict == "refuted")


@pytest.mark.integration
def test_validate_python_parameterless_postcondition_refutation() -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    provider = MagicMock()
    provider.complete.return_value = json.dumps({"atoms": [{
        "name": "constant",
        "params": [],
        "return_type": "i64",
        "requires": "true",
        "ensures": "result >= 0",
    }]})
    result = validate_foreign_code(
        "def constant() -> int:\n    return -1\n",
        language="python",
        config=AgentConfig(api_key="sentinel-test-only", mumei_bin=core),
        llm_provider=provider,
    )
    assert result.verdict == "refuted"
    assert result.verification["implementation_checks"] == [
        {"function": "constant", "status": "refuted", "counterexample": {}},
    ]


@pytest.mark.integration
def test_validate_python_postcondition_checks_exact_llm_function_name() -> None:
    core = os.environ.get("MUMEI_BIN")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    provider = MagicMock()
    provider.complete.return_value = json.dumps({"atoms": [{
        "name": "_normalize",
        "params": [{"name": "value", "type": "i64"}],
        "return_type": "i64",
        "requires": "value > 0",
        "ensures": "result >= 0",
    }]})
    result = validate_foreign_code(
        "def normalize(value: int) -> int:\n"
        "    return 0\n\n"
        "def _normalize(value: int) -> int:\n"
        "    return -1\n",
        language="python",
        config=AgentConfig(api_key="sentinel-test-only", mumei_bin=core),
        llm_provider=provider,
    )
    assert result.verdict == "refuted"
    check, = result.verification["implementation_checks"]
    assert check["function"] == "_normalize"
    assert check["counterexample"].keys() == {"value"}
    issue, = [issue for issue in result.issues if issue.kind == "postcondition_violated"]
    assert (issue.location, issue.source_line) == ("_normalize", 4)


@pytest.mark.parametrize(
    ("filename", "expected_language", "code"),
    [
        ("impl.py", "python", "def add(a: int, b: int) -> int:\n    return a + b\n"),
        ("lib.rs", "rust", "pub fn add(a: i64, b: i64) -> i64 { a + b }\n"),
        ("app.ts", "typescript", "export function add(a: number, b: number): number { return a + b; }\n"),
        ("app.tsx", "typescript", "export function add(a: number, b: number): number { return a + b; }\n"),
        ("app.js", "typescript", "function add(a, b) { return a + b; }\n"),
        ("app.jsx", "typescript", "function add(a, b) { return a + b; }\n"),
        ("main.go", "go", "package demo\nfunc add(a int, b int) int { return a + b }\n"),
    ],
)
def test_validate_code_cli_infers_language_from_extension(
    tmp_path: Path,
    filename: str,
    expected_language: str,
    code: str,
) -> None:
    """--language omitted: language is inferred from the file extension."""
    source = tmp_path / filename
    output = tmp_path / "report.json"
    source.write_text(code, encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }
    args = build_validate_code_parser().parse_args(
        ["--input", str(source), "--output", str(output), "--no-llm"]
    )

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = main_validate_code(args)

    assert result.language == expected_language
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["language"] == expected_language


def test_validate_code_cli_unsupported_extension_exits(tmp_path: Path) -> None:
    """Unsupported extension without --language exits with a clear error."""
    source = tmp_path / "data.csv"
    source.write_text("a,b,c\n1,2,3\n", encoding="utf-8")
    args = build_validate_code_parser().parse_args(
        ["--input", str(source), "--no-llm", "--no-mumei"]
    )

    with pytest.raises(SystemExit) as exc:
        main_validate_code(args)

    assert exc.value.code == 1


def test_validate_code_cli_explicit_language_overrides_extension(tmp_path: Path) -> None:
    """Explicit --language takes precedence over the file extension."""
    source = tmp_path / "code.py"
    output = tmp_path / "report.json"
    source.write_text("pub fn add(a: i64, b: i64) -> i64 { a + b }\n", encoding="utf-8")
    mumei = MagicMock()
    mumei.verify.return_value = {
        "success": True,
        "report": {"status": "ok"},
        "stdout": "{}",
        "stderr": "",
    }
    args = build_validate_code_parser().parse_args(
        ["--input", str(source), "--language", "rust", "--output", str(output), "--no-llm"]
    )

    with patch("agent.cross_validation.create_mumei_client", return_value=mumei):
        result = main_validate_code(args)

    assert result.language == "rust"


def test_validate_spec_and_code_parsers_accept_required_flags() -> None:
    spec_args = build_validate_spec_parser().parse_args(
        ["--input", "spec.txt", "--format", "nl", "--no-llm"]
    )
    code_args = build_validate_code_parser().parse_args(
        ["--input", "code.py", "--language", "python", "--no-mumei"]
    )

    assert spec_args.input == "spec.txt"
    assert spec_args.format == "nl"
    assert code_args.language == "python"


def test_validate_spec_cli_markdown_outputs_fix_suggestion_table(
    tmp_path: Path,
    capsys,
) -> None:
    spec = tmp_path / "spec.txt"
    spec.write_text("requires: x > 0 && x < 0;\nensures: result == x;", encoding="utf-8")
    args = build_validate_spec_parser().parse_args(
        [
            "--input",
            str(spec),
            "--format",
            "markdown",
            "--no-llm",
            "--no-mumei",
        ]
    )

    with pytest.raises(SystemExit) as exc:
        main_validate_spec(args)

    captured = capsys.readouterr()
    assert exc.value.code == 1
    assert "| kind | severity | location | message | evidence | fix_suggestion |" in captured.out
    assert "Weaken the `requires` clause" in captured.out


def test_validate_spec_to_code_detects_missing_requires(tmp_path: Path) -> None:
    code_path = tmp_path / "impl.py"
    code_path.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

    result = validate_spec_to_code(
        "requires: x > 0;\nensures: result == x;",
        str(code_path),
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert result.missing_constraints
    assert result.missing_constraints[0] == "x > 0"
    assert result.missing_constraint_issues[0].kind == "missing_implementation"
    assert "x > 0" in result.missing_constraint_issues[0].evidence
    assert result.constraint_violations[0]["spec_constraint"] == "x > 0"
    assert result.constraint_violations[0]["code_line"] == 1
    assert "def identity" in str(result.constraint_violations[0]["code_snippet"])


def test_validate_spec_to_code_surfaces_spec_validation_issues(tmp_path: Path) -> None:
    code_path = tmp_path / "impl.py"
    code_path.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

    result = validate_spec_to_code(
        "常に残高を更新する、かつ決して残高を更新する。requires: true;\nensures: result == x;",
        str(code_path),
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert any(issue.message.startswith("Spec validation issue") for issue in result.divergences)
    assert result.constraint_violations == []


def test_validate_code_to_spec_detects_postcondition_drift(tmp_path: Path) -> None:
    spec_path = tmp_path / "spec.txt"
    code_path = tmp_path / "impl.py"
    spec_path.write_text("requires: true;\nensures: result == x + 1;", encoding="utf-8")
    code_path.write_text("def inc(x: int) -> int:\n    return x + 2\n", encoding="utf-8")

    result = validate_code_to_spec(
        str(code_path),
        str(spec_path),
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert result.drift_issues
    assert result.drift_issues[0].kind == "drift"


def test_validate_code_to_spec_detects_go_postcondition_drift(tmp_path: Path) -> None:
    spec_path = tmp_path / "spec.txt"
    code_path = tmp_path / "impl.go"
    spec_path.write_text("requires: true;\nensures: result == x + 1;", encoding="utf-8")
    code_path.write_text(
        "package demo\nfunc inc(x int) int { return x + 2 }\n",
        encoding="utf-8",
    )

    result = validate_code_to_spec(
        str(code_path),
        str(spec_path),
        config=AgentConfig(api_key=""),
        language="go",
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert result.language == "go"
    assert result.drift_issues
    assert result.drift_issues[0].kind == "drift"


def test_validate_code_to_spec_detects_undocumented_code_precondition(tmp_path: Path) -> None:
    spec_path = tmp_path / "spec.txt"
    code_path = tmp_path / "impl.py"
    spec_path.write_text("requires: true;\nensures: result == a // b;", encoding="utf-8")
    code_path.write_text("def div(a: int, b: int) -> int:\n    return a // b\n", encoding="utf-8")

    result = validate_code_to_spec(
        str(code_path),
        str(spec_path),
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert any("not documented" in issue.message for issue in result.drift_issues)


def test_validate_spec_to_code_cli_emits_japanese_report(tmp_path: Path, capsys) -> None:
    spec_path = tmp_path / "spec.txt"
    code_path = tmp_path / "impl.py"
    report_path = tmp_path / "report.md"
    spec_path.write_text("requires: true;\nensures: result == a + b;", encoding="utf-8")
    code_path.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    args = build_validate_spec_to_code_parser().parse_args(
        [
            "--spec",
            str(spec_path),
            "--code",
            str(code_path),
            "--lang",
            "ja",
            "--output",
            str(report_path),
            "--no-llm",
            "--no-mumei",
        ]
    )

    result = main_validate_spec_to_code(args)
    captured = capsys.readouterr()

    assert result.success is True
    assert "仕様→コード適合レポート" in captured.out
    assert "次の手順 (V1-E-1)" in report_path.read_text(encoding="utf-8")


def test_new_cross_validation_parsers_accept_lang_and_paths() -> None:
    spec_to_code_args = build_validate_spec_to_code_parser().parse_args(
        ["--spec", "spec.txt", "--code", "code.py", "--lang", "ja", "--format", "human", "--no-mumei"]
    )
    code_to_spec_args = build_validate_code_to_spec_parser().parse_args(
        ["--code", "code.py", "--spec", "spec.txt", "--lang", "en", "--format", "json", "--no-llm"]
    )

    assert spec_to_code_args.lang == "ja"
    assert spec_to_code_args.format == "human"
    assert spec_to_code_args.code == "code.py"
    assert code_to_spec_args.spec == "spec.txt"
    assert code_to_spec_args.format == "json"


def test_cross_validation_formatter_highlights_human_review() -> None:
    result = {
        "success": False,
        "code_path": "impl.py",
        "language": "python",
        "spec_atoms": [],
        "code_atoms": [],
        "drift_issues": [
            {
                "kind": "drift",
                "message": "Spec postcondition is stale.",
                "evidence": "result == x + 1",
                "location": "inc",
            }
        ],
        "changed_hunks": ["@@ -1 +1 @@\n-return x + 1\n+return x + 2"],
        "warnings": [],
        "errors": [],
    }

    report = format_cross_validation_report(result, lang="ja")

    assert "コード→仕様ドリフトレポート" in report
    assert "次の手順 (V1-E-1)" in report
    assert "Human-in-the-Loop" not in report


def test_cross_validation_prompts_include_json_schema() -> None:
    nl_prompt = build_nl_cross_validation_prompt("常Xか決て")
    code_prompt = build_code_cross_validation_prompt("def add(a, b): return a + b", "python")
    conformance_prompt = build_conformance_verification_prompt(
        "requires: true; ensures: result == a + b",
        "def add(a, b): return a + b",
        "python",
    )

    assert "requires" in nl_prompt
    assert "ensures" in nl_prompt
    assert "```json" in code_prompt
    assert "traceability_matrix" in conformance_prompt
    assert "next_steps" in conformance_prompt
    assert "def add" in code_prompt
    assert "source_line" not in code_prompt


def test_spec_to_code_line_mapping_ignores_llm_source_line() -> None:
    issue = CrossValidationIssue(
        kind="alignment",
        message="Code behavior for `identity` does not imply the spec postcondition.",
        evidence="spec ensures: result == x + 1; code ensures: result == x",
        location="identity",
        source_line=99,
    )

    [mapped] = _with_spec_code_source_lines(
        [issue],
        source_line_map={"identity": 2},
        constraint_to_line={"result == x + 1": 3},
    )

    assert mapped.source_line == 3


def test_validate_nl_spec_sets_spec_internal_contradiction_type() -> None:
    """Spec-internal contradictions set contradiction_type == 'spec_internal'."""
    spec = (
        "常に残高を更新する、かつ決して残高を更新する。"
        "requires: x > 0 && x < 0;\n"
        "ensures: result == x;"
    )

    result = validate_nl_spec(
        spec,
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert result.contradictions
    assert result.contradiction_type == "spec_internal"


def test_validate_nl_spec_sets_overconstraint_contradiction_type() -> None:
    result = validate_nl_spec(
        "requires: x > 0 && x < 0;\nensures: result == x;",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.contradiction_type == "spec_overconstraint"


def test_validate_nl_spec_sets_vacuity_contradiction_type() -> None:
    result = validate_nl_spec(
        "requires: true;\nensures: true;",
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.contradiction_type == "spec_vacuity"


def test_validate_spec_to_code_sets_spec_vs_code_contradiction_type(tmp_path: Path) -> None:
    """Code comparison divergence sets contradiction_type to a spec_vs_code variant."""
    code_path = tmp_path / "impl.py"
    code_path.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

    result = validate_spec_to_code(
        "requires: x > 0;\nensures: result == x;",
        str(code_path),
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.success is False
    assert result.contradiction_type == "spec_vs_code"
    assert result.constraint_violations
    assert result.constraint_violations[0]["contradiction_type"] == "spec_stronger"


def test_validate_code_to_spec_sets_spec_vs_code_contradiction_type(tmp_path: Path) -> None:
    spec_path = tmp_path / "spec.txt"
    code_path = tmp_path / "impl.py"
    spec_path.write_text("requires: true;\nensures: result == x + 1;", encoding="utf-8")
    code_path.write_text("def inc(x: int) -> int:\n    return x + 2\n", encoding="utf-8")

    result = validate_code_to_spec(
        str(code_path),
        str(spec_path),
        config=AgentConfig(api_key=""),
        use_llm=False,
        run_mumei=False,
    )

    assert result.contradiction_type == "spec_vs_code"


def test_no_mm_audit_terms_do_not_alias_cross_validation_keys() -> None:
    from agent.audit import AUDIT_SCHEMA_KEYS

    assert "cross_validation_gaps" in AUDIT_SCHEMA_KEYS
    assert "next_steps" in AUDIT_SCHEMA_KEYS
    assert "missing_constraints" not in AUDIT_SCHEMA_KEYS
    assert "divergences" not in AUDIT_SCHEMA_KEYS
    assert "repair_hints" not in AUDIT_SCHEMA_KEYS


def test_verify_conformance_returns_structured_json_keys(tmp_path: Path) -> None:
    code = tmp_path / "impl.py"
    code.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

    result = verify_conformance(
        "requires: x >= 0;\nensures: result == x + 1;",
        str(code),
        config=AgentConfig(api_key=""),
        language="python",
        use_llm=False,
        run_mumei=False,
    )
    payload = result.__dict__

    assert result.success is False
    assert result.unimplemented_conditions
    assert result.verification_violations
    assert result.cross_validation_gaps
    assert result.next_steps
    assert result.traceability_matrix
    assert "human_review" not in payload
    assert "recommendations" not in payload


def test_verify_conformance_detects_hidden_specifications(tmp_path: Path) -> None:
    code = tmp_path / "impl.py"
    code.write_text("def divide(a: int, b: int) -> int:\n    return a // b\n", encoding="utf-8")

    result = verify_conformance(
        "requires: true;\nensures: result == a / b;",
        str(code),
        config=AgentConfig(api_key=""),
        language="python",
        use_llm=False,
        run_mumei=False,
    )

    assert result.hidden_specifications
    assert result.hidden_specifications[0].condition == "b != 0"
    assert result.cross_validation_gaps
    assert result.next_steps


def test_validate_code_to_spec_reports_spec_gaps_and_next_steps(tmp_path: Path) -> None:
    code = tmp_path / "impl.py"
    spec = tmp_path / "spec.txt"
    code.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")
    spec.write_text("requires: true;\nensures: result == x + 1;", encoding="utf-8")

    result = validate_code_to_spec(
        str(code),
        str(spec),
        config=AgentConfig(api_key=""),
        language="python",
        use_llm=False,
        run_mumei=False,
    )
    payload = result.__dict__

    assert result.extracted_spec
    assert result.spec_gaps
    assert result.cross_validation_gaps
    assert result.next_steps == [
        {
            "priority": "high",
            "action": "Update the natural-language spec or justify the extra implementation.",
            "command": f"mumei-agent validate-code-to-spec --code {code} --spec {spec} --format human",
        }
    ]
    assert "human_review" not in payload
    assert "review_actions" not in payload

def test_verify_conformance_human_report_keeps_next_steps_first_and_review_keys(
    tmp_path: Path,
) -> None:
    code = tmp_path / "impl.py"
    code.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

    result = verify_conformance(
        "requires: x >= 0;\nensures: result == x + 1;",
        str(code),
        config=AgentConfig(api_key=""),
        language="python",
        use_llm=False,
        run_mumei=False,
    )

    assert result.next_steps
    assert result.cross_validation_gaps
    assert result.report.index("### next_steps (V1-E-1)") < result.report.index(
        "### Human review entrypoints"
    )
    assert "`cross_validation_gaps`" in result.report
    assert "```bash" in result.report


def test_verify_conformance_cli_formats_keep_next_steps_and_fixed_keys(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = tmp_path / "impl.py"
    json_output = tmp_path / "conformance.json"
    code.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")
    args = build_verify_conformance_parser().parse_args(
        [
            "--spec",
            "spec.txt",
            "--code",
            str(code),
            "--format",
            "markdown",
            "--lang",
            "en",
            "--no-mumei",
        ]
    )

    result = verify_conformance(
        "requires: x >= 0;\nensures: result == x + 1;",
        str(code),
        config=AgentConfig(api_key=""),
        language="python",
        use_llm=False,
        run_mumei=False,
    )

    assert args.format == "markdown"
    assert args.lang == "en"
    for output_format in ("human", "markdown"):
        emit_conformance_report(result, None, output_format, "en")
        report = capsys.readouterr().out
        assert report.index("### next_steps (V1-E-1)") < report.index(
            "### Human review entrypoints"
        )
        assert "`cross_validation_gaps`" in report
        assert "recommendations" not in report
        assert "review_actions" not in report
        assert "human_review" not in report

    emit_conformance_report(result, str(json_output), "json", "en")
    payload = json.loads(json_output.read_text(encoding="utf-8"))
    assert payload["next_steps"] == result.next_steps
    assert payload["verification_violations"] == result.verification_violations
    assert payload["cross_validation_gaps"] == result.cross_validation_gaps
    assert "recommendations" not in payload
    assert "review_actions" not in payload
    assert "human_review" not in payload


def test_validate_code_to_spec_human_report_preserves_drift_review_entrypoint(
    tmp_path: Path,
) -> None:
    code = tmp_path / "impl.py"
    spec = tmp_path / "spec.txt"
    code.write_text("def inc(x: int) -> int:\n    return x + 2\n", encoding="utf-8")
    spec.write_text("requires: true;\nensures: result == x + 1;", encoding="utf-8")

    result = validate_code_to_spec(
        str(code),
        str(spec),
        config=AgentConfig(api_key=""),
        language="python",
        use_llm=False,
        run_mumei=False,
    )

    assert result.next_steps
    assert result.drift_issues
    assert result.cross_validation_gaps
    assert result.report.index("### next_steps (V1-E-1)") < result.report.index(
        "### Human review entrypoints"
    )
    assert "`drift_issues`" in result.report
    assert "```bash" in result.report


def test_verify_conformance_accepts_typescript_language(tmp_path: Path) -> None:
    code = tmp_path / "impl.ts"
    code.write_text(
        "export function identity(x: number): number { return x; }\n",
        encoding="utf-8",
    )

    result = verify_conformance(
        "requires: x > 0;\nensures: result == x;",
        str(code),
        config=AgentConfig(api_key=""),
        language="typescript",
        use_llm=False,
        run_mumei=False,
    )

    assert result.language == "typescript"
    assert result.traceability_matrix


def test_verify_conformance_typescript_source_line_map(tmp_path: Path) -> None:
    ts_code = "export function add(a: number, b: number): number {\n  return a + b;\n}\n"
    code = tmp_path / "math.ts"
    code.write_text(ts_code, encoding="utf-8")

    result = verify_conformance(
        "requires: true;\nensures: result == a + b;",
        str(code),
        config=AgentConfig(api_key=""),
        language="typescript",
        use_llm=False,
        run_mumei=False,
    )

    assert result.language == "typescript"
    matrix_lines = [row.code_line for row in result.traceability_matrix if row.code_line > 0]
    assert matrix_lines, "traceability_matrix should have non-zero code_line entries for TypeScript"


def test_verify_conformance_typescript_next_steps_before_findings(tmp_path: Path) -> None:
    code = tmp_path / "impl.ts"
    code.write_text(
        "export function identity(x: number): number { return x; }\n",
        encoding="utf-8",
    )

    result = verify_conformance(
        "requires: x > 0;\nensures: result == x;",
        str(code),
        config=AgentConfig(api_key=""),
        language="typescript",
        use_llm=False,
        run_mumei=False,
    )

    assert result.next_steps
    assert result.report.index("### next_steps (V1-E-1)") < result.report.index(
        "### Human review entrypoints"
    )


def test_json_from_text_tolerates_trailing_prose() -> None:
    from agent.cross_validation_payload import _json_from_text

    # JSON, then a trailing sentence (the common local/OSS-model shape).
    assert _json_from_text('{"atoms": []}\n\nThis contract has no preconditions.') == {
        "atoms": []
    }
    # Leading prose, then JSON (previously the only tolerated shape).
    assert _json_from_text("Here is the JSON:\n{\"atoms\": []}") == {"atoms": []}
    # A fenced object with nested braces must survive intact.
    assert _json_from_text(
        '```json\n{"atoms": [{"name": "f", "params": []}]}\n```'
    ) == {"atoms": [{"name": "f", "params": []}]}
    # Small OSS models may mix Python ``None``/``True``/``False`` into JSON.
    # These must be normalized to JSON literals without touching the same words
    # when they appear inside string values.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "return_type": None, "requires": True, "ensures": False}]}'
    ) == {"atoms": [{"name": "f", "return_type": None, "requires": True, "ensures": False}]}
    assert _json_from_text(
        '{"atoms": [], "note": "None of the True or False values here"}'
    ) == {"atoms": [], "note": "None of the True or False values here"}
    # A literal control character inside a string should not abort parsing.
    assert _json_from_text('{"atoms": [{"name": "f", "ensures": "x\\ny"}]}') == {
        "atoms": [{"name": "f", "ensures": "x\ny"}]
    }
    assert _json_from_text('{"atoms": [{"name": "f", "ensures": "x\ny"}]}') == {
        "atoms": [{"name": "f", "ensures": "x\ny"}]
    }
    # Invalid escape sequences copied from foreign regexes/literals are repaired
    # so the original character sequence is preserved.
    assert _json_from_text(r'{"atoms": [{"name": "f", "ensures": "replace(/\\/|\\+/g, x)"}]}') == {
        "atoms": [{"name": "f", "ensures": "replace(/\\/|\\+/g, x)"}]
    }
    # Trailing commas before closing braces/brackets are removed.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "effects": [],}], "issues": [],}'
    ) == {"atoms": [{"name": "f", "effects": []}], "issues": []}
    assert _json_from_text('{"atoms": [], "note": "a, b, c,"}') == {
        "atoms": [],
        "note": "a, b, c,",
    }
    # Missing commas between array/object entries are inserted.
    assert _json_from_text('{"atoms": [{"name": "f"} {"name": "g"}]}') == {
        "atoms": [{"name": "f"}, {"name": "g"}]
    }
    assert _json_from_text('{"atoms": [], "a": 1 "b": 2}') == {
        "atoms": [],
        "a": 1,
        "b": 2,
    }
    assert _json_from_text('{"atoms": [{"name": "a"} {"name": "b"} {"name": "c"}]}') == {
        "atoms": [{"name": "a"}, {"name": "b"}, {"name": "c"}]
    }
    # Missing colons between property names and values are inserted.
    assert _json_from_text('{"atoms": [{"name" "f"}]}') == {
        "atoms": [{"name": "f"}]
    }
    assert _json_from_text('{"atoms": [], "count" 1}') == {
        "atoms": [],
        "count": 1,
    }
    # A non-object first value is still rejected.
    with pytest.raises(json.JSONDecodeError):
        _json_from_text("[1, 2, 3]")


def test_json_from_text_repairs_oss_llm_artifacts() -> None:
    from agent.cross_validation_payload import _json_from_text

    fixtures = Path(__file__).parent / "fixtures" / "llm_json_artifacts"

    # Model emitted a parenthesized JavaScript tuple as the ``ensures`` value.
    paren_raw = (fixtures / "html_base_fail_1.json").read_text(encoding="utf-8")
    payload = _json_from_text(paren_raw)
    assert isinstance(payload, dict)
    assert payload["atoms"][0]["name"] == "processString"
    assert isinstance(payload["atoms"][0]["ensures"], str)

    # Model emitted ``//`` line comments and other non-JSON fragments.
    comment_raw = (fixtures / "html_base_fail_6.json").read_text(encoding="utf-8")
    payload = _json_from_text(comment_raw)
    assert isinstance(payload, dict)
    assert payload["atoms"][0]["name"] == "raw"
    assert isinstance(payload["atoms"][0]["ensures"], str)

    # Split string literals joined with ``+`` are merged into one clause.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "ensures": "a === 1 " + "&& b === 2"}]}'
    ) == {"atoms": [{"name": "f", "ensures": "a === 1 && b === 2"}]}

    # A continuation string after a comma is merged into the previous value.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "ensures": "a === 1", "b === 2", "x": 1}]}'
    ) == {"atoms": [{"name": "f", "ensures": "a === 1b === 2", "x": 1}]}

    # ``//`` line comments and ``/* */`` block comments are stripped outside strings.
    assert _json_from_text(
        '{"atoms": [{"name": "f"}], // ignored\n "issues": []}'
    ) == {"atoms": [{"name": "f"}], "issues": []}
    assert _json_from_text(
        '{"atoms": [{"name": "f"}], /* ignored */ "issues": []}'
    ) == {"atoms": [{"name": "f"}], "issues": []}

    # Backtick or single-quoted JavaScript literals in value positions are
    # converted to JSON strings.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "ensures": `result === x`}]}'
    ) == {"atoms": [{"name": "f", "ensures": "result === x"}]}
    assert _json_from_text(
        "{\"atoms\": [{\"name\": \"f\", \"ensures\": ''}]}"
    ) == {"atoms": [{"name": "f", "ensures": ""}]}

    # An ``ensures`` array with a missing comma between elements and a stray
    # closing brace copied from a JS ``if`` block is repaired.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "ensures": ["a", "b"\n          "c"\n        ]}]}'
    ) == {"atoms": [{"name": "f", "ensures": ["a", "b", "c"]}]}

    # Single- or backtick-quoted object keys are normalized to JSON strings.
    assert _json_from_text(
        "{'name': 'f', \"ensures\": 'x'}"
    ) == {"name": "f", "ensures": "x"}
    assert _json_from_text(
        '{`name`: `f`, "ensures": `x`}'
    ) == {"name": "f", "ensures": "x"}

    # JavaScript ``undefined``, ``NaN``, and ``Infinity`` literals outside of
    # strings are converted to JSON ``null`` (whole-word only).
    assert _json_from_text(
        '{"atoms": [{"name": "f", "ensures": undefined, "return_type": null}]}'
    ) == {"atoms": [{"name": "f", "ensures": None, "return_type": None}]}
    assert _json_from_text(
        '{"value": NaN, "other": Infinity}'
    ) == {"value": None, "other": None}
    assert _json_from_text(
        '{"value": -Infinity, "other": -NaN}'
    ) == {"value": None, "other": None}
    assert _json_from_text(
        '{"msg": "undefined is not a function"}'
    ) == {"msg": "undefined is not a function"}

    # Adjacent string literals in an object value (no ``+`` or comma) are merged
    # into a single string, while an adjacent object key is not swallowed.
    assert _json_from_text(
        '{"name": "f", "requires": "part1,\\n" "part2"}'
    ) == {"name": "f", "requires": "part1,\npart2"}
    assert _json_from_text(
        '{"name": "f" "requires": "x"}'
    ) == {"name": "f", "requires": "x"}

    # Type-union and intersection literals split into separate quoted fragments
    # are merged back into one string, preserving the operator.
    assert _json_from_text(
        '{"return_type": "str"|"None"}'
    ) == {"return_type": "str|None"}
    assert _json_from_text(
        '{"type": "string" & "number"}'
    ) == {"type": "string&number"}

    # `type` and `return_type` emitted as JSON schema objects are flattened to
    # strings to match the expected schema.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "return_type": {"type": "dict", "of": "i64"}, "params": [{"name": "x", "type": {"type": "array", "items": "i64"}}]}]}'
    ) == {
        "atoms": [
            {
                "name": "f",
                "return_type": '{"type": "dict", "of": "i64"}',
                "params": [{"name": "x", "type": '{"type": "array", "items": "i64"}'}],
            }
        ]
    }

    # Keyless brace expressions (common in model ``requires``/``ensures``
    # hallucinations with backtick-quoted sub-expressions) are collapsed to a
    # single string; nested braces without keys are preserved.
    assert _json_from_text(
        '{"requires": {`_a == 1`, `b > 2`}}'
    ) == {"requires": "{_a == 1, b > 2}"}
    assert _json_from_text(
        '{"type": { as_json == True -> {True} otherwise -> { if x then "a" else "b" } }}'
    ) == {"type": "{ as_json == True -> {True} otherwise -> { if x then a else b } }"}

    # Set-like braced lists with an odd number of quoted strings are still
    # preserved as opaque strings, not forced into an invalid object parse.
    assert _json_from_text('{"requires": {"a", "b", "c"}}') == {
        "requires": "{a, b, c}"
    }

    # Empty objects are not swallowed by the keyless-brace repair.
    assert _json_from_text('{}') == {}
    assert _json_from_text(
        '{"atoms": [{"name": "f", "effects": {}}]}'
    ) == {"atoms": [{"name": "f", "effects": {}}]}

    # Trailing fields (e.g. ``effects``) emitted after an object's closing
    # brace are merged back into the object.
    assert _json_from_text(
        '{"atoms": [{"name": "f", "ensures": "x"}, "effects": []}]}'
    ) == {"atoms": [{"name": "f", "ensures": "x", "effects": []}]}

    # A string token that accidentally contains both key and value due to
    # mismatched quotes is split into a proper key/value pair.
    assert _json_from_text(
        """{"atoms": [{"name": "f", "ensures': 'x"}]}"""
    ) == {"atoms": [{"name": "f", "ensures": "x"}]}


def test_json_from_text_debug_dump_on_failure(tmp_path: Path) -> None:
    """When MUMEI_DEBUG_JSON_FAIL_DIR is set, raw and repaired JSON are dumped."""
    import os
    from agent.cross_validation_payload import _json_from_text

    debug_dir = tmp_path / "json_fails"
    os.environ["MUMEI_DEBUG_JSON_FAIL_DIR"] = str(debug_dir)
    os.environ["MUMEI_DEBUG_JSON_STAMP"] = "test_stamp"
    try:
        with pytest.raises(json.JSONDecodeError):
            _json_from_text('{"atoms": [1, 2,}')
        raw_file = debug_dir / "raw_test_stamp.txt"
        repaired_file = debug_dir / "repaired_test_stamp.txt"
        assert raw_file.read_text() == '{"atoms": [1, 2,}'
        assert repaired_file.exists()
    finally:
        os.environ.pop("MUMEI_DEBUG_JSON_FAIL_DIR", None)
        os.environ.pop("MUMEI_DEBUG_JSON_STAMP", None)


def test_validate_python_resolves_method_atoms_and_source_lines() -> None:
    from agent.cross_validation import _is_function_name_in_source

    code = (
        "class First:\n    def calculate(self, x): return x + 1\n"
        "class Second:\n    def calculate(self, x): return x + 2\n"
    )
    provider = MagicMock()
    provider.complete.return_value = json.dumps({
        "atoms": [{"name": "calculate"}, {"name": "Second.calculate"}],
        "issues": [{"kind": "alignment", "location": "Second.calculate", "message": "Method-specific issue."}],
    })
    result = validate_foreign_code(code, "python", llm_provider=provider, run_mumei=False)

    assert [(atom.name, atom.ensures) for atom in result.inferred_atoms] == [
        ("First_calculate", "result == x + 1"), ("Second_calculate", "result == x + 2"),
    ]
    assert result.source_line_map == {"First_calculate": 2, "Second_calculate": 4}
    assert _is_function_name_in_source("First_calculate", code, "python")
    assert _is_function_name_in_source("Second_calculate", code, "python")
    assert not _is_function_name_in_source("calculate", code, "python")
    assert any((issue.location, issue.source_line) == ("Second_calculate", 4) for issue in result.issues)


@pytest.mark.parametrize(
    "name, verdict", [("calculate", "unverifiable"), ("ghost", "verified"), ("First.calculate", "verified")],
)
def test_validate_python_does_not_verify_ambiguous_llm_method_intent(name, verdict) -> None:
    code = (
        "class First:\n    def calculate(self, x): return x + 1\n"
        "class Second:\n    def calculate(self, x): return x + 2\n"
    )
    provider = MagicMock()
    provider.complete.return_value = json.dumps({
        "atoms": [{"name": name, "params": [{"name": "x", "type": "i64"}], "ensures": "result == x"}],
    })
    result = validate_foreign_code(code, "python", llm_provider=provider, run_mumei=False)

    assert result.verdict == verdict
    assert any("ambiguous Python method names" in warning for warning in result.warnings) == (name == "calculate")
    prompt = provider.complete.call_args.args[0][-1]["content"]
    assert "`First.calculate` → `First_calculate`" in prompt
    assert "`Second.calculate` → `Second_calculate`" in prompt


def test_validate_python_reserves_conditional_and_nested_function_names() -> None:
    code = (
        "class First:\n    def calculate(self, x): return x + 1\n"
        "class Second:\n    def calculate(self, x): return x + 2\n"
        "if enabled:\n    def First_calculate(x): return x\n"
        "def outer():\n    async def First_calculate_2(x): return x\n"
        "    def Second_calculate(x): ...\n"
    )
    provider = MagicMock()
    provider.complete.return_value = json.dumps({
        "atoms": [{"name": "First_calculate", "ensures": "result >= 0"}],
    })
    result = validate_foreign_code(code, "python", llm_provider=provider, run_mumei=False)

    assert {atom.name: atom.ensures for atom in result.inferred_atoms} == {
        "First_calculate_3": "result == x + 1",
        "Second_calculate": "result == x + 2",
        "outer": "true",
        "First_calculate": "result >= 0",
    }
    assert result.source_line_map == {
        "First_calculate_3": 2, "Second_calculate": 4,
        "First_calculate": 6, "outer": 7, "First_calculate_2": 8,
    }


def test_validate_python_falls_back_to_declaration_search_on_older_parser() -> None:
    from agent.cross_validation import _is_function_name_in_source

    code = (
        "type Alias = int\n\n"
        "def calculate(x: Alias): return x + 1\n"
        "async def refresh(): return 0\n"
    )
    provider = MagicMock()
    provider.complete.return_value = json.dumps({
        "atoms": [{"name": "calculate"}, {"name": "refresh"}, {"name": "ghost"}],
    })
    parse = ast.parse
    with patch("agent.cross_validation_foreign.ast", wraps=ast) as parser:
        parser.parse.side_effect = lambda source: parse(source, feature_version=(3, 11))
        result = validate_foreign_code(code, "python", llm_provider=provider, run_mumei=False)
        assert _is_function_name_in_source("calculate", code, "python")
        assert not _is_function_name_in_source("ghost", code, "python")

    assert [atom.name for atom in result.inferred_atoms] == ["calculate", "refresh"]
    assert result.source_line_map == {"calculate": 3, "refresh": 4}
    assert "Dropped inferred atom(s) not found in source: ghost" in result.warnings


def test_python_ensures_string_literal_call_falls_back_to_true():
    from agent.cross_validation_foreign import _infer_python_contracts

    code = (
        'def post_payment(balances, amount_cents, fee_basis_points):\n'
        '    fee = fee_cents(amount_cents, fee_basis_points)\n'
        '    updated = transfer_cents(balances, "operating", "merchant", amount_cents)\n'
        '    return transfer_cents(updated, "merchant", "fees", fee)\n'
    )
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["post_payment"].ensures == "true"


def test_python_ensures_floor_division_falls_back_to_true():
    from agent.cross_validation_foreign import _infer_python_contracts

    # Python ``//`` floors toward negative infinity while mumei ``/`` truncates
    # toward zero; there is no exact-mechanical translation, so the ensures is
    # an honest vacuous fallback rather than a silent semantic change. Even
    # positive literals must not be rewritten to ``/``.
    code = "def fee_cents(amount_cents, basis_points):\n    return amount_cents * basis_points // 10_000\n"
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["fee_cents"].ensures == "true"


def test_python_ensures_modulo_and_true_division_fall_back_to_true():
    from agent.cross_validation_foreign import _infer_python_contracts

    # ``%`` takes the divisor's sign in Python but the dividend's in mumei/Rust,
    # and ``/`` is float true division in Python — neither translates exactly.
    code = (
        "def mod(x, y):\n    return x % y\n"
        "def div(x, y):\n    return x / y\n"
    )
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["mod"].ensures == "true"
    assert atoms["div"].ensures == "true"


def test_python_ensures_plain_arithmetic_expression_unchanged():
    from agent.cross_validation_foreign import _infer_python_contracts

    code = "def fee_cents(amount_cents, basis_points):\n    return amount_cents * basis_points\n"
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["fee_cents"].ensures == "result == amount_cents * basis_points"


def test_python_ensures_boolean_connectives_translate_exactly():
    from agent.cross_validation_foreign import _infer_python_contracts

    code = "def is_valid(x):\n    return x > 0 and x < 100\n"
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["is_valid"].ensures == "result == ((x > 0) && (x < 100))"


def test_python_ensures_string_literal_never_rewritten():
    from agent.cross_validation_foreign import _infer_python_contracts

    # String constants are not translated at all, so operators inside string
    # literals can never be corrupted by translation; the whole expression
    # falls back honestly.
    code = 'def f(x):\n    return x == "a//b and c"\n'
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["f"].ensures == "true"


def test_python_ensures_numeric_literal_call_argument_unchanged():
    from agent.cross_validation_foreign import _infer_python_contracts

    code = "def f(amount):\n    return min(amount, 100)\n"
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["f"].ensures == "result == min(amount, 100)"


def test_python_ensures_keyword_string_argument_also_fallback():
    from agent.cross_validation_foreign import _infer_python_contracts

    code = 'def f(x):\n    return lookup(x, key="name")\n'
    atoms = {atom.name: atom for atom in _infer_python_contracts(code)}
    assert atoms["f"].ensures == "true"


def test_is_expression_lowerable_rejects_string_literal_call():
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert not _is_expression_lowerable(
        'transfer_cents(updated, "merchant", "fees", fee)', {"fee"}, None, {"updated"}
    )


def test_is_expression_lowerable_plain_expression_unchanged():
    from agent.cross_validation_foreign import _is_expression_lowerable

    assert _is_expression_lowerable("amount_cents - fee", {"amount_cents", "fee"}, None, set())


def test_python_str_param_types_as_mumei_str():
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def name_len(name: str) -> int:\n    return len(name)\n"
    )
    param_types = {p.name: p.type for p in atoms[0].params}
    assert param_types["name"] == "Str"


def test_python_str_typing_negative_controls():
    from agent.cross_validation_foreign import _infer_python_contracts

    atoms = _infer_python_contracts(
        "def mixed(a, b: str | None, c: int, d: str) -> int:\n    return c\n"
    )
    param_types = {p.name: p.type for p in atoms[0].params}
    # Unannotated params, union wrappers and non-str scalars keep the i64
    # encoding; only the plain ``str`` annotation maps to the mumei string type.
    assert param_types["a"] == "i64"
    assert param_types["b"] == "i64"
    assert param_types["c"] == "i64"
    assert param_types["d"] == "Str"


def test_typescript_return_type_string_is_spelled_str():
    from agent.cross_validation_foreign import _typescript_return_type

    assert _typescript_return_type("string") == "Str"
    assert _typescript_return_type("str") == "Str"

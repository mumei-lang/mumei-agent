"""Tests for the narrow ZeroDivisionError EAFP lane in python_implementation_check."""
from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from agent.cross_validation_models import ContractParam, MumeiContractAtom
from agent.mumei_client import MumeiClient
from agent.python_implementation_check import (
    ImplementationCheck,
    _probe_module,
    _Unsupported,
    check_python_implementations,
)


def _function(source: str) -> ast.FunctionDef:
    tree = ast.parse(source)
    node = tree.body[0]
    assert isinstance(node, ast.FunctionDef)
    return node


def _atom(name: str, ensures: str, params: tuple[str, ...] = ("a", "b")) -> MumeiContractAtom:
    return MumeiContractAtom(
        name=name,
        params=[ContractParam(param, "i64") for param in params],
        return_type="i64",
        requires="true",
        ensures=ensures,
    )


class _RecordingVerifier:
    """Fake verifier capturing the generated module and answering by content."""

    def __init__(self) -> None:
        self.modules: list[str] = []

    def verify(self, path: str, report_dir: str, extra_args: list[str]) -> dict:
        module = Path(path).read_text(encoding="utf-8")
        self.modules.append(module)
        if "POSTCONDITION_SHOULD_FAIL" in module:
            return {
                "success": False,
                "report": {
                    "status": "failed",
                    "failure_type": "postcondition_violated",
                    "counterexample": {"a": "1", "b": "0"},
                },
            }
        return {"success": True, "report": {"status": "verified"}}


def _check(
    source: str, ensures: str = "result == result", return_type: str | None = None,
    params: tuple[str, ...] = ("a", "b"),
) -> tuple[ImplementationCheck, _RecordingVerifier]:
    verifier = _RecordingVerifier()
    tree = ast.parse(source)
    functions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    node = next((n for n in functions if n.name == "f"), functions[0] if functions else tree.body[0])
    if return_type is None:
        # Infer the atom return type from the source annotation so negative
        # fixtures exercise the intended rejection rather than a trivial
        # return-type mismatch.
        annotation = node.returns
        return_type = {"bool": "bool", "int": "i64"}.get(
            annotation.id if isinstance(annotation, ast.Name) else "", "i64",
        )
    atom = _atom(node.name, ensures, params=params)
    atom = MumeiContractAtom(
        name=atom.name, params=atom.params, return_type=return_type,
        requires=atom.requires, ensures=atom.ensures, effects=atom.effects,
    )
    checks = check_python_implementations(source, [atom], verifier, source_names={node.name})
    assert len(checks) == 1
    return checks[0], verifier


# ---------------------------------------------------------------------------
# Positive fixtures: narrow EAFP shapes are modeled, not just unverifiable
# ---------------------------------------------------------------------------

def test_form_a_try_return_is_modeled() -> None:
    check, verifier = _check(
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    assert check.status == "verified"
    (module,) = verifier.modules
    assert "if ((b != 0))" in module
    assert "} else { 0 }" in module
    assert "atom python_implementation" in module


def test_form_b_try_assign_is_modeled_with_substitution() -> None:
    check, verifier = _check(
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        x = a // b\n"
        "    except ZeroDivisionError:\n"
        "        x = 0\n"
        "    return x + 1\n"
    )
    assert check.status == "verified"
    (module,) = verifier.modules
    # The branch encoding is substituted into the return expression.
    assert "+ 1)" in module
    assert "x" not in module.split("ensures:")[1].split(";")[0].replace("result", "")


def test_form_b_target_used_in_guard_after_try() -> None:
    check, verifier = _check(
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        x = a // b\n"
        "    except ZeroDivisionError:\n"
        "        x = 0\n"
        "    if x < 0:\n"
        "        raise ValueError()\n"
        "    return x\n",
        ensures="result >= 0",
    )
    assert check.status == "verified"
    assert verifier.modules


def test_form_a_with_preceding_guard() -> None:
    check, _ = _check(
        "def f(a: int, b: int) -> int:\n"
        "    if a < 0:\n"
        "        raise ValueError()\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    assert check.status == "verified"


def test_floor_division_encoding_adjusts_negative_signs() -> None:
    check, verifier = _check(
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    assert check.status == "verified"
    (module,) = verifier.modules
    # Truncation-to-floor adjustment must be present verbatim in the encoding.
    assert "((a / b) - 1)" in module
    assert "((a < 0) && (b > 0))" in module


def test_multiple_distinct_divisors_all_guarded() -> None:
    check, verifier = _check(
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return (a // b) + (a // (b + 1))\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    assert check.status == "verified"
    (module,) = verifier.modules
    assert "(b != 0)" in module
    assert "((b + 1) != 0)" in module


def test_refutation_propagates_for_wrong_postcondition() -> None:
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    verifier = _RecordingVerifier()
    node = _function(source)
    atom = _atom("f", "result == result")
    # Force the fake verifier to fail this module by content marker.
    original_verify = verifier.verify

    def verify(path: str, report_dir: str, extra_args: list[str]) -> dict:
        module = Path(path).read_text(encoding="utf-8")
        Path(path).write_text(module + "\n# POSTCONDITION_SHOULD_FAIL", encoding="utf-8")
        return original_verify(path, report_dir, extra_args)

    verifier.verify = verify  # type: ignore[method-assign]
    checks = check_python_implementations(source, [atom], verifier, source_names={"f"})
    assert checks[0].status == "refuted"
    assert checks[0].counterexample == {"a": "1", "b": "0"}


# ---------------------------------------------------------------------------
# Negative fixtures: shapes outside the narrow lane stay unverifiable
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "source",
    [
        # Wrong exception types are not the modeled lane.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except Exception:\n        return 0\n",
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ValueError:\n        return 0\n",
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except:\n        return 0\n",
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except (ZeroDivisionError, ValueError):\n        return 0\n",
        # Binding the exception instance is outside the lane.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ZeroDivisionError as exc:\n        return 0\n",
        # else/finally regions are not modeled.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ZeroDivisionError:\n        return 0\n    else:\n        return 1\n",
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ZeroDivisionError:\n        return 0\n    finally:\n        pass\n",
        "def f(a: int, b: int) -> int:\n    try:\n        x = 1\n    finally:\n        return 0\n",
        # Multiple handlers or nested tries are outside the lane.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ZeroDivisionError:\n        return 0\n    except ValueError:\n        return 1\n",
        "def f(a: int, b: int) -> int:\n    try:\n        try:\n            return a // b\n        except ZeroDivisionError:\n            return 0\n    except ZeroDivisionError:\n        return 1\n",
        # A division-raising handler escapes the function; not modeled.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ZeroDivisionError:\n        return a // b\n",
        # Divisor containing division: guards would not be pure comparisons.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // (b // 2)\n    except ZeroDivisionError:\n        return 0\n",
        # No division in the try body: the except is dead, outside the lane.
        "def f(a: int, b: int) -> int:\n    try:\n        return a + b\n    except ZeroDivisionError:\n        return 0\n",
        # Mismatched branch shapes.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ZeroDivisionError:\n        x = 0\n    return 1\n",
        "def f(a: int, b: int) -> int:\n    try:\n        x = a // b\n    except ZeroDivisionError:\n        y = 0\n    return x\n",
        # Form A with trailing statements after the try.
        "def f(a: int, b: int) -> int:\n    try:\n        return a // b\n    except ZeroDivisionError:\n        return 0\n    x = 1\n",
        # Form B without a final return.
        "def f(a: int, b: int) -> int:\n    try:\n        x = a // b\n    except ZeroDivisionError:\n        x = 0\n",
        # Floor division outside any try stays unsupported.
        "def f(a: int, b: int) -> int:\n    return a // b\n",
        # Guard before the try referencing the unbound target: NameError in
        # Python, must stay unsupported rather than invent returning paths.
        "def f(a: int, b: int) -> int:\n    if x > 0:\n        raise ValueError()\n    try:\n        x = a // b\n    except ZeroDivisionError:\n        x = 0\n    return x\n",
        # Assignment target colliding with a parameter name.
        "def f(a: int, b: int) -> int:\n    try:\n        a = a // b\n    except ZeroDivisionError:\n        a = 0\n    return a\n",
        # Multiple statements inside the try body.
        "def f(a: int, b: int) -> int:\n    try:\n        x = a // b\n        x = x + 1\n    except ZeroDivisionError:\n        x = 0\n    return x\n",
        # Floor division inside a short-circuiting BoolOp may never evaluate,
        # so zero divisors do not always raise: the branching condition would
        # be inexact. Must stay unsupported (form A).
        "def f(a: int, b: int) -> bool:\n    try:\n        return (a > 0) and ((a // b) > 1)\n    except ZeroDivisionError:\n        return True\n",
        # `or` side of the same short-circuit gap.
        "def f(a: int, b: int) -> bool:\n    try:\n        return (a <= 0) or ((a // b) > 1)\n    except ZeroDivisionError:\n        return True\n",
        # Nested BoolOps do not rescue exactness.
        "def f(a: int, b: int) -> bool:\n    try:\n        return ((a > 0) and (b != 0)) and ((a // b) > 1)\n    except ZeroDivisionError:\n        return True\n",
        # Form B variant: division under BoolOp in the assigned expression.
        "def f(a: int, b: int) -> bool:\n    try:\n        x = (a > 0) and ((a // b) > 1)\n    except ZeroDivisionError:\n        x = True\n    return x\n",
    ],
    ids=[
        "except-exception",
        "except-value-error",
        "bare-except",
        "tuple-except",
        "except-as-binding",
        "try-else",
        "try-finally",
        "finally-only",
        "multiple-handlers",
        "nested-try",
        "division-in-handler",
        "division-in-divisor",
        "no-division-in-try",
        "mixed-return-assign",
        "differing-targets",
        "form-a-trailing-statement",
        "form-b-no-return",
        "floordiv-outside-try",
        "guard-before-try-unbound",
        "target-collides-param",
        "multi-statement-try",
        "boolop-and-short-circuit-form-a",
        "boolop-or-short-circuit-form-a",
        "boolop-nested-short-circuit",
        "boolop-short-circuit-form-b",
    ],
)
def test_outside_narrow_lane_stays_unverifiable(source: str) -> None:
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_short_circuit_boolop_division_never_generates_module() -> None:
    # Regression for the exact unsound shape: with a <= 0 and b == 0, Python
    # short-circuits `(a > 0)` to False without evaluating `a // b`, so no
    # ZeroDivisionError arises and the result is False. The previous encoding
    # sent every zero-divisor input to the handler (True), inventing a wrong
    # implementation model. The lane must fail closed instead.
    source = (
        "def f(a: int, b: int) -> bool:\n"
        "    try:\n"
        "        return (a > 0) and ((a // b) > 1)\n"
        "    except ZeroDivisionError:\n"
        "        return True\n"
    )
    node = _function(source)
    atom = MumeiContractAtom(
        name="f",
        params=[ContractParam("a", "i64"), ContractParam("b", "i64")],
        return_type="bool",
        requires="true",
        ensures="result or !(a <= 0)",
    )
    with pytest.raises(_Unsupported):
        _probe_module(node, atom)
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_division_under_leftmost_boolop_operand_also_rejected() -> None:
    # Conservative lane: even though the leftmost BoolOp operand always
    # evaluates in Python, any division that is a descendant of a BoolOp is
    # rejected rather than special-casing positions.
    check, verifier = _check(
        "def f(a: int, b: int) -> bool:\n"
        "    try:\n"
        "        return ((a // b) > 1) and (a > 0)\n"
        "    except ZeroDivisionError:\n"
        "        return True\n"
    )
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_bool_comparison_division_outside_boolop_still_modeled() -> None:
    # A comparison over a division evaluates unconditionally in Python, so the
    # branching condition stays exact and the shape is still modeled.
    check, verifier = _check(
        "def f(a: int, b: int) -> bool:\n"
        "    try:\n"
        "        return (a // b) > 1\n"
        "    except ZeroDivisionError:\n"
        "        return True\n"
)
    assert check.status == "verified"
    assert verifier.modules


def test_boolop_without_division_in_try_still_modeled() -> None:
    # BoolOps in the try expression are fine when no division sits under them.
    check, verifier = _check(
        "def f(a: int, b: int) -> bool:\n"
        "    try:\n"
        "        return ((a // b) > 1) == True\n"
        "    except ZeroDivisionError:\n"
        "        return (a > 0) and (b > 0)\n"
    )
    assert check.status == "verified"
    assert verifier.modules


# ---------------------------------------------------------------------------
# Exception-name binding exactness: handler must really match the builtin
# ---------------------------------------------------------------------------

def test_form_b_target_named_zero_division_error_unverifiable() -> None:
    # Assigning the name makes it function-local everywhere, so the except
    # clause type evaluation itself raises UnboundLocalError when the division
    # fails — the handler value 0 is never reached. Modeling it as the builtin
    # handler would invent returning paths. Verified independently against the
    # Python runtime: f(4, 0) raises UnboundLocalError.
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        ZeroDivisionError = a // b\n"
        "    except ZeroDivisionError:\n"
        "        ZeroDivisionError = 0\n"
        "    return ZeroDivisionError\n"
    )
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


@pytest.mark.parametrize(
    "shadowing_line",
    [
        "ZeroDivisionError = ValueError",
        "import ZeroDivisionError",
        "from exceptions import ZeroDivisionError",
        "def ZeroDivisionError():\n    pass",
        "class ZeroDivisionError:\n    pass",
        "from exceptions import *",
        "match ValueError:\n    case ZeroDivisionError:\n        pass",
        "match (1, 2):\n    case (x, *ZeroDivisionError):\n        pass",
        "match {'x': 1}:\n    case {'x': y, **ZeroDivisionError}:\n        pass",
        "match ValueError:\n    case _ as ZeroDivisionError:\n        pass",
    ],
    ids=[
        "assign", "import", "from-import", "def", "class",
        "wildcard-import", "match-capture", "match-star", "match-mapping-rest", "match-as",
    ],
)
def test_module_level_shadowing_stays_unverifiable(shadowing_line: str) -> None:
    # When ZeroDivisionError is statically bound at module scope, the handler
    # matches that binding, not the builtin: a raised ZeroDivisionError escapes
    # while the model would invent the handler path.
    source = (
        shadowing_line + "\n"
        "\n"
        "\n"
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_shadowing_in_other_function_still_unverifiable() -> None:
    # A global assignment inside another function can rebind the module name
    # at runtime; conservatively fail closed even though it may never run.
    source = (
        "def rebind():\n"
        "    global ZeroDivisionError\n"
        "    ZeroDivisionError = ValueError\n"
        "\n"
        "\n"
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_except_as_binding_elsewhere_still_unverifiable() -> None:
    source = (
        "def other():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception as ZeroDivisionError:\n"
        "        pass\n"
        "\n"
        "\n"
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_param_named_zero_division_error_unverifiable() -> None:
    # A parameter binding shadows the builtin inside the function, so the
    # handler type evaluates to the parameter value, not the builtin.
    source = (
        "def f(ZeroDivisionError: int, b: int) -> int:\n"
        "    try:\n"
        "        return ZeroDivisionError // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    tree = ast.parse(source)
    node = tree.body[0]
    atom = MumeiContractAtom(
        name="f",
        params=[ContractParam("ZeroDivisionError", "i64"), ContractParam("b", "i64")],
        return_type="i64",
        requires="true",
        ensures="result == result",
    )
    verifier = _RecordingVerifier()
    checks = check_python_implementations(source, [atom], verifier, source_names={"f"})
    assert checks[0].status == "unverifiable"
    assert not verifier.modules


def test_unrelated_module_content_does_not_block_lane() -> None:
    # Module content that does not bind ZeroDivisionError must not affect the
    # positive lane.
    source = (
        "import os\n"
        "\n"
        "ZeroDivisionErrorHelper = 1\n"
        "\n"
        "\n"
        "def helper():\n"
        "    x = 1\n"
        "    return x\n"
        "\n"
        "\n"
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source)
    assert check.status == "verified"
    assert verifier.modules


def test_async_eafp_stays_unverifiable() -> None:
    source = (
        "async def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    node = ast.parse(source).body[0]
    assert isinstance(node, ast.AsyncFunctionDef)
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_too_many_divisors_stays_unverifiable() -> None:
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return (a // b) + (a // (b + 1)) + (a // (b + 2)) + (a // (b + 3))\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source)
    assert check.status == "unverifiable"
    assert not verifier.modules


# ---------------------------------------------------------------------------
# Regression: pre-existing fragment behavior is unchanged
# ---------------------------------------------------------------------------

def test_plain_fragment_still_verified() -> None:
    check, verifier = _check(
        "def f(a: int, b: int) -> int:\n"
        "    if b < 0:\n"
        "        raise ValueError()\n"
        "    return a - b\n",
        ensures="result >= a || b < 0",
    )
    assert check.status == "verified"
    (module,) = verifier.modules
    assert "(b < 0) ||" in module


def test_non_try_non_fragment_statements_stay_unverifiable() -> None:
    check, _ = _check(
        "def f(a: int, b: int) -> int:\n"
        "    x = a + b\n"
        "    return x\n"
    )
    assert check.status == "unverifiable"


def test_probe_module_docstring_and_try() -> None:
    node = _function(
        "def f(a: int, b: int) -> int:\n"
        '    """Docstring."""\n'
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    module = _probe_module(node, _atom("f", "result == result"))
    assert "atom python_implementation" in module


def test_wrong_exception_in_unprotected_region_still_defect_surface() -> None:
    # A ZeroDivisionError raised outside the try region is not protected; this
    # lane only models exact narrow shapes and never suppresses anything.
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        x = a // b\n"
        "    except ZeroDivisionError:\n"
        "        x = 0\n"
        "    return x + (a // b)\n"
    )
    check, verifier = _check(source)
    # The return expression uses floor division outside the try: unsupported.
    assert check.status == "unverifiable"
    assert not verifier.modules


# ---------------------------------------------------------------------------
# Real-binary integration: the encoding is genuinely floor division
# ---------------------------------------------------------------------------

def _trusted_core() -> str:
    core = os.environ.get("MUMEI_BIN", "")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        pytest.skip("set MUMEI_BIN to an absolute trusted Core executable")
    return core


@pytest.mark.integration
@pytest.mark.parametrize(
    ("ensures", "verdict"),
    [
        # Floor semantics: -7 // 2 == -4 in Python. Verified only when the
        # encoding genuinely floors.
        ("!(a == (-7) and b == 2) or result == (-4)", "verified"),
        # Truncation semantics would give -3; a correct floor encoding refutes.
        ("!(a == (-7) and b == 2) or result == (-3)", "refuted"),
        # 7 // -2 == -4 in Python floor semantics.
        ("!(a == 7 and b == (-2)) or result == (-4)", "verified"),
        # -7 // -2 == 3 in Python floor semantics.
        ("!(a == (-7) and b == (-2)) or result == 3", "verified"),
        # Exact division never adjusts: 6 // 2 == 3.
        ("!(a == 6 and b == 2) or result == 3", "verified"),
        # Zero-divisor path returns the handler value.
        ("!(b == 0) or result == 0", "verified"),
    ],
    ids=[
        "floor-negative-dividend-verified",
        "truncation-value-refuted",
        "floor-negative-divisor-verified",
        "floor-both-negative-verified",
        "exact-division-unadjusted",
        "zero-divisor-handler-value",
    ],
)
def test_real_core_floor_semantics(ensures: str, verdict: str) -> None:
    core = _trusted_core()
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    atom = _atom("f", ensures)
    client = MumeiClient(core)
    checks = check_python_implementations(source, [atom], client, source_names={"f"})
    assert len(checks) == 1
    assert checks[0].status == verdict


@pytest.mark.integration
def test_real_core_form_b_end_to_end() -> None:
    core = _trusted_core()
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        x = a // b\n"
        "    except ZeroDivisionError:\n"
        "        x = 0\n"
        "    return x + 1\n"
    )
    # On the zero-divisor path x is 0, so the result is exactly 1.
    atom = _atom("f", "!(b == 0) or result == 1")
    checks = check_python_implementations(source, [atom], MumeiClient(core), source_names={"f"})
    assert checks[0].status == "verified"


@pytest.mark.integration
def test_real_core_wrong_spec_still_refuted() -> None:
    core = _trusted_core()
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    # result >= 0 is false for positive b and negative a: must stay a defect.
    atom = _atom("f", "result >= 0")
    checks = check_python_implementations(source, [atom], MumeiClient(core), source_names={"f"})
    assert checks[0].status == "refuted"


def test_deeply_nested_floor_division_rejected_before_encoding() -> None:
    # `_floor_division` duplicates operands ~6x per nesting level: depth 7
    # reaches megabytes and depth 10 gigabytes of text. The pre-encoding AST
    # budget must reject these fast, before any text is built.
    nested = "a"
    for divisor in ("b", "c", "d", "e", "g", "h", "i"):
        nested = f"({nested} // {divisor})"
    source = (
        "def f(a: int, b: int, c: int, d: int, e: int, g: int, h: int, i: int) -> int:\n"
        "    try:\n"
        f"        return {nested}\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source, params=("a", "b", "c", "d", "e", "g", "h", "i"))
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_shallow_nested_floor_division_positive_control() -> None:
    # Depth 2 stays inside the budget so the lane is not vacuously closed.
    check, verifier = _check(
        "def f(a: int, b: int, c: int) -> int:\n"
        "    try:\n"
        "        return (a // b) // c\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n",
        params=("a", "b", "c"),
    )
    assert verifier.modules, "depth-2 nesting should still be encoded"
    assert "if" in verifier.modules[0]


def test_long_parameter_names_rejected_before_encoding() -> None:
    # The estimator must use actual leaf lengths: a 1400-character parameter
    # name at depth 1 encodes to ~8500 chars, over the 8000 cap, while a
    # fixed-width leaf estimate would pass it and build the text anyway.
    long_a = "a" * 1400
    long_b = "b" * 300
    source = (
        f"def f({long_a}: int, {long_b}: int) -> int:\n"
        "    try:\n"
        f"        return {long_a} // {long_b}\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source, params=(long_a, long_b))
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_long_parameter_names_depth_two_rejected() -> None:
    long_a = "a" * 300
    long_b = "b" * 300
    source = (
        f"def f({long_a}: int, {long_b}: int) -> int:\n"
        "    try:\n"
        f"        return ({long_a} // {long_b}) // {long_b}\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
    )
    check, verifier = _check(source, params=(long_a, long_b))
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_estimate_is_upper_bound_of_actual_encoding() -> None:
    # Property: for encodable shapes the estimator never undershoots the real
    # encoded length. If leaf costs regress to fixed widths this fails on the
    # long-name cases.
    from agent.python_implementation_check import _estimate_encoded_size, _expr

    names = {"a" * 100: "i64", "b" * 100: "i64", "x": "i64", "y": "i64"}
    long_a, long_b = "a" * 100, "b" * 100
    samples = [
        f"{long_a} // {long_b}",
        f"({long_a} // {long_b}) // x",
        "x // y",
        "x + y",
        "(x > 1) and (y < 2)",
        f"({long_a} + {long_b}) - x",
    ]
    for sample in samples:
        tree = ast.parse(sample, mode="eval").body
        estimate = _estimate_encoded_size(tree)
        encoded, _ = _expr(tree, names, divisors=[])
        assert estimate >= len(encoded), f"undershoot on {sample[:40]}: {estimate} < {len(encoded)}"


def test_cross_guard_substitution_total_budget_enforced() -> None:
    # Form B branch text is copied into every post-try guard predicate. When
    # the try division uses a long parameter name, the substitution text is
    # kilobytes per guard, so 20 guards produce ~150k characters of module
    # text even though each individual expression looks small. The shared
    # cross-expression budget must reject this fail-closed.
    long_p = "p" * 1200
    guards = "".join(f"    if x > {i}:\n        raise ValueError\n" for i in range(20))
    source = (
        f"def f({long_p}: int, b: int) -> int:\n"
        "    try:\n"
        f"        x = {long_p} // b\n"
        "    except ZeroDivisionError:\n"
        "        x = 0\n"
        f"{guards}"
        "    return x\n"
    )
    check, verifier = _check(source, params=(long_p, "b"))
    assert check.status == "unverifiable"
    assert not verifier.modules


def test_few_guards_positive_control() -> None:
    # A couple of small post-try guards stay inside the shared budget.
    check, verifier = _check(
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        x = a // b\n"
        "    except ZeroDivisionError:\n"
        "        x = 0\n"
        "    if x > 100:\n"
        "        raise ValueError\n"
        "    return x\n"
    )
    assert verifier.modules, "small guard counts should still encode"


def test_estimate_upper_bound_extended_shapes() -> None:
    # Extended property coverage: unary/negative literals, equality,
    # multi-way BoolOp, and substitution-aware leaf costs.
    from agent.python_implementation_check import _estimate_encoded_size, _expr

    names = {"x": "i64", "y": "i64", "z" * 200: "i64"}
    long_z = "z" * 200
    samples = [
        "-x // y",
        "x // -5",
        f"x == {long_z}",
        "(x > 1) and (y > 2) and (x < y) or (x == 0)",
        f"({long_z} // x) - y",
    ]
    for sample in samples:
        tree = ast.parse(sample, mode="eval").body
        estimate = _estimate_encoded_size(tree)
        encoded, _ = _expr(tree, names, divisors=[])
        assert estimate >= len(encoded), f"undershoot on {sample[:40]}: {estimate} < {len(encoded)}"
    # Substitution-aware leaves cost the substituted text length.
    tree = ast.parse(f"{long_z} + x", mode="eval").body
    substituted = ("Q" * 5000, "i64")
    estimate = _estimate_encoded_size(tree, {long_z: substituted})
    encoded, _ = _expr(tree, names, substitutions={long_z: substituted})
    assert estimate >= len(encoded)


def test_probe_module_rejects_unsupported_directly() -> None:
    node = _function(
        "def f(a: int, b: int) -> int:\n"
        "    try:\n"
        "        return a // b\n"
        "    except Exception:\n"
        "        return 0\n"
    )
    with pytest.raises(_Unsupported):
        _probe_module(node, _atom("f", "result == result"))

"""Check extracted postconditions against a small Python normal-return fragment."""
from __future__ import annotations

import ast
import re
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, AbstractSet

from agent.cross_validation_models import ForeignCodeVerdict, MumeiContractAtom
from agent.python_symbols import resolve_python_symbols, unique_python_method_names
from agent.secret_redaction import redact_secrets, redact_value

if TYPE_CHECKING:
    from agent.audit_models import MumeiVerifyClientLike

_MAX_SOURCE_CHARS = 64_000
_MAX_CLAUSE_CHARS = 2_000
_MAX_FUNCTION_NODES = 256
_MAX_EAFP_DIVISORS = 3
_MAX_EAFP_ENCODED_CHARS = 8_000
_MAX_MODULE_CHARS = 16_000
_SCALAR_TYPES = {"int": "i64", "bool": "bool"}
_ARITHMETIC = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}
_COMPARISONS = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
_EQUALITIES = {ast.Eq: "==", ast.NotEq: "!="}
_TRIVIAL = {"", "true", "1"}


@dataclass(frozen=True)
class ImplementationCheck:
    function: str
    status: ForeignCodeVerdict
    counterexample: dict[str, str | int | bool] = field(default_factory=dict)

    @property
    def violation(self) -> str:
        return f"{self.function}: Python return violates the extracted postcondition (Z3 counterexample)."


class _Unsupported(ValueError):
    pass


def _floor_division(lhs: str, rhs: str) -> str:
    # Python `//` floors toward negative infinity; mumei `/` truncates toward
    # zero. Adjust exactly when the truncated remainder is nonzero and the
    # operand signs differ. `lhs`/`rhs` are duplicated textually; callers must
    # bound expression size.
    return (
        f"(if (({lhs} - (({lhs} / {rhs}) * {rhs})) != 0 && "
        f"((({lhs} < 0) && ({rhs} > 0)) || (({lhs} > 0) && ({rhs} < 0)))) "
        f"{{ (({lhs} / {rhs}) - 1) }} else {{ ({lhs} / {rhs}) }})"
    )


def _expr(
    node: ast.AST | None,
    names: dict[str, str],
    *,
    divisors: list[str] | None = None,
    substitutions: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, str]:
    if isinstance(node, ast.Name):
        if substitutions and node.id in substitutions:
            substituted = substitutions[node.id]
            if len(substituted[0]) > _MAX_EAFP_ENCODED_CHARS:
                raise _Unsupported
            return substituted
        if node.id in names:
            return node.id, names[node.id]
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return str(node.value).lower(), "bool"
        if isinstance(node.value, int) and node.value.bit_length() <= 63:
            return str(node.value), "i64"
    if isinstance(node, ast.UnaryOp):
        operand, kind = _expr(node.operand, names, divisors=divisors, substitutions=substitutions)
        if isinstance(node.op, ast.USub) and kind == "i64":
            return f"(-{operand})", kind
        if isinstance(node.op, ast.Not) and kind == "bool":
            return f"(!{operand})", kind
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.FloorDiv):
            if divisors is None:
                raise _Unsupported
            lhs, left_kind = _expr(node.left, names, divisors=divisors, substitutions=substitutions)
            # The divisor must itself be division-free so the nonzero guards
            # stay pure comparisons, safe to evaluate on every path.
            rhs, right_kind = _expr(node.right, names, substitutions=substitutions)
            if left_kind == right_kind == "i64":
                divisors.append(rhs)
                return _floor_division(lhs, rhs), "i64"
            raise _Unsupported
        op = _ARITHMETIC.get(type(node.op))
        lhs, left_kind = _expr(node.left, names, divisors=divisors, substitutions=substitutions)
        rhs, right_kind = _expr(node.right, names, divisors=divisors, substitutions=substitutions)
        if op and left_kind == right_kind == "i64":
            return f"({lhs} {op} {rhs})", "i64"
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        op = type(node.ops[0])
        lhs, left_kind = _expr(node.left, names, divisors=divisors, substitutions=substitutions)
        rhs, right_kind = _expr(node.comparators[0], names, divisors=divisors, substitutions=substitutions)
        if op in _EQUALITIES and left_kind == right_kind:
            return f"({lhs} {_EQUALITIES[op]} {rhs})", "bool"
        if op in _COMPARISONS and left_kind == right_kind == "i64":
            return f"({lhs} {_COMPARISONS[op]} {rhs})", "bool"
    if isinstance(node, ast.BoolOp):
        # Python `and`/`or` short-circuit: a floor division inside a BoolOp
        # subtree may never evaluate, so "exception iff some divisor is zero"
        # is no longer the exact branching condition. Rather than modeling
        # short-circuit evaluation, keep the EAFP lane fail-closed and reject
        # any division nested under a BoolOp.
        if divisors is not None and any(
            isinstance(descendant, ast.FloorDiv)
            for value in node.values
            for descendant in ast.walk(value)
        ):
            raise _Unsupported
        parts = [_expr(value, names, divisors=divisors, substitutions=substitutions) for value in node.values]
        if all(kind == "bool" for _, kind in parts):
            op = " && " if isinstance(node.op, ast.And) else " || "
            return f"({op.join(expr for expr, _ in parts)})", "bool"
    raise _Unsupported


# Python 3.12 folded capture patterns into MatchAs; MatchCapture only exists
# on 3.10/3.11, so resolve it optionally.
_MATCH_CAPTURE_TYPES = tuple(
    kind
    for kind in (getattr(ast, "MatchCapture", None), ast.MatchAs, ast.MatchStar)
    if kind is not None
)


def _module_binds_name(tree: ast.AST, name: str) -> bool:
    """Conservative scan: is `name` bound anywhere in the module AST?

    Covers Store/Del contexts (assignments, for/with targets, walrus),
    function/class definitions, import bindings and except-as bindings.
    Conservatively includes bindings inside nested scopes, since a
    `global` assignment in any other function can rebind the module name.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return True
        if isinstance(node, ast.Import):
            if any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names):
                return True
        if isinstance(node, ast.ImportFrom):
            if any((alias.asname or alias.name) == name for alias in node.names):
                return True
        if isinstance(node, ast.ExceptHandler) and node.name == name:
            return True
        # Wildcard imports may bind any name; whether they do is unknowable
        # statically, so fail closed.
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            return True
        # Structural pattern matching capture bindings rebind names at
        # runtime (e.g. `case ZeroDivisionError:` binds the name), so treat
        # them like any other store.
        if isinstance(node, _MATCH_CAPTURE_TYPES) and node.name == name:
            return True
        if isinstance(node, ast.MatchMapping) and node.rest == name:
            return True
    return False


def _eafp_shapes(node: ast.Try) -> tuple[ast.expr, ast.expr, str | None]:
    """Validate the narrow ZeroDivisionError EAFP shape.

    Returns (try_expression, handler_expression, assignment_target). The
    target is None when both branches return directly (form A); otherwise both
    branches assign the same plain name (form B). Anything outside these two
    shapes raises _Unsupported so the function stays unverifiable as before.
    """
    if node.orelse or node.finalbody or len(node.handlers) != 1 or len(node.body) != 1:
        raise _Unsupported
    handler = node.handlers[0]
    if not (isinstance(handler.type, ast.Name) and handler.type.id == "ZeroDivisionError"):
        raise _Unsupported
    if handler.name or len(handler.body) != 1:
        raise _Unsupported
    if any(
        isinstance(nested, ast.Try)
        for child in ast.iter_child_nodes(node)
        for nested in ast.walk(child)
    ):
        raise _Unsupported
    body_statement, handler_statement = node.body[0], handler.body[0]
    if isinstance(body_statement, ast.Return) and isinstance(handler_statement, ast.Return):
        if body_statement.value is None or handler_statement.value is None:
            raise _Unsupported
        return body_statement.value, handler_statement.value, None
    if (
        isinstance(body_statement, ast.Assign)
        and isinstance(handler_statement, ast.Assign)
        and len(body_statement.targets) == 1
        and len(handler_statement.targets) == 1
        and isinstance(body_statement.targets[0], ast.Name)
        and isinstance(handler_statement.targets[0], ast.Name)
        and body_statement.targets[0].id == handler_statement.targets[0].id
    ):
        return body_statement.value, handler_statement.value, body_statement.targets[0].id
    raise _Unsupported


def _estimate_encoded_size(
    node: ast.AST, substitutions: dict[str, tuple[str, str]] | None = None,
) -> int:
    """Upper-bound estimate of the encoded mumei text size, before encoding.

    `_floor_division` duplicates its operands textually six times per nesting
    level, so nested floor divisions grow exponentially (~6**depth) and the
    post-construction length cap cannot prevent the CPU/memory cost of
    building the text. This estimator mirrors the duplication structurally on
    the AST and must stay an upper bound of the real encoding: leaf costs use
    the actual name/literal length (or the actual substituted text length),
    and the per-node overheads cover every fixed character of the templates.
    """
    if isinstance(node, ast.Name):
        if substitutions and node.id in substitutions:
            return len(substitutions[node.id][0])
        return len(node.id)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return 5
        if isinstance(node.value, int):
            return len(str(node.value))
        return 64
    if isinstance(node, ast.UnaryOp):
        return _estimate_encoded_size(node.operand, substitutions) + 8
    if isinstance(node, ast.BinOp):
        left = _estimate_encoded_size(node.left, substitutions)
        right = _estimate_encoded_size(node.right, substitutions)
        if isinstance(node.op, ast.FloorDiv):
            # The floor template repeats each operand six times; its fixed
            # text is under 128 characters.
            return 6 * (left + right) + 128
        return left + right + 8
    if isinstance(node, ast.Compare):
        return (
            _estimate_encoded_size(node.left, substitutions)
            + sum(_estimate_encoded_size(comparator, substitutions) for comparator in node.comparators)
            + 8
        )
    if isinstance(node, ast.BoolOp):
        return sum(_estimate_encoded_size(value, substitutions) for value in node.values) + 8 * len(node.values)
    return 64


def _check_encoding_budget(
    *expressions: ast.expr, substitutions: dict[str, tuple[str, str]] | None = None,
) -> None:
    for expression in expressions:
        if _estimate_encoded_size(expression, substitutions) > _MAX_EAFP_ENCODED_CHARS:
            raise _Unsupported


def _eafp_branch(
    try_expression: ast.expr, handler_expression: ast.expr, names: dict[str, str],
) -> tuple[str, str]:
    """Encode the branch `if all divisors nonzero { try } else { handler }`.

    Within this fragment the only exception source is integer floor division
    by zero: arithmetic never raises and comparisons never raise. The try path
    raises ZeroDivisionError exactly when some divisor evaluates to zero, so
    the conjunction of nonzero divisor conditions is the exact branching
    condition. The handler expression must be division-free: a re-raised
    ZeroDivisionError there escapes the function, which this encoding cannot
    represent, so those shapes stay unsupported.
    """
    _check_encoding_budget(try_expression, handler_expression)
    divisors: list[str] = []
    try_encoded, try_kind = _expr(try_expression, names, divisors=divisors)
    if not divisors or len(divisors) > _MAX_EAFP_DIVISORS:
        raise _Unsupported
    handler_encoded, handler_kind = _expr(handler_expression, names)
    if try_kind != handler_kind:
        raise _Unsupported
    guard = " && ".join(f"({divisor} != 0)" for divisor in dict.fromkeys(divisors))
    encoded = f"(if ({guard}) {{ {try_encoded} }} else {{ {handler_encoded} }})"
    if len(encoded) > _MAX_EAFP_ENCODED_CHARS:
        raise _Unsupported
    return encoded, try_kind


def _annotation_type(node: ast.AST | None) -> str:
    if isinstance(node, ast.Name) and node.id in _SCALAR_TYPES:
        return _SCALAR_TYPES[node.id]
    raise _Unsupported


def _probe_module(
    node: ast.FunctionDef, atom: MumeiContractAtom, *, shadowed_names: AbstractSet[str] = frozenset(),
) -> str:
    args = node.args
    if (
        node.decorator_list or args.vararg or args.kwarg or args.kwonlyargs
        or atom.effects or len(atom.ensures) > _MAX_CLAUSE_CHARS or "#" in atom.ensures
        or sum(1 for _ in ast.walk(node)) > _MAX_FUNCTION_NODES
    ):
        raise _Unsupported
    params = {arg.arg: _annotation_type(arg.annotation) for arg in [*args.posonlyargs, *args.args]}
    returns = _annotation_type(node.returns)
    if (
        list(params.items()) != [(param.name, param.type) for param in atom.params]
        or returns != atom.return_type
        or "result" in params or any(not name.isascii() for name in params)
    ):
        raise _Unsupported

    statements = node.body
    if ast.get_docstring(node) is not None:
        statements = statements[1:]
    if not statements:
        raise _Unsupported
    try_indexes = [index for index, statement in enumerate(statements) if isinstance(statement, ast.Try)]
    substitutions: dict[str, tuple[str, str]] | None = None
    eafp_body: tuple[str, str] | None = None
    if len(try_indexes) > 1:
        raise _Unsupported
    if try_indexes:
        if "ZeroDivisionError" in params or "ZeroDivisionError" in shadowed_names:
            # A binding of ZeroDivisionError — whether a function parameter,
            # or a module-level assignment/import/def/class/except-as — means
            # the handler type no longer necessarily evaluates to the builtin
            # exception, so the modeled branch could invent handler paths.
            # Cross-module monkeypatching is a documented boundary, but
            # statically visible bindings must fail closed.
            raise _Unsupported
        try_expression, handler_expression, target = _eafp_shapes(statements[try_indexes[0]])
        encoded, kind = _eafp_branch(try_expression, handler_expression, params)
        if target is None:
            # Form A: both branches return, so the try must be the final
            # statement and there is no trailing return expression.
            if try_indexes[0] != len(statements) - 1:
                raise _Unsupported
            eafp_body = encoded, kind
            guard_statements = [(s, False) for s in statements[:-1]]
            tail: ast.expr | None = None
        else:
            # Form B: both branches assign the same name; substitute the
            # encoded branch for that name in the final return expression.
            if target in params or target == "ZeroDivisionError" or not isinstance(statements[-1], ast.Return):
                raise _Unsupported
            substitutions = {target: (encoded, kind)}
            guard_statements = [
                (s, i > try_indexes[0]) for i, s in enumerate(statements[:-1]) if i != try_indexes[0]
            ]
            tail = statements[-1].value
    else:
        if not isinstance(statements[-1], ast.Return):
            raise _Unsupported
        guard_statements = [(s, False) for s in statements[:-1]]
        tail = statements[-1].value
    guards: list[str] = []
    # Shared cross-expression budget: the same substitution text is copied
    # into every post-try guard predicate and the tail, so per-expression
    # caps alone do not bound the total module size.
    total_estimate = 0
    for guard, after_try in guard_statements:
        if (
            not isinstance(guard, ast.If) or guard.orelse
            or len(guard.body) != 1 or not isinstance(guard.body[0], ast.Raise)
        ):
            raise _Unsupported
        # A guard before the try cannot see the assigned name: referencing it
        # there raises NameError in Python, so it stays unsupported rather than
        # being substituted (which would invent returning paths).
        guard_substitutions = substitutions if after_try else None
        total_estimate += _estimate_encoded_size(guard.test, guard_substitutions)
        if total_estimate > _MAX_EAFP_ENCODED_CHARS:
            raise _Unsupported
        if guard_substitutions:
            _check_encoding_budget(guard.test, substitutions=guard_substitutions)
        predicate, kind = _expr(
            guard.test, params, substitutions=guard_substitutions,
        )
        if kind != "bool":
            raise _Unsupported
        guards.append(predicate)
    if eafp_body is not None:
        body, body_type = eafp_body
    elif tail is not None:
        total_estimate += _estimate_encoded_size(tail, substitutions)
        if total_estimate > _MAX_EAFP_ENCODED_CHARS:
            raise _Unsupported
        if substitutions:
            _check_encoding_budget(tail, substitutions=substitutions)
        body, body_type = _expr(tail, params, substitutions=substitutions)
    else:
        raise _Unsupported
    if len(body) > _MAX_EAFP_ENCODED_CHARS:
        raise _Unsupported
    clause = atom.ensures.replace("&&", " and ").replace("||", " or ")
    clause = re.sub(r"!(?!=)", " not ", clause)
    clause = re.sub(r"\b(true|false)\b", lambda match: match[0].capitalize(), clause)
    ensures, ensures_type = _expr(ast.parse(clause.strip(), mode="eval").body, {**params, "result": returns})
    if body_type != returns or ensures_type != "bool":
        raise _Unsupported
    # A rejecting path owes no postcondition. Put this implication in ensures
    # so a postcondition impossible on every returning path still yields a model.
    if guards:
        ensures = f"({' || '.join(guards)} || {ensures})"
    signature = ", ".join(f"{name}: {kind}" for name, kind in params.items())
    module = (
        f"atom python_implementation({signature}) -> {returns} {{\n"
        "    requires: true;\n"
        f"    ensures: {ensures};\n"
        f"    body: {{ {body} }}\n"
        "}\n"
    )
    if len(module) > _MAX_MODULE_CHARS:
        raise _Unsupported
    return module


def _check_one(
    node: ast.FunctionDef, atom: MumeiContractAtom, verifier: MumeiVerifyClientLike,
    *, shadowed_names: AbstractSet[str] = frozenset(),
) -> ImplementationCheck:
    name = redact_secrets(atom.name)
    inconclusive = ImplementationCheck(name, "unverifiable")
    try:
        module = _probe_module(node, atom, shadowed_names=shadowed_names)
        if redact_secrets(module) != module:
            return inconclusive
        with tempfile.TemporaryDirectory(prefix="mumei-python-implementation-") as tmp:
            path = Path(tmp) / "python_implementation.mm"
            path.write_text(module, encoding="utf-8")
            verification = verifier.verify(
                str(path), report_dir=str(Path(tmp) / "report"),
                extra_args=["--solver-timeout", "1000"],
            )
    except (SyntaxError, _Unsupported, RecursionError, OSError, subprocess.SubprocessError):
        return inconclusive
    report = verification.get("report")
    if not isinstance(report, dict):
        return inconclusive
    status = report.get("status")
    if verification.get("success") is True and status in ("success", "verified"):
        return ImplementationCheck(name, "verified")
    params = {param.name for param in atom.params}
    model = report.get("counterexample")
    if model is None and not params:
        model = {}
    if (
        verification.get("success") is False and status == "failed"
        and report.get("failure_type") == "postcondition_violated"
        and report.get("counterexample_fidelity", "exact") == "exact"
        and isinstance(model, dict) and (model or not params)
    ):
        if model.keys() <= params and all(isinstance(value, (str, int)) for value in model.values()):
            # Redact integer values too, if their textual form matches a credential.
            safe_model = redact_value({key: str(value) for key, value in model.items()})
            return ImplementationCheck(name, "refuted", safe_model)
    return inconclusive


def _python_function_scopes(
    tree: ast.Module,
) -> tuple[dict[str, ast.FunctionDef | ast.AsyncFunctionDef], set[str], Counter[str]]:
    definitions = [
        node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    counts = Counter(node.name for node in definitions)
    direct_nodes = set(tree.body)
    module_functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and counts[node.name] == 1
    }
    return module_functions, {node.name for node in definitions if node not in direct_nodes}, counts


def _parse_python(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (SyntaxError, RecursionError, ValueError):
        return None


def python_contract_sources(source: str) -> tuple[set[str], set[str], dict[str, str]]:
    tree = _parse_python(source)
    if tree is None:
        return set(), set(), {}
    _, non_module_names, _ = _python_function_scopes(tree)
    symbols = resolve_python_symbols(tree)
    module_names = {symbol.atom_name for symbol in symbols if not symbol.in_class}
    non_module_names.update(symbol.atom_name for symbol in symbols if symbol.in_class)
    return module_names, non_module_names - module_names, unique_python_method_names(symbols)


def check_python_implementations(
    source: str, atoms: list[MumeiContractAtom], verifier: MumeiVerifyClientLike,
    *, source_names: AbstractSet[str],
) -> list[ImplementationCheck]:
    candidates = [atom for atom in atoms if atom.ensures.strip().lower() not in _TRIVIAL]
    if not candidates:
        return []
    tree = _parse_python(source) if len(source) <= _MAX_SOURCE_CHARS else None
    if tree is None:
        return [ImplementationCheck(redact_secrets(atom.name), "unverifiable") for atom in candidates]
    module_functions, _, declared_names = _python_function_scopes(tree)
    method_atom_names = {symbol.atom_name for symbol in resolve_python_symbols(tree) if symbol.in_class}
    shadowed_names = frozenset(
        name for name in ("ZeroDivisionError",) if _module_binds_name(tree, name)
    )
    checks = []
    for atom in candidates:
        if atom.name not in declared_names and atom.name not in method_atom_names:
            continue
        node = (
            module_functions.get(atom.name)
            if atom.name in source_names and atom.name not in method_atom_names else None
        )
        if not isinstance(node, ast.FunctionDef):
            checks.append(ImplementationCheck(redact_secrets(atom.name), "unverifiable"))
        else:
            checks.append(_check_one(node, atom, verifier, shadowed_names=shadowed_names))
    return checks

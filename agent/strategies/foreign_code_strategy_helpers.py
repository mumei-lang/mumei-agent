"""Foreign-code contract inference helpers for foreign code strategy."""
from __future__ import annotations

import ast
import copy
import io
import tokenize
from collections import Counter
from datetime import datetime, timezone
from fractions import Fraction
from functools import lru_cache
from dataclasses import dataclass, field, replace
import hashlib
import json
import re
import shlex
from pathlib import Path
from typing import Iterable, Literal, Mapping, TypedDict

import z3

from agent import dataflow_facts, semantic_safety, tree_sitter_extract
from agent.dataflow_facts import _split_top_level
from agent.cross_validation_foreign import (
    SOLIDITY_UINT256_MAX,
    _addition_pairs_regex,
    _dedupe_strings,
    _extract_return_expression,
    _go_function_declarations,
    _go_nillable_param_names,
    _go_type_is_nillable,
    _go_param_types,
    _is_go_test_name,
    _local_variable_names,
    _mask_nested_function_literals,
    _split_params,
    _split_signature_params,
    _strip_go_rust_literals_and_comments,
)

_SOLIDITY_FUNCTION_PATTERN = re.compile(
    r"function\s+(?P<name>[A-Za-z_$][\w$]*)\s*"
    r"\((?P<params>[^)]*)\)"
    r"(?P<attrs>[^{;]*?)\{",
    re.DOTALL,
)
_SOLIDITY_EXTERNAL_CALL_PATTERNS = (
    re.compile(r"\.call\s*\{[^}]*value\s*:", re.DOTALL),
    re.compile(r"\.call\s*\(", re.DOTALL),
    re.compile(r"\.transfer\s*\(", re.DOTALL),
    re.compile(r"\.send\s*\(", re.DOTALL),
)
_SOLIDITY_STORAGE_WRITE_PATTERN = re.compile(
    r"(?:^|;|\{)\s*(?P<lhs>[A-Za-z_][\w$]*(?:\[[^\]]+\]|\.[A-Za-z_][\w$]*)*)\s*"
    r"(?P<op>(?<![=!<>])=(?![=])|\+=|-=|\*=)",
    re.DOTALL | re.MULTILINE,
)
_SOLIDITY_STORAGE_INCREMENT_PATTERN = re.compile(
    r"(?:^|;|\{|\})\s*(?P<lhs>[A-Za-z_][\w$]*(?:\[[^\]]+\]|\.[A-Za-z_][\w$]*)*)\s*(?P<op>\+\+|--)",
    re.DOTALL | re.MULTILINE,
)
_SOLIDITY_LOCAL_DECLARATION_PATTERN = re.compile(
    r"^(?:"
    r"uint(?:8|16|32|64|128|256)?|"
    r"int(?:8|16|32|64|128|256)?|"
    r"bool|"
    r"address(?:\s+payable)?|"
    r"bytes(?:\d+)?|"
    r"string|"
    r"mapping\b|"
    r"[A-Z][\w$]*\s+(?:memory|storage|calldata)\b"
    r")",
    re.DOTALL,
)
_SOLIDITY_ACCESS_MODIFIER_PATTERN = re.compile(r"\bonly[A-Z]\w*|\bauth\b")
_SOLIDITY_TX_ORIGIN_GUARD_PATTERNS = (
    re.compile(r"require\s*\(\s*tx\.origin\s*==(?!\s*msg\.sender\b)\s*"),
    re.compile(r"require\s*\(\s*(?:_?owner|owner\(\))\s*==\s*tx\.origin"),
    re.compile(
        r"if\s*\(\s*(?:tx\.origin\s*!=(?!\s*msg\.sender\b)\s*|(?:_?owner|owner\(\))\s*!=\s*tx\.origin)"
        r"[^)]*\)\s*(?:revert\b|\{\s*revert\b)",
        re.DOTALL,
    ),
)
_SOLIDITY_ACCESS_GUARD_PATTERNS = (
    re.compile(r"require\s*\(\s*msg\.sender\s*=="),
    re.compile(r"require\s*\(\s*(?:_?owner|owner\(\))"),
    re.compile(r"hasRole\s*\("),
    re.compile(r"_checkOwner\s*\("),
    re.compile(r"_checkRole\s*\("),
    re.compile(
        r"if\s*\(\s*(?:msg\.sender\s*[!=]=\s*(?:_?owner|owner\(\))|"
        r"(?:_?owner|owner\(\))\s*[!=]=\s*msg\.sender)[^)]*\)\s*revert\b",
        re.DOTALL,
    ),
    re.compile(
        r"if\s*\(\s*(?:msg\.sender\s*[!=]=\s*(?:_?owner|owner\(\))|"
        r"(?:_?owner|owner\(\))\s*[!=]=\s*msg\.sender)[^)]*\)\s*\{[^}]*\brevert\b",
        re.DOTALL,
    ),
)
_SOLIDITY_REENTRANCY_GUARD_MODIFIER_PATTERN = re.compile(
    r"\b(?:nonReentrant|noReentrancy|nonreentrant)\b",
    re.IGNORECASE,
)
_SOLIDITY_MANUAL_LOCK_REQUIRE_PATTERNS = (
    re.compile(r"require\s*\(\s*!\s*(?P<var>[A-Za-z_$][\w$]*)\b"),
    re.compile(r"require\s*\(\s*(?P<var>[A-Za-z_$][\w$]*)\s*==\s*false\b", re.IGNORECASE),
)
_SOLIDITY_OP_TRACE_PATTERN = re.compile(
    r"(?P<externalCall>\.call\s*\{[^}]*value\s*:\s*[^}]*\}|\.[cC]all\s*\(|\.transfer\s*\(|\.send\s*\()"
    r"|(?P<stateWrite>(?:^|;|\{)\s*(?P<lhs>[A-Za-z_][\w$]*(?:\[[^\]]+\]|\.[A-Za-z_][\w$]*)*)\s*"
    r"(?P<op>(?<![=!<>])=(?![=])|\+=|-=|\*=))",
    re.DOTALL | re.MULTILINE,
)
_SOLIDITY_GUARD_UNLOCKED = z3.IntVal(0)
_SOLIDITY_GUARD_LOCKED = z3.IntVal(1)


class _MemoryParameter(TypedDict):
    name: str
    access: str
    count: dict[str, str | int]
    nullability: str
    overlap: str
    partial_write: dict[str, str]


class _MemoryFunction(TypedDict):
    name: str
    parameters: list[_MemoryParameter]
    return_borrow: dict[str, str]


@dataclass(frozen=True)
class ForeignCodeSpec:
    """Function-level contract inferred from foreign source code."""

    function_name: str
    params: dict[str, str]
    return_type: str
    preconditions: list[str] = field(default_factory=list)
    postconditions: list[str] = field(default_factory=list)
    source_line: int = 0
    # Detector-inferred preconditions (e.g. divisor nonzero) seed migration
    # drafts only. They must never flow into audit detection or verification
    # lanes: suppressing a defect finding with a contract inferred from the
    # defect's own presence would be circular evidence. Marker-authored
    # contracts alone keep their audit-lane semantics.
    inferred_preconditions: list[str] = field(default_factory=list)
    memory_footprint: _MemoryFunction | None = None

# How certain a ``ForeignSafetyIssue`` detector is in its own finding:
# ``high`` for findings verified against the syntax tree (or Python's
# ``ast``), ``medium`` for body-text/regex heuristics.
ConfidenceLevel = Literal["high", "medium", "low"]


@dataclass(frozen=True)
class ForeignSafetyIssue:
    function_name: str
    message: str
    required_contracts: tuple[str, ...] = ()
    counterexample: dict[str, object] = field(default_factory=dict)
    confidence: ConfidenceLevel = "high"
    # 1-based source line of the offending construct; 0 when unknown.
    line: int = 0
    # Cataloged host-language pattern when this row is handled-noise evidence
    # rather than a defect finding. The verifier keeps the row visible in a
    # separate report-only lane; it never silently suppresses it.
    handled_pattern: str | None = None


@dataclass(frozen=True)
class _SolidityOpTraceItem:
    kind: str
    offset: int
    snippet: str

_MUMEI_CONTRACT_BUILTINS = frozenset(
    {
        "len",
        "forall",
        "exists",
        "old",
        "abs",
        "min",
        "max",
        "sum",
        "implies",
        "result",
        "int",
        "bool",
    }
)
_CALL_CALLEE_RE = re.compile(r"\b(?P<callee>[A-Za-z_]\w*)\s*\(")


def _clause_references_undeclared_helper(clause: str, declared: set[str]) -> bool:
    """True when ``clause`` calls a helper atom that the skeleton doesn't declare.

    A generated ``ensures`` such as ``result == Hex2Bytes(s)`` can never verify
    in a single-atom skeleton because ``Hex2Bytes`` is undefined there. Such
    clauses are dropped rather than emitted (#283).
    """
    for match in _CALL_CALLEE_RE.finditer(clause):
        callee = match.group("callee")
        if callee in _MUMEI_CONTRACT_BUILTINS or callee in declared:
            continue
        return True
    return False


def to_mumei_atom(
    spec: ForeignCodeSpec,
    requires_labels: Mapping[str, str] | None = None,
) -> str:
    """Convert a foreign-code contract into Mumei atom syntax."""
    function_name = _safe_identifier(spec.function_name, preserve_identifier=True)
    params = ", ".join(
        f"{_safe_identifier(name)}: {_mumei_type(type_name)}"
        for name, type_name in spec.params.items()
    )
    return_type = _mumei_type(spec.return_type)
    if return_type in ("i64", "u64") and any(
        re.search(r'result\s*==\s*"[^"]*"', clause) for clause in spec.postconditions
    ):
        # Named string types (e.g. backendplugin.Target) return string literals.
        # The mumei string type is spelled ``Str``; lowercase ``string`` is an
        # unknown type and fails lowering after mumei#1521.
        return_type = "Str"
    requires = _join_contracts(spec.preconditions)
    if requires_labels:
        cleaned_preconditions = _clean_contracts(spec.preconditions)
        if cleaned_preconditions:
            requires_lines = []
            for clause in cleaned_preconditions:
                label = requires_labels.get(clause)
                if isinstance(label, str):
                    normalized_label = re.sub(r"\s+", " ", label).strip()
                    escaped_label = (
                        normalized_label.replace("\\", "\\\\").replace('"', '\\"')
                    )
                    requires_lines.append(
                        f'    requires "{escaped_label}": {clause};'
                    )
                else:
                    requires_lines.append(f"    requires: {clause};")
        else:
            requires_lines = ["    requires: true;"]
    else:
        requires_lines = [f"    requires: {requires};"]
    declared = {
        function_name,
        *(_safe_identifier(name) for name in spec.params),
    }
    safe_postconditions = [
        clause
        for clause in spec.postconditions
        if not _clause_references_undeclared_helper(clause, declared)
    ]
    ensures = _join_contracts(safe_postconditions)
    default_value = _default_literal(return_type)
    body_lines = (
        ["    body: {", f"        {default_value}", "    }"]
        if default_value
        # A unit return has no honest placeholder value; emit an empty body.
        else ["    body: {", "    }"]
    )
    return "\n".join(
        [
            f"trusted atom {function_name}({params}) -> {return_type} {{",
            *requires_lines,
            f"    ensures: {ensures};",
            *body_lines,
            "}",
        ]
    )

def _python_inferred_divisor_params(func: ast.FunctionDef) -> set[str]:
    """Parameter names used directly as the divisor of `/`, `//`, or `%`.

    Only the function's own body is scanned: nested defs/classes are separate
    analysis units, and lambda bodies are excluded as well because a lambda
    executes only when called, so its divisions are not unconditional caller
    contracts of the enclosing function.
    """
    divisors: set[str] = set()
    stack = list(func.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            if node is not func:
                continue
        if (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod))
            and isinstance(node.right, ast.Name)
        ):
            if isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) and isinstance(node.left.value, (str, bytes)):
                # `"..." % value` is string formatting, not arithmetic: zero is
                # not a crash condition for the right operand.
                stack.extend(ast.iter_child_nodes(node))
                continue
            divisors.add(node.right.id)
        stack.extend(ast.iter_child_nodes(node))
    return divisors


def _python_index_guard_len_targets(func: ast.FunctionDef) -> set[tuple[str, str]]:
    """(index, container) pairs with a deterministic positional-index guard.

    Matches direct upper-bound guards ``i < len(arr)`` (and the reversed
    ``len(arr) > i`` spelling) anywhere in the function's own body, including
    as one operand of an ``and``-connected test. The guard is evidence that
    the author treats ``i`` as a positional index into ``arr`` — even a full
    lower+upper guard counts, because the contract seed states the complete
    mumei-semantics precondition for the human reviewer to keep or relax.
    Nested defs/classes/lambdas are separate analysis units.
    """
    pairs: set[tuple[str, str]] = set()
    stack = list(func.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            if node is not func:
                continue
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for op, left, right in zip(node.ops, operands[:-1], operands[1:], strict=True):
                if (
                    isinstance(op, ast.Lt)
                    and isinstance(left, ast.Name)
                    and isinstance(right, ast.Call)
                    and isinstance(right.func, ast.Name)
                    and right.func.id == "len"
                    and len(right.args) == 1
                    and isinstance(right.args[0], ast.Name)
                    and not right.keywords
                ):
                    pairs.add((left.id, right.args[0].id))
                if (
                    isinstance(op, ast.Gt)
                    and isinstance(right, ast.Name)
                    and isinstance(left, ast.Call)
                    and isinstance(left.func, ast.Name)
                    and left.func.id == "len"
                    and len(left.args) == 1
                    and isinstance(left.args[0], ast.Name)
                    and not left.keywords
                ):
                    pairs.add((right.id, left.args[0].id))
        stack.extend(ast.iter_child_nodes(node))
    return pairs


def _python_indexed_param_accesses(func: ast.FunctionDef) -> set[tuple[str, str]]:
    """(index, container) pairs where a bare name subscripts another bare name.

    Only the function's own body; nested defs/classes/lambdas are excluded.
    """
    pairs: set[tuple[str, str]] = set()
    stack = list(func.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            if node is not func:
                continue
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and isinstance(node.slice, ast.Name)
        ):
            pairs.add((node.slice.id, node.value.id))
        stack.extend(ast.iter_child_nodes(node))
    return pairs


def _python_args(args: ast.arguments) -> Iterable[ast.arg]:
    return [*args.posonlyargs, *args.args, *args.kwonlyargs]

def _line_for_offset(source: str, offset: int) -> int:
    return source[:offset].count("\n") + 1

def _python_type(annotation: ast.expr | None) -> str:
    if annotation is None:
        return "i64"
    try:
        return _mumei_type(ast.unparse(annotation))
    except ValueError:
        return "i64"

def _typescript_params(params_text: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for index, raw in enumerate(_split_typescript_params(params_text)):
        raw = raw.strip()
        if not raw:
            continue
        raw = raw.split("=", 1)[0].strip()
        raw = raw.removeprefix("readonly ").strip()
        name_text, _, type_text = raw.partition(":")
        name = _safe_identifier(name_text.strip().rstrip("?") or f"arg{index}")
        params[name] = _typescript_type(type_text.strip() or "number")
    return params

def _rust_params(params_text: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for index, raw in enumerate(_split_params(params_text)):
        raw = raw.strip()
        if raw in {"self", "&self", "&mut self", "mut self"}:
            continue
        name_text, _, type_text = raw.partition(":")
        name_text = name_text.strip().removeprefix("mut ").strip()
        name = _safe_identifier(name_text or f"arg{index}")
        params[name] = _rust_type(type_text.strip() or "i64")
    return params

def _go_params(params_text: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for index, raw in enumerate(_split_top_level(params_text, ",")):
        raw = raw.strip()
        if not raw:
            continue
        pieces = raw.split()
        if len(pieces) >= 2:
            name_text, type_text = pieces[0], pieces[-1]
        else:
            name_text, type_text = raw, "int"
        params[_safe_identifier(name_text or f"arg{index}")] = _go_type(type_text)
    return params


_MEMORY_SCALARS = {
    "python": frozenset({"bool", "complex", "float", "int", "None", "str"}),
    "go": frozenset(
        "bool byte complex64 complex128 float32 float64 int int8 int16 int32 int64 rune string "
        "uint uint8 uint16 uint32 uint64 uintptr".split()
    ),
    "typescript": frozenset({"bigint", "boolean", "never", "null", "number", "string", "symbol", "undefined", "void"}),
    "rust": frozenset("() bool char f32 f64 i8 i16 i32 i64 i128 isize u8 u16 u32 u64 u128 usize".split()),
}
_MEMORY_ACCESS = {"read", "write", "update", "retain", "unknown"}
_MEMORY_OVERLAP = {"disjoint", "may_alias", "same_object", "unknown"}


def _split_typescript_params(text: str) -> Iterable[str]:
    closers: list[str] = []
    brackets = {"(": ")", "[": "]", "{": "}"}
    start = 0
    quote = ""
    escaped = False
    in_default = False
    for i, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "'\"\x60":
            quote = char
        elif char in brackets:
            closers.append(brackets[char])
        elif char == "<" and not in_default:
            closers.append(">")
        elif closers and char == closers[-1]:
            if char != ">" or text[i - 1] != "=":
                closers.pop()
        elif not closers and char == "=" and text[i:i + 2] != "=>":
            in_default = True
        elif not closers and char == ",":
            yield text[start:i].strip()
            start = i + 1
            in_default = False
    if tail := text[start:].strip():
        yield tail


def _raw_memory_parameters(params_text: str, language: str) -> dict[str, str]:
    entries: list[tuple[str | None, str]] = []
    if language == "go":
        pending: list[str] = []
        for part in _split_top_level(params_text, ","):
            part = part.strip()
            if not part:
                continue
            match = re.fullmatch(r"([^\W\d]\w*)\s+(.+)", part, flags=re.DOTALL)
            if match and match[1] not in {"chan", "func", "interface", "map", "struct"}:
                entries.extend((name, match[2].strip()) for name in [*pending, match[1]])
                pending.clear()
            elif part.isidentifier():
                pending.append(part)
            else:
                entries.extend((None, name) for name in pending)
                pending.clear()
                entries.append((None, part))
        entries.extend((None, name) for name in pending)
    else:
        parts = _split_typescript_params(params_text) if language == "typescript" else _split_signature_params(params_text)
        for raw in parts:
            if not raw:
                continue
            if language == "typescript":
                raw = re.sub(r"^(?:(?:public|protected|private|readonly|override)\s+)+(?=[^\W\d]|\$)", "", raw)
                match = re.match(r"(?:\.\.\.)?((?:[^\W\d]|\$)[\w$]*)\s*\??\s*(?::\s*([^=]*(?:=>[^=]*)*))?", raw)
                entries.append((match[1], (match[2] or "").strip()) if match else (None, ""))
            else:
                name, separator, typ = raw.partition(":")
                name = name.strip().removeprefix("mut ").strip()
                if name == "self" or (separator and (name.isidentifier() or name.removeprefix("r#").isidentifier())):
                    entries.append((name, typ.strip()))
                elif re.fullmatch(r"&\s*(?:'\w+\s+)?(?:mut\s+)?self", name):
                    entries.append(("self", name.removesuffix("self") + "Self"))
                else:
                    entries.append((None, ""))

    named = {name for name, _ in entries}
    params: dict[str, str] = {}
    for i, (name, typ) in enumerate(entries):
        if name is None or (name == "_" and language != "typescript"):
            name = f"arg{i}"
            while name in named:
                name += "_"
        params[name] = typ
    return params


def _memory_parameter(name: str, access: str = "unknown") -> _MemoryParameter:
    return {
        "name": name,
        "access": access,
        "count": {"kind": "unknown"},
        "nullability": "unknown",
        "overlap": "unknown",
        "partial_write": {"kind": "none" if access == "read" else "unknown"},
    }


def _typed_memory_parameter(name: str, typ: str, language: str, rust_return_type: str) -> _MemoryParameter | None:
    if language == "python":
        typ = _python_type_name(typ)
    if typ in _MEMORY_SCALARS[language]:
        return None
    # The schema's read and update modes do not allow retention. Infer them
    # only for elided Rust borrows with no reference carried by the result.
    if language == "rust" and rust_return_type in _MEMORY_SCALARS["rust"]:
        ref = re.fullmatch(r"&\s*(?:(mut)\s+)?(.+)", typ, flags=re.DOTALL)
        if ref:
            mutable, target = ref.groups()
            slice_type = re.fullmatch(r"\[\s*([^;\]]+?)\s*\]", target, flags=re.DOTALL)
            if mutable and slice_type:
                row = _memory_parameter(name, "update")
                row["nullability"] = "non_null"
                row["overlap"] = "disjoint"
                return row
            # Shared slices of opaque element types can contain interior-mutable storage.
            if not mutable and (target == "str" or (slice_type and slice_type[1] in _MEMORY_SCALARS["rust"])):
                row = _memory_parameter(name, "read")
                row["nullability"] = "non_null"
                return row
    return _memory_parameter(name)


def _memory_marker_fields(text: str, options: set[str]) -> tuple[str, dict[str, str]]:
    kind, *words = shlex.split(text)
    fields = {}
    for word in words:
        key, _, value = word.partition("=")
        if key not in options or key in fields or not value.strip():
            raise ValueError
        fields[key] = value
    return kind, fields


def _annotated_memory_parameter(name: str, text: str, param_types: Mapping[str, str]) -> _MemoryParameter:
    access, fields = _memory_marker_fields(text, {"count", "unit", "nullability", "overlap", "partial_write"})
    if access not in _MEMORY_ACCESS:
        raise ValueError
    row = _memory_parameter(name, access)
    count, separator, amount = fields.get("count", "unknown").partition(":")
    row["count"] = {"kind": count}
    if count == "fixed" and re.fullmatch(r"[0-9]+", amount):
        row["count"]["value"] = int(amount)
    elif count in {"param", "bounded_by_param"} and separator and amount in param_types:
        row["count"]["param"] = amount
    elif separator or count not in {"null_terminated", "unknown"}:
        raise ValueError
    if "unit" in fields:
        if fields["unit"] not in {"bytes", "elements", "unknown"}:
            raise ValueError
        row["count"]["unit"] = fields["unit"]
    nullability = fields.get("nullability", "unknown")
    overlap = fields.get("overlap", "unknown")
    if nullability not in {"non_null", "nullable", "unknown"} or overlap not in _MEMORY_OVERLAP:
        raise ValueError
    row["nullability"], row["overlap"] = nullability, overlap
    partial, separator, out_param = fields.get("partial_write", row["partial_write"]["kind"]).partition(":")
    if access == "read" and partial != "none":
        raise ValueError
    row["partial_write"] = {"kind": partial}
    if partial == "prefix_by_out_param" and separator and out_param in param_types and out_param != name:
        row["partial_write"]["out_param"] = out_param
    elif separator or partial not in {"none", "prefix_by_return", "arbitrary", "unknown"}:
        raise ValueError
    return row


def _annotated_return_borrow(text: str, param_types: Mapping[str, str]) -> dict[str, str]:
    kind, fields = _memory_marker_fields(text, {"source_param", "lifetime"})
    if kind not in {"none", "borrows_param", "owned", "static", "unknown"}:
        raise ValueError
    if kind == "borrows_param":
        if fields.get("source_param") not in param_types:
            raise ValueError
    elif "source_param" in fields:
        raise ValueError
    return {"kind": kind, **fields}


def _extract_memory_footprint(
    name: str, param_types: Mapping[str, str], language: str, comment: str, *, rust_return_type: str = "()",
) -> _MemoryFunction | None:
    rows = {}
    for param, typ in param_types.items():
        row = _typed_memory_parameter(param, typ, language, rust_return_type)
        if row is not None:
            rows[param] = row

    borrow = {"kind": "unknown"}
    seen: set[str] = set()
    saw_borrow = False
    for line in comment.splitlines():
        line = line.strip()
        marker = re.fullmatch(r"@footprint\s+([^\s:]+)(.*)", line)
        if marker and marker[1] in param_types:
            param, declaration = marker.groups()
            try:
                if param in seen or not declaration.lstrip().startswith(":"):
                    raise ValueError
                rows[param] = _annotated_memory_parameter(param, declaration.lstrip()[1:], param_types)
            except ValueError:
                rows[param] = _memory_parameter(param)
            seen.add(param)
        elif return_marker := re.fullmatch(r"@return-borrow(?=[:\s]|$)(.*)", line):
            try:
                if saw_borrow:
                    raise ValueError
                borrow = _annotated_return_borrow(return_marker[1].lstrip().removeprefix(":"), param_types)
            except ValueError:
                borrow = {"kind": "unknown"}
            saw_borrow = True

    # A malformed marker cannot take normal extraction down or assert a stronger effect.
    invalid = {
        param for param, row in rows.items()
        if (out := row["partial_write"].get("out_param")) in rows
        and (
            rows[out]["access"] == "read"
            or (rows[out]["count"]["kind"] == "fixed" and rows[out]["count"].get("value") == 0)
        )
    }
    for param in invalid:
        rows[param] = _memory_parameter(param)
    referenced = {borrow.get("source_param")}
    for row in rows.values():
        referenced.update((row["count"].get("param"), row["partial_write"].get("out_param")))
    for param in param_types:
        if param in referenced and param not in rows:
            rows[param] = _memory_parameter(param)
    if not rows and not saw_borrow:
        return None
    return {"name": name, "parameters": [rows[param] for param in param_types if param in rows], "return_borrow": borrow}


def export_memory_footprints(specs: Iterable[ForeignCodeSpec]) -> dict[str, object]:
    """Export declarations as v1; duplicate names cannot be represented in the same document."""
    seen = set()
    functions: list[_MemoryFunction] = []
    for spec in specs:
        if spec.function_name in seen:
            raise ValueError("duplicate function name in extern memory footprint")
        seen.add(spec.function_name)
        functions.append(copy.deepcopy(spec.memory_footprint) if spec.memory_footprint is not None else {
            "name": spec.function_name, "parameters": [], "return_borrow": {"kind": "unknown"},
        })
    return {
        "schema_version": "mumei.extern-memory-footprint/v1",
        "unannotated_policy": "conservative",
        "functions": functions,
    }


def summarize_memory_footprint(spec: ForeignCodeSpec) -> dict[str, dict[str, dict[str, object]]]:
    """Separate known and unknown access without turning unknown into a no-op."""
    summary: dict[str, dict[str, dict[str, object]]] = {"known": {}, "unknown": {}}
    rows = spec.memory_footprint["parameters"] if spec.memory_footprint else []
    for row in rows:
        access = row["access"]
        conservative = access == "unknown"
        summary["unknown" if conservative else "known"][row["name"]] = {
            "access": access,
            "conservative": conservative,
            "is_noop": False,
            "may_read": access != "write",
            "may_write": access != "read",
            "may_retain": access in {"retain", "unknown"},
            "may_alias": conservative or row["overlap"] != "disjoint",
        }
    return summary


def _clean_jsdoc(comment: str) -> str:
    lines: list[str] = []
    for line in comment.splitlines():
        stripped = line.strip()
        stripped = stripped.removeprefix("/**").removesuffix("*/").strip()
        stripped = stripped.removeprefix("*").strip()
        if stripped:
            lines.append(stripped)
    return "\n".join(lines)

def _preceding_jsdoc(source: str, declaration_start: int) -> str:
    prefix = source[:declaration_start]
    comment_start = prefix.rfind("/**")
    comment_end = prefix.rfind("*/")
    if comment_start == -1 or comment_end == -1 or comment_end < comment_start:
        return ""
    comment_end += 2
    if prefix[comment_end:].strip():
        return ""
    return prefix[comment_start:comment_end]

def _clean_rust_doc(comment: str) -> str:
    lines: list[str] = []
    for line in comment.splitlines():
        stripped = line.strip()
        if stripped.startswith("///"):
            stripped = stripped[3:].strip()
        if stripped:
            lines.append(stripped)
    return "\n".join(lines)

def _clean_go_doc(comment: str) -> str:
    lines: list[str] = []
    for line in comment.splitlines():
        stripped = line.strip()
        if stripped.startswith("//"):
            stripped = stripped[2:].strip()
        if stripped:
            lines.append(stripped)
    return "\n".join(lines)

def _contract_lines(text: str) -> tuple[list[str], list[str]]:
    preconditions: list[str] = []
    postconditions: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip().lstrip("-").strip()
        lower = line.lower()
        target: list[str] | None = None
        marker = ""
        for prefix in ("@requires", "@pre", "requires:", "precondition:", "preconditions:"):
            if lower.startswith(prefix):
                target = preconditions
                marker = prefix
                break
        if target is None:
            for prefix in ("@ensures", "@post", "ensures:", "postcondition:", "postconditions:"):
                if lower.startswith(prefix):
                    target = postconditions
                    marker = prefix
                    break
        if target is not None:
            value = _strip_contract_marker(line, marker)
            # Human-language contracts such as ``X returns true`` are not
            # boolean Mumei expressions and would fail spec lowering.
            if re.search(r"\breturns\b", value):
                value = "true"
            # Natural-language preconditions (``the maps are populated``) are not
            # valid Mumei expressions; treat them as an unannotated contract.
            if re.search(
                r"\b(?:the|are|is|must|shall|populated|present|defined|maps?)\b",
                value,
                flags=re.IGNORECASE,
            ):
                value = "true"
            target.append(value)
    return preconditions, postconditions

def _strip_contract_marker(line: str, marker: str) -> str:
    value = line[len(marker) :].strip()
    value = value.lstrip(":").strip().rstrip(".")
    return value or "true"

def _clean_contracts(contracts: Iterable[str]) -> list[str]:
    return [contract.strip().rstrip(";") for contract in contracts if contract.strip()]

def _join_contracts(contracts: list[str]) -> str:
    cleaned = _clean_contracts(contracts)
    return " && ".join(cleaned) if cleaned else "true"

def _python_type_name(type_name: str) -> str:
    return type_name.replace("typing.", "").replace("builtins.", "")

def _typescript_type(type_name: str) -> str:
    normalized = type_name.strip().split("|", 1)[0].strip()
    normalized = re.sub(r"\s+", " ", normalized)
    return _mumei_type(normalized)

def _rust_type(type_name: str) -> str:
    normalized = type_name.strip().lstrip("&").removeprefix("mut ").strip()
    if "::" in normalized and "<" not in normalized:
        segments = [segment.strip() for segment in normalized.split("::")]
        if all(re.fullmatch(r"[A-Za-z_]\w*", segment) for segment in segments):
            normalized = segments[-1]
    return _mumei_type(normalized)

def _go_type(type_name: str) -> str:
    return _mumei_type(type_name.strip().lstrip("*"))

def _solidity_type(type_name: str) -> str:
    normalized = type_name.strip().removesuffix("[]")
    for modifier in ("memory", "calldata", "storage", "payable"):
        normalized = normalized.replace(modifier, "").strip()
    # Solidity declarations may include a parameter name (``bool flag``); keep only the type.
    if normalized and " " in normalized:
        normalized = normalized.split()[0]
    lowered = normalized.lower()
    if lowered.startswith("uint"):
        return "u64"
    if lowered.startswith("int"):
        return "i64"
    if lowered == "bool":
        return "bool"
    if lowered == "string":
        # Mumei's string type is spelled ``Str`` (see ``_mumei_type``).
        return "Str"
    if lowered == "address":
        return "i64"
    return _mumei_type(normalized)

def _solidity_params(params_text: str, *, normalize: bool = True) -> dict[str, str]:
    params: dict[str, str] = {}
    modifiers = {"memory", "calldata", "storage", "payable", "indexed"}
    for index, raw in enumerate(_split_params(params_text)):
        raw = raw.strip()
        if not raw:
            continue
        tokens = [token for token in raw.split() if token.lower() not in modifiers]
        if len(tokens) >= 2:
            type_text, name_text = tokens[0], tokens[-1]
        elif tokens:
            type_text, name_text = tokens[0], f"arg{index}"
        else:
            continue
        params[_safe_identifier(name_text)] = (
            _solidity_type(type_text) if normalize else type_text
        )
    return params

_BYTE_LIKE_TYPE_RE = re.compile(
    r"^(?:"
    r"\[\](?:byte|uint8)"  # Go []byte / []uint8
    r"|vec<\s*u8\s*>"  # Rust Vec<u8>
    r"|\[\s*u8\s*(?:;[^\]]*)?\]"  # Rust [u8] / [u8; N]
    r"|uint8array|arraybuffer|buffer"  # TS Uint8Array / ArrayBuffer / Buffer
    r"|bytes\d*"  # Solidity/general bytes, bytes32
    r")$"
)


# Container type arguments that have an exact 1-dimensional mumei array
# representation. Python host lists are dynamically sized while mumei arrays
# are fixed-length, but spec verification only reasons about the length
# symbolically (`len(x)`), so the mapping is faithful for contract checking;
# migration evidence consumers should keep the fixed-length caveat in mind.
_ARRAY_ELEMENT_TYPES: dict[str, str] = {
    "int": "[i64]",
    "integer": "[i64]",
    "i64": "[i64]",
    "str": "[Str]",
    "string": "[Str]",
    "float": "[f64]",
    "double": "[f64]",
    "f64": "[f64]",
}

_ARRAY_CONTAINER_NAMES = {"list", "sequence"}


def _mumei_array_type(type_name: str) -> str | None:
    """Map a 1-dimensional container type to a mumei array type, or ``None``.

    Bare containers, nested containers, heterogeneous/unknown element types,
    tuples, dicts and sets stay unrepresentable (``None``) so type fidelity
    accounting keeps treating them as unfaithful.
    """
    normalized = _python_type_name(type_name).strip()
    java_match = re.fullmatch(r"([A-Za-z_][\w.]*)\[\]", normalized.replace(" ", ""))
    if java_match:
        element = java_match.group(1).rsplit(".", 1)[-1].lower()
        return _ARRAY_ELEMENT_TYPES.get(element)
    generic_match = re.fullmatch(r"([A-Za-z_]\w*)\s*\[\s*([^\[\]]+?)\s*\]", normalized)
    if not generic_match:
        return None
    container = generic_match.group(1).lower()
    if container not in _ARRAY_CONTAINER_NAMES:
        return None
    element = generic_match.group(2).strip().lower()
    return _ARRAY_ELEMENT_TYPES.get(element)


def _mumei_type(type_name: str) -> str:
    normalized = _python_type_name(type_name).strip()
    normalized = normalized.removeprefix("Promise<").removesuffix(">")
    normalized = normalized.strip()
    byte_probe = _python_type_name(type_name).replace(" ", "").lstrip("&").lower()
    if byte_probe.startswith("promise<") and byte_probe.endswith(">"):
        byte_probe = byte_probe[len("promise<") : -1]
    if _BYTE_LIKE_TYPE_RE.match(byte_probe):
        # Byte slices / arrays / buffers have no faithful mumei representation:
        # Z3 strings are unicode sequences, not byte arrays, and the historical
        # lowercase ``string`` emission was not even a known mumei type (it
        # silently verified as an integer). Fall through to the i64 unknown-type
        # fallback; type fidelity accounting treats them as unrepresentable.
        pass
    if re.fullmatch(r"\[(i64|u64|f64|Str|bool)\]", normalized.replace(" ", "")):
        # Already a mumei array type: mapping must be idempotent because
        # extraction stores mapped types and the skeleton builder maps again.
        return normalized.replace(" ", "")
    array_type = _mumei_array_type(type_name)
    if array_type is not None:
        return array_type
    normalized = normalized.removesuffix("[]").strip()
    literal_probe = normalized.replace(" ", "")
    if re.fullmatch(r"(?:(?:typing|t)\.)?Literal\[(?:True|False)\]", literal_probe):
        # ``Literal[True]``/``Literal[False]`` are boolean singleton return
        # annotations; preserving them as ``bool`` avoids fabricating an
        # integer equality that cannot lower.
        return "bool"
    normalized_lower = normalized.lower()
    if normalized_lower in {"int", "integer", "number", "i8", "i16", "i32", "i64", "isize"}:
        return "i64"
    if normalized_lower in {"uint", "usize", "u8", "u16", "u32", "u64"}:
        return "u64"
    if normalized_lower in {"float", "double", "f32", "f64"}:
        return "f64"
    if normalized_lower in {"bool", "boolean"}:
        return "bool"
    if normalized_lower in {"str", "string", "String".lower(), "&str"}:
        # Mumei's string type is spelled ``Str``; lowercase ``string`` is not
        # a known type and silently falls through to the integer sort in
        # verification.
        return "Str"
    if normalized_lower in {"none", "void", "unit", "()"}:
        # A None/void/unit annotation means the function returns no value,
        # not a boolean: ``()`` is the honest mumei spelling and matches the
        # value-based inference lane (``_mumei_type_from_python_value``).
        return "()"
    return "i64"

def _default_literal(type_name: str) -> str:
    normalized = type_name.strip().lower()
    if normalized in {"bool", "boolean"}:
        return "true"
    if normalized in {"str", "string"}:
        return '""'
    if normalized == "f64":
        return "0.0"
    if normalized in {"()", "void", "unit", "none", "nonetype"}:
        # mumei has no unit literal: `()` in a body is a syntax error, which is
        # parse-breaking and kills verification for every atom in the file.
        return ""
    return "0"

_MUMEI_RESERVED_IDENTIFIERS = {
    "call",
}


def _safe_identifier(value: str, *, preserve_identifier: bool = False) -> str:
    safe = value if preserve_identifier and value.isidentifier() else re.sub(r"\W+", "_", value.strip()).strip("_")
    if not safe:
        return "foreign_code_atom"
    if safe[0].isdigit():
        return f"atom_{safe}"
    if safe in _MUMEI_RESERVED_IDENTIFIERS:
        return f"{safe}_"
    return safe

def _normalize_language(language: str) -> str:
    aliases = {
        "py": "python",
        "rs": "rust",
        "ts": "typescript",
        "tsx": "typescript",
        "javascript": "typescript",
        "js": "typescript",
        "jsx": "typescript",
        "golang": "go",
        "sol": "solidity",
    }
    return aliases.get(language.strip().lower(), language.strip().lower())


_CREDENTIAL_WORDS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "credential",
        "credentials",
        "apikey",
        "privatekey",
        "accesskey",
        "sessionkey",
        "signingkey",
        "encryptionkey",
    }
)
_CREDENTIAL_KEY_PAIRS = frozenset(
    {
        ("api", "key"),
        ("private", "key"),
        ("access", "key"),
        ("session", "key"),
        ("signing", "key"),
        ("encryption", "key"),
    }
)
_CREDENTIAL_METADATA_SUFFIXES = {
    "header",
    "headername",
    "name",
    "env",
    "envvar",
    "variable",
    "param",
    "parameter",
    "type",
}
_CREDENTIAL_NAME_PART = re.compile(
    r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+"
)


def _credential_name_words(name: str) -> list[str]:
    return [
        match.group(0).lower()
        for component in re.split(r"[._$\-]+", name)
        for match in _CREDENTIAL_NAME_PART.finditer(component)
    ]


def _is_hardcoded_secret_name(name: str) -> bool:
    """True when a credential word is a whole lexical word in ``name``."""
    words = _credential_name_words(name)
    if words and words[-1] in _CREDENTIAL_METADATA_SUFFIXES:
        return False
    return bool(
        any(word in _CREDENTIAL_WORDS for word in words)
        or any(pair in _CREDENTIAL_KEY_PAIRS for pair in zip(words, words[1:]))
    )



def _is_timing_credential_function_name(name: str) -> bool:
    """Credential-purpose evidence for timing comparison, excluding metadata bindings."""
    if not _is_hardcoded_secret_name(name):
        return False
    words = _credential_name_words(name)
    single_word_hit = any(
        word in _CREDENTIAL_WORDS
        and (index + 1 >= len(words) or words[index + 1] not in _CREDENTIAL_METADATA_SUFFIXES)
        for index, word in enumerate(words)
    )
    key_pair_hit = any(
        pair in _CREDENTIAL_KEY_PAIRS
        and (index + 2 >= len(words) or words[index + 2] not in _CREDENTIAL_METADATA_SUFFIXES)
        for index, pair in enumerate(zip(words, words[1:]))
    )
    return single_word_hit or key_pair_hit


def _is_placeholder_secret_value(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return True
    lowered = stripped.lower()
    if any(
        marker in lowered
        for marker in (
            "placeholder",
            "example",
            "sample",
            "dummy",
            "changeme",
            "change-me",
            "redacted",
        )
    ):
        return True
    compact = re.sub(r"[\s_\-]+", "", lowered)
    return bool(
        compact
        in {
            "test",
            "testing",
            "secret",
            "password",
            "token",
            "apikey",
            "key",
            "changeme",
            "yourtokenhere",
            "yoursecrethere",
            "todo",
        }
        or re.fullmatch(r"x+|\*+", lowered)
    )


def _node_text(source_bytes: bytes, node) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _string_literal_content(node, source_bytes: bytes, language: str) -> str | None:
    """Return string contents for exactly one simple literal node, never emitting it."""
    text = _node_text(source_bytes, node)
    if language == "go":
        if node.type == "raw_string_literal" and len(text) >= 2 and text.startswith("`") and text.endswith("`"):
            return text[1:-1]
        if node.type != "interpreted_string_literal":
            return None
    elif language == "rust":
        if node.type != "string_literal":
            return None
    elif language == "typescript":
        if node.type != "string":
            return None
    else:
        return None
    if len(text) < 2 or text[0] not in {'"', "'"} or text[-1] != text[0]:
        return None
    return text[1:-1]


def _tree_secret_assignment(node, source_bytes: bytes, language: str) -> tuple[str, str, int] | None:
    """Extract ``(name, literal contents, line)`` from one direct constant assignment."""
    value_node = None
    name_node = None
    if language == "go" and node.type == "const_spec":
        name_node = node.child_by_field_name("name")
        expression_list = node.child_by_field_name("value")
        if expression_list is None or len(expression_list.named_children) != 1:
            return None
        value_node = expression_list.named_children[0]
    elif language == "rust" and node.type == "const_item":
        name_node = node.child_by_field_name("name")
        value_node = node.child_by_field_name("value")
    elif language == "typescript" and node.type == "variable_declarator":
        parent = node.parent
        if (
            parent is None
            or parent.type != "lexical_declaration"
            or not parent.children
            or parent.children[0].type != "const"
        ):
            return None
        name_node = node.child_by_field_name("name")
        value_node = node.child_by_field_name("value")
    else:
        return None
    if name_node is None or name_node.type != "identifier" or value_node is None:
        return None
    value = _string_literal_content(value_node, source_bytes, language)
    if value is None:
        return None
    return _node_text(source_bytes, name_node), value, node.start_point[0] + 1


_TREE_FUNCTION_TYPES = {
    "go": {"function_declaration", "method_declaration"},
    "rust": {"function_item", "function_signature_item"},
    "typescript": {"function_declaration", "method_definition", "function_expression", "arrow_function"},
}


def _tree_enclosing_function_name(node, source_bytes: bytes, language: str) -> str | None:
    current = node.parent
    while current is not None:
        if current.type in _TREE_FUNCTION_TYPES.get(language, set()):
            name_node = current.child_by_field_name("name")
            if name_node is not None:
                return _node_text(source_bytes, name_node)
            return None
        current = current.parent
    return None


def _tree_first_use_function(root, source_bytes: bytes, language: str, name: str, declaration_node) -> str | None:
    stack = [root]
    while stack:
        node = stack.pop()
        if (
            declaration_node.start_byte <= node.start_byte
            and node.end_byte <= declaration_node.end_byte
        ):
            continue
        if node.type == "identifier" and _node_text(source_bytes, node) == name:
            function_name = _tree_enclosing_function_name(node, source_bytes, language)
            if function_name:
                return function_name
        stack.extend(reversed(node.children))
    return None


def _tree_hardcoded_secret_issues(source: str, language: str) -> list[ForeignSafetyIssue]:
    tree, source_bytes = tree_sitter_extract.parse(source, language)
    if tree is None or source_bytes is None:
        return []
    label = {"go": "Go", "rust": "Rust", "typescript": "TypeScript"}[language]
    issues: list[ForeignSafetyIssue] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        extracted = _tree_secret_assignment(node, source_bytes, language)
        if extracted is not None:
            name, value, line = extracted
            if _is_hardcoded_secret_name(name) and not _is_placeholder_secret_value(value):
                enclosing = _tree_enclosing_function_name(node, source_bytes, language)
                use_function = enclosing or _tree_first_use_function(
                    tree.root_node, source_bytes, language, name, node
                )
                if use_function:
                    message = (
                        f"{label} function `{use_function}` uses hardcoded credential "
                        f"constant `{name}` stored directly in source"
                    )
                    function_name = use_function
                elif language == "go" and re.search(r"^\s*package\s+main\b", source, re.MULTILINE):
                    message = (
                        f"{label} hardcoded credential constant `{name}` in package main "
                        "is stored directly in source"
                    )
                    function_name = "main"
                else:
                    message = (
                        f"{label} hardcoded credential constant `{name}` "
                        "is stored directly in source"
                    )
                    function_name = name
                issues.append(
                    ForeignSafetyIssue(
                        function_name=function_name,
                        message=message,
                        line=line,
                    )
                )
        stack.extend(reversed(node.children))
    return issues


def _python_enclosing_function(tree: ast.AST, line: int) -> str | None:
    candidates = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    if not candidates:
        return None
    innermost = max(candidates, key=lambda node: (node.lineno, node.end_lineno or node.lineno))
    return innermost.name


def _python_single_string_literal(source: str, value_node: ast.AST) -> bool:
    segment = ast.get_source_segment(source, value_node)
    if segment is None:
        return False
    try:
        count = sum(
            1
            for token in tokenize.generate_tokens(io.StringIO(segment).readline)
            if token.type == tokenize.STRING
        )
    except (IndentationError, SyntaxError, tokenize.TokenError):
        return False
    return count == 1


def _python_hardcoded_secret_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    direct_escape_names = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in {"html", "markupsafe"}
        for alias in node.names
        if alias.name == "escape"
    }
    issues: list[ForeignSafetyIssue] = []
    for node in ast.walk(tree):
        value_node: ast.AST | None = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            value_node = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            value_node = node.value
            targets = [node.target]
        if not isinstance(value_node, ast.Constant) or not isinstance(value_node.value, str):
            continue
        if _is_placeholder_secret_value(value_node.value):
            continue
        for target in targets:
            if not isinstance(target, ast.Name) or not _is_hardcoded_secret_name(target.id):
                continue
            if not _python_single_string_literal(source, value_node):
                continue
            function_name = _python_enclosing_function(tree, node.lineno) or target.id
            if function_name == target.id:
                message = (
                    f"Python hardcoded credential constant `{target.id}` "
                    "is stored directly in source"
                )
            else:
                message = (
                    f"Python function `{function_name}` uses hardcoded credential "
                    f"constant `{target.id}` stored directly in source"
                )
            issues.append(
                ForeignSafetyIssue(
                    function_name=function_name,
                    message=message,
                    line=node.lineno,
                )
            )
    return issues


def _go_string_parameter_names(function_node, source_bytes: bytes) -> set[str]:
    parameters = function_node.child_by_field_name("parameters")
    if parameters is None:
        return set()
    names: set[str] = set()
    for parameter in parameters.named_children:
        if parameter.type != "parameter_declaration":
            continue
        type_name = None
        identifiers = []
        for child in parameter.named_children:
            if child.type == "identifier":
                identifiers.append(_node_text(source_bytes, child))
            elif child.type in {"type_identifier", "qualified_type"}:
                type_name = _node_text(source_bytes, child)
        if type_name == "string":
            names.update(identifiers)
    return names


def _go_direct_string_equality_return(function_node, source_bytes: bytes):
    string_params = _go_string_parameter_names(function_node, source_bytes)
    block = next((child for child in function_node.named_children if child.type == "block"), None)
    statements = next((child for child in block.named_children if child.type == "statement_list"), None) if block else None
    executable_statements = [
        child for child in statements.named_children if child.type != "comment"
    ] if statements is not None else []
    if len(executable_statements) != 1:
        return None
    ret = executable_statements[0]
    if ret.type != "return_statement":
        return None
    expressions = next((child for child in ret.named_children if child.type == "expression_list"), None)
    comparison = expressions.named_children[0] if expressions is not None and len(expressions.named_children) == 1 else None
    if comparison is None or comparison.type != "binary_expression":
        return None
    operands = [child for child in comparison.children if child.type == "identifier"]
    operator = next((child for child in comparison.children if child.type == "=="), None)
    if (
        operator is not None
        and len(operands) == 2
        and all(_node_text(source_bytes, operand) in string_params for operand in operands)
    ):
        return ret
    return None


def _go_timing_credential_issues(source: str) -> list[ForeignSafetyIssue]:
    tree, source_bytes = tree_sitter_extract.parse(source, "go")
    if tree is None or source_bytes is None:
        return []
    issues: list[ForeignSafetyIssue] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "function_declaration":
            name_node = node.child_by_field_name("name")
            if name_node is None:
                stack.extend(reversed(node.children))
                continue
            function_name = _node_text(source_bytes, name_node)
            if _is_timing_credential_function_name(function_name):
                ret = _go_direct_string_equality_return(node, source_bytes)
                if ret is not None:
                    issues.append(ForeignSafetyIssue(
                        function_name=function_name,
                        message=(f"Go function `{function_name}` uses non-constant-time credential "
                                 "comparison that may expose a timing side channel"),
                        line=ret.start_point[0] + 1,
                    ))
        stack.extend(reversed(node.children))
    return issues


def _python_early_exit_compare_loop(function: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.For | None:
    parameter_names = {
        parameter.arg
        for parameter in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    }
    for statement in function.body:
        if not isinstance(statement, ast.For):
            continue
        if not isinstance(statement.iter, ast.Call) or not isinstance(statement.iter.func, ast.Name):
            continue
        if statement.iter.func.id != "zip" or len(statement.iter.args) != 2:
            continue
        if not all(isinstance(arg, ast.Name) and arg.id in parameter_names for arg in statement.iter.args):
            continue
        if (
            not isinstance(statement.target, ast.Tuple)
            or len(statement.target.elts) != 2
            or not all(isinstance(element, ast.Name) for element in statement.target.elts)
        ):
            continue
        loop_variables = {element.id for element in statement.target.elts}
        if len(statement.body) != 1 or not isinstance(statement.body[0], ast.If):
            continue
        test = statement.body[0].test
        if (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.NotEq)
            and isinstance(test.left, ast.Name)
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Name)
            and {test.left.id, test.comparators[0].id} == loop_variables
            and len(statement.body[0].body) == 1
            and isinstance(statement.body[0].body[0], ast.Return)
            and isinstance(statement.body[0].body[0].value, ast.Constant)
            and statement.body[0].body[0].value.value is False
        ):
            return statement
    return None


def _python_timing_credential_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    issues: list[ForeignSafetyIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_timing_credential_function_name(node.name):
            continue
        loop = _python_early_exit_compare_loop(node)
        if loop is None:
            continue
        scope_names = []
        cursor = node
        while cursor in parents:
            cursor = parents[cursor]
            if isinstance(cursor, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                scope_names.append(cursor.name)
        display_name = ".".join([*reversed(scope_names), node.name])
        issues.append(ForeignSafetyIssue(
            function_name=display_name,
            message=(f"Python function `{display_name}` uses early-exit credential comparison "
                     "that may expose a timing side channel"),
            line=loop.lineno,
        ))
    return issues


_STRONG_CREDENTIAL_WORDS = frozenset({"token", "session", "secret", "password", "key"})
_STRONG_ENTROPY_SELECTION_WORDS = frozenset({"winner", "prize", "lottery", "raffle"})


def _name_parts(name: str) -> list[str]:
    normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
    return [part for part in re.split(r"[^a-z0-9]+", normalized) if part]


def _has_strong_credential_name(name: str) -> bool:
    return any(part in _STRONG_CREDENTIAL_WORDS for part in _name_parts(name))


def _has_entropy_selection_name(name: str) -> bool:
    return any(part in _STRONG_ENTROPY_SELECTION_WORDS for part in _name_parts(name))


def _tree_nodes(node):
    yield node
    for child in node.children:
        yield from _tree_nodes(child)


def _python_target_names(target: ast.AST) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Starred):
        return _python_target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return {name for element in target.elts for name in _python_target_names(element)}
    return set()


def _python_binds_name(tree: ast.AST, name: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            if any(parameter.arg == name for parameter in arguments):
                return True
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [item.optional_vars for item in node.items if item.optional_vars is not None]
        elif isinstance(node, ast.NamedExpr):
            targets = [node.target]
        if any(name in _python_target_names(target) for target in targets):
            return True
        if isinstance(node, ast.ExceptHandler) and node.name == name:
            return True
    return False


def _python_imports_random_module(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Import)
        and any(alias.name == "random" and alias.asname in {None, "random"} for alias in node.names)
        for node in tree.body
    )


def _python_function_own_nodes(function: ast.AST):
    stack = list(function.body) if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(node))


def _python_ast_contains(root: ast.AST | None, needle: ast.AST) -> bool:
    return root is not None and any(node is needle for node in ast.walk(root))


def _python_contains_system_random(value: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == "SystemRandom"
        and isinstance(node.value, ast.Name)
        and node.value.id == "random"
        for node in ast.walk(value)
    )


def _python_weak_random_only_expression(value: ast.AST | None, random_call: ast.AST) -> bool:
    if value is None or isinstance(value, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
        return False
    if not _python_ast_contains(value, random_call) or _python_contains_system_random(value):
        return False
    # Precision-first shallow witness: local variables such as scale factors are
    # intentional false negatives rather than scope/dataflow inference.
    allowed_names = {"random", "int", "str", "hex", "round", "format", "repr", "hashlib"}
    return not any(
        isinstance(node, ast.Name) and node.id not in allowed_names
        for node in ast.walk(value)
    )


_PYTHON_NONCREDENTIAL_METADATA_KEY_PARTS = frozenset({
    "after",
    "age",
    "attempt",
    "attempts",
    "backoff",
    "cooldown",
    "count",
    "deadline",
    "delay",
    "duration",
    "expiration",
    "expire",
    "expires",
    "expiry",
    "interval",
    "jitter",
    "lifetime",
    "period",
    "retry",
    "seconds",
    "sleep",
    "timeout",
    "timestamp",
    "ttl",
    "until",
    "validity",
    "wait",
})


def _python_noncredential_metadata_key(key: ast.AST) -> bool:
    if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
        return True
    parts = _name_parts(key.value)
    if any(part in _PYTHON_NONCREDENTIAL_METADATA_KEY_PARTS for part in parts):
        return True
    credential_indexes = [index for index, part in enumerate(parts) if part in _STRONG_CREDENTIAL_WORDS]
    if not credential_indexes:
        return True
    return any(
        part == "time" and not (index > 0 and parts[index - 1] == "one")
        for index, part in enumerate(parts[max(credential_indexes) + 1:], start=max(credential_indexes) + 1)
    )


def _python_dict_credential_context(value: ast.Dict, random_call: ast.AST) -> bool:
    for key, item in zip(value.keys, value.values, strict=True):
        if not (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and _has_strong_credential_name(key.value)
            and not _python_noncredential_metadata_key(key)
        ):
            continue
        if _python_weak_random_only_expression(item, random_call):
            return True
        if isinstance(item, ast.Dict) and _python_dict_credential_context(item, random_call):
            return True
    return False


def _python_return_credential_context(return_node: ast.Return, random_call: ast.AST, function_is_credential: bool) -> bool:
    if not function_is_credential:
        return False
    value = return_node.value
    if isinstance(value, ast.Dict):
        return _python_dict_credential_context(value, random_call)
    if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        return False
    return _python_weak_random_only_expression(value, random_call)


def _python_tuple_assignment_credential_context(target: ast.Tuple | ast.List, value: ast.AST, random_call: ast.AST) -> bool:
    if any(isinstance(element, ast.Starred) for element in target.elts):
        return False
    if not isinstance(value, (ast.Tuple, ast.List)) or len(target.elts) != len(value.elts):
        return False
    for target_element, value_element in zip(target.elts, value.elts, strict=True):
        if isinstance(target_element, (ast.Tuple, ast.List)):
            if _python_tuple_assignment_credential_context(target_element, value_element, random_call):
                return True
        elif any(_has_strong_credential_name(name) for name in _python_target_names(target_element)):
            if _python_weak_random_only_expression(value_element, random_call):
                return True
    return False


def _python_assignment_credential_context(assign: ast.Assign, random_call: ast.AST) -> bool:
    for target in assign.targets:
        target_names = _python_target_names(target)
        if not any(_has_strong_credential_name(name) for name in target_names):
            continue
        if isinstance(target, (ast.Tuple, ast.List)):
            if _python_tuple_assignment_credential_context(target, assign.value, random_call):
                return True
        elif _python_weak_random_only_expression(assign.value, random_call):
            return True
    return False


def _python_insecure_randomness_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    if not _python_imports_random_module(tree) or _python_binds_name(tree, "random"):
        return []
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    issues: list[ForeignSafetyIssue] = []
    for function in [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        function_is_credential = _has_strong_credential_name(function.name)
        for node in _python_function_own_nodes(function):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "random"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "random"
            ):
                continue
            credential_context = False
            cursor = node
            while cursor in parents and parents[cursor] is not function:
                cursor = parents[cursor]
                if isinstance(cursor, ast.Return):
                    credential_context = _python_return_credential_context(cursor, node, function_is_credential)
                elif isinstance(cursor, ast.Assign):
                    credential_context = _python_assignment_credential_context(cursor, node)
                elif isinstance(cursor, ast.AnnAssign):
                    credential_context = any(
                        _has_strong_credential_name(name)
                        for name in _python_target_names(cursor.target)
                    ) and _python_weak_random_only_expression(cursor.value, node)
                if credential_context:
                    break
            if credential_context:
                issues.append(ForeignSafetyIssue(
                    function_name=function.name,
                    message=(
                        f"Python function `{function.name}` generates credential material "
                        f"with direct weak randomness at line {node.lineno}"
                    ),
                    line=node.lineno,
                ))
                break
    return issues


def _go_unaliased_import_names(root, source_bytes: bytes) -> set[str]:
    names: set[str] = set()
    for node in _tree_nodes(root):
        if node.type != "import_spec":
            continue
        path_node = node.child_by_field_name("path")
        if path_node is None:
            continue
        path = _node_text(source_bytes, path_node).strip('"`')
        if path not in {"fmt", "time"}:
            continue
        alias_node = node.child_by_field_name("name")
        if alias_node is None or _node_text(source_bytes, alias_node) == path:
            names.add(path)
    return names


def _go_function_shadowed_package_names(function_node, source_bytes: bytes) -> set[str]:
    shadowed: set[str] = set()
    for node in _tree_nodes(function_node):
        if node.type == "parameter_declaration":
            for child in node.children:
                if child.type == "identifier" and _node_text(source_bytes, child) in {"fmt", "time"}:
                    shadowed.add(_node_text(source_bytes, child))
        elif node.type == "var_spec":
            first = next((child for child in node.children if child.type == "identifier"), None)
            if first is not None and _node_text(source_bytes, first) in {"fmt", "time"}:
                shadowed.add(_node_text(source_bytes, first))
        elif node.type == "short_var_declaration":
            expression_lists = [child for child in node.children if child.type == "expression_list"]
            if expression_lists:
                for child in _tree_nodes(expression_lists[0]):
                    if child.type == "identifier" and _node_text(source_bytes, child) in {"fmt", "time"}:
                        shadowed.add(_node_text(source_bytes, child))
    return shadowed


def _go_node_belongs_to_function(node, function_node) -> bool:
    cursor = node.parent
    while cursor is not None:
        if cursor == function_node:
            return True
        if cursor.type == "func_literal":
            return False
        cursor = cursor.parent
    return False


def _go_direct_timestamp_sprintf(node, source_bytes: bytes) -> bool:
    for child in _tree_nodes(node):
        if child.type != "call_expression":
            continue
        function = child.child_by_field_name("function")
        arguments = child.child_by_field_name("arguments")
        if function is None or arguments is None or _node_text(source_bytes, function) != "fmt.Sprintf":
            continue
        args = arguments.named_children
        if len(args) != 2 or args[0].type != "interpreted_string_literal":
            continue
        if re.fullmatch(r"time\s*\.\s*Now\s*\(\s*\)\s*\.\s*UnixNano\s*\(\s*\)", _node_text(source_bytes, args[1])):
            return True
    return False


def _go_insecure_randomness_issues(source: str) -> list[ForeignSafetyIssue]:
    tree, source_bytes = tree_sitter_extract.parse(source, "go")
    if tree is None or source_bytes is None:
        return []
    imported = _go_unaliased_import_names(tree.root_node, source_bytes)
    if not {"fmt", "time"} <= imported:
        return []
    issues: list[ForeignSafetyIssue] = []
    for function_node in [node for node in _tree_nodes(tree.root_node) if node.type in {"function_declaration", "method_declaration"}]:
        if _go_function_shadowed_package_names(function_node, source_bytes):
            continue
        name_node = function_node.child_by_field_name("name")
        function_name = _node_text(source_bytes, name_node) if name_node is not None else "main"
        for node in _tree_nodes(function_node):
            if node.type != "short_var_declaration" or not _go_node_belongs_to_function(node, function_node):
                continue
            expression_lists = [child for child in node.children if child.type == "expression_list"]
            if len(expression_lists) < 2:
                continue
            lhs_nodes = [child for child in expression_lists[0].named_children if child.type == "identifier"]
            rhs_nodes = list(expression_lists[1].named_children)
            credential_timestamp = any(
                index < len(rhs_nodes)
                and _has_strong_credential_name(_node_text(source_bytes, lhs))
                and _go_direct_timestamp_sprintf(rhs_nodes[index], source_bytes)
                for index, lhs in enumerate(lhs_nodes)
            )
            if not credential_timestamp:
                continue
            issues.append(ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Go function `{function_name}` generates credential material "
                    f"from a timestamp at line {node.start_point[0] + 1}"
                ),
                line=node.start_point[0] + 1,
            ))
    return issues


def _typescript_pattern_binds_math(node, source_bytes: bytes) -> bool:
    if node is None:
        return False
    if node.type in {"identifier", "shorthand_property_identifier_pattern"}:
        return _node_text(source_bytes, node) == "Math"
    return any(_typescript_pattern_binds_math(child, source_bytes) for child in node.children)


def _typescript_declares_math(root, source_bytes: bytes) -> bool:
    for node in _tree_nodes(root):
        if node.type == "variable_declarator":
            if _typescript_pattern_binds_math(node.child_by_field_name("name"), source_bytes):
                return True
        elif node.type in {"required_parameter", "optional_parameter"}:
            pattern = next(
                (child for child in node.children if child.type in {"identifier", "object_pattern", "array_pattern"}),
                None,
            )
            if _typescript_pattern_binds_math(pattern, source_bytes):
                return True
        elif node.type in {"function_declaration", "class_declaration"}:
            name = node.child_by_field_name("name")
            if name is not None and _node_text(source_bytes, name) == "Math":
                return True
        elif node.type == "import_statement":
            clause = next((child for child in node.children if child.type == "import_clause"), None)
            if _typescript_pattern_binds_math(clause, source_bytes):
                return True
    return False


def _typescript_is_math_random_call(node, source_bytes: bytes) -> bool:
    if node.type != "call_expression":
        return False
    function = node.child_by_field_name("function")
    if function is None or function.type != "member_expression":
        return False
    obj = function.child_by_field_name("object")
    prop = function.child_by_field_name("property")
    return (
        obj is not None
        and prop is not None
        and _node_text(source_bytes, obj) == "Math"
        and _node_text(source_bytes, prop) == "random"
    )


def _typescript_contains_direct_call(node, source_bytes: bytes, callee: str) -> bool:
    for child in _tree_nodes(node):
        if child.type != "call_expression":
            continue
        function = child.child_by_field_name("function")
        if function is not None and function.type == "identifier" and _node_text(source_bytes, function) == callee:
            return True
    return False


def _typescript_member_call(node, source_bytes: bytes) -> tuple[str, str, list[str]] | None:
    if node.type != "call_expression":
        return None
    function = node.child_by_field_name("function")
    arguments = node.child_by_field_name("arguments")
    if function is None or function.type != "member_expression" or arguments is None:
        return None
    prop = function.child_by_field_name("property")
    obj = function.child_by_field_name("object")
    if prop is None or obj is None:
        return None
    args = [
        _node_text(source_bytes, child)
        for child in arguments.named_children
        if child.type == "identifier"
    ]
    return _node_text(source_bytes, obj), _node_text(source_bytes, prop), args


def _typescript_capability_key_witness(root, source_bytes: bytes, weak_functions: set[str]) -> set[str]:
    key_weak_functions: dict[tuple[str, str], set[str]] = {}
    for function_node in [node for node in _tree_nodes(root) if node.type in _TREE_FUNCTION_TYPES["typescript"]]:
        for declaration in [node for node in _tree_nodes(function_node) if node.type == "variable_declarator"]:
            name = declaration.child_by_field_name("name")
            value = declaration.child_by_field_name("value")
            if name is None or value is None:
                continue
            key = _node_text(source_bytes, name)
            called_weak_functions = {
                weak for weak in weak_functions
                if _typescript_contains_direct_call(value, source_bytes, weak)
            }
            if not called_weak_functions:
                continue
            for call in [node for node in _tree_nodes(function_node) if node.type == "call_expression"]:
                parts = _typescript_member_call(call, source_bytes)
                if parts is not None and parts[1] == "set" and parts[2] and parts[2][0] == key:
                    key_weak_functions.setdefault((parts[0], key), set()).update(called_weak_functions)
    witnessed_weak_functions: set[str] = set()
    for call in [node for node in _tree_nodes(root) if node.type == "call_expression"]:
        parts = _typescript_member_call(call, source_bytes)
        if parts is not None and parts[1] == "get" and parts[2]:
            witnessed_weak_functions.update(key_weak_functions.get((parts[0], parts[2][0]), set()))
    return witnessed_weak_functions


def _typescript_insecure_randomness_issues(source: str) -> list[ForeignSafetyIssue]:
    tree, source_bytes = tree_sitter_extract.parse(source, "typescript")
    if tree is None or source_bytes is None or _typescript_declares_math(tree.root_node, source_bytes):
        return []
    weak_calls: list[tuple[str, object]] = []
    weak_functions: set[str] = set()
    for node in _tree_nodes(tree.root_node):
        if not _typescript_is_math_random_call(node, source_bytes):
            continue
        function_name = _tree_enclosing_function_name(node, source_bytes, "typescript")
        if function_name:
            weak_calls.append((function_name, node))
            weak_functions.add(function_name)
    capable_weak_functions = _typescript_capability_key_witness(tree.root_node, source_bytes, weak_functions)
    if not weak_calls or not capable_weak_functions:
        return []
    issues: list[ForeignSafetyIssue] = []
    seen: set[str] = set()
    for function_name, node in weak_calls:
        if function_name in seen or function_name not in capable_weak_functions:
            continue
        seen.add(function_name)
        line = node.start_point[0] + 1
        issues.append(ForeignSafetyIssue(
            function_name=function_name,
            message=(
                f"TypeScript function `{function_name}` generates a lookup capability "
                f"with direct weak randomness at line {line}"
            ),
            confidence="medium",
            line=line,
        ))
    return issues


def _solidity_tree_contains_block_entropy(node, source_bytes: bytes) -> bool:
    for child in _tree_nodes(node):
        if child.type == "member_expression":
            text = _node_text(source_bytes, child)
            if re.fullmatch(r"block\.(?:timestamp|prevrandao|difficulty|coinbase|number)", text):
                return True
        elif child.type == "call_expression" and re.match(r"\s*blockhash\s*\(", _node_text(source_bytes, child)):
            return True
    return False


def _solidity_entropy_selection_witness(function_node, source_bytes: bytes) -> bool:
    names: list[str] = []
    name_node = function_node.child_by_field_name("name")
    if name_node is not None:
        names.append(_node_text(source_bytes, name_node))
    for node in _tree_nodes(function_node):
        if node.type == "variable_declaration":
            identifier = next((child for child in node.children if child.type == "identifier"), None)
            if identifier is not None:
                names.append(_node_text(source_bytes, identifier))
    return any(_has_entropy_selection_name(name) for name in names)


def _solidity_entropy_selection_expression(function_node, source_bytes: bytes):
    for node in _tree_nodes(function_node):
        if node.type == "binary_expression":
            operator = next((child for child in node.children if not child.is_named and _node_text(source_bytes, child) == "%"), None)
            if operator is not None and node.named_children:
                left = node.named_children[0]
                if _solidity_tree_contains_block_entropy(left, source_bytes):
                    return node
        elif node.type == "array_access":
            children = node.named_children
            if len(children) >= 2 and _solidity_tree_contains_block_entropy(children[1], source_bytes):
                return node
    return None


def _solidity_insecure_randomness_issues(source: str) -> list[ForeignSafetyIssue]:
    tree, source_bytes = tree_sitter_extract.parse(source, "solidity")
    if tree is None or source_bytes is None:
        return []
    issues: list[ForeignSafetyIssue] = []
    for function_node in [node for node in _tree_nodes(tree.root_node) if node.type == "function_definition"]:
        if not _solidity_entropy_selection_witness(function_node, source_bytes):
            continue
        expression = _solidity_entropy_selection_expression(function_node, source_bytes)
        if expression is None:
            continue
        name_node = function_node.child_by_field_name("name")
        function_name = _node_text(source_bytes, name_node) if name_node is not None else "<unknown>"
        line = expression.start_point[0] + 1
        issues.append(ForeignSafetyIssue(
            function_name=function_name,
            message=(
                f"Solidity function `{function_name}` derives random winner selection "
                f"from predictable block entropy at line {line}"
            ),
            line=line,
        ))
    return issues


def _insecure_randomness_issues(source: str, language: str) -> list[ForeignSafetyIssue]:
    if language == "python":
        return _python_insecure_randomness_issues(source)
    if language == "go":
        return _go_insecure_randomness_issues(source)
    if language == "typescript":
        return _typescript_insecure_randomness_issues(source)
    return []


def _timing_credential_issues(source: str, language: str) -> list[ForeignSafetyIssue]:
    if language == "go":
        return _go_timing_credential_issues(source)
    if language == "python":
        return _python_timing_credential_issues(source)
    return []


def _hardcoded_secret_issues(source: str, language: str) -> list[ForeignSafetyIssue]:
    if language == "python":
        return _python_hardcoded_secret_issues(source)
    if language in {"go", "rust", "typescript"}:
        return _tree_hardcoded_secret_issues(source, language)
    return []


def _rust_swallowed_error_issues(source: str) -> list[ForeignSafetyIssue]:
    stripped = _strip_go_rust_literals_and_comments(source)
    issues: list[ForeignSafetyIssue] = []
    parse_unwrap = re.compile(
        r"\.\s*parse\s*::\s*<[^>]+>\s*\(\s*\)\s*\.\s*unwrap\s*\(",
        re.DOTALL,
    )
    for function_name, body, _params in _rust_function_scopes(stripped):
        match = parse_unwrap.search(body)
        if match is None:
            continue
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Rust function `{function_name}` uses `parse::<...>().unwrap()`, "
                    "so malformed input reaches a panic path instead of a handled error"
                ),
                confidence="medium",
            )
        )
    return issues


def _go_swallowed_error_issues(source: str) -> list[ForeignSafetyIssue]:
    stripped = _strip_go_rust_literals_and_comments(source)
    declarations = tree_sitter_extract.extract_functions(stripped, "go", _safe_identifier)
    tree, source_bytes = tree_sitter_extract.parse(stripped, "go")
    condition_ranges: list[tuple[int, int]] = []
    if tree is not None:
        def byte_to_char(offset: int) -> int:
            return len(source_bytes[:offset].decode("utf-8"))

        def collect_condition_ranges(node) -> None:
            if node.type == "if_statement":
                condition = node.child_by_field_name("condition")
                if condition is not None:
                    condition_ranges.append(
                        (byte_to_char(condition.start_byte), byte_to_char(condition.end_byte))
                    )
            for child in node.children:
                collect_condition_ranges(child)

        collect_condition_ranges(tree.root_node)
    if declarations is not None:
        blocks = [(fn.name, fn.body, fn.params_text, fn.body_start_char) for fn in declarations]
    else:
        blocks = [(name, body, params, 0) for name, params, _ret, body in _go_function_declarations(stripped)]
    blank_error = re.compile(
        r"(?:^|[\n;])\s*(?:[A-Za-z_]\w*\s*,\s*)+_\s*(?::=|=)\s*"
        r"(?:time\.Parse(?:InLocation)?|strconv\.Parse\w+|(?:json|xml)\.Unmarshal)\s*\("
    )
    bare_unmarshal = re.compile(
        r"(?:^|[\n;])\s*(?:_\s*=\s*)?(?:json|xml)\.Unmarshal\s*\("
    )
    direct_decode = re.compile(
        r"(?:^|[\n;])\s*(?:_\s*=\s*)?"
        r"(?P<receiver>[A-Za-z_]\w*)\s*\.\s*Decode\s*\("
    )
    issues: list[ForeignSafetyIssue] = []
    for function_name, body, params_text, body_start_char in blocks:
        decoder_names = set(
            re.findall(
                r"\b([A-Za-z_]\w*)\s+\*?(?:json|xml)\.Decoder\b",
                params_text,
            )
        )
        decoder_names.update(
            re.findall(
                r"\b([A-Za-z_]\w*)\s*:=\s*(?:json|xml)\.NewDecoder\s*\(",
                body,
            )
        )
        decoder_names.update(
            re.findall(
                r"\bvar\s+([A-Za-z_]\w*)\s+\*?(?:json|xml)\.Decoder\b",
                body,
            )
        )
        match = blank_error.search(body) or bare_unmarshal.search(body)
        if match is None and tree is not None:
            for decode in direct_decode.finditer(body):
                receiver_pos = body_start_char + decode.start("receiver")
                in_condition = any(start <= receiver_pos < end for start, end in condition_ranges)
                if decode.group("receiver") in decoder_names and not in_condition:
                    match = decode
                    break
        if match is None:
            continue
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Go function `{function_name}` has an ignored error from parsing or decoding, "
                    "so malformed input can be silently accepted or zero-valued"
                ),
                confidence="medium",
            )
        )
    return issues


def _python_swallowed_error_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    def parse_like_call_present(root: ast.AST) -> bool:
        for node in ast.walk(root):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            else:
                continue
            lowered = name.lower()
            if "parse" in lowered or "decode" in lowered or "load" in lowered or lowered in {"int", "float", "decimal", "fromisoformat"}:
                return True
        return False

    def broad_exception_handler(handler: ast.ExceptHandler) -> bool:
        if handler.type is None:
            return True
        return "Exception" in _python_exception_type_names(handler.type)

    def silent_handler(handler: ast.ExceptHandler) -> bool:
        return bool(handler.body) and all(
            isinstance(stmt, (ast.Pass, ast.Break, ast.Continue))
            for stmt in handler.body
        )

    issues: list[ForeignSafetyIssue] = []
    for function in [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        reported = False

        def visit(statements: list[ast.stmt], inside_loop: bool) -> None:
            nonlocal reported
            if reported:
                return
            for stmt in statements:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                if isinstance(stmt, ast.Try):
                    if (
                        inside_loop
                        and any(parse_like_call_present(part) for part in stmt.body)
                        and any(
                            broad_exception_handler(handler) and silent_handler(handler)
                            for handler in stmt.handlers
                        )
                    ):
                        issues.append(
                            ForeignSafetyIssue(
                                function_name=function.name,
                                message=(
                                    f"Python function `{function.name}` swallows a broad exception "
                                    "while parsing input inside a loop, so malformed entries can be silently skipped"
                                ),
                                confidence="medium",
                                line=stmt.lineno,
                            )
                        )
                        reported = True
                        return
                    visit(stmt.body, inside_loop)
                    for handler in stmt.handlers:
                        visit(handler.body, inside_loop)
                    visit(stmt.orelse, inside_loop)
                    visit(stmt.finalbody, inside_loop)
                    continue
                if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                    visit(stmt.body, True)
                    visit(stmt.orelse, inside_loop)
                    continue
                if isinstance(stmt, ast.Match):
                    for case in stmt.cases:
                        visit(case.body, inside_loop)
                    continue
                for field_name in ("body", "orelse", "finalbody"):
                    child = getattr(stmt, field_name, None)
                    if isinstance(child, list) and child and isinstance(child[0], ast.stmt):
                        visit(child, inside_loop)

        visit(function.body, False)
    return issues


def _typescript_swallowed_error_issues(source: str) -> list[ForeignSafetyIssue]:
    tree, source_bytes = tree_sitter_extract.parse(source, "typescript")
    if tree is None:
        return []

    def walk(node):
        yield node
        for child in node.children:
            yield from walk(child)

    def text(node) -> str:
        return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    def containing_function(node) -> tuple[str, int] | None:
        current = node.parent
        while current is not None:
            if current.type in {
                "arrow_function",
                "function",
                "function_declaration",
                "function_expression",
                "generator_function",
                "generator_function_declaration",
                "method_definition",
            }:
                name_node = current.child_by_field_name("name")
                if name_node is not None:
                    return text(name_node), current.start_byte
                parent = current.parent
                if current.type in {"arrow_function", "function_expression"} and parent is not None and parent.type == "variable_declarator":
                    declarator_name = parent.child_by_field_name("name")
                    if declarator_name is not None:
                        return text(declarator_name), current.start_byte
                current = current.parent
                continue
            current = current.parent
        return None

    def inside_loop(node) -> bool:
        current = node.parent
        while current is not None:
            if current.type in {"for_statement", "for_in_statement", "while_statement", "do_statement"}:
                return True
            if current.type in {
                "arrow_function",
                "function",
                "function_declaration",
                "function_expression",
                "generator_function",
                "generator_function_declaration",
                "method_definition",
            }:
                return False
            current = current.parent
        return False

    def parse_like_call(root) -> bool:
        for node in walk(root):
            if node.type != "call_expression":
                continue
            function_node = node.child_by_field_name("function")
            if function_node is None:
                continue
            lowered = text(function_node).lower()
            if "parse" in lowered or "decode" in lowered or "load" in lowered:
                return True
        return False

    issues: list[ForeignSafetyIssue] = []
    reported: set[tuple[str, int]] = set()
    for node in walk(tree.root_node):
        if node.type != "try_statement" or not inside_loop(node):
            continue
        catch_clause = next((child for child in node.children if child.type == "catch_clause"), None)
        try_block = next((child for child in node.children if child.type == "statement_block"), None)
        if catch_clause is None or try_block is None or not parse_like_call(try_block):
            continue
        catch_block = next((child for child in catch_clause.children if child.type == "statement_block"), None)
        if catch_block is None:
            continue
        significant = [
            child
            for child in catch_block.children
            if child.type not in {"{", "}", "comment"}
        ]
        if not all(child.type in {"break_statement", "continue_statement"} for child in significant):
            continue
        containing = containing_function(node)
        if containing is None or containing in reported:
            continue
        function_name, function_start = containing
        reported.add(containing)
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"TypeScript function `{function_name}` swallows an exception while parsing input "
                    "inside a loop, so malformed entries can be silently skipped"
                ),
                confidence="medium",
                line=source_bytes[: node.start_byte].count(b"\n") + 1,
            )
        )
    return issues


def _python_resource_leak_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    def receiver_name(call: ast.Call, method: str) -> str | None:
        func = call.func
        if not isinstance(func, ast.Attribute) or func.attr != method:
            return None
        if isinstance(func.value, ast.Name):
            return func.value.id
        return None

    def nodes_in_scope(function: ast.AST) -> list[ast.AST]:
        found: list[ast.AST] = []

        def visit(node: ast.AST) -> None:
            if node is not function and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                return
            found.append(node)
            for child in ast.iter_child_nodes(node):
                visit(child)

        visit(function)
        return found

    issues: list[ForeignSafetyIssue] = []
    for function in [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        nodes = nodes_in_scope(function)
        calls = [node for node in nodes if isinstance(node, ast.Call)]
        acquires = [
            (node, receiver)
            for node in calls
            if (receiver := receiver_name(node, "acquire")) is not None
        ]
        if not acquires:
            continue
        returns = [node for node in nodes if isinstance(node, ast.Return)]
        parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
        try_finally_receivers: set[str] = set()
        for node in nodes:
            if not isinstance(node, ast.Try):
                continue
            for child in ast.walk(ast.Module(body=node.finalbody, type_ignores=[])):
                if isinstance(child, ast.Call):
                    receiver = receiver_name(child, "release")
                    if receiver is not None:
                        try_finally_receivers.add(receiver)
        for acquire, receiver in acquires:
            if receiver in try_finally_receivers:
                continue
            result_names: set[str] = set()
            for node in nodes:
                if isinstance(node, ast.Assign) and node.value is acquire and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    result_names.add(node.targets[0].id)
                elif isinstance(node, ast.AnnAssign) and node.value is acquire and isinstance(node.target, ast.Name):
                    result_names.add(node.target.id)
            def returns_acquire(node: ast.Return) -> bool:
                return any(
                    child is acquire or (isinstance(child, ast.Name) and child.id in result_names)
                    for child in ast.walk(node)
                )

            def failure_guarded_return(node: ast.Return) -> bool:
                cursor = parents.get(node)
                while cursor is not None and cursor is not function:
                    if isinstance(cursor, (ast.If, ast.While, ast.Assert)):
                        test = getattr(cursor, "test", None)
                        if test is not None and any(
                            child is acquire or (isinstance(child, ast.Name) and child.id in result_names)
                            for child in ast.walk(test)
                        ):
                            return True
                    cursor = parents.get(cursor)
                return False

            def after_success_escape(node: ast.Return) -> bool:
                for candidate in nodes:
                    if not isinstance(candidate, ast.If):
                        continue
                    test_hit = any(
                        child is acquire or (isinstance(child, ast.Name) and child.id in result_names)
                        for child in ast.walk(candidate.test)
                    )
                    escape_hit = any(
                        isinstance(child, ast.Return) and returns_acquire(child)
                        for body_node in candidate.body
                        for child in ast.walk(body_node)
                    )
                    if test_hit and escape_hit and node not in list(ast.walk(candidate)) and node.lineno > (candidate.end_lineno or 0):
                        return True
                return False

            visible_returns = [
                node
                for node in returns
                if not returns_acquire(node) and not failure_guarded_return(node) and not after_success_escape(node)
            ]
            releases = [
                node
                for node in calls
                if receiver_name(node, "release") == receiver and node.lineno >= acquire.lineno
            ]
            first_release_line = min((node.lineno for node in releases), default=None)
            leaking_return = next(
                (
                    node
                    for node in sorted(visible_returns, key=lambda item: item.lineno)
                    if node.lineno > acquire.lineno
                    and (first_release_line is None or node.lineno < first_release_line)
                ),
                None,
            )
            if leaking_return is None:
                continue
            issues.append(
                ForeignSafetyIssue(
                    function_name=function.name,
                    message=(
                        f"Python function `{function.name}` acquires `{receiver}` resource but has a return path "
                        "before release, so the resource can leak"
                    ),
                    confidence="medium",
                    line=leaking_return.lineno,
                )
            )
            break
    return issues


def _go_resource_leak_issues(source: str) -> list[ForeignSafetyIssue]:
    stripped = _strip_go_rust_literals_and_comments(source)
    declarations = tree_sitter_extract.extract_functions(stripped, "go", _safe_identifier)
    if declarations is not None:
        blocks = [(fn.name, fn.body) for fn in declarations]
    else:
        blocks = [(name, body) for name, _params, _ret, body in _go_function_declarations(stripped)]
    open_file = re.compile(
        r"(?P<name>[A-Za-z_]\w*)\s*,\s*(?:err|_)\s*:=\s*os\.(?:Open|OpenFile)\s*\("
    )
    tree, source_bytes = tree_sitter_extract.parse(stripped, "go")
    issues: list[ForeignSafetyIssue] = []
    return_nodes: dict[str, list] = {}
    if tree is not None and source_bytes is not None:
        for function_node in [node for node in _tree_nodes(tree.root_node) if node.type in {"function_declaration", "method_declaration"}]:
            name_node = function_node.child_by_field_name("name")
            function_name = _node_text(source_bytes, name_node) if name_node is not None else ""
            return_nodes[function_name] = [node for node in _tree_nodes(function_node) if node.type == "return_statement"]

        reported_loop_functions: set[tuple[str, int, int]] = set()
        for loop_node in [node for node in _tree_nodes(tree.root_node) if node.type == "for_statement"]:
            for defer_node in [node for node in _tree_nodes(loop_node) if node.type == "defer_statement"]:
                call_node = next((child for child in defer_node.children if child.type == "call_expression"), None)
                if call_node is None:
                    continue
                close_match = re.fullmatch(
                    r"(?P<name>[A-Za-z_]\w*)\s*\.\s*Close\s*\(\s*\)",
                    _node_text(source_bytes, call_node).strip(),
                )
                if close_match is None:
                    continue
                name = close_match.group("name")
                def containing_func_literal(node):
                    current = node.parent
                    while current is not None and current.type not in {"function_declaration", "method_declaration"}:
                        if current.type == "func_literal":
                            return current
                        current = current.parent
                    return None

                defer_literal = containing_func_literal(defer_node)
                loop_literal = containing_func_literal(loop_node)
                same_literal = (
                    defer_literal is None
                    and loop_literal is None
                ) or (
                    defer_literal is not None
                    and loop_literal is not None
                    and defer_literal.start_byte == loop_literal.start_byte
                    and defer_literal.end_byte == loop_literal.end_byte
                )
                if not same_literal:
                    continue

                function_node = defer_node.parent
                while function_node is not None and function_node.type not in {"function_declaration", "method_declaration"}:
                    function_node = function_node.parent
                if function_node is None:
                    continue

                def same_function(node) -> bool:
                    declaration_literal = containing_func_literal(node)
                    same_defer_literal = (
                        declaration_literal is None
                        and defer_literal is None
                    ) or (
                        declaration_literal is not None
                        and defer_literal is not None
                        and declaration_literal.start_byte == defer_literal.start_byte
                        and declaration_literal.end_byte == defer_literal.end_byte
                    )
                    if not same_defer_literal:
                        return False
                    current = node.parent
                    while current is not None and current.type not in {"function_declaration", "method_declaration"}:
                        current = current.parent
                    return (
                        current is not None
                        and current.type == function_node.type
                        and current.start_byte == function_node.start_byte
                        and current.end_byte == function_node.end_byte
                    )

                def same_node(left, right) -> bool:
                    return (
                        left is not None
                        and right is not None
                        and left.type == right.type
                        and left.start_byte == right.start_byte
                        and left.end_byte == right.end_byte
                    )

                def innermost_block(node):
                    current = node.parent
                    while current is not None:
                        if current.type == "block":
                            return current
                        current = current.parent
                    return None

                def declaration_scope(declaration):
                    if declaration.parent is not None and declaration.parent.type == "statement_list":
                        return innermost_block(declaration)
                    if declaration.parent is not None and declaration.parent.type == "for_clause":
                        current = declaration.parent
                        while current is not None and current.type != "for_statement":
                            current = current.parent
                        return current
                    if declaration.parent is not None and declaration.parent.type in {"if_statement", "expression_switch_statement", "type_switch_statement", "select_statement"}:
                        return declaration.parent
                    return None

                def contains_node(ancestor, node) -> bool:
                    current = node.parent
                    while current is not None:
                        if same_node(current, ancestor):
                            return True
                        current = current.parent
                    return False

                def block_depth(node) -> int:
                    depth = 0
                    current = node.parent
                    while current is not None:
                        depth += current.type == "block"
                        current = current.parent
                    return depth

                def declaration_parts(declaration):
                    expression_lists = [child for child in declaration.children if child.type == "expression_list"]
                    if len(expression_lists) < 2:
                        return None
                    return expression_lists[0], expression_lists[1]

                def binds_name(declaration) -> bool:
                    parts = declaration_parts(declaration)
                    return parts is not None and any(
                        child.type == "identifier" and _node_text(source_bytes, child) == name
                        for child in parts[0].named_children
                    )

                def opens_file(declaration) -> bool:
                    parts = declaration_parts(declaration)
                    return parts is not None and any(
                        child.type == "call_expression"
                        and re.match(r"os\.(?:Open|OpenFile)\s*\(", _node_text(source_bytes, child).strip())
                        for child in parts[1].named_children
                    )

                visible_declarations = []
                loop_body = loop_node.child_by_field_name("body")
                for declaration in _tree_nodes(loop_body) if loop_body is not None else []:
                    if (
                        declaration.type != "short_var_declaration"
                        or declaration.start_byte >= defer_node.start_byte
                        or not same_function(declaration)
                        or not binds_name(declaration)
                    ):
                        continue
                    declaration_block = declaration_scope(declaration)
                    if (
                        declaration_block is not None
                        and declaration.start_byte < defer_node.start_byte
                        and contains_node(declaration_block, defer_node)
                    ):
                        visible_declarations.append((block_depth(declaration), declaration.start_byte, declaration))

                innermost_visible = max(visible_declarations, key=lambda item: (item[0], item[1]), default=None)
                if innermost_visible is None or not opens_file(innermost_visible[2]):
                    continue

                def contains_control_transfer(node, nested_loop=False) -> bool:
                    if node.type == "func_literal":
                        return False
                    if node.type in {"return_statement", "goto_statement"}:
                        return True
                    if node.type in {"continue_statement", "break_statement"} and not nested_loop:
                        return True
                    if node.type == "for_statement":
                        return any(contains_control_transfer(child, True) for child in node.children)
                    return any(contains_control_transfer(child, nested_loop) for child in node.children)

                def condition_call_is_guaranteed(call_node, condition) -> bool:
                    current = call_node
                    while current is not None and not same_node(current, condition):
                        parent = current.parent
                        if parent is not None and parent.type == "binary_expression":
                            operator = parent.child_by_field_name("operator")
                            right = parent.child_by_field_name("right")
                            if (
                                operator is not None
                                and right is not None
                                and _node_text(source_bytes, operator) in {"&&", "||"}
                                and (same_node(right, current) or contains_node(right, current))
                            ):
                                return False
                        current = parent
                    return current is not None and same_node(current, condition)

                def inside_func_literal_within(node, boundary) -> bool:
                    current = node.parent
                    while current is not None and not same_node(current, boundary):
                        if current.type == "func_literal":
                            return True
                        current = current.parent
                    return False

                def statement_guarantees_close(statement, close_pattern) -> bool:
                    if statement.type == "expression_statement":
                        return close_pattern.fullmatch(_node_text(source_bytes, statement).strip()) is not None
                    if statement.type != "if_statement":
                        return False
                    initializer = statement.child_by_field_name("initializer")
                    condition = statement.child_by_field_name("condition")
                    return any(
                        node.type == "call_expression"
                        and close_pattern.fullmatch(_node_text(source_bytes, node).strip()) is not None
                        and (
                            (
                                initializer is not None
                                and contains_node(initializer, node)
                                and not inside_func_literal_within(node, initializer)
                            )
                            or (
                                condition is not None
                                and contains_node(condition, node)
                                and not inside_func_literal_within(node, condition)
                                and condition_call_is_guaranteed(node, condition)
                            )
                        )
                        for node in _tree_nodes(statement)
                    )

                def failed_open_guard(statement) -> bool:
                    if statement.type != "if_statement":
                        return False
                    condition = statement.child_by_field_name("condition")
                    return condition is not None and re.fullmatch(
                        r"err\s*!=\s*nil",
                        _node_text(source_bytes, condition).strip(),
                    ) is not None

                def left_side_binds_identifier(node, identifier) -> bool:
                    def unparenthesized(expression):
                        while expression.type == "parenthesized_expression" and len(expression.named_children) == 1:
                            expression = expression.named_children[0]
                        return expression

                    left = node.child_by_field_name("left")
                    return left is not None and any(
                        unparenthesized(child).type == "identifier"
                        and _node_text(source_bytes, unparenthesized(child)) == identifier
                        for child in left.named_children
                    )

                def assigns_identifier(statement, identifier) -> bool:
                    return any(
                        node.type in {"assignment_statement", "short_var_declaration"}
                        and left_side_binds_identifier(node, identifier)
                        for node in _tree_nodes(statement)
                    )


                def guard_reassigns_error_before_condition(statement) -> bool:
                    if statement.type != "if_statement":
                        return False
                    initializer = statement.child_by_field_name("initializer")
                    condition = statement.child_by_field_name("condition")
                    return (
                        initializer is not None and assigns_identifier(initializer, "err")
                    ) or (
                        condition is not None and assigns_identifier(condition, "err")
                    )

                def transfer_bypasses_close(statement, error_reassigned) -> bool:
                    if (
                        failed_open_guard(statement)
                        and not error_reassigned
                        and not guard_reassigns_error_before_condition(statement)
                    ):
                        alternative = statement.child_by_field_name("alternative")
                        return alternative is not None and contains_control_transfer(alternative)
                    return contains_control_transfer(statement)

                def scan_close_in_statement_list(statement_list, declaration, close_pattern) -> bool:
                    later_nodes = [
                        node
                        for node in (_tree_nodes(loop_body) if loop_body is not None else [])
                        if node.start_byte >= declaration.end_byte
                    ]
                    error_assignments = [
                        node for node in later_nodes
                        if node.type == "assignment_statement" and left_side_binds_identifier(node, "err")
                    ]
                    error_declarations = [
                        node for node in later_nodes
                        if node.type == "short_var_declaration" and left_side_binds_identifier(node, "err")
                    ]
                    resource_assignments = [
                        node for node in later_nodes
                        if node.type == "assignment_statement" and left_side_binds_identifier(node, name)
                    ]
                    resource_declarations = [
                        node for node in later_nodes
                        if node.type == "short_var_declaration" and left_side_binds_identifier(node, name)
                    ]

                    def declaration_visible_at_statement(declaration_node, statement) -> bool:
                        scope = declaration_scope(declaration_node)
                        return scope is not None and (
                            same_node(scope, statement) or contains_node(scope, statement)
                        )

                    def node_in_branch(branch, node) -> bool:
                        return branch is not None and (
                            same_node(branch, node) or contains_node(branch, node)
                        )

                    def mutually_exclusive_branches(first, second) -> bool:
                        current = first.parent
                        while current is not None:
                            if current.type == "if_statement":
                                consequence = current.child_by_field_name("consequence")
                                alternative = current.child_by_field_name("alternative")
                                if (
                                    node_in_branch(consequence, first)
                                    and node_in_branch(alternative, second)
                                ) or (
                                    node_in_branch(alternative, first)
                                    and node_in_branch(consequence, second)
                                ):
                                    return True
                            current = current.parent
                        return False

                    def binding_node_can_precede_statement(node, statement) -> bool:
                        return (
                            node.start_byte < statement.start_byte
                            and not mutually_exclusive_branches(node, statement)
                        )

                    def error_reassigned_before(statement) -> bool:
                        return any(
                            binding_node_can_precede_statement(node, statement) for node in error_assignments
                        ) or any(
                            binding_node_can_precede_statement(node, statement)
                            and declaration_visible_at_statement(node, statement)
                            for node in error_declarations
                        )

                    def resource_reassigned_before(statement) -> bool:
                        return any(
                            binding_node_can_precede_statement(node, statement) for node in resource_assignments
                        ) or any(
                            binding_node_can_precede_statement(node, statement)
                            and declaration_visible_at_statement(node, statement)
                            for node in resource_declarations
                        )

                    transfer_seen = False
                    for statement in statement_list.named_children:
                        if same_node(statement, declaration) or statement.end_byte <= declaration.start_byte:
                            continue
                        error_was_reassigned = error_reassigned_before(statement)
                        if (
                            statement_guarantees_close(statement, close_pattern)
                            and not transfer_seen
                            and not resource_reassigned_before(statement)
                            and not assigns_identifier(statement, name)
                        ):
                            return True
                        transfer_seen = transfer_seen or transfer_bypasses_close(statement, error_was_reassigned)
                    return False

                def containing_statement_list(node):
                    current = node.parent
                    while current is not None and current.type != "statement_list":
                        current = current.parent
                    return current

                def direct_close_suppresses_accumulation() -> bool:
                    declaration = innermost_visible[2]
                    declaration_list = declaration.parent
                    defer_list = containing_statement_list(defer_node)
                    declaration_scope_node = declaration_scope(declaration)
                    body_statements = next(
                        (child for child in loop_body.children if child.type == "statement_list"),
                        None,
                    ) if loop_body is not None else None
                    close_pattern = re.compile(rf"{re.escape(name)}\s*\.\s*Close\s*\(\s*\)")
                    candidates = []
                    for statement_list in (declaration_list, defer_list, body_statements):
                        if (
                            statement_list is None
                            or statement_list.type != "statement_list"
                            or declaration_scope_node is None
                            or not contains_node(declaration_scope_node, statement_list)
                        ):
                            continue
                        if any(same_node(statement_list, candidate) for candidate in candidates):
                            continue
                        candidates.append(statement_list)
                    return any(
                        scan_close_in_statement_list(statement_list, declaration, close_pattern)
                        for statement_list in candidates
                    )

                if direct_close_suppresses_accumulation():
                    continue
                name_node = function_node.child_by_field_name("name")
                function_name = _node_text(source_bytes, name_node) if name_node is not None else ""
                owner_node = defer_literal if defer_literal is not None else function_node
                function_key = (function_name, owner_node.start_byte, owner_node.end_byte)
                if not function_name or function_key in reported_loop_functions:
                    continue
                reported_loop_functions.add(function_key)
                issues.append(
                    ForeignSafetyIssue(
                        function_name=function_name,
                        message=(
                            f"Go function `{function_name}` defers closing `{name}` inside a loop, "
                            "so resources can accumulate until the loop owner returns and the resource can leak"
                        ),
                        confidence="medium",
                        line=defer_node.start_point[0] + 1,
                    )
                )

    def returns_file(function_name: str, name: str) -> bool:
        if tree is None or source_bytes is None:
            return False
        for node in return_nodes.get(function_name, []):
            expressions = next((child for child in node.children if child.type == "expression_list"), None)
            if expressions is not None and any(
                (child.type == "identifier" and _node_text(source_bytes, child) == name) or (child.type == "unary_expression" and _node_text(source_bytes, child) == "&" + name)
                for child in expressions.named_children
            ):
                return True
        return False

    for function_name, body in blocks:
        for match in open_file.finditer(body):
            name = match.group("name")
            suffix = body[match.end() :]
            if re.search(rf"\b{re.escape(name)}\s*\.\s*Close\s*\(", suffix):
                continue
            if returns_file(function_name, name):
                continue
            if re.search(rf"(?:\(|,)\s*(?:&\s*)?{re.escape(name)}\s*(?:,|\))", suffix):
                continue
            issues.append(
                ForeignSafetyIssue(
                    function_name=function_name,
                    message=(
                        f"Go function `{function_name}` opens `{name}` without a visible Close call, "
                        "so the file resource can leak"
                    ),
                    confidence="medium",
                )
            )
            break
    return issues


def _resource_lifecycle_issues(source: str, language: str) -> list[ForeignSafetyIssue]:
    if language == "python":
        return _python_resource_leak_issues(source)
    if language == "go":
        return _go_resource_leak_issues(source)
    return []


def _swallowed_error_issues(source: str, language: str) -> list[ForeignSafetyIssue]:
    if language == "python":
        return _python_swallowed_error_issues(source)
    if language == "go":
        return _go_swallowed_error_issues(source)
    if language == "rust":
        return _rust_swallowed_error_issues(source)
    if language == "typescript":
        return _typescript_swallowed_error_issues(source)
    return []


def _with_hardcoded_secret_issues(
    issues: list[ForeignSafetyIssue], source: str, language: str
) -> list[ForeignSafetyIssue]:
    return [
        *issues,
        *_hardcoded_secret_issues(source, language),
        *_timing_credential_issues(source, language),
        *_insecure_randomness_issues(source, language),
        *_split_index_issues(source, language),
        *_swallowed_error_issues(source, language),
        *_resource_lifecycle_issues(source, language),
    ]


def _is_generated_source(source: str) -> bool:
    """Return True when ``source`` starts with a standard generated-code marker."""
    return bool(re.search(r"^\s*//\s*Code generated by", source, re.MULTILINE))


def _is_go_build_ignore(source: str) -> bool:
    """Return True for files with a ``//go:build ignore`` tag.

    Such files are not part of the build; they are typically standalone
    generators or cheat sheets whose code is not exercised normally.
    """
    return bool(re.search(r"//\s*(?:go:build|\+build)\s+ignore\b", source))


def _is_go_test_helper(source: str) -> bool:
    """Return True for Go test-helper files (package test/testing with t *testing.T)."""
    return bool(re.search(r"^\s*func\s+\w+\s*\(\s*t\s+\*?testing\.(?:T|TB)\b", source, re.MULTILINE))


def _go_pointer_valued_map_names(source: str) -> set[str]:
    names: set[str] = set()
    patterns = (
        r"^\s*var\s+(\w+)\s*=\s*map\[[^\]]+\]\s*\*\w+",
        r"^\s*var\s+(\w+)\s+map\[[^\]]+\]\s*\*\w+",
        r"^\s*(\w+)\s+map\[[^\]]+\]\s*\*\w+",
    )
    for pattern in patterns:
        names.update(match.group(1) for match in re.finditer(pattern, source, re.MULTILINE))
    return names


def _go_struct_pointer_fields(source: str) -> dict[str, set[str]]:
    fields: dict[str, set[str]] = {}
    for match in re.finditer(r"\btype\s+(\w+)\s+struct\s*\{(.*?)\}", source, re.DOTALL):
        type_name, body = match.groups()
        fields[type_name] = {
            field.group(1)
            for field in re.finditer(r"^\s*(\w+)\s+\*[\w.]+\b", body, re.MULTILINE)
        }
    return fields


def _go_guarded_or_reassigned_before(prefix: str, name: str) -> bool:
    if re.search(rf"\b{re.escape(name)}\s*(?:==|!=)\s*nil\b|\bnil\s*(?:==|!=)\s*{re.escape(name)}\b", prefix):
        return True
    return re.search(rf"(?m)^\s*{re.escape(name)}\s*(?:=|:=)", prefix) is not None


def _go_shallow_null_dereference_issues(
    function_name: str,
    body: str,
    params_text: str,
    package_source: str,
    receiver_name: str | None = None,
) -> list[ForeignSafetyIssue]:
    """Shallow witness for visible pointer map lookups and pointer-field chains."""
    issues: list[ForeignSafetyIssue] = []
    pointer_maps = sorted(_go_pointer_valued_map_names(package_source))
    if pointer_maps:
        map_names = "|".join(re.escape(name) for name in pointer_maps)
        lookup = re.compile(rf"\b(\w+)\s*:=\s*(?:{map_names})\s*\[[^\n;\]]+\]")
        for match in lookup.finditer(body):
            name = match.group(1)
            rest = body[match.end():]
            access = re.search(rf"\b{re.escape(name)}\s*\.|\*\s*{re.escape(name)}\b", rest)
            if access is None:
                continue
            if _go_guarded_or_reassigned_before(rest[:access.start()], name):
                continue
            issues.append(ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Go function `{function_name}` can dereference nil "
                    "from a missing pointer-valued map lookup"
                ),
                confidence="medium",
            ))
            break

    struct_fields = _go_struct_pointer_fields(package_source)
    param_types = _go_param_types(params_text)
    param_types.pop(receiver_name or "", None)
    for param, raw_type in param_types.items():
        type_name = raw_type.strip().lstrip("*")
        if not raw_type.strip().startswith("*") or type_name not in struct_fields:
            continue
        for field in sorted(struct_fields[type_name]):
            access = re.search(rf"\b{re.escape(param)}\s*\.\s*{re.escape(field)}\s*\.\s*([A-Za-z_]\w*)", body)
            if access is None:
                continue
            following = body[access.end():].lstrip()
            if following.startswith("("):
                continue
            prefix = body[:access.start()]
            chain = rf"{re.escape(param)}\s*\.\s*{re.escape(field)}"
            if re.search(rf"\b{chain}\s*(?:==|!=)\s*nil\b|\bnil\s*(?:==|!=)\s*{chain}\b", prefix):
                continue
            if re.search(rf"(?m)^\s*{re.escape(param)}\s*(?:=|:=)", prefix):
                continue
            issues.append(ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Go function `{function_name}` can dereference nil "
                    "through a pointer struct field chain"
                ),
                confidence="medium",
            ))
            return issues
    return issues


# Precision-first shallow witness: track only direct split results and positive
# literal indexes. Only a prior same-block bad-direction length guard whose body
# cannot fall through suppresses a finding; broader dominance or dataflow is out of scope.
def _split_index_issue(function_name: str, label: str, source_desc: str) -> ForeignSafetyIssue:
    return ForeignSafetyIssue(
        function_name=function_name,
        message=(
            f"{label} function `{function_name}` indexes {source_desc} "
            "with a positive literal index without a dominating length guard"
        ),
        confidence="medium",
    )


def _python_split_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "split"
    )


def _python_positive_literal_index(node: ast.AST) -> int | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and node.value >= 1
    ):
        return node.value
    return None


def _python_walk_expression_shallow(node: ast.AST) -> Iterable[ast.AST]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(current))


def _python_body_definitely_exits(body: list[ast.stmt]) -> bool:
    return bool(body) and isinstance(body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))


_PYTHON_EAFP_HANDLED_EXCEPTIONS = frozenset({"KeyError", "IndexError", "AttributeError"})


def _python_exception_type_names(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Tuple):
        return {name for element in node.elts for name in _python_exception_type_names(element)}
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    return set()


def _python_try_handles_eafp_noise(node: ast.Try) -> bool:
    return any(
        _python_exception_type_names(handler.type) & _PYTHON_EAFP_HANDLED_EXCEPTIONS
        for handler in node.handlers
    )


def _python_eafp_handled_node_ids(function: ast.FunctionDef) -> set[int]:
    """AST nodes lexically protected by a narrow EAFP handler in this function.

    Only statements inside the ``try`` body inherit the handler. ``else`` and
    ``finally`` do not: Python evaluates them outside the protected region.
    Nested function/class/lambda bodies are separate execution units and are
    never marked through the outer ``try``.
    """
    protected: set[int] = set()

    def mark_nodes(root: ast.AST) -> None:
        protected.add(id(root))
        for child in ast.iter_child_nodes(root):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            mark_nodes(child)

    def visit_statements(statements: list[ast.stmt], inherited: bool) -> None:
        for stmt in statements:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if inherited:
                mark_nodes(stmt)
            if isinstance(stmt, ast.Try):
                handles = _python_try_handles_eafp_noise(stmt)
                visit_statements(stmt.body, inherited or handles)
                for handler in stmt.handlers:
                    visit_statements(handler.body, inherited)
                visit_statements(stmt.orelse, inherited)
                visit_statements(stmt.finalbody, inherited)
                continue
            for field_name in ("body", "orelse", "finalbody"):
                child = getattr(stmt, field_name, None)
                if isinstance(child, list) and child and isinstance(child[0], ast.stmt):
                    visit_statements(child, inherited)

    visit_statements(function.body, False)
    return protected


def _python_eafp_noise_issue(issue: ForeignSafetyIssue) -> bool:
    return (
        "without a bounds contract" in issue.message
        or "positive literal index without a dominating length guard" in issue.message
    )


def _python_len_exit_guard_limit(test: ast.AST) -> tuple[str, int] | None:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None

    def len_name(node: ast.AST) -> str | None:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "len"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Name)
        ):
            return node.args[0].id
        return None

    def literal(node: ast.AST) -> int | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            return node.value
        return None

    left_len = len_name(test.left)
    right_literal = literal(test.comparators[0])
    op = test.ops[0]
    if left_len is not None and right_literal is not None:
        if isinstance(op, ast.LtE):
            return left_len, right_literal
        if isinstance(op, ast.Lt):
            return left_len, right_literal - 1
        return None
    left_literal = literal(test.left)
    right_len = len_name(test.comparators[0])
    if left_literal is not None and right_len is not None:
        if isinstance(op, ast.GtE):
            return right_len, left_literal
        if isinstance(op, ast.Gt):
            return right_len, left_literal - 1
    return None


def _python_len_boolop_bound(operand: ast.AST, op_is_or: bool) -> tuple[str, int] | None:
    """Length lower bound an operand guarantees for later operands.

    In ``or``, a preceding falsy ``len(x) < N`` means ``len(x) >= N`` (safe
    indexes ``0..N-1``, returned limit ``N - 1``) and a falsy ``len(x) <= N``
    means ``len(x) > N`` (limit ``N``). In ``and``, a preceding truthy
    ``len(x) >= N`` / ``len(x) > N`` guarantees the same bounds. Only the
    single comparison ``len(<simple name>) <op> <int literal>`` shape.
    """
    if not isinstance(operand, ast.Compare) or len(operand.ops) != 1 or len(operand.comparators) != 1:
        return None
    left = operand.left
    if not (
        isinstance(left, ast.Call)
        and isinstance(left.func, ast.Name)
        and left.func.id == "len"
        and len(left.args) == 1
        and isinstance(left.args[0], ast.Name)
    ):
        return None
    right = operand.comparators[0]
    if not (
        isinstance(right, ast.Constant)
        and isinstance(right.value, int)
        and not isinstance(right.value, bool)
    ):
        return None
    name = left.args[0].id
    op = operand.ops[0]
    if op_is_or:
        if isinstance(op, ast.Lt):
            return name, right.value - 1
        if isinstance(op, ast.LtE):
            return name, right.value
    else:
        if isinstance(op, ast.GtE):
            return name, right.value - 1
        if isinstance(op, ast.Gt):
            return name, right.value
    return None


def _python_count_call_origin(node: ast.AST) -> tuple[str, str] | None:
    """``(receiver path, separator)`` of a narrow ``recv.count(sep)`` call."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "count"
        and len(node.args) == 1
        and not node.keywords
    ):
        return None
    sep_node = node.args[0]
    if not (isinstance(sep_node, ast.Constant) and isinstance(sep_node.value, str)):
        return None
    recv = _python_path_name(node.func.value)
    if not recv:
        return None
    return recv, sep_node.value


def _python_count_guard(test: ast.AST) -> tuple[str, str, int] | None:
    """Positive ``if <recv>.count(<sep>) == <N>:`` guard for split lengths.

    ``str.count(sep) == N`` implies ``str.split(sep)`` yields exactly ``N + 1``
    parts, so literal indexes ``0..N`` are in bounds. Only the narrow exact
    shape: a single ``==`` comparison, count call on the left, integer literal
    on the right, literal string separator.
    """
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and isinstance(test.ops[0], ast.Eq)
    ):
        return None
    right = test.comparators[0]
    if not (
        isinstance(right, ast.Constant)
        and isinstance(right.value, int)
        and not isinstance(right.value, bool)
        and right.value >= 0
    ):
        return None
    origin = _python_count_call_origin(test.left)
    if origin is None:
        return None
    return origin[0], origin[1], right.value


def _python_count_test_origin(
    expression: ast.AST,
    count_aliases: dict[str, tuple[str, str]],
) -> tuple[str, str] | None:
    direct = _python_count_call_origin(expression)
    if direct is not None:
        return direct
    if isinstance(expression, ast.Name):
        return count_aliases.get(expression.id)
    return None


def _python_nonnegative_int_set(node: ast.AST) -> frozenset[int] | None:
    if not isinstance(node, (ast.Tuple, ast.Set, ast.List)) or not node.elts:
        return None
    values: set[int] = set()
    for element in node.elts:
        if not (
            isinstance(element, ast.Constant)
            and isinstance(element.value, int)
            and not isinstance(element.value, bool)
            and element.value >= 0
        ):
            return None
        values.add(element.value)
    return frozenset(values)


def _python_count_test_values(
    test: ast.AST,
    count_aliases: dict[str, tuple[str, str]],
) -> tuple[tuple[str, str], frozenset[int], bool] | None:
    """Finite count values established by a narrow count comparison.

    The boolean is true for positive knowledge (``==`` / ``in``), false for
    negative knowledge whose false branch establishes the finite set
    (``!=`` / ``not in``).
    """
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
    ):
        return None
    origin = _python_count_test_origin(test.left, count_aliases)
    if origin is None:
        return None
    op = test.ops[0]
    right = test.comparators[0]
    values: frozenset[int] | None = None
    positive: bool
    if isinstance(op, (ast.Eq, ast.NotEq)):
        if not (
            isinstance(right, ast.Constant)
            and isinstance(right.value, int)
            and not isinstance(right.value, bool)
            and right.value >= 0
        ):
            return None
        values = frozenset({right.value})
        positive = isinstance(op, ast.Eq)
    elif isinstance(op, (ast.In, ast.NotIn)):
        values = _python_nonnegative_int_set(right)
        if values is None:
            return None
        positive = isinstance(op, ast.In)
    else:
        return None
    return origin, values, positive


def _python_split_call_key(split_call: ast.AST) -> tuple[str, str] | None:
    if not (
        isinstance(split_call, ast.Call)
        and isinstance(split_call.func, ast.Attribute)
        and split_call.func.attr == "split"
        and 1 <= len(split_call.args) <= 2
    ):
        return None
    sep_node = split_call.args[0]
    if not (isinstance(sep_node, ast.Constant) and isinstance(sep_node.value, str)):
        return None
    recv = _python_path_name(split_call.func.value)
    if not recv:
        return None
    return recv, sep_node.value


def _python_split_maxsplit_node(split_call: ast.AST) -> tuple[bool, ast.AST | None]:
    if len(split_call.args) == 2:
        return True, split_call.args[1]
    for keyword in split_call.keywords:
        if keyword.arg == "maxsplit":
            return True, keyword.value
    if split_call.keywords:
        return True, None
    return False, None


def _python_int_constant_value(node: ast.AST) -> int | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    ):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, int)
        and not isinstance(node.operand.value, bool)
    ):
        return -node.operand.value
    return None


def _python_effective_split_lower_bound(
    count: int,
    maxsplit_node: ast.AST | None,
    count_aliases: dict[str, tuple[str, str]],
    split_origin: tuple[str, str],
) -> int | None:
    """Lower bound on split count for one possible separator count.

    Python's ``str.split`` uses unlimited splitting for negative ``maxsplit``
    values, so the effective split count is ``count`` in that case and
    ``min(count, maxsplit)`` otherwise.
    """
    literal_maxsplit = _python_int_constant_value(maxsplit_node)
    if literal_maxsplit is not None:
        return count if literal_maxsplit < 0 else min(count, literal_maxsplit)
    if isinstance(maxsplit_node, ast.Name) and count_aliases.get(maxsplit_node.id) == split_origin:
        return count
    if (
        isinstance(maxsplit_node, ast.BinOp)
        and isinstance(maxsplit_node.op, ast.Sub)
        and isinstance(maxsplit_node.left, ast.Name)
        and count_aliases.get(maxsplit_node.left.id) == split_origin
    ):
        offset = _python_int_constant_value(maxsplit_node.right)
        if offset is None:
            return None
        maxsplit = count - offset
        return count if maxsplit < 0 else min(count, maxsplit)
    return None


def _merge_count_values(
    count_values: dict[tuple[str, str], frozenset[int]],
    key: tuple[str, str],
    values: frozenset[int],
) -> None:
    existing = count_values.get(key)
    count_values[key] = values if existing is None else existing & values


def _python_count_guard_limit(
    split_call: ast.AST,
    count_guards: dict[tuple[str, str], int],
    count_values: dict[tuple[str, str], frozenset[int]] | None = None,
    count_aliases: dict[str, tuple[str, str]] | None = None,
) -> int | None:
    """Highest positive split-result index proved safe by count arithmetic."""
    split_origin = _python_split_call_key(split_call)
    if split_origin is None:
        return None
    possible = (count_values or {}).get(split_origin)
    exact = count_guards.get(split_origin)
    if possible is None and exact is not None:
        possible = frozenset({exact})
    if not possible:
        return None

    has_maxsplit, maxsplit_node = _python_split_maxsplit_node(split_call)
    if not has_maxsplit:
        return min(possible)
    if maxsplit_node is None:
        return None

    aliases = count_aliases or {}
    effective_bounds = [
        bound
        for count in possible
        if (bound := _python_effective_split_lower_bound(count, maxsplit_node, aliases, split_origin)) is not None
    ]
    if len(effective_bounds) != len(possible):
        return None
    # ``effective`` is a lower bound on the number of splits, so the result has
    # at least ``effective + 1`` parts and positive indexes up to ``effective``.
    return min(effective_bounds)


def _python_count_guard_suppresses(
    split_call: ast.AST,
    index: int,
    count_guards: dict[tuple[str, str], int],
    count_values: dict[tuple[str, str], frozenset[int]] | None = None,
    count_aliases: dict[str, tuple[str, str]] | None = None,
) -> bool:
    limit = _python_count_guard_limit(split_call, count_guards, count_values, count_aliases)
    return limit is not None and index <= limit


def _python_split_call_origin(split_call: ast.AST) -> tuple[str, str] | None:
    """``(receiver path, separator)`` of a ``recv.split(sep)`` call, if narrow.

    Single string-literal separator, no keywords (an explicit maxsplit
    invalidates the parts-count arithmetic), simple or dotted receiver path.
    """
    if not (
        isinstance(split_call, ast.Call)
        and isinstance(split_call.func, ast.Attribute)
        and split_call.func.attr == "split"
        and len(split_call.args) == 1
        and not split_call.keywords
    ):
        return None
    sep_node = split_call.args[0]
    if not (isinstance(sep_node, ast.Constant) and isinstance(sep_node.value, str)):
        return None
    recv = _python_path_name(split_call.func.value)
    if not recv:
        return None
    return recv, sep_node.value


def _python_membership_split_guard(operand: ast.AST) -> tuple[str, str] | None:
    """Positive ``<sep str literal> in <recv>`` membership guard for splits.

    ``sep in recv`` holding means ``recv.split(sep)`` yields at least two
    parts, so index 1 is in bounds — the ``count(sep) >= 1`` special case of
    the count-guard arithmetic. Only index exactly 1 is ever suppressed;
    higher indexes need an exact count.
    """
    if not (
        isinstance(operand, ast.Compare)
        and len(operand.ops) == 1
        and len(operand.comparators) == 1
        and isinstance(operand.ops[0], ast.In)
    ):
        return None
    sep_node = operand.left
    if not (isinstance(sep_node, ast.Constant) and isinstance(sep_node.value, str)):
        return None
    recv = _python_path_name(operand.comparators[0])
    if not recv:
        return None
    return recv, sep_node.value


def _python_base_name_reassigned(statements: list[ast.stmt], base: str) -> bool:
    """True when ``base`` is assigned anywhere inside ``statements``.

    Nested function/lambda/class bodies are separate scopes and do not count.
    Conservative whole-body scan: any reassignment between guard and use
    invalidates the count guard regardless of lexical order.
    """
    stack = list(statements)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name) and node.target.id == base:
            return True
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [item.optional_vars for item in node.items if item.optional_vars is not None]
        for target in targets:
            for child in ast.walk(target):
                if isinstance(child, ast.Name) and child.id == base:
                    return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _python_base_name_reassigned_after_line(statements: list[ast.stmt], base: str, line: int) -> bool:
    """True when ``base`` is assigned at a source line after ``line``.

    This is a conservative lexical ordering check used for count-alias facts.
    Nested function/lambda/class bodies remain separate scopes.
    """
    stack = list(statements)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        targets: list[ast.AST] = []
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name) and node.target.id == base:
            targets = [node.target]
        elif isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [item.optional_vars for item in node.items if item.optional_vars is not None]
        for target in targets:
            for child in ast.walk(target):
                if (
                    isinstance(child, ast.Name)
                    and child.id == base
                    and getattr(node, "lineno", line) > line
                ):
                    return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _python_split_index_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    def statement_expressions(stmt: ast.stmt) -> Iterable[ast.AST]:
        statement_lists = {"body", "orelse", "finalbody", "handlers"}
        for _field, value in ast.iter_fields(stmt):
            if _field in statement_lists:
                continue
            if isinstance(value, ast.AST):
                yield value
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST) and not isinstance(item, ast.stmt):
                        yield item

    def nested_statement_lists(stmt: ast.stmt) -> Iterable[list[ast.stmt]]:
        for field in ("body", "orelse", "finalbody"):
            value = getattr(stmt, field, None)
            if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
                yield value
        for handler in getattr(stmt, "handlers", []):
            if isinstance(handler, ast.ExceptHandler):
                yield handler.body

    def analyze_function(function: ast.FunctionDef) -> ForeignSafetyIssue | None:
        eafp_handled_nodes = _python_eafp_handled_node_ids(function)
        handled_hit_line: int | None = None
        assignment_counts: dict[str, int] = {}
        for node in ast.walk(function):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    assignment_counts[target.id] = assignment_counts.get(target.id, 0) + 1

        count_aliases: dict[str, tuple[str, str]] = {}
        for node in ast.walk(function):
            if not (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and assignment_counts.get(node.targets[0].id, 0) == 1
            ):
                continue
            origin = _python_count_call_origin(node.value)
            if origin is None:
                continue
            target = node.targets[0].id
            if not _python_base_name_reassigned_after_line(
                function.body, origin[0].split(".")[0], node.lineno
            ) and not _python_base_name_reassigned_after_line(function.body, target, node.lineno):
                count_aliases[target] = origin

        def scan_expression(
            expression: ast.AST,
            split_vars: set[str],
            guarded_limits: dict[str, int],
            count_guards: dict[tuple[str, str], int],
            count_values: dict[tuple[str, str], frozenset[int]],
            membership_guards: frozenset[tuple[str, str]],
        ) -> bool:
            def subscript_hit(node: ast.AST, extra_limits: dict[str, int]) -> bool:
                nonlocal handled_hit_line
                if not isinstance(node, ast.Subscript):
                    return False
                index = _python_positive_literal_index(node.slice)
                if index is None:
                    return False

                def unguarded_hit() -> bool:
                    nonlocal handled_hit_line
                    if id(node) in eafp_handled_nodes:
                        if handled_hit_line is None:
                            handled_hit_line = node.lineno
                        return False
                    return True

                if _python_split_call(node.value):
                    if index == 1 and _python_split_call_origin(node.value) in membership_guards:
                        # `sep in recv` guarantees at least two split parts,
                        # so index 1 is in bounds.
                        return False
                    if _python_count_guard_suppresses(
                        node.value, index, count_guards, count_values, count_aliases
                    ):
                        return False
                    return unguarded_hit()
                if isinstance(node.value, ast.Name) and node.value.id in split_vars:
                    limit = max(guarded_limits.get(node.value.id, -1), extra_limits.get(node.value.id, -1))
                    if limit < index:
                        return unguarded_hit()
                return False

            def scan_node(node: ast.AST, extra_limits: dict[str, int]) -> bool:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    return False
                if subscript_hit(node, extra_limits):
                    return True
                if isinstance(node, ast.BoolOp):
                    # Short-circuit operand positions are expression-local
                    # guarantees: in `or`, later operands evaluate only when
                    # earlier ones are falsy; in `and`, when they are truthy.
                    # Nested boolops are scanned but yield no guarantees.
                    walrus_names = {
                        sub.target.id
                        for operand in node.values
                        for sub in ast.walk(operand)
                        if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name)
                    }
                    running: dict[str, int] = {}
                    is_or = isinstance(node.op, ast.Or)
                    for position, operand in enumerate(node.values):
                        merged = dict(extra_limits)
                        for key, value in running.items():
                            merged[key] = max(value, merged.get(key, -1))
                        if scan_node(operand, merged):
                            return True
                        if position < len(node.values) - 1 and not isinstance(operand, ast.BoolOp):
                            bound = _python_len_boolop_bound(operand, is_or)
                            if bound is not None and bound[0] not in walrus_names:
                                running[bound[0]] = max(bound[1], running.get(bound[0], -1))
                    return False
                return any(scan_node(child, extra_limits) for child in ast.iter_child_nodes(node))

            return scan_node(expression, {})

        def analyze_block(
            statements: list[ast.stmt],
            split_vars: set[str],
            inherited_limits: dict[str, int] | None = None,
            inherited_count_guards: dict[tuple[str, str], int] | None = None,
            inherited_count_values: dict[tuple[str, str], frozenset[int]] | None = None,
            inherited_membership_guards: frozenset[tuple[str, str]] = frozenset(),
        ) -> bool:
            guarded_limits = dict(inherited_limits or {})
            count_guards = dict(inherited_count_guards or {})
            count_values = dict(inherited_count_values or {})
            membership_guards = inherited_membership_guards
            for stmt in statements:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if any(
                    scan_expression(expression, split_vars, guarded_limits, count_guards, count_values, membership_guards)
                    for expression in statement_expressions(stmt)
                ):
                    return True
                guard_update: tuple[str, int] | None = None
                or_guard_updates: list[tuple[str, int]] = []
                if isinstance(stmt, ast.If) and _python_body_definitely_exits(stmt.body):
                    guard_update = _python_len_exit_guard_limit(stmt.test)
                    if (
                        guard_update is None
                        and isinstance(stmt.test, ast.BoolOp)
                        and isinstance(stmt.test.op, ast.Or)
                    ):
                        # An exiting `or` test guarantees every operand was
                        # falsy on the fall-through path, so each operand's
                        # bad-direction length comparison holds as a lower
                        # bound after the block — the same arithmetic as the
                        # operand-position rule, in the exit-guard direction.
                        walrus_in_test = {
                            sub.target.id
                            for operand in stmt.test.values
                            for sub in ast.walk(operand)
                            if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name)
                        }
                        for operand in stmt.test.values:
                            if isinstance(operand, ast.BoolOp):
                                continue
                            bound = _python_len_boolop_bound(operand, True)
                            if bound is not None and bound[0] not in walrus_in_test:
                                or_guard_updates.append(bound)
                if isinstance(stmt, ast.Assign):
                    if len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                        target = stmt.targets[0].id
                        if target in split_vars:
                            split_vars.remove(target)
                            guarded_limits.pop(target, None)
                        if assignment_counts.get(target, 0) == 1 and _python_split_call(stmt.value):
                            split_vars.add(target)
                            # A split assigned inside a positive membership
                            # guard body is evaluated after the test, so
                            # `sep in recv` guarantees at least two parts:
                            # index 1 is safe wherever the variable is used.
                            if _python_split_call_origin(stmt.value) in membership_guards:
                                guarded_limits[target] = max(1, guarded_limits.get(target, -1))
                            count_limit = _python_count_guard_limit(
                                stmt.value, count_guards, count_values, count_aliases
                            )
                            if count_limit is not None:
                                guarded_limits[target] = max(count_limit, guarded_limits.get(target, -1))
                elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
                    target_node = stmt.target
                    if isinstance(target_node, ast.Name):
                        target = target_node.id
                        if target in split_vars:
                            split_vars.remove(target)
                            guarded_limits.pop(target, None)
                        if (
                            isinstance(stmt, ast.AnnAssign)
                            and stmt.value is not None
                            and assignment_counts.get(target, 0) == 1
                            and _python_split_call(stmt.value)
                        ):
                            split_vars.add(target)
                            if _python_split_call_origin(stmt.value) in membership_guards:
                                guarded_limits[target] = max(1, guarded_limits.get(target, -1))
                            count_limit = _python_count_guard_limit(
                                stmt.value, count_guards, count_values, count_aliases
                            )
                            if count_limit is not None:
                                guarded_limits[target] = max(count_limit, guarded_limits.get(target, -1))
                if isinstance(stmt, ast.If):
                    # An exiting bad-direction length guard dominates the else/elif
                    # arm, but not uses inside the exiting body itself.
                    body_count_guards = count_guards.copy()
                    body_count_values = count_values.copy()
                    else_count_values = count_values.copy()
                    count_test = _python_count_test_values(stmt.test, count_aliases)
                    negative_count_update: tuple[tuple[str, str], frozenset[int]] | None = None
                    if count_test is not None:
                        count_key, count_value_set, positive_count_test = count_test
                        if positive_count_test:
                            if not _python_base_name_reassigned(stmt.body, count_key[0].split(".")[0]):
                                _merge_count_values(body_count_values, count_key, count_value_set)
                        elif not _python_base_name_reassigned_after_line(
                            function.body, count_key[0].split(".")[0], stmt.lineno
                        ):
                            negative_count_update = (count_key, count_value_set)
                            _merge_count_values(else_count_values, count_key, count_value_set)
                    count_update = _python_count_guard(stmt.test)
                    if count_update is not None:
                        recv, sep, count_limit = count_update
                        if not _python_base_name_reassigned(stmt.body, recv.split(".")[0]):
                            key = (recv, sep)
                            body_count_guards[key] = max(count_limit, body_count_guards.get(key, -1))
                    body_membership_guards = membership_guards
                    membership_updates = {
                        update
                        for operand in _python_positive_test_operands(stmt.test)
                        if (update := _python_membership_split_guard(operand)) is not None
                    }
                    membership_updates = {
                        (recv, sep)
                        for recv, sep in membership_updates
                        if not _python_base_name_reassigned(stmt.body, recv.split(".")[0])
                    }
                    if membership_updates:
                        body_membership_guards = membership_guards | membership_updates
                    if analyze_block(
                        stmt.body,
                        split_vars.copy(),
                        guarded_limits.copy(),
                        body_count_guards,
                        body_count_values,
                        body_membership_guards,
                    ):
                        return True
                    else_limits = guarded_limits.copy()
                    if guard_update is not None:
                        name, limit = guard_update
                        else_limits[name] = max(limit, else_limits.get(name, -1))
                    for name, limit in or_guard_updates:
                        else_limits[name] = max(limit, else_limits.get(name, -1))
                    if analyze_block(
                        stmt.orelse,
                        split_vars.copy(),
                        else_limits,
                        count_guards.copy(),
                        else_count_values,
                        membership_guards,
                    ):
                        return True
                else:
                    for nested in nested_statement_lists(stmt):
                        if analyze_block(
                            nested,
                            split_vars.copy(),
                            guarded_limits.copy(),
                            count_guards.copy(),
                            count_values.copy(),
                            membership_guards,
                        ):
                            return True
                if (
                    isinstance(stmt, ast.If)
                    and negative_count_update is not None
                    and _python_body_definitely_exits(stmt.body)
                ):
                    _merge_count_values(count_values, *negative_count_update)
                if guard_update is not None:
                    name, limit = guard_update
                    guarded_limits[name] = max(limit, guarded_limits.get(name, -1))
                for name, limit in or_guard_updates:
                    guarded_limits[name] = max(limit, guarded_limits.get(name, -1))
            return False

        if analyze_block(function.body, set(), {}):
            return _split_index_issue(
                function.name,
                "Python",
                "a `str.split(...)` result",
            )
        if handled_hit_line is not None:
            return replace(
                _split_index_issue(
                    function.name,
                    "Python",
                    "a `str.split(...)` result",
                ),
                confidence="low",
                line=handled_hit_line,
                handled_pattern="python_eafp_exception_flow",
            )
        return None

    issues: list[ForeignSafetyIssue] = []
    for function in [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]:
        issue = analyze_function(function)
        if issue is not None:
            issues.append(issue)
    return issues


def _is_control_brace(text: str, index: int) -> bool:
    line_start = text.rfind("\n", 0, index) + 1
    prefix = text[line_start:index].strip()
    previous = index - 1
    while previous >= 0 and text[previous].isspace():
        previous -= 1
    return bool(
        re.match(
            r"(?:\}\s*)?(?:if|for|else|switch|select|while|loop|match)\b",
            prefix,
        )
        or (previous >= 0 and text[previous] == ")")
    )


def _control_depths(text: str) -> list[int]:
    """Return shallow control-flow depth before each position in ``text``.

    Braces in composite literals do not affect depth; control keywords and
    parenthesized headers/function literals do. This is structured syntax only,
    not CFG or dataflow analysis.
    """
    depths = [0] * (len(text) + 1)
    depth = 0
    brace_kinds: list[bool] = []
    for index, char in enumerate(text):
        depths[index] = depth
        if char == "{":
            is_control = _is_control_brace(text, index)
            brace_kinds.append(is_control)
            if is_control:
                depth += 1
        elif char == "}":
            is_control = brace_kinds.pop() if brace_kinds else True
            if is_control:
                depth = max(0, depth - 1)
    depths[len(text)] = depth
    return depths


def _top_level_block_text(text: str) -> str:
    depth = 0
    output: list[str] = []
    for char in text:
        if char == "{":
            depth += 1
            output.append(" ")
        elif char == "}":
            depth = max(0, depth - 1)
            output.append(" ")
        elif depth == 0:
            output.append(char)
        else:
            output.append(" ")
    return "".join(output)


def _block_definitely_exits(block: str, language: str) -> bool:
    top = _top_level_block_text(block)
    if language == "go":
        return bool(re.search(r"\b(?:return|continue|break)\b|\bpanic\s*\(|\bos\.Exit\s*\(", top))
    return bool(re.search(r"\b(?:return|continue|break)\b|\bpanic\s*!|\bstd::process::exit\s*\(", top))


def _text_len_exit_guard_limit(
    body: str,
    variable: str,
    use_pos: int,
    index: int,
    language: str,
) -> bool:
    len_expr = rf"(?:len\s*\(\s*{re.escape(variable)}\s*\)|{re.escape(variable)}\s*\.\s*len\s*\(\s*\))"
    pattern = re.compile(
        rf"\bif\s+{len_expr}\s*(<=|<)\s*(\d+)\s*\{{"
    )
    depths = _control_depths(body)
    for match in pattern.finditer(body, 0, use_pos):
        bound = int(match.group(2)) - (1 if match.group(1) == "<" else 0)
        if bound < index:
            continue
        opening = body.find("{", match.start(), match.end())
        if opening < 0:
            continue
        block = _balanced_brace_body(body, opening)
        if not _block_definitely_exits(block, language):
            continue
        close_pos = opening + 1 + len(block)
        after_guard = close_pos + 1
        if use_pos < after_guard:
            continue
        guard_depth = depths[match.start()]
        if min(depths[after_guard : use_pos + 1]) < guard_depth:
            continue
        # A case/default label or match arm boundary at or above the guard's
        # depth is a sibling branch, not a dominated continuation.
        if _sibling_branch_boundary(body, after_guard, use_pos, guard_depth, depths, language):
            continue
        return True
    return False


def _sibling_branch_boundary(
    body: str,
    start: int,
    end: int,
    guard_depth: int,
    depths: list[int],
    language: str,
) -> bool:
    segment = body[start:end]
    if language == "go":
        boundary = re.compile(r"(?m)^[ \t]*(?:case\b|default[ \t]*:)")
    else:
        boundary = re.compile(r"=>")
    for hit in boundary.finditer(segment):
        if depths[start + hit.start()] <= guard_depth:
            return True
    return False


def _text_reassigned_between(body: str, variable: str, start: int, end: int) -> bool:
    return re.search(
        rf"(?<![\w$]){re.escape(variable)}\s*(?::=|=(?![=]))",
        body[start:end],
    ) is not None


def _go_split_index_issues(source: str) -> list[ForeignSafetyIssue]:
    stripped = _strip_go_rust_literals_and_comments(source)
    issues: list[ForeignSafetyIssue] = []
    declarations = tree_sitter_extract.extract_functions(stripped, "go", _safe_identifier)
    if declarations is not None:
        blocks = [(fn.name, fn.body) for fn in declarations]
    else:
        blocks = [(name, body) for name, _params, _ret, body in _go_function_declarations(stripped)]
    assign_re = re.compile(
        r"\b(?:(?:var\s+(?P<varname>\w+)(?:\s+[\w\[\]*.]+)?\s*=)|(?:(?P<shortname>\w+)\s*:=))\s*strings\.(?P<callee>Split|Fields)\s*\("
    )
    direct_re = re.compile(r"\bstrings\.(?:Split|Fields)\s*\(")
    for function_name, body in blocks:
        reported = False
        for direct in direct_re.finditer(body):
            opening = direct.end() - 1
            closing = _balanced_paren_end(body, opening)
            if closing is None:
                continue
            index_match = re.match(r"\s*\[\s*([1-9]\d*)\s*\]", body[closing + 1:])
            if index_match is None:
                continue
            issues.append(_split_index_issue(
                function_name,
                "Go",
                "a `strings.Split`/`strings.Fields` result",
            ))
            reported = True
            break
        if reported:
            continue
        for assign in assign_re.finditer(body):
            name = assign.group("varname") or assign.group("shortname")
            use_re = re.compile(rf"\b{re.escape(name)}\s*\[\s*([1-9]\d*)\s*\]")
            for use in use_re.finditer(body, assign.end()):
                index = int(use.group(1))
                if _text_reassigned_between(body, name, assign.end(), use.start()):
                    break
                if _text_len_exit_guard_limit(body, name, use.start(), index, "go"):
                    continue
                issues.append(_split_index_issue(
                    function_name,
                    "Go",
                    "a `strings.Split`/`strings.Fields` result",
                ))
                reported = True
                break
            if reported:
                break
    return issues


def _rust_is_split_vec_expression(expression: str, annotation: str | None) -> bool:
    split = re.search(
        r"\.\s*(?:split_whitespace\s*\(\s*\)|split\s*\([^)]*\))",
        expression,
    )
    if split is None:
        return False
    collect = re.search(r"\.\s*collect\b", expression)
    if collect is None:
        return False
    vec_annotation = annotation is not None and re.match(r"^:\s*Vec\s*<", annotation) is not None
    return vec_annotation or re.search(r"\.\s*collect\s*::\s*<\s*Vec\b", expression) is not None


def _rust_split_index_issues(source: str) -> list[ForeignSafetyIssue]:
    stripped = _strip_go_rust_literals_and_comments(source)
    issues: list[ForeignSafetyIssue] = []
    assign_re = re.compile(
        r"\blet\s+(?:mut\s+)?(?P<name>\w+)\s*(?P<annotation>:\s*[^=;]+?)?\s*=\s*(?P<expr>[^;]+);",
        re.DOTALL,
    )
    direct_re = re.compile(r"\.\s*(?:split_whitespace|split)\s*\(")
    for function_name, body, _params in _rust_function_scopes(stripped):
        reported = False
        for direct in direct_re.finditer(body):
            opening = direct.end() - 1
            closing = _balanced_paren_end(body, opening)
            if closing is None:
                continue
            tail = body[closing + 1:]
            index_match = re.match(
                r"\s*\.\s*collect\s*::\s*<(?P<generic>[^;()\[\]]+)>\s*\(\s*\)\s*\[\s*([1-9]\d*)\s*\]",
                tail,
            )
            if index_match is None or not re.search(r"\bVec\b", index_match.group("generic")):
                continue
            issues.append(_split_index_issue(
                function_name,
                "Rust",
                "a split-produced `Vec`",
            ))
            reported = True
            break
        if reported:
            continue
        assigned_names: set[str] = set()
        for assign in assign_re.finditer(body):
            name = assign.group("name")
            if name in assigned_names:
                continue
            assigned_names.add(name)
            if not _rust_is_split_vec_expression(assign.group("expr"), assign.group("annotation")):
                continue
            use_re = re.compile(rf"\b{re.escape(name)}\s*\[\s*([1-9]\d*)\s*\]")
            for use in use_re.finditer(body, assign.end()):
                index = int(use.group(1))
                if _text_reassigned_between(body, name, assign.end(), use.start()):
                    break
                if _text_len_exit_guard_limit(body, name, use.start(), index, "rust"):
                    continue
                issues.append(_split_index_issue(
                    function_name,
                    "Rust",
                    "a split-produced `Vec`",
                ))
                reported = True
                break
            if reported:
                break
    return issues


def _strip_comments_preserve_strings(text: str, *, single_quoted: bool = True) -> str:
    out: list[str] = []
    i = 0
    quote: str | None = None
    while i < len(text):
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if quote is not None:
            out.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            end = text.find("\n", i)
            if end == -1:
                break
            out.append("\n")
            i = end + 1
            continue
        if ch == "/" and nxt == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                break
            out.extend("\n" for c in text[i : end + 2] if c == "\n")
            i = end + 2
            continue
        if ch in {'"', "`"} or (single_quoted and ch == "'"):
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\" and quote != "`":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in {'"', "'", "`"}:
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    parts.append(text[start:].strip())
    return parts


def _balanced_parenthesized_text(text: str, open_index: int) -> str | None:
    depth = 0
    quote: str | None = None
    i = open_index
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\" and quote != "`":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in {'"', "'", "`"}:
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : i]
        i += 1
    return None


def _format_macro_is_dynamic(expression: str) -> bool:
    expression = expression.strip()
    if not expression.startswith("format!"):
        return False
    open_index = expression.find("(", expression.index("format!"))
    if open_index == -1:
        return False
    args_text = _balanced_parenthesized_text(expression, open_index)
    return args_text is not None and len(_split_top_level_commas(args_text)) > 1


def _rust_method_arg_expressions(segment: str) -> list[str]:
    args: list[str] = []
    pos = 0
    while True:
        match = re.search(r"\.arg\s*\(", segment[pos:])
        if match is None:
            return args
        open_index = pos + match.end() - 1
        content = _balanced_parenthesized_text(segment, open_index)
        if content is None:
            return args
        args.append(content.strip())
        pos = open_index + len(content) + 2


def _mask_string_literals(text: str) -> str:
    out: list[str] = []
    i = 0
    quote: str | None = None
    while i < len(text):
        ch = text[i]
        if quote is None and ch in {'\"', "'", "`"}:
            quote = ch
            out.append("S")
            i += 1
            continue
        if quote is not None:
            if ch == "\\" and quote != "`" and i + 1 < len(text):
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _has_string_concatenation(text: str) -> bool:
    masked = _mask_string_literals(text)
    return re.search(r"(?:\bS\s*\+|\+\s*S\b)", masked) is not None


def _semicolon_outside_double_strings(text: str, start: int) -> int:
    quote: str | None = None
    escaped = False
    index = start
    while index < len(text):
        ch = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch == '"':
            quote = ch
        elif ch == "'" and index + 2 < len(text) and (text[index + 1] == "\\" or text[index + 2] == "'"):
            # Rust char literals may contain a double quote. Lifetimes such as
            # `'a` have no closing quote at this position and must not start one.
            quote = ch
        elif ch == ";":
            return index
        index += 1
    return -1


def _plus_outside_string(text: str) -> bool:
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\" and quote != "`":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in {'\"', "'", "`"}:
            quote = ch
        elif ch == "+":
            return True
        i += 1
    return False


def _python_shell_command_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    subprocess_modules: set[str] = set()
    subprocess_functions: set[str] = set()
    shlex_modules: set[str] = set()
    shlex_functions: set[str] = set()
    methods = {"run", "call", "check_call", "check_output", "Popen"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    subprocess_modules.add(alias.asname or "subprocess")
                if alias.name == "shlex":
                    shlex_modules.add(alias.asname or "shlex")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess":
                for alias in node.names:
                    if alias.name in methods:
                        subprocess_functions.add(alias.asname or alias.name)
            elif node.module == "shlex":
                for alias in node.names:
                    if alias.name == "quote":
                        shlex_functions.add(alias.asname or alias.name)
    if not subprocess_modules and not subprocess_functions:
        return []

    def is_quote_call(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        return (
            isinstance(func, ast.Name)
            and func.id in shlex_functions
            or isinstance(func, ast.Attribute)
            and func.attr == "quote"
            and isinstance(func.value, ast.Name)
            and func.value.id in shlex_modules
        )

    def has_unquoted_dynamic(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return False
        if isinstance(node, ast.JoinedStr):
            return any(
                isinstance(value, ast.FormattedValue) and not is_quote_call(value.value)
                for value in node.values
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            if isinstance(node.op, ast.Mod) and isinstance(node.right, (ast.Tuple, ast.List)):
                return any(has_unquoted_dynamic(elt) for elt in node.right.elts)
            return has_unquoted_dynamic(node.left) or has_unquoted_dynamic(node.right)
        if isinstance(node, (ast.Tuple, ast.List)):
            return any(has_unquoted_dynamic(elt) for elt in node.elts)
        if is_quote_call(node):
            return False
        return isinstance(node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.IfExp))

    def is_subprocess_shell_call(node: ast.Call) -> bool:
        func = node.func
        imported = (
            isinstance(func, ast.Attribute)
            and func.attr in methods
            and isinstance(func.value, ast.Name)
            and func.value.id in subprocess_modules
        ) or (isinstance(func, ast.Name) and func.id in subprocess_functions)
        return imported and any(
            keyword.arg == "shell" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
            for keyword in node.keywords
        )

    issues: list[ForeignSafetyIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args or not is_subprocess_shell_call(node):
            continue
        if isinstance(node.args[0], (ast.List, ast.Tuple)):
            continue
        if not has_unquoted_dynamic(node.args[0]):
            continue
        function_name = _python_enclosing_function(tree, node.lineno)
        if function_name is None:
            continue
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Python function `{function_name}` passes a dynamically constructed command string "
                    "to subprocess with shell=True; possible command injection if any component is caller-controlled"
                ),
                line=node.lineno,
                confidence="medium",
                handled_pattern="shell_command_injection_sink",
            )
        )
    return issues


def _go_shell_command_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source, single_quoted=False)
    if '"os/exec"' not in clean:
        return []
    declarations = _go_function_declarations(clean)
    issues: list[ForeignSafetyIssue] = []
    for name, _params, _ret, body in declarations:
        vulnerable = False
        for call in re.finditer(r"\bexec\.Command\s*\(", body):
            args_text = _balanced_parenthesized_text(body, call.end() - 1)
            if args_text is None:
                continue
            args = _split_top_level_commas(args_text)
            if len(args) < 3:
                continue
            if args[0].strip() not in {'"sh"', '"bash"'} or args[1].strip() != '"-c"':
                continue
            if _has_string_concatenation(args[2]):
                vulnerable = True
                break
        if vulnerable:
            issues.append(
                ForeignSafetyIssue(
                    function_name=name,
                    message=(
                        f"Go function `{name}` passes a dynamically concatenated command string "
                        "to a shell; possible command injection if any component is caller-controlled"
                    ),
                    confidence="medium",
                    handled_pattern="shell_command_injection_sink",
                )
            )
    return issues


def _typescript_shell_command_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source)
    import_match = re.search(
        r"import\s*\{(?P<names>[^}]*)\}\s*from\s*[\"'](?:node:)?child_process[\"']",
        clean,
        re.DOTALL,
    )
    if import_match is None or not re.search(r"\b(?:exec|execSync)\b", import_match.group("names")):
        return []
    pattern = re.compile(
        r"\b(?:execSync|exec)\s*\(\s*(?:`(?:[^`\\]|\\.)*\$\{|\"(?:[^\"\\]|\\.)*\"\s*\+|'(?:[^'\\]|\\.)*'\s*\+)",
        re.DOTALL,
    )
    issues: list[ForeignSafetyIssue] = []
    for name, body in _typescript_function_blocks(clean):
        if pattern.search(body):
            issues.append(
                ForeignSafetyIssue(
                    function_name=name,
                    message=(
                        f"TypeScript function `{name}` passes a dynamically constructed command string "
                        "to child_process exec; possible command injection if any component is caller-controlled"
                    ),
                    confidence="medium",
                    handled_pattern="shell_command_injection_sink",
                )
            )
    return issues


def _rust_shell_command_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source, single_quoted=False)
    if "std::process::Command" not in clean:
        return []
    issues: list[ForeignSafetyIssue] = []
    for name, body, _params in _rust_function_scopes(clean):
        format_vars: set[str] = set()
        for assign in re.finditer(
            r"\blet\s+(?:mut\s+)?([A-Za-z_]\w*)\s*=\s*(format!\s*\()",
            body,
            re.DOTALL,
        ):
            open_index = assign.end() - 1
            args_text = _balanced_parenthesized_text(body, open_index)
            if args_text is not None and len(_split_top_level_commas(args_text)) > 1:
                format_vars.add(assign.group(1))
        for command in re.finditer(
            r"\bCommand::new\s*\(\s*\"(?:sh|bash)\"\s*\)",
            body,
        ):
            end = len(body)
            terminator = re.search(r"\.(?:status|output|spawn)\s*\(", body[command.end() :])
            if terminator is not None:
                end = command.end() + terminator.start()
            semicolon = _semicolon_outside_double_strings(body, command.end())
            if semicolon != -1:
                end = min(end, semicolon)
            segment = body[command.end() : end]
            args = _rust_method_arg_expressions(segment)
            if '"-c"' not in args:
                continue
            shell_index = args.index('"-c"')
            if shell_index + 1 >= len(args):
                continue
            for arg in args[shell_index + 1 : shell_index + 2]:
                if _format_macro_is_dynamic(arg) or arg in format_vars:
                    issues.append(
                        ForeignSafetyIssue(
                            function_name=name,
                            message=(
                                f"Rust function `{name}` passes a dynamically formatted command string "
                                "to a shell; possible command injection if any component is caller-controlled"
                            ),
                            confidence="medium",
                            handled_pattern="shell_command_injection_sink",
                        )
                    )
                    break
    return issues


def _mask_string_literal_contents(
    text: str, *, escape_backticks: bool = True, regex_literals: bool = False
) -> str:
    out = list(text)

    def previous_allows_regex(index: int) -> bool:
        pos = index - 1
        while pos >= 0 and text[pos].isspace():
            pos -= 1
        if pos < 0:
            return True
        if text[pos] in "([{:;,=!&|?+-*~^<>":
            return True
        word_end = pos + 1
        while pos >= 0 and (text[pos].isalnum() or text[pos] in {"_", "$"}):
            pos -= 1
        return text[pos + 1 : word_end] in {
            "return", "typeof", "case", "delete", "void", "in", "of", "yield", "await", "else", "do",
        }

    index = 0
    quote: str | None = None
    escaped = False
    while index < len(text):
        ch = text[index]
        if quote is None:
            if ch in {'"', "'", "`"}:
                quote = ch
                escaped = False
                index += 1
                continue
            if regex_literals and ch == "/" and previous_allows_regex(index):
                index += 1
                in_class = False
                regex_escaped = False
                while index < len(text):
                    current = text[index]
                    if current != "\n":
                        out[index] = " "
                    if regex_escaped:
                        regex_escaped = False
                    elif current == "\\":
                        regex_escaped = True
                    elif current == "[":
                        in_class = True
                    elif current == "]":
                        in_class = False
                    elif current == "/" and not in_class:
                        index += 1
                        while index < len(text) and text[index].isalpha():
                            index += 1
                        break
                    index += 1
                continue
            index += 1
            continue
        if ch == "\n":
            escaped = False
            index += 1
            continue
        out[index] = " "
        if escaped:
            escaped = False
        elif ch == "\\" and (escape_backticks or quote != "`"):
            escaped = True
        elif ch == quote:
            quote = None
        index += 1
    return "".join(out)


def _brace_scope_intervals(masked_text: str) -> list[tuple[int, int]]:
    intervals = [(-1, len(masked_text) + 1)]
    stack: list[int] = []
    for index, ch in enumerate(masked_text):
        if ch == "{":
            stack.append(index)
        elif ch == "}" and stack:
            intervals.append((stack.pop(), index))
    return intervals


def _innermost_scope(intervals: list[tuple[int, int]], position: int) -> tuple[int, int]:
    containing = [interval for interval in intervals if interval[0] <= position <= interval[1]]
    return min(containing, key=lambda interval: interval[1] - interval[0])


def _declaration_visible(
    intervals: list[tuple[int, int]], declaration: int, use: int
) -> bool:
    declaration_scope = _innermost_scope(intervals, declaration)
    use_scope = _innermost_scope(intervals, use)
    return (
        declaration_scope == use_scope
        or declaration_scope[0] <= use_scope[0] and declaration_scope[1] >= use_scope[1]
    )


def _quoted_literal_content(text: str, quote_index: int) -> tuple[str, int] | None:
    if quote_index >= len(text) or text[quote_index] not in {'"', "'", "`"}:
        return None
    quote = text[quote_index]
    escaped = False
    content: list[str] = []
    index = quote_index + 1
    while index < len(text):
        ch = text[index]
        if escaped:
            content.append(ch)
            escaped = False
        elif ch == "\\" and quote != "`":
            escaped = True
        elif ch == quote:
            return "".join(content), index + 1
        else:
            content.append(ch)
        index += 1
    return None


def _double_quoted_literals(line: str) -> list[str]:
    literals: list[str] = []
    index = 0
    while index < len(line):
        if line[index] not in {'"', "`"}:
            index += 1
            continue
        parsed = _quoted_literal_content(line, index)
        if parsed is None:
            break
        literals.append(parsed[0])
        index = parsed[1]
    return literals


def _go_weak_hash_issues(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source, single_quoted=False)
    masked = _mask_string_literal_contents(clean, escape_backticks=False)
    imported: set[str] = set()
    in_import_block = False
    for clean_line, masked_line in zip(clean.splitlines(), masked.splitlines()):
        scan_line = False
        if in_import_block:
            if ")" in masked_line:
                in_import_block = False
            else:
                scan_line = True
        elif re.match(r"\s*import\s*\(\s*$", masked_line):
            in_import_block = True
        elif re.match(r"\s*import\s+", masked_line):
            scan_line = True
        if scan_line:
            for literal in _double_quoted_literals(clean_line):
                if literal in {"crypto/md5", "crypto/sha1"}:
                    imported.add(literal.removeprefix("crypto/"))
    if not imported:
        return []
    issues: list[ForeignSafetyIssue] = []
    for name, params, _ret, body in _go_function_declarations(clean):
        body_masked = _mask_string_literal_contents(body, escape_backticks=False)
        intervals = _brace_scope_intervals(body_masked)
        found_weak_hash = False
        for algorithm in sorted(imported):
            declaration_pattern = re.compile(rf"\b(?:var\s+{algorithm}\b|{algorithm}\s*:=)")
            parameter_shadowed = re.search(
                rf"(?:^|,)\s*{algorithm}\s+(?:[\w*\[\]]|\.\.\.)", params
            ) is not None
            for match in re.finditer(rf"(?<![\w.]){algorithm}\.(?:Sum|New)\s*\(", body_masked):
                shadowed = parameter_shadowed or any(
                    declaration.end() <= match.start()
                    and _declaration_visible(intervals, declaration.start(), match.start())
                    for declaration in declaration_pattern.finditer(body_masked)
                )
                if shadowed:
                    continue
                issues.append(
                    ForeignSafetyIssue(
                        function_name=name,
                        message=(
                            f"Go function `{name}` uses weak cryptographic hash {algorithm.upper()} "
                            "for security-sensitive digest construction; possible weak-crypto evidence"
                        ),
                        confidence="medium",
                        handled_pattern="weak_cryptographic_hash_evidence",
                    )
                )
                found_weak_hash = True
                break
            if found_weak_hash:
                break
    return issues


def _typescript_crypto_create_hash_imported(clean: str, masked: str) -> bool:
    import_pattern = re.compile(
        r"\bimport\s*\{(?P<names>[^}]*)\}\s*from\s*(?P<quote>[\"'])",
        re.DOTALL,
    )
    for match in import_pattern.finditer(masked):
        if not re.search(r"\bcreateHash\b", match.group("names")):
            continue
        parsed = _quoted_literal_content(clean, match.start("quote"))
        if parsed is not None and parsed[0] in {"crypto", "node:crypto"}:
            return True
    return False


def _typescript_create_hash_algorithm(body: str, masked_body: str) -> str | None:
    call_pattern = re.compile(r"(?<![\w$.])createHash\s*\(\s*(?P<quote>[\"'])")
    intervals = _brace_scope_intervals(masked_body)
    declaration_pattern = re.compile(r"\b(?:const|let|var|function)\s+createHash\b")
    for match in call_pattern.finditer(masked_body):
        if any(
            declaration.end() <= match.start()
            and _declaration_visible(intervals, declaration.start(), match.start())
            for declaration in declaration_pattern.finditer(masked_body)
        ):
            continue
        parsed = _quoted_literal_content(body, match.start("quote"))
        if parsed is None:
            continue
        algorithm, end = parsed
        if algorithm.lower() in {"md5", "sha1"} and body[end:].lstrip().startswith(")"):
            return algorithm.upper()
    return None


def _typescript_weak_hash_issues_fallback(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source)
    masked = _mask_string_literal_contents(clean, regex_literals=True)
    if not _typescript_crypto_create_hash_imported(clean, masked):
        return []
    issues: list[ForeignSafetyIssue] = []
    for name, body in _typescript_function_blocks(clean):
        algorithm = _typescript_create_hash_algorithm(body, _mask_string_literal_contents(body, regex_literals=True))
        if algorithm is None:
            continue
        issues.append(
            ForeignSafetyIssue(
                function_name=name,
                message=(
                    f"TypeScript function `{name}` uses weak cryptographic hash {algorithm} "
                    "for security-sensitive digest construction; possible weak-crypto evidence"
                ),
                confidence="medium",
                handled_pattern="weak_cryptographic_hash_evidence",
            )
        )
    return issues


def _typescript_weak_hash_issues_tree_sitter(source: str) -> list[ForeignSafetyIssue] | None:
    tree, source_bytes = tree_sitter_extract.parse(source, "typescript")
    if tree is None or source_bytes is None:
        return None

    def text(node) -> str:
        return source_bytes[node.start_byte : node.end_byte].decode(errors="replace")

    def walk(node):
        stack = [node]
        while stack:
            current = stack.pop()
            yield current
            stack.extend(reversed(current.children))

    imported = False
    for node in walk(tree.root_node):
        if node.type != "import_statement":
            continue
        node_text = text(node)
        if not re.search(r"\bcreateHash\b", node_text):
            continue
        for child in walk(node):
            if child.type == "string_fragment" and text(child) in {"crypto", "node:crypto"}:
                imported = True
                break
        if imported:
            break
    if not imported:
        return []

    def containing_function(call_node) -> tuple[str, int] | None:
        current = call_node.parent
        while current is not None:
            if current.type in {
                "arrow_function",
                "function",
                "function_declaration",
                "function_expression",
                "generator_function",
                "generator_function_declaration",
                "method_definition",
            }:
                name_node = current.child_by_field_name("name")
                if name_node is not None:
                    return text(name_node), current.start_byte
                parent = current.parent
                if current.type in {"arrow_function", "function_expression"} and parent is not None and parent.type == "variable_declarator":
                    declarator_name = parent.child_by_field_name("name")
                    if declarator_name is not None:
                        return text(declarator_name), current.start_byte
                current = current.parent
                continue
            current = current.parent
        return None

    def nearest_lexical_scope(node):
        current = node
        while current is not None:
            if current.type in {"statement_block", "program", "arrow_function", "function", "function_declaration", "function_expression", "generator_function", "generator_function_declaration", "method_definition"}:
                return current
            current = current.parent
        return tree.root_node

    def scope_is_ancestor(scope, descendant_scope) -> bool:
        current = descendant_scope
        while current is not None:
            if current == scope:
                return True
            current = current.parent
        return False

    declarations = []
    for node in walk(tree.root_node):
        if node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            if name_node is not None and text(name_node) == "createHash":
                declarations.append(node)
        elif node.type == "function_declaration":
            name_node = node.child_by_field_name("name")
            if name_node is not None and text(name_node) == "createHash":
                declarations.append(node)
        elif node.type in {"required_parameter", "optional_parameter"}:
            identifier = next((child for child in node.children if child.type == "identifier"), None)
            if identifier is not None and text(identifier) == "createHash":
                declarations.append(node)

    issues: list[ForeignSafetyIssue] = []
    reported: set[tuple[str, int]] = set()
    for node in walk(tree.root_node):
        if node.type != "call_expression":
            continue
        function_node = node.child_by_field_name("function")
        if function_node is None or function_node.type != "identifier" or text(function_node) != "createHash":
            continue
        arguments = node.child_by_field_name("arguments")
        if arguments is None or not arguments.named_children:
            continue
        first = arguments.named_children[0]
        if first.type != "string":
            continue
        fragments = [child for child in first.children if child.type == "string_fragment"]
        if len(fragments) != 1:
            continue
        algorithm = text(fragments[0]).upper()
        if algorithm not in {"MD5", "SHA1"}:
            continue
        call_scope = nearest_lexical_scope(node)
        shadowed = False
        for declaration in declarations:
            if declaration.end_byte > node.start_byte:
                continue
            declaration_scope = nearest_lexical_scope(declaration.parent or declaration)
            if declaration_scope == call_scope or scope_is_ancestor(declaration_scope, call_scope):
                shadowed = True
                break
        if shadowed:
            continue
        containing = containing_function(node)
        if containing is None or containing in reported:
            continue
        function_name, _function_start = containing
        reported.add(containing)
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"TypeScript function `{function_name}` uses weak cryptographic hash {algorithm} "
                    "for security-sensitive digest construction; possible weak-crypto evidence"
                ),
                confidence="medium",
                handled_pattern="weak_cryptographic_hash_evidence",
            )
        )
    return issues


def _typescript_weak_hash_issues(source: str) -> list[ForeignSafetyIssue]:
    tree_sitter_issues = _typescript_weak_hash_issues_tree_sitter(source)
    if tree_sitter_issues is not None:
        return tree_sitter_issues
    return _typescript_weak_hash_issues_fallback(source)


def _python_sql_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    sql_keyword = re.compile(r"\b(?:select|insert|update|delete|where)\b", re.IGNORECASE)
    execute_methods = {"execute", "executemany", "executescript"}

    def static_sql_text(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(
                value.value
                for value in node.values
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return static_sql_text(node.left) + static_sql_text(node.right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return static_sql_text(node.left)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
        ):
            return static_sql_text(node.func.value)
        return ""

    def expression_is_dynamic(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return False
        if isinstance(node, ast.JoinedStr):
            return any(isinstance(value, ast.FormattedValue) for value in node.values)
        if isinstance(node, (ast.Tuple, ast.List)):
            return any(expression_is_dynamic(elt) for elt in node.elts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return expression_is_dynamic(node.right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return expression_is_dynamic(node.left) or expression_is_dynamic(node.right)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
        ):
            return any(expression_is_dynamic(arg) for arg in node.args) or any(
                expression_is_dynamic(keyword.value) for keyword in node.keywords
            )
        return isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Call, ast.IfExp))

    def dynamic_sql_expression(node: ast.AST) -> bool:
        return bool(sql_keyword.search(static_sql_text(node))) and expression_is_dynamic(node)

    issues: list[ForeignSafetyIssue] = []
    function_stack: list[tuple[str, int]] = []

    def block_definitely_exits(statements: list[ast.stmt]) -> bool:
        if not statements:
            return False
        last = statements[-1]
        if isinstance(last, (ast.Return, ast.Raise)):
            return True
        return (
            isinstance(last, ast.If)
            and bool(last.orelse)
            and block_definitely_exits(last.body)
            and block_definitely_exits(last.orelse)
        )

    class SqlConstructionVisitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.state: dict[tuple[int, str], bool] = {}
            self.return_state: dict[tuple[int, str], bool] = {}
            self.exception_state: dict[tuple[int, str], bool] = {}
            self.terminal = False

        def merge_abrupt(self, state: dict[tuple[int, str], bool], target: dict[tuple[int, str], bool]) -> None:
            for key, dynamic in state.items():
                target[key] = target.get(key, False) or dynamic

        def run_block(
            self,
            statements: list[ast.stmt],
            initial_state: dict[tuple[int, str], bool],
        ) -> tuple[dict[tuple[int, str], bool], dict[tuple[int, str], bool], dict[tuple[int, str], bool], bool]:
            outer_state = self.state
            outer_return = self.return_state
            outer_exception = self.exception_state
            outer_terminal = self.terminal
            self.state = dict(initial_state)
            self.return_state = {}
            self.exception_state = {}
            self.terminal = False
            for statement in statements:
                if self.terminal:
                    break
                self.visit(statement)
            result = (dict(self.state), dict(self.return_state), dict(self.exception_state), self.terminal)
            self.state = outer_state
            self.return_state = outer_return
            self.exception_state = outer_exception
            self.terminal = outer_terminal
            return result

        @staticmethod
        def union_states(*states: dict[tuple[int, str], bool]) -> dict[tuple[int, str], bool]:
            keys = set().union(*(state.keys() for state in states)) if states else set()
            return {key: any(state.get(key, False) for state in states) for key in keys}

        def record_assignment(self, target: ast.AST, value: ast.AST) -> None:
            if not function_stack or not isinstance(target, ast.Name):
                return
            _name, scope = function_stack[-1]
            self.state[(scope, target.id)] = dynamic_sql_expression(value)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            function_stack.append((node.name, id(node)))
            outer_terminal = self.terminal
            self.terminal = False
            for statement in node.body:
                if self.terminal:
                    break
                self.visit(statement)
            self.terminal = outer_terminal
            function_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            function_stack.append((node.name, id(node)))
            outer_terminal = self.terminal
            self.terminal = False
            for statement in node.body:
                if self.terminal:
                    break
                self.visit(statement)
            self.terminal = outer_terminal
            function_stack.pop()

        def visit_Assign(self, node: ast.Assign) -> None:
            self.visit(node.value)
            if len(node.targets) == 1:
                self.record_assignment(node.targets[0], node.value)
            for target in node.targets:
                self.visit(target)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            if node.value is not None:
                self.visit(node.value)
                self.record_assignment(node.target, node.value)
            self.visit(node.target)
            self.visit(node.annotation)

        def visit_Return(self, node: ast.Return) -> None:
            if node.value is not None:
                self.visit(node.value)
            self.merge_abrupt(self.state, self.return_state)
            self.terminal = True

        def visit_Raise(self, node: ast.Raise) -> None:
            if node.exc is not None:
                self.visit(node.exc)
            if node.cause is not None:
                self.visit(node.cause)
            self.merge_abrupt(self.state, self.exception_state)
            self.terminal = True

        def visit_If(self, node: ast.If) -> None:
            self.visit(node.test)
            before = dict(self.state)
            body_state, body_return, body_exception, body_terminal = self.run_block(node.body, before)
            if node.orelse:
                else_state, else_return, else_exception, else_terminal = self.run_block(node.orelse, before)
            else:
                else_state, else_return, else_exception, else_terminal = dict(before), {}, {}, False
            self.merge_abrupt(body_return, self.return_state)
            self.merge_abrupt(else_return, self.return_state)
            self.merge_abrupt(body_exception, self.exception_state)
            self.merge_abrupt(else_exception, self.exception_state)

            continuations = []
            if not body_terminal:
                continuations.append(body_state)
            if not else_terminal:
                continuations.append(else_state)
            if continuations:
                self.state = self.union_states(*continuations)
                self.terminal = False
            else:
                self.state = dict(before)
                self.terminal = True

        def visit_Try(self, node: ast.Try) -> None:
            before = dict(self.state)
            body_state, body_return, body_exception, body_terminal = self.run_block(node.body, before)
            self.merge_abrupt(body_return, self.return_state)

            normal_states: list[dict[tuple[int, str], bool]] = []
            return_states = [body_return]
            exception_states: list[dict[tuple[int, str], bool]] = []

            if not body_terminal:
                if node.orelse:
                    else_state, else_return, else_exception, else_terminal = self.run_block(node.orelse, body_state)
                    if not else_terminal:
                        normal_states.append(else_state)
                    return_states.append(else_return)
                    exception_states.append(else_exception)
                else:
                    normal_states.append(body_state)

            catches_all = any(
                handler.type is None
                or (isinstance(handler.type, ast.Name) and handler.type.id in {"Exception", "BaseException"})
                for handler in node.handlers
            )
            handler_input = self.union_states(body_exception) if body_exception else {}
            for handler in node.handlers:
                if handler.type is not None:
                    self.visit(handler.type)
                if handler_input:
                    handler_state, handler_return, handler_exception, handler_terminal = self.run_block(handler.body, handler_input)
                    if not handler_terminal:
                        normal_states.append(handler_state)
                    return_states.append(handler_return)
                    exception_states.append(handler_exception)
            if not catches_all:
                exception_states.append(body_exception)

            for state in return_states:
                self.merge_abrupt(state, self.return_state)
            for state in exception_states:
                self.merge_abrupt(state, self.exception_state)

            normal_input = self.union_states(*normal_states) if normal_states else {}
            pre_final_states = [*normal_states, *return_states, *exception_states]
            if node.finalbody and pre_final_states:
                final_input = self.union_states(*pre_final_states)
                self.run_block(node.finalbody, final_input)
                if normal_states:
                    normal_state, normal_return, normal_exception, normal_terminal = self.run_block(node.finalbody, normal_input)
                    self.merge_abrupt(normal_return, self.return_state)
                    self.merge_abrupt(normal_exception, self.exception_state)
                    self.state = normal_state if not normal_terminal else {}
                    self.terminal = normal_terminal and not normal_states
                else:
                    self.state = {}
                    self.terminal = True
            elif normal_states:
                self.state = normal_input
                self.terminal = False
            else:
                self.state = {}
                self.terminal = bool(return_states or exception_states)

        def visit_Call(self, node: ast.Call) -> None:
            if (
                function_stack
                and node.args
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in execute_methods
            ):
                function_name, scope = function_stack[-1]
                query = node.args[0]
                dynamic = dynamic_sql_expression(query)
                if not dynamic and isinstance(query, ast.Name):
                    dynamic = self.state.get((scope, query.id), False)
                if dynamic:
                    issues.append(
                        ForeignSafetyIssue(
                            function_name=function_name,
                            message=(
                                f"Python function `{function_name}` passes dynamically constructed SQL "
                                "to a database execute method; possible SQL injection if any component is caller-controlled"
                            ),
                            line=node.lineno,
                            confidence="medium",
                            handled_pattern="sql_injection_construction_sink",
                        )
                    )
            self.generic_visit(node)

    SqlConstructionVisitor().visit(tree)
    return issues


_HTML_TAG_RE = re.compile(r"</?\s*[A-Za-z][^<>]*>")


def _scan_html_context_char(ch: str, in_tag: bool, quote: str | None) -> tuple[bool, str | None]:
    if in_tag:
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
        elif ch == ">":
            in_tag = False
    return in_tag, quote


def _html_context_after(text: str, in_tag: bool, quote: str | None) -> tuple[bool, str | None]:
    index = 0
    while index < len(text):
        ch = text[index]
        if not in_tag and ch == "<" and index + 1 < len(text) and (
            text[index + 1].isalpha() or text[index + 1] in {"/", "!"}
        ):
            in_tag = True
            quote = None
        else:
            in_tag, quote = _scan_html_context_char(ch, in_tag, quote)
        index += 1
    return in_tag, quote


def _python_html_escape_expression(node: ast.AST, direct_escape_names: set[str] | None = None) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        trusted = {"escape_html", "html_escape", "escapeHtml"} | (direct_escape_names or set())
        return node.func.id in trusted
    if isinstance(node.func, ast.Attribute):
        if node.func.attr == "escape":
            return isinstance(node.func.value, ast.Name) and node.func.value.id in {"html", "markupsafe"}
        return node.func.attr in {"escape_html", "html_escape", "escapeHtml"}
    return False


def _python_html_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    direct_escape_names = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in {"html", "markupsafe"}
        for alias in node.names
        if alias.name == "escape"
    }
    issues: list[ForeignSafetyIssue] = []
    function_stack: list[tuple[str, int]] = []
    reported: set[int] = set()
    assigned_names: dict[int, set[str]] = {}

    class HtmlConstructionVisitor(ast.NodeVisitor):
        def shadowed_escape_params(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
            positional = [*node.args.posonlyargs, *node.args.args]
            default_by_param = {
                param.arg: default
                for param, default in zip(positional[len(positional) - len(node.args.defaults) :], node.args.defaults)
            }
            default_by_param.update(
                {
                    param.arg: default
                    for param, default in zip(node.args.kwonlyargs, node.args.kw_defaults)
                    if default is not None
                }
            )
            shadowed = []
            for param in [*positional, *node.args.kwonlyargs]:
                if param.arg not in direct_escape_names:
                    continue
                default = default_by_param.get(param.arg)
                inherits_imported_escape = isinstance(default, ast.Name) and default.id == param.arg
                if not inherits_imported_escape:
                    shadowed.append(param.arg)
            return shadowed

        def visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            function_stack.append((node.name, id(node)))
            shadowed = self.shadowed_escape_params(node)
            for name in shadowed:
                direct_escape_names.remove(name)
            self.generic_visit(node)
            direct_escape_names.update(shadowed)
            function_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.visit_function(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.visit_function(node)

        def visit_Assign(self, node: ast.Assign) -> None:
            if function_stack:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assigned_names.setdefault(function_stack[-1][1], set()).add(target.id)
            self.generic_visit(node)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            if function_stack and isinstance(node.target, ast.Name):
                assigned_names.setdefault(function_stack[-1][1], set()).add(node.target.id)
            self.generic_visit(node)

        def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
            if function_stack and function_stack[-1][1] not in reported:
                static_text = "".join(
                    value.value
                    for value in node.values
                    if isinstance(value, ast.Constant) and isinstance(value.value, str)
                )
                if _HTML_TAG_RE.search(static_text):
                    in_tag = False
                    quote: str | None = None
                    vulnerable: ast.FormattedValue | None = None
                    for value in node.values:
                        if isinstance(value, ast.Constant) and isinstance(value.value, str):
                            in_tag, quote = _html_context_after(value.value, in_tag, quote)
                        elif isinstance(value, ast.FormattedValue):
                            assigned = assigned_names.get(function_stack[-1][1], set())
                            assigned_html = isinstance(value.value, ast.Name) and value.value.id in assigned
                            if not in_tag and not assigned_html and not _python_html_escape_expression(value.value, direct_escape_names):
                                vulnerable = value
                                break
                    if vulnerable is not None:
                        function_name = function_stack[-1][0]
                        issues.append(
                            ForeignSafetyIssue(
                                function_name=function_name,
                                message=(
                                    f"Python function `{function_name}` interpolates unescaped dynamic data "
                                    "into HTML text; possible XSS if the data is caller-controlled"
                                ),
                                line=vulnerable.lineno,
                                confidence="medium",
                                handled_pattern="html_text_injection_sink",
                            )
                        )
                        reported.add(function_stack[-1][1])
            self.generic_visit(node)

    HtmlConstructionVisitor().visit(tree)
    return issues


def _brace_expression_end(text: str, opening_brace: int) -> int | None:
    depth = 0
    quote: str | None = None
    escaped = False
    index = opening_brace
    while index < len(text):
        ch = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in {'"', "'", "`"}:
            if ch == "`":
                return None
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _typescript_template_parts(text: str) -> list[list[tuple[str, str]]]:
    templates: list[list[tuple[str, str]]] = []
    index = 0
    while index < len(text):
        if text[index] != "`":
            index += 1
            continue
        parts: list[tuple[str, str]] = []
        start = index + 1
        cursor = start
        valid = False
        while cursor < len(text):
            ch = text[cursor]
            if ch == "\\":
                cursor += 2
                continue
            if ch == "`":
                parts.append(("static", text[start:cursor]))
                valid = True
                index = cursor + 1
                break
            if ch == "$" and cursor + 1 < len(text) and text[cursor + 1] == "{":
                end = _brace_expression_end(text, cursor + 1)
                if end is None:
                    break
                parts.append(("static", text[start:cursor]))
                parts.append(("expr", text[cursor + 2 : end]))
                cursor = end + 1
                start = cursor
                continue
            cursor += 1
        if valid:
            templates.append(parts)
        else:
            index += 1
    return templates


def _expression_is_single_call(expression: str, callee_pattern: str) -> bool:
    stripped = expression.strip()
    match = re.match(rf"(?:{callee_pattern})\s*\(", stripped)
    if match is None:
        return False
    open_index = match.end() - 1
    content = _balanced_parenthesized_text(stripped, open_index)
    if content is None:
        return False
    end_index = open_index + len(content) + 2
    return end_index == len(stripped)


def _typescript_html_escape_expression(expression: str, body: str) -> bool:
    if _expression_is_single_call(expression, r"(?:escapeHtml|escapeHTML|htmlEscape|escape)"):
        return True
    join = re.search(r"\b(?P<base>[A-Za-z_$][\w$]*)\.join\s*\(", expression)
    if join is not None:
        base = re.escape(join.group("base"))
        assignment = re.search(rf"\b(?:const|let|var)\s+{base}(?:\s*:[^=;]+)?\s*=\s*[^;\n]*\.map\s*\(", body)
        if assignment is None:
            return False
        callback = _balanced_parenthesized_text(body, assignment.end() - 1)
        return callback is not None and _HTML_TAG_RE.search(callback) is not None
    return False


def _typescript_html_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source)
    issues: list[ForeignSafetyIssue] = []
    for name, body in _typescript_function_blocks(clean):
        vulnerable = False
        for parts in _typescript_template_parts(body):
            static_text = "".join(value for kind, value in parts if kind == "static")
            if not _HTML_TAG_RE.search(static_text):
                continue
            in_tag = False
            quote: str | None = None
            for kind, value in parts:
                if kind == "static":
                    in_tag, quote = _html_context_after(value, in_tag, quote)
                elif not in_tag and not _typescript_html_escape_expression(value, body):
                    vulnerable = True
                    break
            if vulnerable:
                break
        if vulnerable:
            issues.append(
                ForeignSafetyIssue(
                    function_name=name,
                    message=(
                        f"TypeScript function `{name}` interpolates unescaped dynamic data "
                        "into HTML text; possible XSS if the data is caller-controlled"
                    ),
                    confidence="medium",
                    handled_pattern="html_text_injection_sink",
                )
            )
    return issues


def _go_html_escape_expression(expression: str) -> bool:
    return _expression_is_single_call(expression, r"(?:html\.EscapeString|template\.HTMLEscapeString)")


def _go_html_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source, single_quoted=False)
    issues: list[ForeignSafetyIssue] = []
    for name, body in _go_function_blocks(clean):
        vulnerable = False
        for match in re.finditer(r"\bfmt\.Fprintf\s*\(", body):
            open_index = match.end() - 1
            args_text = _balanced_parenthesized_text(body, open_index)
            if args_text is None:
                continue
            args = _split_top_level_commas(args_text)
            if len(args) < 3:
                continue
            try:
                format_text = json.loads(args[1].strip())
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(format_text, str) or not _HTML_TAG_RE.search(format_text):
                continue
            in_tag = False
            quote: str | None = None
            arg_index = 2
            index = 0
            while index < len(format_text):
                if format_text[index] == "%":
                    if index + 1 < len(format_text) and format_text[index + 1] == "%":
                        index += 2
                        continue
                    verb = re.match(r"%(\[(?P<explicit>\d+)\])?[#0\- +]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[bcdoOqxXUeEfFgGspvwTt]", format_text[index:])
                    if verb is not None:
                        directive = verb.group(0)
                        explicit = verb.group("explicit")
                        if explicit is not None and "*" in directive:
                            argument_index = int(explicit) + 2
                            next_index = argument_index + 1
                        elif explicit is not None:
                            argument_index = int(explicit) + 1
                            next_index = int(explicit) + 2
                        else:
                            arg_index += directive.count("*")
                            argument_index = arg_index
                            next_index = arg_index + 1
                        if argument_index < len(args):
                            argument = args[argument_index].strip()
                            constant = re.fullmatch(r"(?:\"(?:\\.|[^\"\\])*\"|\d+(?:\.\d+)?)", argument) is not None
                            string_like = directive[-1] in {"s", "v", "q"}
                            if string_like and not in_tag and not constant and not _go_html_escape_expression(argument):
                                vulnerable = True
                                break
                        arg_index = next_index
                        index += len(verb.group(0))
                        continue
                ch = format_text[index]
                if not in_tag and ch == "<" and index + 1 < len(format_text) and (
                    format_text[index + 1].isalpha() or format_text[index + 1] in {"/", "!"}
                ):
                    in_tag = True
                    quote = None
                else:
                    in_tag, quote = _scan_html_context_char(ch, in_tag, quote)
                index += 1
            if vulnerable:
                break
        if vulnerable:
            issues.append(
                ForeignSafetyIssue(
                    function_name=name,
                    message=(
                        f"Go function `{name}` writes unescaped dynamic data into HTML text; "
                        "possible XSS if the data is caller-controlled"
                    ),
                    confidence="medium",
                    handled_pattern="html_text_injection_sink",
                )
            )
    return issues


def _rust_html_escape_expression(expression: str) -> bool:
    return _expression_is_single_call(expression, r"(?:[A-Za-z_][A-Za-z0-9_]*::)*(?!unescape)[A-Za-z_][A-Za-z0-9_]*escape[A-Za-z0-9_]*")


def _rust_html_injection_issues(source: str) -> list[ForeignSafetyIssue]:
    clean = _strip_comments_preserve_strings(source)
    issues: list[ForeignSafetyIssue] = []
    for name, body in _rust_function_blocks(clean):
        vulnerable = False
        for match in re.finditer(r"\bformat!\s*\(", body):
            open_index = match.end() - 1
            args_text = _balanced_parenthesized_text(body, open_index)
            if args_text is None:
                continue
            args = _split_top_level_commas(args_text)
            if not args:
                continue
            try:
                format_text = json.loads(args[0].strip())
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(format_text, str) or not _HTML_TAG_RE.search(format_text):
                continue
            in_tag = False
            quote: str | None = None
            positional = 1
            index = 0
            while index < len(format_text):
                if format_text.startswith("{{", index) or format_text.startswith("}}", index):
                    index += 2
                    continue
                if format_text[index] == "{":
                    end = format_text.find("}", index + 1)
                    if end == -1:
                        break
                    placeholder = format_text[index + 1 : end]
                    expression: str | None = None
                    if re.fullmatch(r"[A-Za-z_]\w*", placeholder):
                        ident = placeholder
                        if not (ident.isupper() or "_" in ident and ident.upper() == ident):
                            expression = ident
                    elif placeholder == "":
                        if positional < len(args):
                            expression = args[positional].strip()
                        positional += 1
                    if (
                        expression is not None
                        and not in_tag
                        and not re.fullmatch(r"\"(?:\\.|[^\"\\])*\"|\d+(?:\.\d+)?", expression)
                        and not _rust_html_escape_expression(expression)
                    ):
                        vulnerable = True
                        break
                    index = end + 1
                    continue
                ch = format_text[index]
                if not in_tag and ch == "<" and index + 1 < len(format_text) and (
                    format_text[index + 1].isalpha() or format_text[index + 1] in {"/", "!"}
                ):
                    in_tag = True
                    quote = None
                else:
                    in_tag, quote = _scan_html_context_char(ch, in_tag, quote)
                index += 1
            if vulnerable:
                break
        if vulnerable:
            issues.append(
                ForeignSafetyIssue(
                    function_name=name,
                    message=(
                        f"Rust function `{name}` formats unescaped dynamic data into HTML text; "
                        "possible XSS if the data is caller-controlled"
                    ),
                    confidence="medium",
                    handled_pattern="html_text_injection_sink",
                )
            )
    return issues


def _split_index_issues(source: str, language: str) -> list[ForeignSafetyIssue]:
    if language == "python":
        return _python_split_index_issues(source)
    if language == "go":
        return _go_split_index_issues(source)
    if language == "rust":
        return _rust_split_index_issues(source)
    return []


def _detect_safety_issues(
    source: str, language: str, source_file: str | None = None
) -> list[ForeignSafetyIssue]:
    if _is_generated_source(source):
        return []
    normalized = _normalize_language(language)
    original_source = source
    if normalized == "rust":
        # Function boundaries come from tree-sitter (or the regex fallback,
        # which strips literals/comments itself); ``_detect_block_safety_issues``
        # re-strips each body before the regex safety heuristics run. Declared
        # ``const`` values are collected so a non-zero constant divisor/index is
        # not modeled as a free integer (#296, generalized across languages).
        scopes = _rust_function_scopes(source)
        blocks = [(name, body) for name, body, _ in scopes]
        rust_constants = semantic_safety.collect_declared_constants(source, "rust")
        stripped_source = _strip_go_rust_literals_and_comments(source)
        declared_constant_names = re.findall(
            r"\b(?:const|static)\s+(?:mut\s+)?([A-Za-z_]\w*)\s*:",
            stripped_source,
        )
        constant_counts = {
            name: declared_constant_names.count(name)
            for name in set(declared_constant_names)
        }
        duplicate_constants = {
            name for name, count in constant_counts.items() if count > 1
        }
        rust_constants = {
            name: value
            for name, value in rust_constants.items()
            if name not in duplicate_constants
        }
        per_function_types: dict[int, dict[str, str]] = {}
        per_function_raw_types: dict[int, dict[str, str]] = {}
        per_function_lengths: dict[int, dict[str, int]] = {}
        for block_idx, (block_name, block_body, params_text) in enumerate(scopes):
            param_types, param_lengths, raw_types = _rust_param_info(
                params_text, rust_constants
            )
            if param_types:
                per_function_types[block_idx] = param_types
            if raw_types:
                per_function_raw_types[block_idx] = raw_types
            scoped_lengths = {
                key: value
                for key, value in param_lengths.items()
                if not re.search(
                    rf"\blet\s+(?:mut\s+)?{re.escape(key[4:-1])}\b",
                    block_body,
                )
            }
            if scoped_lengths:
                per_function_lengths[block_idx] = scoped_lengths
        issues = _detect_block_safety_issues(
            source,
            blocks,
            "Rust",
            known_constants=rust_constants,
            per_function_lengths=per_function_lengths,
            per_function_param_types=per_function_types,
            per_function_raw_param_types=per_function_raw_types,
        )
        # Suppress false positives for ``(param - N) as usize`` indexing into
        # ``const`` arrays (e.g. ``LAST_DAYS[(month - 1) as usize]``).  The tool
        # lacks the caller range contract, so the cast is unprovable.
        filtered = [
            issue
            for issue in issues
            if not _is_rust_usize_cast_array_issue(issue, source, blocks)
        ]
        filtered.extend(_rust_shell_command_injection_issues(source))
        filtered.extend(_rust_html_injection_issues(source))
        return _with_hardcoded_secret_issues(filtered, original_source, normalized)
    if normalized == "typescript":
        blocks = _typescript_function_blocks(source)
        nullable_params = _typescript_nullable_param_names(source)
        issues = _detect_block_safety_issues(
            source,
            blocks,
            "TypeScript",
            known_constants=semantic_safety.collect_declared_constants(
                source, "typescript"
            ),
            nullable_params=nullable_params,
        )
        issues.extend(_typescript_shell_command_injection_issues(source))
        issues.extend(_typescript_weak_hash_issues(source))
        issues.extend(_typescript_html_injection_issues(source))
        return _with_hardcoded_secret_issues(issues, original_source, normalized)
    if normalized == "go":
        if (
            _is_go_compiler_test(source)
            or _is_go_experimental(source)
            or _is_go_test_helper(source)
            or _is_go_build_ignore(source)
            or (source_file is not None and source_file.endswith("_test.go"))
            or (
                source_file is not None
                and re.search(r"(?:^|[/\\])go[/\\]test[/\\]", source_file) is not None
            )
            or (
                source_file is not None
                and re.search(r"(?:^|[/\\])testdata[/\\]", source_file) is not None
            )
        ):
            return []
        package_source = _go_package_source(source, source_file)
        known_constants = _go_declared_constants(package_source)
        known_constants.update(_go_imported_package_constants(source, source_file))
        stripped_source = _strip_go_rust_literals_and_comments(source)
        issues = _detect_go_safety_issues(stripped_source, known_constants=known_constants, original_source=original_source, source_file=source_file)
        issues.extend(_go_shell_command_injection_issues(source))
        issues.extend(_go_weak_hash_issues(source))
        issues.extend(_go_html_injection_issues(source))
        return _with_hardcoded_secret_issues(issues, original_source, normalized)
    if normalized == "python":
        issues = _detect_python_safety_issues(source)
        issues.extend(_python_shell_command_injection_issues(source))
        issues.extend(_python_sql_injection_issues(source))
        issues.extend(_python_html_injection_issues(source))
        return _with_hardcoded_secret_issues(issues, original_source, normalized)
    if normalized == "solidity":
        mapping_names = _solidity_mapping_names(source)
        solidity_constants = _solidity_declared_constants(
            source, source_file=source_file
        )
        solidity_scopes = _solidity_function_scopes(source)
        issues = _detect_block_safety_issues(
            source,
            [(name, body) for name, body, _params, _attrs in solidity_scopes],
            "Solidity",
            known_constants=solidity_constants,
            mapping_names=mapping_names,
            guaranteed_nonzero=_solidity_guaranteed_nonzero_params(source),
            per_function_lengths=_solidity_fixed_array_lengths(
                solidity_scopes, solidity_constants
            ),
            per_function_locals=_solidity_function_local_identifiers(
                solidity_scopes
            ),
            per_function_param_types={
                block_idx: _solidity_params(params)
                for block_idx, (_name, _body, params, _attrs) in enumerate(solidity_scopes)
            },
            per_function_raw_param_types={
                block_idx: _solidity_params(params, normalize=False)
                for block_idx, (_name, _body, params, _attrs) in enumerate(solidity_scopes)
            },
        )
        issues.extend(_detect_solidity_contract_issues(source, source_file=source_file))
        return issues
    return []


def _solidity_mapping_names(source: str) -> set[str]:
    """Return the set of state-variable names declared as Solidity ``mapping`` types.

    Mapping key access is always safe (a missing key returns the type's zero
    value), so bounds contracts on mapping indices are false positives.
    """
    names: set[str] = set()
    # ``mapping(KeyType => ValueType) visibility name;`` possibly with nested
    # single-level parentheses inside the value type.
    pattern = re.compile(
        r"\bmapping\s*\((?:[^()]|\([^()]*\))*\)\s*(?:[A-Za-z_][\w]*\s+)*([A-Za-z_][\w]*)\s*[;=]",
        re.DOTALL,
    )
    for match in pattern.finditer(source):
        names.add(match.group(1))
    return names


def _evaluate_solidity_constant_expression(expr: str, constants: dict[str, int]) -> int | None:
    """Safely evaluate a Solidity constant arithmetic expression.

    Supports ``+``, ``-``, ``*``, ``/``, ``**``, parentheses, integer literals
    (decimal/hex/binary/octal), and references to already-known constants.
    """
    expr = expr.strip()
    if not expr:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _eval(node: ast.AST) -> int | None:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, int):
                return node.value
            return None
        if isinstance(node, ast.Name):
            return constants.get(node.id)
        if isinstance(node, ast.BinOp):
            left = _eval(node.left)
            right = _eval(node.right)
            if left is None or right is None:
                return None
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if right == 0:
                    return None
                return left // right
            if isinstance(node.op, ast.FloorDiv):
                if right == 0:
                    return None
                return left // right
            if isinstance(node.op, ast.Pow):
                if right < 0 or right > 1024:
                    return None
                result = left ** right
                return result if isinstance(result, int) else None
            return None
        if isinstance(node, ast.UnaryOp):
            operand = _eval(node.operand)
            if operand is None:
                return None
            if isinstance(node.op, ast.UAdd):
                return +operand
            if isinstance(node.op, ast.USub):
                return -operand
            return None
        return None

    return _eval(tree)


_SOLIDITY_IMPORT_RE = re.compile(
    r"""^\s*import\s+(?:(?P<clause>[^"';]*?)\s+from\s+)?["'](?P<path>[^"']+)["']\s*;""",
    re.MULTILINE,
)


def _solidity_import_visible_names(clause: str | None) -> dict[str, str] | None:
    """Return the {visible_name: original_name} bindings an import clause
    introduces, or ``None`` when every global in the target file is visible
    (``import "./x.sol";``). ``import * as ns`` introduces only
    namespace-qualified names, which the constant evaluator cannot resolve,
    so it contributes no bindings."""
    if clause is None:
        return None
    clause = clause.strip()
    if clause.startswith("*"):
        return {}
    names: dict[str, str] = {}
    for part in clause.strip().strip("{}").split(","):
        part = part.strip()
        if not part:
            continue
        match = re.match(r"([A-Za-z_]\w*)(?:\s+as\s+([A-Za-z_]\w*))?$", part)
        if match:
            names[match.group(2) or match.group(1)] = match.group(1)
    return names


def _solidity_top_level_source(source: str) -> str:
    """Return ``source`` with every ``{...}`` region blanked out.

    Only file-level declarations remain, which is what an ``import`` can
    legally bring into scope unqualified — contract/library members stay
    scoped to their declaring type.
    """
    chars = list(source)
    depth = 0
    for i, ch in enumerate(chars):
        if ch == "{":
            depth += 1
            chars[i] = " "
        elif ch == "}":
            depth = max(0, depth - 1)
            chars[i] = " "
        elif depth > 0 and ch != "\n":
            chars[i] = " "
    return "".join(chars)


def _solidity_import_root(base: Path) -> Path:
    """Bound for relative-import resolution: the nearest ancestor containing
    a ``.git`` entry (the enclosing repository), else the file's directory.

    Imports that resolve outside the root are ignored so a submitted file
    cannot make the analyzer read arbitrary host paths via ``../../``.
    """
    for parent in [base.parent, *base.parents]:
        if (parent / ".git").exists():
            return parent
    return base.parent


def _solidity_declared_constants(
    source: str,
    source_file: str | Path | None = None,
    _active: set[Path] | None = None,
    _cache: dict[Path, dict[str, int]] | None = None,
    _root: Path | None = None,
    _top_level_only: bool = False,
) -> dict[str, int]:
    """Map Solidity ``constant``/``immutable`` names to their integer value.

    Resolves arithmetic expressions of already-known constants so that
    composite constants such as ``NEXT_OFFSET = ADDR_SIZE + FEE_SIZE`` are
    treated as concrete non-zero values rather than free Z3 integers (#296).

    When ``source_file`` is given, relative ``import`` paths are followed
    transitively so constants defined in imported sibling files (e.g. a
    shared ``*Config.sol``) also seed the model; local declarations take
    precedence over imported bindings, and only the names an import clause
    makes visible are merged. ``immutable`` assignments in constructors are
    out of scope.

    ``_active`` tracks the recursion stack (cycle detection); ``_cache`` maps
    each resolved file to its exported constants so repeated or diamond
    imports still apply each clause's aliases.  Imported files contribute
    only their file-level declarations (``_top_level_only``): constants
    inside contracts/libraries are not importable unqualified.  Imports
    resolving outside ``_root`` are ignored.
    """
    imported: dict[str, int] = {}
    active = set() if _active is None else _active
    cache = {} if _cache is None else _cache
    base: Path | None = None
    if source_file is not None:
        base = Path(source_file).resolve()
        root = _solidity_import_root(base) if _root is None else _root
        active.add(base)
        for match in _SOLIDITY_IMPORT_RE.finditer(source):
            import_path = match.group("path")
            if not import_path.startswith(("./", "../")):
                continue
            candidate = (base.parent / import_path).resolve()
            if not candidate.is_file():
                continue
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate in cache:
                sub = cache[candidate]
            elif candidate in active:
                continue
            else:
                try:
                    imported_source = candidate.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError:
                    continue
                sub = _solidity_declared_constants(
                    imported_source,
                    candidate,
                    _active=active,
                    _cache=cache,
                    _root=root,
                    _top_level_only=True,
                )
            visible = _solidity_import_visible_names(match.group("clause"))
            if visible is None:
                for name, value in sub.items():
                    imported.setdefault(name, value)
            else:
                for visible_name, original in visible.items():
                    if original in sub:
                        imported.setdefault(visible_name, sub[original])
        active.discard(base)
    pattern = re.compile(
        r"\b(?:u?int\d*|address|bytes\d*|bool)\s+"
        r"(?:(?:public|private|internal|external)\s+)*"
        r"(?:constant|immutable)\s+"
        r"(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<value>[^;]+);"
    )
    scan_source = _solidity_top_level_source(source) if _top_level_only else source
    local: dict[str, int] = {}
    changed = True
    while changed:
        changed = False
        for match in pattern.finditer(scan_source):
            name = match.group("name")
            if name in local:
                continue
            value = _evaluate_solidity_constant_expression(
                match.group("value"), {**imported, **local}
            )
            if value is not None:
                local[name] = value
                changed = True
    result = {**imported, **local}
    if base is not None:
        cache[base] = result
    return result


_SOLIDITY_FIXED_ARRAY_RE = re.compile(
    r"\b(?:u?int\d*|address|bytes\d*|bool)\s*"
    r"\[\s*(?P<size>[^\]]+)\s*\]\s*"
    r"(?:memory|calldata|storage|payable|\s)*\s*"
    r"(?P<name>[A-Za-z_]\w*)\s*(?=[,)=;]|$)"
)

_SOLIDITY_LOCAL_DECL_RE = re.compile(
    r"\b(?:u?int\d*|address|bytes\d*|bool)"
    r"(?:\s*\[[^\]]*\])?\s*"
    r"(?:memory|calldata|storage|payable|\s)*\s*"
    r"(?P<name>[A-Za-z_]\w*)\s*[=;,)]"
)


def _solidity_param_names(params: str) -> set[str]:
    """Parameter names from a Solidity ``(...)`` parameter/returns list."""
    names: set[str] = set()
    for part in params.split(","):
        match = re.search(r"([A-Za-z_]\w*)\s*$", part.strip())
        if match and match.group(1) not in {
            "memory",
            "calldata",
            "storage",
            "payable",
        }:
            names.add(match.group(1))
    return names


def _solidity_function_scopes(
    source: str,
) -> list[tuple[str, str, str, str]]:
    """Return ``(name, body, params_text, attrs_text)`` per function
    declaration, in source order.

    Single enumeration point so per-function facts (fixed-array lengths,
    local identifiers) stay aligned with the block list given to
    ``_detect_block_safety_issues`` — including overloaded functions that
    share a name.
    """
    functions = tree_sitter_extract.extract_functions(
        source, "solidity", _safe_identifier
    )
    if functions is not None:
        return [
            (fn.name, fn.body, fn.params_text, fn.attrs_text)
            for fn in functions
        ]
    scopes: list[tuple[str, str, str, str]] = []
    for match in _SOLIDITY_FUNCTION_PATTERN.finditer(source):
        body = _balanced_brace_body(source, match.end() - 1)
        scopes.append(
            (
                _safe_identifier(match.group("name")),
                body,
                match.group("params") or "",
                match.group("attrs") or "",
            )
        )
    return scopes


def _solidity_fixed_array_lengths(
    scopes: list[tuple[str, str, str, str]], constants: dict[str, int]
) -> dict[int, dict[str, int]]:
    """Per-declaration compile-time lengths for fixed-size Solidity arrays.

    Returns ``{scope_index: {"len(<name>)": size}}`` covering parameters,
    ``returns (...)`` declarators, and body-level locals, where
    ``scope_index`` is the declaration's position in ``scopes``.  Scoping is
    per declaration, so overloaded functions (or same-named functions in
    different contracts of one source unit) get independent lengths — a
    ``uint[10] data`` in one overload cannot mask a ``uint[2] data`` in
    another.
    """
    lengths: dict[int, dict[str, int]] = {}

    def _collect(idx: int, text: str) -> None:
        for match in _SOLIDITY_FIXED_ARRAY_RE.finditer(text):
            size = _evaluate_solidity_constant_expression(
                match.group("size"), constants
            )
            if size is not None and size > 0:
                lengths.setdefault(idx, {})[
                    f"len({match.group('name')})"
                ] = size

    for idx, (_name, body, params, attrs) in enumerate(scopes):
        _collect(idx, params)
        _collect(idx, attrs)
        _collect(idx, body)
    return lengths


def _solidity_function_local_identifiers(
    scopes: list[tuple[str, str, str, str]],
) -> dict[int, set[str]]:
    """Parameter and local-variable names per function declaration, keyed by
    position in ``scopes`` like ``_solidity_fixed_array_lengths``.

    Used to drop same-named imported/file-level constants from a function's
    constant map: Solidity parameters and locals shadow outer bindings, so
    e.g. a parameter named ``divisor`` must not be pinned to an imported
    ``constant divisor = 1``.
    """
    locals_: dict[int, set[str]] = {}
    for idx, (_name, body, params, attrs) in enumerate(scopes):
        names = _solidity_param_names(params)
        returns_match = re.search(r"returns\s*\((?P<rparams>[^)]*)\)", attrs)
        if returns_match:
            names |= _solidity_param_names(returns_match.group("rparams"))
        for decl in _SOLIDITY_LOCAL_DECL_RE.finditer(body):
            names.add(decl.group("name"))
        if names:
            locals_[idx] = names
    return locals_


def _evaluate_go_constant_expression(
    expr: str, values: dict[str, Fraction]
) -> Fraction | None:
    """Safely evaluate a Go constant arithmetic expression.

    Supports ``+``, ``-``, ``*``, ``/``, ``<<``, ``>>``, parentheses, numeric
    literals (decimal, hex, binary, octal, float with exponent/underscores), and
    references to already-known constants.  The result is a ``Fraction`` so that
    floating-point intermediate values (e.g. ``365.2425``) stay exact until a
    final integer conversion is requested.
    """
    expr = expr.strip()
    if not expr:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _constant_value(node: ast.Constant) -> Fraction | None:
        if isinstance(node.value, int):
            return Fraction(node.value)
        if isinstance(node.value, float):
            text = ast.get_source_segment(expr, node)
            if text is None:
                text = str(node.value)
            try:
                return Fraction(text.replace("_", ""))
            except ValueError:
                return None
        return None

    def _eval(node: ast.AST) -> Fraction | None:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            return _constant_value(node)
        if isinstance(node, ast.Name):
            return values.get(node.id)
        if isinstance(node, ast.Attribute):
            return values.get(f"{getattr(node.value, 'id', '')}.{node.attr}")
        if isinstance(node, ast.Call):
            # Allow numeric casts such as ``int64(x)``; ignore the type.
            if (
                isinstance(node.func, ast.Name)
                and node.func.id
                in {
                    "int",
                    "int8",
                    "int16",
                    "int32",
                    "int64",
                    "uint",
                    "uint8",
                    "uint16",
                    "uint32",
                    "uint64",
                    "uintptr",
                    "float32",
                    "float64",
                    "byte",
                    "rune",
                }
                and node.args
            ):
                return _eval(node.args[0])
            return None
        if isinstance(node, ast.BinOp):
            left = _eval(node.left)
            right = _eval(node.right)
            if left is None or right is None:
                return None
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, (ast.Div, ast.FloorDiv)):
                if right == 0:
                    return None
                # Go integer division truncates toward zero.
                return Fraction(int(left / right))
            if isinstance(node.op, ast.Mod):
                if right == 0:
                    return None
                return Fraction(int(left) % int(right))
            if isinstance(node.op, ast.Pow):
                exp = int(right)
                if exp < 0 or exp > 64:
                    return None
                return left ** exp
            if isinstance(node.op, ast.LShift):
                return Fraction(int(left) << int(right))
            if isinstance(node.op, ast.RShift):
                return Fraction(int(left) >> int(right))
            if isinstance(node.op, ast.BitOr):
                return Fraction(int(left) | int(right))
            if isinstance(node.op, ast.BitAnd):
                return Fraction(int(left) & int(right))
            if isinstance(node.op, ast.BitXor):
                return Fraction(int(left) ^ int(right))
            return None
        if isinstance(node, ast.UnaryOp):
            operand = _eval(node.operand)
            if operand is None:
                return None
            if isinstance(node.op, ast.UAdd):
                return +operand
            if isinstance(node.op, ast.USub):
                return -operand
            return None
        return None

    return _eval(tree)


def _go_brace_depths(source: str) -> list[int]:
    """Return the ``{`` nesting depth at every offset of ``source``.

    Braces inside line / block comments, interpreted and raw strings and rune
    literals are ignored, so depth 0 identifies package scope regardless of
    indentation.
    """
    depths = [0] * len(source)
    depth = 0
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        depths[i] = depth
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            end = source.find("\n", i)
            end = n if end == -1 else end
            for k in range(i, end):
                depths[k] = depth
            i = end
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            end = n if end == -1 else end + 2
            for k in range(i, end):
                depths[k] = depth
            i = end
            continue
        if ch in "\"'`":
            j = i + 1
            while j < n and source[j] != ch:
                if ch != "`" and source[j] == "\\":
                    j += 1
                elif ch != "`" and source[j] == "\n":
                    break
                j += 1
            end = min(j + 1, n)
            for k in range(i, end):
                depths[k] = depth
            i = end
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        i += 1
    return depths


def _go_parse_top_level_declarations(source: str) -> list[tuple[str, str, str]]:
    """Return ``(kind, name, value)`` for package-scope ``const``/``var`` declarations.

    Handles both single-line declarations and ``const (...)`` / ``var (...)``
    blocks, including balanced parenthesis scanning so nested expressions do not
    terminate a block prematurely. Declarations nested in any ``{}`` block
    (function bodies, nested blocks) are lexically scoped and skipped.
    """
    decls: list[tuple[str, str, str]] = []
    depths = _go_brace_depths(source)

    def package_scope(offset: int) -> bool:
        return offset >= len(depths) or depths[offset] == 0

    # Single-line: ``const/var name = value`` or ``const/var name int = value``.
    for match in re.finditer(
        r"^\s*(const|var)\s+(\w+)\s*(?:\w+\s*)?=\s*([^;\n]+)",
        source,
        re.MULTILINE,
    ):
        if not package_scope(match.start(1)):
            continue
        value = re.sub(r"\s*//.*", "", match.group(3)).strip()
        decls.append((match.group(1), match.group(2), value))
    # Block declarations.
    i = 0
    while True:
        m = re.search(r"^\s*(const|var)\s*\(", source[i:], re.MULTILINE)
        if not m:
            break
        kind = m.group(1)
        start = i + m.end()
        if not package_scope(i + m.start(1)):
            i = start
            continue
        depth = 1
        j = start
        while j < len(source) and depth > 0:
            if source[j] == "(":
                depth += 1
            elif source[j] == ")":
                depth -= 1
            j += 1
        block = source[start : j - 1]
        prev_value: str | None = None
        for raw_line in block.splitlines():
            line = re.sub(r"//.*", "", raw_line).strip()
            if not line:
                continue
            m2 = re.match(r"(\w+)(?:\s+\w+)?\s*(?:=\s*(.+))?$", line)
            if not m2:
                continue
            name, value = m2.group(1), m2.group(2)
            if value is None:
                if prev_value is None or not prev_value:
                    continue
                value = prev_value
            else:
                prev_value = value
            decls.append((kind, name, value.strip()))
        i = j
    return decls


def _go_nonzero_global_slice_lengths(source: str) -> set[str]:
    """Return ``len(name)`` for package-level slices with non-empty initializers.

    ``var adjectives = []string{"azure", ...}`` is non-empty by construction,
    so ``i % len(adjectives)`` cannot divide by zero.
    """
    nonzero: set[str] = set()
    for kind, name, value in _go_parse_top_level_declarations(source):
        if kind != "var" or not value.startswith("["):
            continue
        pattern = rf"\b{re.escape(name)}(?:\s+\[\]\w+)?\s*=\s*(\[\s*\]\w*)\s*\{{"
        match = re.search(pattern, source)
        if not match:
            continue
        body = _balanced_brace_body(source, match.end() - 1)
        # Remove line comments and check there is at least one element.
        if re.sub(r"//.*", "", body).strip():
            nonzero.add(f"len({name})")
    return nonzero


def _go_package_slice_names(source: str) -> set[str]:
    """Package-level ``var`` names whose initializer / type is a slice or array."""
    names: set[str] = set()
    for kind, name, value in _go_parse_top_level_declarations(source):
        if kind == "var" and value.startswith("["):
            names.add(name)
    for match in re.finditer(r"^\s*var\s+(\w+)\s+\[", source, re.MULTILINE):
        names.add(match.group(1))
    return names


def _go_package_source(
    source: str, source_file: str | None, max_chars: int = 500_000
) -> str:
    """Return ``source`` combined with sibling non-test ``.go`` files.

    Go package-level ``const``/``var`` declarations are visible across files, so
    a single-file audit needs the package context to know array sizes such as
    ``[256]encoding`` declared in a sibling file.  A size cap keeps huge packages
    such as ``cmd/compile/internal/ssa`` from slowing every audit.
    """
    if not source_file:
        return source
    path = Path(source_file)
    if not path.exists():
        return source
    # Large generated files (e.g. ``cmd/compile/internal/ssa/opGen.go``) are
    # dominated by data tables; only the first chunk is needed for constants.
    parts = [source[:max_chars]]
    total = len(parts[0])
    for sibling in sorted(path.parent.glob("*.go")):
        if sibling.name.endswith("_test.go") or sibling == path:
            continue
        try:
            text = sibling.read_text(encoding="utf-8")[:max_chars]
        except Exception:
            continue
        total += len(text)
        if total > max_chars:
            break
        parts.append(text)
    return "\n".join(parts)


def _go_declared_constants(source: str) -> dict[str, int]:
    """Map top-level Go ``const`` names to their integer literal values.

    Constants such as ``gcmStandardNonceSize = 12`` should not be modeled as
    free Z3 integers that can be chosen negative or huge, which would cause
    spurious overflow/index reports on constant-only expressions (#406).
    """
    constants: dict[str, int] = {}
    max_i64 = 9_223_372_036_854_775_807
    min_i64 = -9_223_372_036_854_775_808
    values: dict[str, Fraction] = {}
    changed = True
    while changed:
        changed = False
        for kind, name, value in _go_parse_top_level_declarations(source):
            if kind != "const" or name in values:
                continue
            evaluated = _evaluate_go_constant_expression(value, values)
            if evaluated is not None and evaluated.denominator == 1:
                int_value = int(evaluated)
                if min_i64 <= int_value <= max_i64:
                    values[name] = evaluated
                    constants[name] = int_value
                    changed = True
    # Package-level arrays with a positive literal size have a compile-time ``len``.
    for match in re.finditer(
        r"^\s*var\s+(\w+)\s*(?:=\s*)?\[\s*(\d+)\s*\]",
        source,
        re.MULTILINE,
    ):
        name, size = match.group(1), match.group(2)
        if int(size) > 0:
            constants[f"len({name})"] = int(size)
    return constants


def _go_module_root(source_file: str) -> tuple[Path, str] | None:
    """Return ``(module_root_dir, module_path)`` from the nearest go.mod."""
    directory = Path(source_file).parent
    for candidate in [directory, *directory.parents]:
        gomod = candidate / "go.mod"
        try:
            if not gomod.is_file():
                continue
            match = re.search(
                r"^\s*module\s+(\S+)", gomod.read_text(encoding="utf-8", errors="replace"), re.MULTILINE
            )
        except OSError:
            continue
        if match:
            return candidate, match.group(1)
        return None
    return None


def _go_imported_package_constants(
    source: str, source_file: str | None, max_chars: int = 500_000
) -> dict[str, int]:
    """Resolve same-module imported packages' exported constants.

    A use like ``x / hash.Size`` or ``buf[crc32.Size]`` refers to a constant
    declared in another package of the same module; without the value Z3 can
    pick zero/negative and fabricate a caller-contract violation.  Import paths
    under the module path in the nearest ``go.mod`` are mapped to directories,
    and each package's exported integer constants are exposed qualified as
    ``alias.Name``.
    """
    if not source_file:
        return {}
    aliases = _go_import_aliases(source)
    if not aliases:
        return {}
    module = _go_module_root(source_file)
    if module is None:
        return {}
    root_dir, module_path = module
    constants: dict[str, int] = {}
    for alias, pkg in aliases.items():
        if pkg != module_path and not pkg.startswith(module_path + "/"):
            continue
        rel = pkg[len(module_path):].lstrip("/")
        if ".." in rel.split("/"):
            continue
        pkg_dir = root_dir / rel
        if not pkg_dir.is_dir():
            continue
        parts: list[str] = []
        total = 0
        for sibling in sorted(pkg_dir.glob("*.go")):
            if sibling.name.endswith("_test.go"):
                continue
            try:
                text = sibling.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            total += len(text)
            if total > max_chars:
                break
            parts.append(text[: max_chars])
        for name, value in _go_declared_constants("\n".join(parts)).items():
            # Only exported identifiers are reachable through the qualifier.
            if name and name[0].isupper():
                constants[f"{alias}.{name}"] = value
    return constants


def _go_fixed_array_sizes(source: str) -> dict[str, int]:
    """Map Go type names defined as fixed-size arrays to their length."""
    sizes: dict[str, int] = {}
    for match in re.finditer(
        r"^\s*type\s+(\w+)\s+\[\s*(\d+)\s*\]\w+",
        source,
        re.MULTILINE,
    ):
        name, size = match.group(1), match.group(2)
        if int(size) > 0:
            sizes[name] = int(size)
    return sizes


def _go_actor_nonnil_params(
    param_types: dict[str, str],
    function_name: str = "",
    params_text: str = "",
    return_type: str | None = None,
) -> set[str]:
    """Return parameter names that are non-nil for ``Actor.Act`` implementations.

    ``go/cmd/go/internal/work.Actor`` interface methods have signature
    ``Act(*Builder, context.Context, *Action) error``. The concrete implementations
    are always invoked with non-nil ``*Builder`` and ``*Action`` values by the
    action graph executor, so nil-receiver counterexamples for those parameters are
    caller-contract noise.
    """
    if function_name != "Act":
        return set()
    if not _go_method_receiver_type(params_text or ""):
        return set()
    if return_type and "error" not in return_type:
        return set()
    nonnil: set[str] = set()
    type_by_name = {name: raw.strip() for name, raw in param_types.items()}
    values = set(type_by_name.values())
    if "*Builder" in values and "context.Context" in values and "*Action" in values:
        for name, raw in type_by_name.items():
            if raw in {"*Builder", "*Action"}:
                nonnil.add(_safe_identifier(name))
    return nonnil


def _go_nonzero_constants(source: str) -> set[str]:
    """Return top-level Go identifiers that are provably non-zero.

    Includes ``const``/``var`` initializer values and, for the ``runtime`` package,
    common non-zero sizing constants such as ``pageSize`` and ``physPageSize`` that
    are declared across multiple source files.
    """
    nonzero: set[str] = set(_go_known_nonzero_selectors(source))

    pkg_match = re.search(r"^\s*package\s+(\w+)", source, re.MULTILINE)
    if pkg_match and pkg_match.group(1) == "runtime":
        # Runtime page/summary constants are always positive; the audit is per
        # file and cannot see cross-file declarations.
        nonzero.update(
            {
                "pageSize",
                "physPageSize",
                "minPhysPageSize",
                "maxPhysPageSize",
                "heapArenaBytes",
                "pagesPerArena",
                "pagesPerReclaimerChunk",
                "pagesPerSpanRoot",
                "pallocChunkBytes",
                "pallocChunkPages",
                "summaryLevels",
                "levelBits",
                "levelLogPages",
                "traceTimeDiv",
                "minTimeForTicksPerSecond",
            }
        )

    # Seed values with known positive package constants (``time.Second`` etc.).
    values: dict[str, Fraction] = {
        "time.Nanosecond": Fraction(1),
        "time.Microsecond": Fraction(1000),
        "time.Millisecond": Fraction(1_000_000),
        "time.Second": Fraction(1_000_000_000),
        "time.Minute": Fraction(60 * 1_000_000_000),
        "time.Hour": Fraction(3600 * 1_000_000_000),
    }
    changed = True
    while changed:
        changed = False
        for kind, name, value in _go_parse_top_level_declarations(source):
            if name in values:
                continue
            evaluated = _evaluate_go_constant_expression(value, values)
            if evaluated is not None and evaluated != 0:
                values[name] = evaluated
                nonzero.add(name)
                changed = True
            elif re.fullmatch(r"\d+\s*<<\s*\w+", value):
                # ``1 << iota`` and similar repeated expressions are always non-zero
                # in a Go constant declaration (``iota`` is non-negative).  The
                # exact value is not needed for non-zero propagation; use 1 as a
                # sentinel so the fixed-point loop terminates.
                values[name] = Fraction(1)
                nonzero.add(name)
                changed = True
    return nonzero


def _go_rounded_factor_nonzero(body: str) -> set[str]:
    """Return constants used as ``math.Round(score*K) / K`` rounding factors.

    Such factors are package-level positive constants (e.g. ``ScoreRoundingFactor``),
    so division by them is safe.
    """
    factors: set[str] = set()
    for match in re.finditer(
        r"\b(?:math\.)?Round\([^)]*\*(\w+)\)[^/]*/\s*\1", body, re.DOTALL
    ):
        name = match.group(1)
        if name[0].isupper() or name.endswith("Factor"):
            factors.add(name)
    return factors


def _go_import_aliases(source: str) -> dict[str, str]:
    """Return a mapping ``{alias: package}`` for Go import declarations.

    Handles single imports ``import "time"`` and block imports. Blank imports
    and dot imports are ignored.
    """
    aliases: dict[str, str] = {}
    single = re.search(r'^\s*import\s+"([^"]+)"', source, re.MULTILINE)
    if single:
        pkg = single.group(1)
        aliases[pkg.split("/")[-1]] = pkg
    block = re.search(r'^\s*import\s*\((.*?)\)', source, re.MULTILINE | re.DOTALL)
    if block:
        for line in block.group(1).splitlines():
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            m = re.match(r'^(?:(\w+)\s+)?["\']([^"\']+)["\']', line)
            if m:
                alias, pkg = m.group(1), m.group(2)
                if alias is None:
                    alias = pkg.split("/")[-1]
                if alias != "_":
                    aliases[alias] = pkg
    return aliases


def _go_known_nonzero_selectors(source: str) -> set[str]:
    """Return package constants that are provably non-zero.

    ``time.Second`` / ``time.Minute`` etc. and ``math.Pi`` / ``math.E`` etc. are
    positive constants, so divisions by them are safe. Within the ``math`` package
    itself these constants are referenced without a qualifier.
    """
    aliases = _go_import_aliases(source)
    pkg_constants: dict[str, set[str]] = {
        "time": {"Nanosecond", "Microsecond", "Millisecond", "Second", "Minute", "Hour"},
        "math": {
            "Pi", "E", "Phi", "Sqrt2", "SqrtPi", "SqrtE", "Ln2", "Log2E",
            "MaxFloat32", "SmallestNonzeroFloat32", "MaxFloat64", "SmallestNonzeroFloat64",
        },
    }
    nonzero: set[str] = set()
    for alias, pkg in aliases.items():
        for const in pkg_constants.get(pkg, set()):
            nonzero.add(f"{alias}.{const}")
    # Inside the ``math`` package itself, these constants are unqualified.
    if _go_package_name(source) == "math":
        nonzero.update(pkg_constants.get("math", set()))
    return nonzero


def _go_beacon_config_nonzero_locals(body: str, source: str) -> set[str]:
    """Return local variables assigned from ``params.BeaconConfig().*``.

    Prysm/config fields and methods such as ``MaxBlobsPerBlock`` and
    ``DataColumnSidecarSubnetCount`` are protocol constants and are never zero,
    so divisions by them are safe.
    """
    aliases = _go_import_aliases(source)
    params_aliases = {
        alias for alias, pkg in aliases.items()
        if pkg == "params" or pkg.endswith("/params")
    }
    if not params_aliases:
        return set()
    alias_re = "|".join(re.escape(a) for a in params_aliases)
    locals: set[str] = set()
    for match in re.finditer(
        rf"\b(\w+)\s*:?=\s*(?:\w+\s*\(\s*)?({alias_re})\.BeaconConfig\(\)\.(\w+)(?:\s*\([^)]*\))?\b",
        body,
    ):
        locals.add(match.group(1))
    return locals


def _go_expression_is_float(expression: str, float_vars: set[str]) -> bool:
    """Heuristic: is ``expression`` a Go floating-point expression?"""
    text = _strip_go_rust_literals_and_comments(expression)
    # Explicit float conversion or float literal.
    if re.search(r"\b(?:float64|float32)\s*\(", text):
        return True
    if re.search(r"\b\d+\.\d+(?:[eE][-+]?\d+)?\b|\b\d+[eE][-+]?\d+\b", text):
        return True
    # If any top-level operand is already float, the whole expression is float.
    func_re = rf"\b(?:{'|'.join(_GO_FLOAT_FUNCTIONS)})\s*\("
    for part in _split_top_level_operators(text, ("+", "-", "*", "/", "%")):
        part = part.strip().lstrip("-").strip()
        if not part:
            continue
        if re.search(r"\b(?:float64|float32)\s*\(", part):
            return True
        if re.search(r"\b\d+\.\d+(?:[eE][-+]?\d+)?\b|\b\d+[eE][-+]?\d+\b", part):
            return True
        if re.search(func_re, part):
            return True
        # An operand that is a single known float variable is enough.
        if part in float_vars:
            return True
    return False


def _go_float_variables(body: str, param_float_vars: set[str] | None = None) -> set[str]:
    """Return local variable names that are initialized with floating-point values."""
    float_vars = set(param_float_vars or set())
    changed = True
    while changed:
        changed = False
        for match in re.finditer(
            r"^\s*(\w+)\s*:=\s*([^;\n]+)$", body, re.MULTILINE
        ):
            name, rhs = match.group(1), match.group(2).strip()
            if name in float_vars:
                continue
            if _go_expression_is_float(rhs, float_vars):
                float_vars.add(name)
                changed = True
    return float_vars


def _go_float_param_names(params_text: str) -> set[str]:
    """Return parameter names whose declared type is ``float32`` or ``float64``."""
    return {
        name
        for name, raw_type in _go_param_types(params_text).items()
        if raw_type.strip().lstrip("*").lower() in {"float32", "float64"}
    }


def _go_float_casts(expression: str) -> set[str]:
    """Return source snippets of explicit ``float32(...)`` / ``float64(...)`` casts.

    Go float division by zero is well-defined (produces +/-Inf or NaN), so
    these cast expressions should not be reported as integer divide-by-zero.
    """
    return set(re.findall(r"\b(?:float32|float64)\s*\([^()]*\)", expression))


_RUST_FLOAT_METHODS = (
    "round|floor|ceil|sqrt|powf|exp|ln|log|log2|log10|sin|cos|tan|"
    "asin|acos|atan|atan2|sinh|cosh|tanh|trunc|fract|recip|"
    "to_degrees|to_radians|mul_add"
)


def _rust_expression_is_float(expression: str, float_vars: set[str]) -> bool:
    """Heuristic: is ``expression`` a Rust floating-point expression?"""
    text = _strip_go_rust_literals_and_comments(expression)
    # Float literal (e.g. 100.0, 10_000.0, 1e9).
    if re.search(r"\b\d[\d_]*\.\d[\d_]*(?:[eE][-+]?\d+)?\b|\b\d[\d_]*[eE][-+]?\d+\b", text):
        return True
    # Explicit cast to a float type.
    if re.search(r"\b(?:as\s+(?:f32|f64)|f32::|f64::)\b", text):
        return True
    # num::cast of a float literal or a known float variable.
    for match in re.finditer(r"\bnum::cast\s*\(\s*([^)]+)\s*\)", text):
        arg = match.group(1).strip()
        if arg in float_vars:
            return True
        if re.search(r"\b\d[\d_]*\.\d[\d_]*(?:[eE][-+]?\d+)?\b|\b\d[\d_]*[eE][-+]?\d+\b", arg):
            return True
    # Known float-returning method calls such as `.round()`.
    if re.search(r"\.\s*(?:" + _RUST_FLOAT_METHODS + r")\s*\(", text):
        return True
    # The whole expression is a known float variable.
    if text.strip() in float_vars:
        return True
    return False


def _rust_float_variables(body: str) -> set[str]:
    """Return local variable names that are initialized with floating-point values."""
    body = _strip_go_rust_literals_and_comments(body)
    float_vars: set[str] = set()
    changed = True
    while changed:
        changed = False
        for match in re.finditer(
            r"let\s+(?:mut\s+)?(\w+)\s*(?::\s*[\w<>,\s]+)?\s*=\s*([^;]+);",
            body,
            re.DOTALL,
        ):
            name, rhs = match.group(1), match.group(2).strip()
            if name in float_vars:
                continue
            if _rust_expression_is_float(rhs, float_vars):
                float_vars.add(name)
                changed = True
    return float_vars


_RUST_UNSIGNED_TYPES = {"usize", "u64", "u32", "u16", "u8"}


def _rust_unsigned_variables(source: str, body: str, function_name: str) -> set[str]:
    """Return Rust variable names that are known to have an unsigned integer type."""
    stripped = _strip_go_rust_literals_and_comments(source)
    unsigned: set[str] = set()
    # Parameters declared with an unsigned type in the function signature.
    sig_pattern = re.compile(
        r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+"
        + re.escape(function_name)
        + r"\s*(?:<[^>]+>)?\s*\((?P<params>[^)]*)\)"
    )
    sig_match = sig_pattern.search(stripped)
    if sig_match:
        for param_match in re.finditer(
            r"(?P<name>[A-Za-z_]\w*)\s*:\s*(?P<type>[^,=]+)",
            sig_match.group("params"),
        ):
            raw_type = param_match.group("type").strip().removeprefix("&mut ").removeprefix("&")
            if re.sub(r"\s+", "", raw_type).lower() in _RUST_UNSIGNED_TYPES:
                unsigned.add(param_match.group("name"))

    body_stripped = _strip_go_rust_literals_and_comments(body)
    # Single source-ordered pass — a ``let`` binding may only reference
    # earlier bindings, so forward order already resolves shadowing. A
    # fixed-point loop over all declarations would never settle for
    # alternating typed redeclarations (``let x: u8 = …; let x: i8 = …``
    # adds then discards ``x`` on every pass).
    for match in re.finditer(
        r"let\s+(?:mut\s+)?(?P<name>\w+)\s*(?::\s*(?P<typ>[^;=]+))?\s*=\s*(?P<rhs>[^;]+);",
        body_stripped,
        re.DOTALL,
    ):
        name = match.group("name")
        typ = (match.group("typ") or "").strip()
        rhs = match.group("rhs").strip()
        if typ:
            raw_type = typ.removeprefix("&mut ").removeprefix("&")
            if re.sub(r"\s+", "", raw_type).lower() in _RUST_UNSIGNED_TYPES:
                unsigned.add(name)
            else:
                # A typed redeclaration (``let x: i8 = …``) shadows the
                # earlier unsigned binding — the name no longer denotes
                # an unsigned value.
                unsigned.discard(name)
            continue
        provably_unsigned = (
            # Atomic fetch ops return the previous unsigned value.
            re.search(r"\.\s*fetch_[a-z]+\s*\(", rhs) is not None
            # ``expr as uN`` casts to unsigned.
            or re.search(r"\bas\s+u(?:8|16|32|64|128|size)\b", rhs)
            is not None
            # Typed unsigned literals (``5u8``).
            or re.fullmatch(
                r"\d+u(?:8|16|32|64|128|size)", rhs
            )
            is not None
            # Another known-unsigned identifier.
            or (
                re.fullmatch(r"[A-Za-z_]\w*", rhs) is not None
                and rhs in unsigned
            )
            # Arithmetic on a known-unsigned left operand keeps its
            # type (``let x = x + 1`` where ``x: u64`` is still ``u64``).
            or (
                re.match(
                    r"[A-Za-z_]\w*\s*(?:[+\-*/%&|^]|<<|>>)", rhs
                )
                is not None
                and re.match(r"[A-Za-z_]\w*", rhs).group(0) in unsigned
            )
        )
        if provably_unsigned:
            unsigned.add(name)
        else:
            # Untyped redeclaration from an rhs that is not provably
            # unsigned (e.g. ``let x = signed_call()``) shadows the
            # earlier binding into an unknown-type value.
            unsigned.discard(name)
    # Closure parameters used in an addition with a known-unsigned operand.
    # This loop only ever adds names, so it is monotone and terminates.
    changed = True
    while changed:
        changed = False
        for match in re.finditer(
            r"\|\s*(?P<param>\w+)\s*\|\s*(?P<body>[^;\n]+)",
            body_stripped,
        ):
            param = match.group("param")
            if param in unsigned:
                continue
            closure_body = match.group("body")
            for um in re.finditer(
                r"\b(?P<left>\w+)\s*\+\s*(?P<right>\w+)\b",
                closure_body,
            ):
                left, right = um.group("left"), um.group("right")
                if (left == param and right in unsigned) or (right == param and left in unsigned):
                    unsigned.add(param)
                    changed = True
                    break
    return unsigned


def _go_nonempty_container_names(source: str | None, body: str) -> set[str]:
    """Return Go container names that are provably non-empty (``len > 0``).

    Non-emptiness comes from:

    * package-level slices with a non-empty composite literal initializer
      (``var adjectives = []string{"a", ...}``);
    * package-level fixed-size arrays ``var t [N]T`` with ``N > 0``;
    * local non-empty composite literals ``xs := []T{a, b}`` / ``xs := [N]T{...}``;
    * local ``xs := make([]T, n[, ...])`` where ``n`` is a positive integer
      literal.

    This lets ``xs[expr % len(xs)]`` be recognised as bounds-safe only when the
    modulus ``len(xs)`` is known to be positive; an unknown-length slice
    parameter is deliberately excluded so the empty-container case keeps its
    warning (``expr % 0`` panics — the caller's responsibility).
    """
    names: set[str] = set()
    if source:
        for token in _go_nonzero_global_slice_lengths(source):
            match = re.fullmatch(r"len\((\w+)\)", token)
            if match:
                names.add(match.group(1))
        for key, value in _go_declared_constants(source).items():
            match = re.fullmatch(r"len\((\w+)\)", key)
            if match and value > 0:
                names.add(match.group(1))
    # Local non-empty composite literals: ``xs := []T{a, b}`` / ``xs := [N]T{...}``.
    for match in re.finditer(
        r"\b(\w+)\s*:?=\s*(?:\[\s*\d*\s*\]|\[\s*\]|\[\s*\.\.\.\s*\])\w[\w.\[\]]*\s*\{",
        body,
    ):
        name = match.group(1)
        literal_body = _balanced_brace_body(body, match.end() - 1)
        if re.sub(r"//.*", "", literal_body).strip():
            names.add(name)
    # Local ``xs := make([]T, <positive literal>...)``.
    for match in re.finditer(
        r"\b(\w+)\s*:?=\s*make\(\s*\[\s*\]\w[\w.\[\]]*\s*,\s*(\d+)",
        body,
    ):
        if int(match.group(2)) > 0:
            names.add(match.group(1))
    return names


def _go_nonnegative_dividend(rhs: str, nonneg_vars: set[str]) -> bool:
    """Return whether a modulo dividend expression is provably non-negative.

    A dividend is non-negative when it is a ``len(...)`` call, a non-negative
    integer literal, or a single identifier known to be non-negative (a loop
    counter/range index or a ``len(...)``-assigned local).
    """
    expr = rhs.strip()
    if re.fullmatch(r"len\(\s*\w+\s*\)", expr):
        return True
    if re.fullmatch(r"\d+", expr):
        return True
    if re.fullmatch(r"\w+", expr) and expr in nonneg_vars:
        return True
    return False


def _go_map_or_channel_names(body: str, source: str | None = None) -> set[str]:
    """Return Go variable names that are maps or channels.

    Ranging over a map yields the key and ranging over a channel yields the
    received value as the first loop variable; neither is a 0-based index, so
    these targets must be excluded from range-index non-negativity reasoning.
    """
    names: set[str] = set()
    if source:
        names |= _go_map_names(source)
    names |= _go_local_map_names(body, names or None)
    # Channels created locally: ``ch := make(chan T)``.
    for match in re.finditer(r"\b(\w+)\s*:=\s*make\(\s*chan\b", body):
        names.add(match.group(1))
    # Map/channel-typed declarations, parameters and struct fields
    # (``taskMap map[int]string``, ``ch chan T`` / ``ch <-chan T``). Over-detecting
    # a map/channel only makes the range-index reasoning more conservative, so
    # scanning the whole source here stays on the sound side.
    for text in (body, source or ""):
        for match in re.finditer(r"\b(\w+)\s+map\[", text):
            names.add(match.group(1))
        for match in re.finditer(r"\b(\w+)\s+(?:<-)?chan\b", text):
            names.add(match.group(1))
    return names


def _go_nonnegative_local_vars(body: str, source: str | None = None) -> set[str]:
    """Return Go local variable names that are provably non-negative.

    Covers counter loops ``for i := 0; ...``, range indices ``for i := range xs``
    / ``for i, _ := range xs``, ``v := len(...)`` and ``v := <non-negative literal>``.

    A range index is only 0-based when the ranged-over target is a
    slice/array/string/int. For a map the first variable is the key and for a
    channel it is the received value, either of which can be negative for signed
    element types, so ranges over known map/channel names are excluded.
    """
    nonneg: set[str] = set()
    for match in re.finditer(r"\bfor\s+(\w+)\s*:=\s*0\s*;", body):
        nonneg.add(match.group(1))
    map_or_chan = _go_map_or_channel_names(body, source)
    for match in re.finditer(
        r"\bfor\s+(\w+)\s*(?:,\s*\w+\s*)?:=\s*range\s+([\w.]+)", body
    ):
        target = match.group(2).split(".", 1)[0]
        if target in map_or_chan:
            continue
        nonneg.add(match.group(1))
    for match in re.finditer(r"\b(\w+)\s*:=\s*len\(\s*\w+\s*\)\s*(?:$|\n|;)", body):
        nonneg.add(match.group(1))
    for match in re.finditer(r"\b(\w+)\s*:=\s*(\d+)\s*(?:$|\n|;)", body, re.MULTILINE):
        nonneg.add(match.group(1))
    return nonneg


def _rust_guarded_indices(body: str) -> set[str]:
    """Return Rust local variable names that are bounded by ``% .len()``.

    Patterns such as ``let index = (time / 70) % frames.len();`` ensure
    ``0 <= index < len(frames)``, so any subsequent ``frames[index]`` is safe.
    """
    guarded: set[str] = set()
    body = _strip_go_rust_literals_and_comments(body)
    # ``let index = ... % container.len();``  or ``... % (container.len());``
    pattern = re.compile(
        r"let\s+(?:mut\s+)?(\w+)\s*(?::\s*[\w<>,\s]+)?\s*=\s*([^;]+)\s*;",
        re.DOTALL,
    )
    for match in pattern.finditer(body):
        name, rhs = match.group(1), match.group(2)
        if re.search(r"%\s*[A-Za-z_]\w*\.\s*len\s*\(\s*\)", rhs):
            guarded.add(name)
    return guarded


def _rust_collection_len_division_issues(
    function_name: str, body: str, raw_param_types: dict[str, str] | None = None
) -> list[ForeignSafetyIssue]:
    """Find integer division/modulo by simple collection ``len()`` in Rust.

    Unlike the expression-level heuristic, this scan is positional: an empty
    check suppresses a finding only when it is a top-level early-exit guard
    that textually dominates the division. Suppression is further limited to
    immutable reference parameters whose raw type is still visible after
    shadowing analysis. The finding itself is type-independent because zero
    integer division panics regardless of whether the receiver is mutable.
    """
    parser = tree_sitter_extract._get_parser("rust")
    if parser is None:
        return []
    source = f"fn __mumei_len_division_scan() {{\n{body}\n}}"
    source_bytes = source.encode("utf-8")
    try:
        tree = parser.parse(source_bytes)
    except Exception:
        return []
    if tree.root_node.has_error:
        return []
    function = next(
        (child for child in tree.root_node.named_children if child.type == "function_item"),
        None,
    )
    block = function.child_by_field_name("body") if function is not None else None
    if block is None:
        return []

    def text(node) -> str:
        return source_bytes[node.start_byte : node.end_byte].decode("utf-8")

    normalized_types = {
        name: re.sub(r"\s+", "", type_text.strip())
        for name, type_text in (raw_param_types or {}).items()
    }
    immutable_receivers = {
        name
        for name, type_text in normalized_types.items()
        if re.fullmatch(r"&(?:'\w+)?(?:\[[^\]]+\]|Vec<.+>)", type_text)
    }

    def fixed_len_is_nonzero(receiver: str) -> bool:
        type_text = normalized_types.get(receiver, "")
        array = re.fullmatch(r"&(?:'\w+)?(?:mut)?\[[^;]+;(\d+)\]", type_text)
        return array is not None and int(array.group(1)) > 0

    integer_types = {
        "i8", "i16", "i32", "i64", "i128", "isize",
        "u8", "u16", "u32", "u64", "u128", "usize",
    }

    def primitive_integer_type(type_node) -> bool:
        return type_node is not None and text(type_node) in integer_types

    def primitive_integer_syntax(node) -> bool:
        if node is None:
            return False
        if node.type == "integer_literal":
            return True
        if node.type == "type_cast_expression":
            return primitive_integer_type(node.child_by_field_name("type"))
        if node.type == "unary_expression":
            operator = node.child_by_field_name("operator")
            argument = node.child_by_field_name("argument")
            return operator is not None and text(operator) == "-" and primitive_integer_syntax(argument)
        return False

    def pattern_binding_identifiers(pattern) -> set[str]:
        if pattern is None:
            return set()
        if pattern.type == "identifier":
            return {text(pattern)}
        if pattern.type == "shorthand_field_identifier":
            return {text(pattern)}
        if pattern.type == "field_pattern":
            nested = pattern.child_by_field_name("pattern")
            if nested is not None:
                return pattern_binding_identifiers(nested)
            return {
                text(child)
                for child in pattern.named_children
                if child.type == "shorthand_field_identifier"
            }
        if pattern.type == "match_pattern":
            return (
                pattern_binding_identifiers(pattern.named_children[0])
                if pattern.named_children
                else set()
            )
        if pattern.type == "tuple_struct_pattern":
            names: set[str] = set()
            for child in pattern.named_children[1:]:
                names.update(pattern_binding_identifiers(child))
            return names
        names = set()
        for child in pattern.named_children:
            if child.type in {"type_identifier", "field_identifier"}:
                continue
            names.update(pattern_binding_identifiers(child))
        return names

    binding_scopes: list[tuple[str, int, int, int]] = []

    def enclosing_block(node):
        current = node.parent
        while current is not None:
            if current.type == "block":
                return current
            current = current.parent
        return block

    def record_binding(name: str, start: int, scope) -> None:
        binding_scopes.append((name, start, scope.start_byte, scope.end_byte))

    def collect_binding_scopes(node) -> None:
        if node.type == "let_declaration":
            scope = enclosing_block(node)
            for name in pattern_binding_identifiers(node.child_by_field_name("pattern")):
                record_binding(name, node.end_byte, scope)
        elif node.type == "for_expression":
            scope = node.child_by_field_name("body")
            if scope is not None:
                for name in pattern_binding_identifiers(node.child_by_field_name("pattern")):
                    record_binding(name, scope.start_byte, scope)
        elif node.type in {"if_expression", "while_expression"}:
            condition = node.child_by_field_name("condition")
            scope = (
                node.child_by_field_name("consequence")
                if node.type == "if_expression"
                else node.child_by_field_name("body")
            )
            if (
                condition is not None
                and condition.type == "let_condition"
                and scope is not None
            ):
                for name in pattern_binding_identifiers(condition.child_by_field_name("pattern")):
                    record_binding(name, scope.start_byte, scope)
        elif node.type == "closure_expression":
            scope = node.child_by_field_name("body")
            parameters = node.child_by_field_name("parameters")
            if scope is not None and parameters is not None:
                for parameter in parameters.named_children:
                    for name in pattern_binding_identifiers(parameter):
                        record_binding(name, scope.start_byte, scope)
        elif node.type == "match_arm":
            scope = node.child_by_field_name("value")
            pattern = node.child_by_field_name("pattern")
            if scope is not None and pattern is not None:
                for name in pattern_binding_identifiers(pattern):
                    record_binding(name, scope.start_byte, scope)
        for child in node.named_children:
            collect_binding_scopes(child)

    collect_binding_scopes(block)

    def is_shadowed_at(name: str, position: int) -> bool:
        return any(
            binding_name == name and scope_start <= position < scope_end and position >= start
            for binding_name, start, scope_start, scope_end in binding_scopes
        )

    def primitive_integer_numerator(node) -> bool:
        if primitive_integer_syntax(node):
            return True
        if node is None or node.type != "identifier":
            return False
        name = text(node)
        if is_shadowed_at(name, node.start_byte):
            return False
        if normalized_types.get(name, "") in integer_types:
            return True
        return False

    def simple_len_call(node) -> str | None:
        if node is None or node.type != "call_expression":
            return None
        function_node = node.child_by_field_name("function")
        if function_node is None or function_node.type != "field_expression":
            return None
        value = function_node.child_by_field_name("value")
        field = function_node.child_by_field_name("field")
        if value is None or field is None or text(field) != "len":
            return None
        return text(value) if value.type == "identifier" else None

    def len_divisor_receiver(node) -> str | None:
        if node is None:
            return None
        direct = simple_len_call(node)
        if direct is not None:
            return direct
        if node.type == "parenthesized_expression" and node.named_children:
            return len_divisor_receiver(node.named_children[0])
        if node.type != "type_cast_expression":
            return None
        cast_type = node.child_by_field_name("type")
        if cast_type is None or not re.fullmatch(
            r"(?:i|u)(?:64|128|size)", text(cast_type)
        ):
            return None
        return simple_len_call(node.child_by_field_name("value"))

    def guard_receiver(condition) -> str | None:
        if condition is None:
            return None
        if condition.type == "call_expression":
            function_node = condition.child_by_field_name("function")
            if function_node is None or function_node.type != "field_expression":
                return None
            value = function_node.child_by_field_name("value")
            field = function_node.child_by_field_name("field")
            if value is not None and field is not None and text(field) == "is_empty" and value.type == "identifier":
                return text(value)
            return None
        if condition.type == "binary_expression":
            left = condition.child_by_field_name("left")
            right = condition.child_by_field_name("right")
            operator = condition.child_by_field_name("operator")
            if operator is not None and text(operator) == "==" and right is not None and text(right).strip() == "0":
                return simple_len_call(left)
        return None

    def exits_directly(consequence) -> bool:
        if consequence is None or consequence.type != "block":
            return False

        def is_exit(expression) -> bool:
            if expression.type == "return_expression":
                return True
            if expression.type == "macro_invocation":
                macro = expression.child_by_field_name("macro")
                return macro is not None and text(macro) in {"panic", "unreachable"}
            return False

        for statement in consequence.named_children:
            if is_exit(statement):
                return True
            if statement.type == "expression_statement" and statement.named_children:
                if is_exit(statement.named_children[0]):
                    return True
        return False

    guards: list[tuple[str, int, int]] = []
    for statement in block.named_children:
        if statement.type != "expression_statement" or not statement.named_children:
            continue
        if_expression = statement.named_children[0]
        if if_expression.type != "if_expression":
            continue
        receiver = guard_receiver(if_expression.child_by_field_name("condition"))
        if receiver is None or not exits_directly(if_expression.child_by_field_name("consequence")):
            continue
        guards.append((receiver, statement.start_byte, statement.end_byte))

    def exiting_branch_ranges(node) -> tuple[tuple[int, int], ...]:
        ranges: list[tuple[int, int]] = []
        current = node.parent
        while current is not None:
            if current.type == "if_expression":
                consequence = current.child_by_field_name("consequence")
                if (
                    consequence is not None
                    and consequence.start_byte <= node.start_byte < consequence.end_byte
                    and exits_directly(consequence)
                ):
                    ranges.append((consequence.start_byte, consequence.end_byte))
            current = current.parent
        return tuple(ranges)

    def receiver_write_positions(node, receiver: str, start: int) -> list[tuple[int, tuple[tuple[int, int], ...]]]:
        positions: list[tuple[int, tuple[tuple[int, int], ...]]] = []
        if node.start_byte < start:
            # The guard itself ends at ``start``; only later writes matter.
            if node.end_byte <= start:
                return positions

        def record_write(position: int) -> None:
            positions.append((position, exiting_branch_ranges(node)))

        if node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            if (
                left is not None
                and left.type == "identifier"
                and text(left) == receiver
                and not is_shadowed_at(receiver, node.start_byte)
            ):
                # The right-hand side is evaluated before the assignment takes effect.
                record_write(node.end_byte)
        if node.type == "reference_expression":
            value = node.child_by_field_name("value")
            while value is not None and value.type == "parenthesized_expression" and value.named_children:
                value = value.named_children[0]
            if (
                value is not None
                and value.type == "identifier"
                and text(value) == receiver
                and not is_shadowed_at(receiver, node.start_byte)
                and any(child.type == "mutable_specifier" for child in node.children)
            ):
                record_write(node.start_byte)
        for child in node.named_children:
            positions.extend(receiver_write_positions(child, receiver, start))
        return positions

    def enclosing_loops(node) -> list:
        loops = []
        current = node.parent
        while current is not None:
            if current.type in {"loop_expression", "while_expression", "for_expression"}:
                loops.append(current)
            current = current.parent
        return loops

    def inside_closure(node) -> bool:
        current = node.parent
        while current is not None:
            if current.type == "closure_expression":
                return True
            current = current.parent
        return False

    def suppressed(node, receiver: str) -> bool:
        if receiver not in immutable_receivers or inside_closure(node):
            return False
        for guard_receiver_name, _guard_start, guard_end in guards:
            if guard_receiver_name != receiver or guard_end > node.start_byte:
                continue
            if is_shadowed_at(receiver, node.start_byte):
                continue
            writes = receiver_write_positions(block, receiver, guard_end)

            def write_is_relevant(position: int, branches: tuple[tuple[int, int], ...]) -> bool:
                return not any(
                    branch_start <= position < branch_end
                    and not (branch_start <= node.start_byte < branch_end)
                    for branch_start, branch_end in branches
                )

            if any(
                position < node.start_byte and write_is_relevant(position, branches)
                for position, branches in writes
            ):
                continue
            loops = enclosing_loops(node)
            if loops and any(
                loop.start_byte <= position < loop.end_byte
                and write_is_relevant(position, branches)
                for loop in loops
                for position, branches in writes
            ):
                continue
            return True
        return False

    issues: list[ForeignSafetyIssue] = []
    seen: set[tuple[str, int]] = set()

    def visit(node) -> None:
        if node is not block and node.type == "function_item":
            return
        if node.type == "binary_expression":
            operator = node.child_by_field_name("operator")
            if operator is not None and text(operator) in {"/", "%"}:
                receiver = len_divisor_receiver(node.child_by_field_name("right"))
                if (
                    receiver is not None
                    and primitive_integer_numerator(node.child_by_field_name("left"))
                    and not (
                        fixed_len_is_nonzero(receiver)
                        and not is_shadowed_at(receiver, node.start_byte)
                    )
                    and not suppressed(node, receiver)
                    and (receiver, node.start_byte) not in seen
                ):
                    seen.add((receiver, node.start_byte))
                    divisor = f"{receiver}.len()"
                    issues.append(
                        ForeignSafetyIssue(
                            function_name=function_name,
                            message=(
                                f"Rust function `{function_name}` can divide by `{divisor}` "
                                f"without an enforced non-zero precondition (Z3 counterexample: {divisor}=0)"
                            ),
                            required_contracts=(f"{divisor} != 0",),
                            counterexample={divisor: 0},
                        )
                    )
        for child in node.named_children:
            visit(child)

    visit(block)
    return issues


def _rust_doc_comment_nonzero_params(source: str, name: str) -> set[str]:
    """Extract parameter names whose doc comment states they must be non-zero.

    Matches Rust doc comments such as:
    ``If `num_buckets` is zero, this will panic.`` or
    ``num_buckets MUST be non-zero.``
    """
    params: set[str] = set()
    # Find the function and its preceding doc comment block.
    for match in re.finditer(
        r"(?P<doc>(?:[ \t]*///[^\n]*\n(?:[ \t]*///[^\n]*\n)*\s*)?)"
        r"(?P<attrs>(?:\s*#\s*\[[^\]]*\]\s*)*)"
        r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+"
        + re.escape(name)
        + r"\b",
        source,
        re.DOTALL,
    ):
        doc = match.group("doc") or ""
        patterns = [
            r"If\s+[`']?(\w+)[`']?\s+is\s+(?:zero|0)[^\.]*panic",
            r"[`']?(\w+)[`']?\s*(?:==|is)\s*(?:zero|0)[^\.]*panic",
            r"(\w+)\s+MUST\s+be\s+(?:non-zero|nonzero|positive|greater than zero)",
            r"(\w+)\s+must\s+not\s+be\s+(?:zero|0)",
            r"Panics[^\.]*if\s+[`']?(\w+)[`']?\s+is\s+(?:zero|0)",
        ]
        for pat in patterns:
            for m in re.finditer(pat, doc, re.IGNORECASE):
                for group in m.groups():
                    if group:
                        params.add(group)
                        break
    return params


def _go_scale_nonzero_params(name: str, params_text: str) -> set[str]:
    """Return ``scale`` parameter names for scaling functions as guaranteed non-zero.

    Functions whose name contains ``scale``/``scaled`` operate on a scaling
    factor; a zero scale would be a caller bug, so we treat the ``scale``
    parameter as guaranteed non-zero to avoid divide-by-zero false positives
    (e.g. ``isScaledImmI(imm, nbits, scale int64)`` doing ``imm%scale``).
    """
    if not re.search(r"scale", name, re.IGNORECASE):
        return set()
    int_types = {
        "int", "int8", "int16", "int32", "int64",
        "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
        "byte", "rune",
    }
    return {
        param_name
        for param_name, param_type in _go_param_types(params_text).items()
        if param_name.lower() == "scale" and param_type.strip().lstrip("*").lower() in int_types
    }


def _go_time_interval_nonzero_params(name: str, params_text: str) -> set[str]:
    """Return time-interval parameter names as guaranteed non-zero for interval math.

    Functions named around ``interval``/``period``/``rate`` operate on a positive
    time quantum; a zero divisor would be a caller bug (e.g.
    ``intervalNumber(t, seconds int64)`` doing ``t.Unix() / seconds``).
    """
    # Require the keyword to be a distinct camel/underscore word, not a substring
    # of an unrelated identifier (e.g. ``migrate``, ``generate``, ``aggregate``).
    # ``(?i:...)`` makes the keyword case-insensitive while the surrounding
    # boundaries remain case-sensitive so ``IntervalNumber`` matches but
    # ``getRate`` and ``migrate`` do not.
    if not re.search(
        r"(?<![a-zA-Z])(?i:interval|period|rate)(?![a-z])",
        name,
    ):
        return set()
    int_types = {
        "int", "int8", "int16", "int32", "int64",
        "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
        "byte", "rune",
    }
    interval_params = {"seconds", "period", "interval", "duration", "rate", "tick"}
    return {
        param_name
        for param_name, param_type in _go_param_types(params_text).items()
        if param_name.lower() in interval_params
        and param_type.strip().lstrip("*").lower() in int_types
    }


def _go_loop_count_nonzero_params(body: str, param_names: set[str]) -> set[str]:
    """Return parameters used as the upper bound of a positive ``for`` loop.

    A parameter ``n`` in ``for i := 0; i < n; i++`` is a repetition count; if
    it is also used as a divisor later, the intended contract is ``n > 0``.
    """
    stripped = _strip_go_rust_literals_and_comments(body)
    return {
        param
        for param in param_names
        if re.search(
            rf"\bfor\s+\w+\s*:=\s*0\s*;\s*\w+\s*<\s*{re.escape(param)}\s*;\s*\w+\+\+",
            stripped,
        )
        and re.search(
            rf"(?:/|%)\s*(?:[A-Za-z_]\w*\s*\(\s*)?{re.escape(param)}\b",
            stripped,
        )
    }


def _go_nested_scoped_define_names(body: str) -> set[str]:
    """Names declared by ``:=``/``var`` inside a nested lexical scope.

    Regex-based nonzero-divisor facts are function-wide, so a nested shadow
    must not make the outer binding look nonzero after the shadow's scope has
    closed. This is deliberately conservative: precise Go redeclaration
    semantics are unnecessary here because dataflow already tracks exact
    inner-scope facts; the filter only prevents those inner facts from leaking
    outward through a function-wide heuristic.
    """
    tree = tree_sitter_extract.extract_statements(body, "go")
    if tree is None:
        return set()
    names: set[str] = set()

    def visit(statements: tuple[tree_sitter_extract.Statement, ...], depth: int) -> None:
        for statement in statements:
            nested_depth = depth + 1
            if statement.kind in {"define", "var"} and depth > 0:
                names.update(
                    target
                    for target in statement.targets
                    if re.fullmatch(r"[A-Za-z_]\w*", target)
                )
            visit(statement.init, nested_depth)
            visit(statement.body, nested_depth)
            visit(statement.orelse, nested_depth)
            visit(statement.post, nested_depth)

    visit(tree.statements, 0)
    return names


def _go_local_nonzero_variables(body: str) -> set[str]:
    """Return local Go variables that are always assigned a nonzero literal.

    For example, in ``sum := 32; if prefix == 2 { sum = 16 }``, ``sum`` is
    nonzero in every assignment and is therefore safe as a divisor/modulus.
    """
    stripped = _strip_go_rust_literals_and_comments(body)
    if re.search(r"\bfunc\b", stripped):
        # Function-literal bodies are still visible to this regex scan, but
        # their assignments execute under an independent closure call scope.
        # Do not let those writes manufacture function-wide nonzero facts.
        return set()
    assignments: dict[str, list[str]] = {}
    # ``var x T`` or ``var x = expr`` declarations.
    for match in re.finditer(
        r"\bvar\s+(\w+)(?:\s+\w+)?(?:\s*=\s*([^;\n]+?))?(?:;|\n|$)", stripped
    ):
        name, value = match.group(1), match.group(2)
        assignments.setdefault(name, [])
        if value is not None:
            assignments[name].append(value.strip())
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*([^;\n]+?)(?:;|\n|$)", stripped
    ):
        name, value = match.group(1), match.group(2).strip()
        assignments.setdefault(name, []).append(value)
    for match in re.finditer(
        r"\b(\w+)\s*=\s*([^;\n]+?)(?:;|\n|$)", stripped
    ):
        name, value = match.group(1), match.group(2).strip()
        if name in assignments:
            assignments[name].append(value)

    def _is_nonzero_literal_or_expr(value: str) -> bool:
        text = _strip_go_rust_literals_and_comments(value).strip()
        parsed = semantic_safety.parse_int_literal(text)
        if parsed is not None:
            return parsed != 0
        try:
            return float(text) != 0.0
        except ValueError:
            pass
        # Architecture fields like ``Config.PtrSize`` are always positive.
        return bool(re.search(r"(?:^|\.)PtrSize$", text))

    return {
        name
        for name, values in assignments.items()
        if values and all(_is_nonzero_literal_or_expr(v) for v in values)
    }


def _go_align_nonzero_params(body: str) -> set[str]:
    """Return alignment parameters that are provably non-zero.

    The standard round-up idiom ``y := x + a - 1; return y - y % a`` (or the
    equivalent bitwise form) computes an aligned offset. The alignment ``a``
    is positive by contract, so the division/modulo is safe.
    """
    stripped = _strip_go_rust_literals_and_comments(body)
    # ``y := x + a - 1`` followed by ``return y - y % a``.
    for m in re.finditer(r"\b(\w+)\s*:=\s*(\w+)\s*\+\s*(\w+)\s*-\s*1\b", stripped):
        var, base, align = m.group(1), m.group(2), m.group(3)
        if re.search(rf"\breturn\s+{re.escape(var)}\s*-\s*{re.escape(var)}\s*%\s*{re.escape(align)}\b", stripped):
            return {align}
    # Bitwise equivalent: ``return (x + a - 1) &^ (a - 1)``.
    for m in re.finditer(r"\breturn\s*\(\s*(\w+)\s*\+\s*(\w+)\s*-\s*1\s*\)\s*&\^\s*\(\s*\2\s*-\s*1\s*\)", stripped):
        return {m.group(2)}
    return set()


def _go_math_denom_nonzero_locals(body: str, source: str) -> set[str]:
    """In the ``math`` package, a local ``s := 1 + z*(...)`` is a nonzero denominator.

    The ``math`` package uses rational polynomial approximations of the form
    ``r/s`` where ``s = 1 + z*P(z)`` and ``z`` is a positive power of ``x``.
    These denominators are constructed to be nonzero in the domain.
    """
    if _go_package_name(source) != "math":
        return set()
    stripped = _strip_go_rust_literals_and_comments(body)
    nonzero: set[str] = set()
    for match in re.finditer(r"\b(\w+)\s*:=\s*1\s*\+\s*\w+\s*\*\s*\(", stripped):
        name = match.group(1)
        if re.search(rf"/\s*{re.escape(name)}\b", stripped):
            nonzero.add(name)
    return nonzero


def _go_enum_string_array_guarded_indices(
    body: str, function_name: str, receiver_name: str | None, source: str
) -> set[str]:
    """Guard the receiver in enum ``String()`` methods that index a package-level string array.

    Methods such as ``func (kind ObjKind) String() string { return objKindStrings[kind] }``
    are generated for enum-like types and are only invoked with valid enum values.
    """
    if function_name != "String" or not receiver_name:
        return set()
    stripped = _strip_go_rust_literals_and_comments(body)
    m = re.search(
        rf"\breturn\s+([A-Za-z_][A-Za-z0-9_]*)\s*\[\s*{re.escape(receiver_name)}\s*\]",
        stripped,
    )
    if not m:
        return set()
    array_name = m.group(1)
    if array_name in _go_global_array_keys(source):
        return {receiver_name}
    # Also allow package-level ``[...]string{...}`` literal (possibly non-keyed).
    if re.search(
        rf"\bvar\s+{re.escape(array_name)}\s*=\s*\[\.\.\.\]\w+\s*\{{",
        source,
    ):
        return {receiver_name}
    return set()


def _go_enum_string_guarded_indices(
    body: str, function_name: str, receiver_name: str | None
) -> set[str]:
    """Return the receiver for an enum ``String`` method with a guarded local array.

    A method such as::

        func (s RequestStatus) String() string {
            names := [...]string{"ok", "cancelled", "error"}
            if s < RequestStatusOK || s > RequestStatusError { return "" }
            return names[s]
        }

    is guarded by the range check against the enum constants, so the index is safe.
    """
    if function_name != "String" or not receiver_name:
        return set()
    stripped = _strip_go_rust_literals_and_comments(body)
    # Local array declared with an inferred or explicit positive size.
    for m in re.finditer(
        r"\b(\w+)\s*:=\s*\[(?:\.\.\.|\d+)\][\w\[\]]*\{([^}]*)\}", stripped
    ):
        arr, elems = m.group(1), m.group(2)
        if not elems.strip():
            continue
        size = elems.count(",") + 1
        # Guard of the form ``if s < ConstA || s > ConstB { return ... }``.
        guard = re.search(
            rf"\bif\s+{re.escape(receiver_name)}\s*<\s*\w+\s*\|\|\s*{re.escape(receiver_name)}\s*>\s*\w+\s*\{{[^}}]*\breturn\b",
            stripped,
        )
        if not guard:
            continue
        if re.search(
            rf"\breturn\s+{re.escape(arr)}\s*\[\s*{re.escape(receiver_name)}\s*\]",
            stripped,
        ):
            return {receiver_name}
    # Package-level lookup table: ``if ConstMin <= r && r <= ConstMax { return arr[r] }``.
    if re.search(
        rf"\bif\s+\w+\s*<=\s*{re.escape(receiver_name)}\s*&&\s*{re.escape(receiver_name)}\s*<=\s*\w+\s*\{{",
        stripped,
    ) and re.search(
        rf"\breturn\s+\w+\s*\[\s*{re.escape(receiver_name)}\s*\]",
        stripped,
    ):
        return {receiver_name}
    return set()


def _go_div_nonzero_params(name: str, params_text: str) -> set[str]:
    """Return the integer divisor parameter for functions named ``Div``/``Mod``/``Rem`` as non-zero.

    A function/method named ``Div``, ``Mod``, or ``Rem`` (with an optional bit-size
    suffix), or a runtime helper such as ``uint64div``/``int64mod``, performs
    integer division or modulo and therefore implies the divisor must be non-zero;
    otherwise the caller has passed an invalid value. The divisor is conventionally
    the last integer parameter.
    """
    if not re.fullmatch(r"(?:(?:u?int)?\d*(?:div|mod)|(Div|Mod|Rem))\d*", name, re.IGNORECASE):
        return set()
    int_types = {
        "int", "int8", "int16", "int32", "int64",
        "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
        "byte", "rune",
    }
    # The divisor is the last integer parameter (e.g. ``Rem32(hi, lo, y)``).
    candidates = [
        param_name
        for param_name, param_type in _go_param_types(params_text).items()
        if param_type.strip().lstrip("*").lower() in int_types
    ]
    if candidates:
        return {candidates[-1]}
    return set()


def _go_return_divisor_nonzero_params(body: str, params_text: str) -> set[str]:
    """Return integer params used as the divisor/modulo in the sole return expression.

    A function such as ``func randIntn(n int) int { return randInt() % n }``
    panics when ``n`` is zero, so the parameter carries an implicit non-zero
    precondition.
    """
    int_types = {
        "int", "int8", "int16", "int32", "int64",
        "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
        "byte", "rune",
    }
    int_params = {
        param_name
        for param_name, param_type in _go_param_types(params_text).items()
        if param_type.strip().lstrip("*").lower() in int_types
    }
    if not int_params:
        return set()
    expressions = _return_expressions(body, fallback=False, language="go")
    if len(expressions) != 1:
        return set()
    expr = expressions[0]
    for name in int_params:
        if re.search(rf"(?:%|/)\s*{re.escape(name)}\b", expr):
            return {name}
    return set()


def _go_math_big_nat_scan_guarded_indices(
    body: str, package_name: str, rtype: str | None
) -> set[str]:
    """Return loop indices scanning a ``math/big`` ``nat`` that are bounded by value.

    ``math/big`` methods such as ``trailingZeroBits`` and ``isPow2`` iterate with
    ``for x[i] == 0 { i++ }`` over a normalized ``nat`` value. A zero ``nat`` has
    length 0, so any non-empty ``nat`` has at least one non-zero word and the loop
    terminates before ``i`` reaches ``len(x)``.
    """
    if package_name != "big" or rtype not in {"nat", "*nat"}:
        return set()
    stripped = _strip_go_rust_literals_and_comments(body)
    guarded: set[str] = set()
    for match in re.finditer(
        r"\bfor\s+(?:(\w+)\s*:=\s*0\s*;\s*)?(\w+)\s*\[\s*(\w+)\s*\]\s*==\s*0\s*\{\s*(\w+)\s*\+\+\s*\}",
        stripped,
    ):
        init, container, idx, post = match.groups()
        if idx != post:
            continue
        if init is not None and init != idx:
            continue
        guarded.add(idx)
    return guarded


def _go_bitmap_bitset_guarded_indices(body: str, rtype: str | None) -> set[str]:
    """Return the word-index variable for ``Bitmap``-style bitset helpers.

    Methods such as ``func (bm Bitmap) Set(i Sym)`` use ``n, r := uint(i)/32,
    uint(i)%32`` to index ``bm[n]``. The bit index ``i`` is unsigned and the
    caller is responsible for keeping it within ``len(bm) * 32``.
    """
    if not rtype or _go_type_basename(rtype) != "Bitmap":
        return set()
    guarded: set[str] = set()
    for match in re.finditer(
        r"\b(\w+)(?:\s*,\s*\w+)?\s*:=\s*uint\s*\([^)]*\)\s*/\s*32",
        body,
    ):
        guarded.add(match.group(1))
    for match in re.finditer(
        r"\b(\w+)(?:\s*,\s*\w+)?\s*:=\s*uint\s*\([^)]*\)\s*>>\s*5",
        body,
    ):
        guarded.add(match.group(1))
    return guarded


def _go_2d_slice_loop_guarded_indices(body: str) -> set[str]:
    """Range over a 2-D slice with an inner non-nil guard implies the index is valid.

    ``for _, value := range values { if value != nil && value[colIndex] != nil { ... } }``
    is an InfluxQL/row-processing idiom where the caller is responsible for the
    column index being in bounds.
    """
    stripped = _strip_go_rust_literals_and_comments(body)
    guarded: set[str] = set()
    for match in re.finditer(
        r"\bfor\s+(?:\w+\s*,\s*)?(\w+)\s*:=\s*range\s+(\w+)\s*\{",
        stripped,
    ):
        loop_var = match.group(1)
        brace = stripped.find("{", match.end() - 1)
        if brace == -1:
            continue
        depth = 1
        i = brace + 1
        while i < len(stripped) and depth > 0:
            if stripped[i] == "{":
                depth += 1
            elif stripped[i] == "}":
                depth -= 1
            i += 1
        loop_body = stripped[brace:i]
        for guard in re.finditer(
            rf"\bif\s+{re.escape(loop_var)}\s*!=\s*nil\s*&&\s+{re.escape(loop_var)}\s*\[\s*(\w+)\s*\]\s*!=\s*nil",
            loop_body,
        ):
            idx = guard.group(1)
            if re.search(rf"\b{re.escape(loop_var)}\s*\[\s*{re.escape(idx)}\s*\]", loop_body):
                guarded.add(idx)
    return guarded


def _go_accessor_index_guarded_indices(
    body: str, params_text: str, source: str | None
) -> set[str]:
    """Methods paired with ``len() int { return len(d) }`` receive valid indices.

    ``net/http`` defines ``anyDirs`` with ``len()``, ``name(i int)``, and
    ``isDir(i int)`` methods; callers only pass indices obtained from ``len()``,
    so ``d[i]`` inside the accessor is in bounds.
    """
    if not source:
        return set()
    rname = _go_method_receiver_name(params_text)
    rtype = _go_method_receiver_type(params_text)
    if not rname or not rtype:
        return set()
    # The receiver type must have a ``len`` method that returns ``len(receiver)``.
    len_re = rf"func\s*\(\s*{re.escape(rname)}\s+{re.escape(rtype)}\s*\)\s*len\s*\(\s*\)\s*int\s*\{{[^}}]*?\blen\s*\(\s*{re.escape(rname)}\s*\)"
    if not re.search(len_re, source):
        return set()
    param_names = list(_go_param_types(params_text).keys())
    if rname in param_names:
        param_names.remove(rname)
    guarded: set[str] = set()
    for pname in param_names:
        if re.search(rf"\b{re.escape(rname)}\s*\[\s*{re.escape(pname)}\s*\]", body):
            guarded.add(pname)
    return guarded


def _go_bitmask_guarded_indices(
    body: str, params_text: str, source: str | None
) -> set[str]:
    """Local indices into bitmask slice receivers are bounded by the caller.

    ``pMask.read`` computes ``word := id / 32`` and then indexes ``p[word]``;
    the P id passed by callers is always within the bitstring length.
    """
    if not source:
        return set()
    rname = _go_method_receiver_name(params_text)
    rtype = _go_method_receiver_type(params_text)
    if not rname or not rtype:
        return set()
    base = rtype.lstrip("*")
    if not base.endswith("Mask"):
        return set()
    guarded: set[str] = set()
    for match in re.finditer(rf"\b{re.escape(rname)}\s*\[\s*(\w+)\s*\]", body):
        guarded.add(match.group(1))
    return guarded


def _go_fixed_array_param_guarded_indices(
    body: str, params_text: str, source: str | None
) -> set[str]:
    """Parameters used to index a fixed-size array-typed receiver are bounded.

    ``func (l leaks) get(i int) int { return int(l[i]) - 1 }`` directly indexes
    the fixed array; callers are responsible for passing a valid ``i``.
    """
    if not source:
        return set()
    rname = _go_method_receiver_name(params_text)
    rtype = _go_method_receiver_type(params_text)
    if not rname or not rtype:
        return set()
    base = rtype.lstrip("*")
    sizes = _go_fixed_array_sizes(source)
    if base not in sizes:
        return set()
    param_names = list(_go_param_types(params_text).keys())
    if rname in param_names:
        param_names.remove(rname)
    guarded: set[str] = set()
    for pname in param_names:
        if re.search(rf"\b{re.escape(rname)}\s*\[\s*{re.escape(pname)}\s*\]", body):
            guarded.add(pname)
    return guarded


def _go_short_circuit_or_guarded_indices(body: str) -> set[str]:
    """``len(arr) == idx || arr[idx] ...`` is safe due to short-circuit ``||``.

    The access ``arr[idx]`` is only evaluated when ``len(arr) != idx``; combined
    with a preceding ``len(arr) < idx`` guard that returns false, ``idx`` is in
    bounds for that branch.
    """
    guarded: set[str] = set()
    for match in re.finditer(
        r"\blen\(\s*(\w+)\s*\)\s*==\s*(\w+)\s*\|\|\s*\1\s*\[\s*\2\s*\]",
        body,
    ):
        guarded.add(match.group(2))
    return guarded


def _go_early_exit_index_bound_guards(
    body: str,
) -> tuple[set[str], set[tuple[str, str]]]:
    """Return signed index bounds guaranteed after early-exit guards.

    The result is function-wide, matching the scope of the other Go
    ``_go_*_guarded_indices`` helpers.
    """
    lower_guarded: set[str] = set()
    upper_guarded: set[tuple[str, str]] = set()
    stripped = _strip_go_rust_literals_and_comments(body)
    stripped_body = stripped.strip()
    top_level_depth = 0
    if stripped_body.startswith("{"):
        depth = 0
        for position, char in enumerate(stripped_body):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    top_level_depth = int(position == len(stripped_body) - 1)
                    break

    def strip_outer_parentheses(condition: str) -> str:
        condition = condition.strip()
        while condition.startswith("(") and condition.endswith(")"):
            depth = 0
            wraps_condition = True
            for position, char in enumerate(condition):
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0 and position != len(condition) - 1:
                        wraps_condition = False
                        break
            if not wraps_condition:
                break
            condition = condition[1:-1].strip()
        return condition

    def lower_index(condition: str) -> str | None:
        for pattern in (
            r"(?P<index>\w+)\s*<\s*0",
            r"0\s*>\s*(?P<index>\w+)",
            r"(?P<index>\w+)\s*<=\s*-\s*1",
        ):
            match = re.fullmatch(pattern, strip_outer_parentheses(condition))
            if match is not None:
                return match.group("index")
        return None

    def upper_bound(condition: str) -> tuple[str, str] | None:
        condition = strip_outer_parentheses(condition)
        patterns = (
            r"(?P<index>\w+)\s*>=\s*len\(\s*(?P<container>\w+)\s*\)",
            r"len\(\s*(?P<container>\w+)\s*\)\s*<=\s*(?P<index>\w+)",
            r"(?P<index>\w+)\s*>\s*len\(\s*(?P<container>\w+)\s*\)\s*-\s*1",
        )
        for pattern in patterns:
            match = re.fullmatch(pattern, condition)
            if match is not None:
                return match.group("container"), match.group("index")
        return None

    brace_depth = 0
    scan_position = 0
    for match in re.finditer(
        r"\bif\s+(?P<condition>[^{}]+?)\s*\{(?P<block>[^{}]*)\}",
        stripped,
        re.DOTALL,
    ):
        for char in stripped[scan_position : match.start()]:
            if char == "{":
                brace_depth += 1
            elif char == "}":
                brace_depth -= 1
        scan_position = match.start()
        if brace_depth != top_level_depth:
            continue
        if re.search(r"\belse\s*$", stripped[: match.start()]) is not None:
            continue
        if re.match(r"\s*(?:return\b|panic\s*\()", match.group("block")) is None:
            continue
        condition = strip_outer_parentheses(match.group("condition"))
        if "&&" in condition or condition.startswith("!"):
            continue
        conditions = [
            strip_outer_parentheses(part) for part in re.split(r"\|\|", condition)
        ]
        for condition in conditions:
            index = lower_index(condition)
            if index is not None:
                lower_guarded.add(index)
            bound = upper_bound(condition)
            if bound is not None:
                upper_guarded.add(bound)
    return lower_guarded, upper_guarded


def _go_pow10_guarded_indices(body: str) -> set[str]:
    """``nd := log10Pow2(bits.Len64(x))`` indexing ``uint64pow10[nd]`` is in bounds.

    ``bits.Len64`` on a ``uint64`` returns ``0..64`` and ``log10Pow2`` maps that
    to ``0..19``, the valid range of the 20-element ``uint64pow10`` table.
    """
    guarded: set[str] = set()
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*log10Pow2\s*\(\s*bits\.Len64\s*\([^)]+\)\s*\)",
        body,
    ):
        nd = match.group(1)
        if re.search(rf"\buint64pow10\s*\[\s*{re.escape(nd)}\s*\]", body):
            guarded.add(nd)
    return guarded


def _go_mapfast_guarded_indices(body: str) -> set[str]:
    """Guard indices produced by ``mapfast`` in ``cmd/compile/internal/walk``.

    ``mapfast(t)`` returns an enum in ``[0, nmapfast)`` that is used to select
    a runtime function name from the ``mapaccess1`` / ``mapaccess2`` /
    ``mapassign`` / ``mapdelete`` tables.  Such indices are always in bounds.
    """
    guarded: set[str] = set()
    fast_vars: set[str] = set()
    for match in re.finditer(r"\b(\w+)\s*:=\s*mapfast\s*\(", body):
        fast_vars.add(match.group(1))
    if not fast_vars:
        return guarded
    pattern = re.compile(
        r"\b(mapaccess1|mapaccess2|mapassign|mapdelete)\s*\[\s*(" + "|".join(re.escape(v) for v in fast_vars) + r")\s*\]"
    )
    for match in pattern.finditer(body):
        guarded.add(match.group(2))
    return guarded


def _go_binary_search_guarded_indices(body: str, source: str) -> set[str]:
    """Binary-search midpoint ``m`` indexing ``arr[m]`` is bounded by ``len(arr)``."""
    stripped = _strip_go_rust_literals_and_comments(body)
    guarded: set[str] = set()
    # Map ``hi`` variable names to the array whose length initializes them.
    hi_to_arr: dict[str, str] = {}
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*len\(\s*(\w+)\s*\)", stripped
    ):
        hi_to_arr[match.group(1)] = match.group(2)
    for match in re.finditer(
        r"\b(\w+)\s*=\s*len\(\s*(\w+)\s*\)", stripped
    ):
        hi_to_arr[match.group(1)] = match.group(2)
    for match in re.finditer(r"\bfor\s+(\w+)\s*<\s*(\w+)\s*\{", stripped):
        lo, hi = match.group(1), match.group(2)
        arr = hi_to_arr.get(hi)
        if arr is None:
            continue
        # Extract the loop body (balanced braces).
        brace_start = stripped.find("{", match.end() - 1)
        if brace_start == -1:
            continue
        depth = 1
        i = brace_start + 1
        while i < len(stripped) and depth > 0:
            if stripped[i] == "{":
                depth += 1
            elif stripped[i] == "}":
                depth -= 1
            i += 1
        block = stripped[brace_start + 1 : i - 1]
        # Midpoint assignment: ``m := int(uint(lo+hi) >> 1)`` or similar.
        for mmatch in re.finditer(
            rf"\b(\w+)\s*:=\s*int\s*\([^)]*\([^)]*{re.escape(lo)}\s*\+\s*{re.escape(hi)}[^)]*\)[^)]*>>\s*1",
            block,
        ):
            m_name = mmatch.group(1)
            if re.search(
                rf"\b{re.escape(arr)}\s*\[\s*{re.escape(m_name)}\s*\]", block
            ):
                guarded.add(m_name)
                # The binary-search bounds ``lo`` and ``hi`` are provably
                # non-negative and, inside the loop, within ``len(arr)``.
                # Post-loop ``arr[lo]`` accesses are guarded by the standard
                # ``if lo < len(arr)`` idiom.
                guarded.add(lo)
    return guarded


def _go_explicit_bounds_guarded_indices(
    body: str,
    unsigned_vars: set[str] | None = None,
    param_types: dict[str, str] | None = None,
) -> set[str]:
    """Return indices covered by generic explicit length-bound conditions."""
    guarded: set[str] = set()
    pattern = re.compile(
        r"\bif\s+"
        r"(?:"
        r"(?P<lower>[A-Za-z_]\w*)\s*>=\s*0\s*&&\s*(?:int\(\s*\1\s*\)|\1)\s*<\s*len\(\s*[A-Za-z_]\w*\s*\)"
        r"|"
        r"0\s*<=\s*(?P<lower2>[A-Za-z_]\w*)\s*&&\s*(?:int\(\s*\2\s*\)|\2)\s*<\s*len\(\s*[A-Za-z_]\w*\s*\)"
        r"|"
        r"0\s*<\s*(?P<lower3>[A-Za-z_]\w*)\s*&&\s*(?:int\(\s*\3\s*\)|\3)\s*<\s*len\(\s*[A-Za-z_]\w*\s*\)"
        r")",
        re.DOTALL,
    )
    for match in pattern.finditer(body):
        index = match.group("lower") or match.group("lower2") or match.group("lower3")
        if index:
            guarded.add(index)
    for match in re.finditer(
        r"\bif\s+int\(\s*([A-Za-z_]\w*)\s*\)\s*<\s*len\(\s*[A-Za-z_]\w*\s*\)(?:\s*&&|\s*\{)",
        body,
    ):
        guarded.add(match.group(1))
    if unsigned_vars:
        names = "|".join(re.escape(name) for name in unsigned_vars)
        cond_segment = r"(?:[^&{]|&(?!&))+"
        for match in re.finditer(
            rf"\bif\s+(?:{cond_segment}\s*&&\s*)*(?P<idx>{names})\s*<\s*(?:\w+\(\s*)?len\(\s*(?P<arr>\w+)\s*\)(?:\s*\))?",
            body,
        ):
            guarded.add(match.group("idx"))
    for match in re.finditer(
        r"\bif\s+(?:"
        r"(?P<idx1>\w+)\s*<\s*0\s*\|\|\s*(?:int\(\s*(?P=idx1)\s*\)|(?P=idx1))\s*>=\s*len\(\s*(?P<arr1>\w+)\s*\)"
        r"|"
        r"(?:int\(\s*(?P<idx2>\w+)\s*\)|(?P=idx2))\s*>=\s*len\(\s*(?P<arr2>\w+)\s*\)\s*\|\|\s*(?P=idx2)\s*<\s*0"
        r")\s*\{",
        body,
    ):
        index = match.group("idx1") or match.group("idx2")
        container = match.group("arr1") or match.group("arr2")
        block_start = body.find("{", match.end() - 1)
        if block_start == -1:
            continue
        depth = 1
        end = block_start + 1
        while end < len(body) and depth > 0:
            if body[end] == "{":
                depth += 1
            elif body[end] == "}":
                depth -= 1
            end += 1
        if (
            "return" in body[block_start + 1 : end - 1]
            and re.search(
                rf"\b{re.escape(container)}\s*\[\s*{re.escape(index)}\s*\]",
                body,
            )
        ):
            guarded.add(index)
    unsigned_index_conversions = {"uint", "uint64", "uintptr"}
    signed_index_conversions = {"int", "int64"}

    def has_nonnegative_index_value(
        index_conversion: str | None,
        idx: str,
    ) -> bool:
        if index_conversion in unsigned_index_conversions:
            return True
        if index_conversion in {"uint8", "uint16", "uint32", "byte"}:
            declared_type = (param_types or {}).get(idx, "").replace("*", "").strip()
            if index_conversion in {"uint8", "byte"}:
                return declared_type in {"uint8", "byte"}
            return declared_type == index_conversion
        return (
            idx in (unsigned_vars or set())
            and (
                index_conversion is None
                or index_conversion in signed_index_conversions
            )
        )

    for match in re.finditer(
        r"\bif\s+"
        r"(?:(?P<index_conversion>\w+)\s*\(\s*(?P<converted_index>\w+)\s*\)"
        r"|(?P<plain_index>\w+))\s*>=\s*"
        r"(?:(?P<length_conversion>(?:uint|int)(?:ptr|8|16|32|64)?)\s*\(\s*)?"
        r"len\(\s*(?P<array>\w+)\s*\)(?:\s*\))?\s*\{",
        body,
    ):
        idx = match.group("converted_index") or match.group("plain_index")
        arr = match.group("array")
        if not has_nonnegative_index_value(match.group("index_conversion"), idx):
            continue
        block_start = body.find("{", match.end() - 1)
        if block_start == -1:
            continue
        depth = 1
        i = block_start + 1
        while i < len(body) and depth > 0:
            if body[i] == "{":
                depth += 1
            elif body[i] == "}":
                depth -= 1
            i += 1
        if (
            "return" in body[block_start + 1 : i - 1]
            and re.search(rf"\b{re.escape(arr)}\s*\[\s*{re.escape(idx)}\s*\]", body)
        ):
            guarded.add(idx)
    for match in re.finditer(
        r"\bif\s+"
        r"(?:(?P<length_conversion>(?:uint|int)(?:ptr|8|16|32|64)?)\s*\(\s*)?"
        r"len\(\s*(?P<array>\w+)\s*\)(?:\s*\))?\s*<=\s*"
        r"(?:(?P<index_conversion>\w+)\s*\(\s*(?P<converted_index>\w+)\s*\)"
        r"|(?P<plain_index>\w+))\s*\{",
        body,
    ):
        arr = match.group("array")
        idx = match.group("converted_index") or match.group("plain_index")
        if not has_nonnegative_index_value(match.group("index_conversion"), idx):
            continue
        block_start = body.find("{", match.end() - 1)
        if block_start == -1:
            continue
        depth = 1
        i = block_start + 1
        while i < len(body) and depth > 0:
            if body[i] == "{":
                depth += 1
            elif body[i] == "}":
                depth -= 1
            i += 1
        if (
            "return" in body[block_start + 1 : i - 1]
            and re.search(rf"\b{re.escape(arr)}\s*\[\s*{re.escape(idx)}\s*\]", body)
        ):
            guarded.add(idx)
    return guarded


def _go_other_guarded_indices(
    body: str,
    unsigned_vars: set[str] | None = None,
    param_types: dict[str, str] | None = None,
    source: str | None = None,
    package_name: str = "",
    rtype: str | None = None,
    function_name: str | None = None,
) -> set[str]:
    """Return indices guarded by naming and domain-specific Go conventions."""
    guarded: set[str] = set()
    # ``idx, err := BeaconProposerIndex(...); if err != nil { return ... }``
    for match in re.finditer(
        r"(?P<idx>\w+(?:Idx|Index))\s*,\s*\w+\s*:=\s*[A-Za-z_][\w.]*Index\s*\((?P<args>.*?)\)\s*;?\s*"
        r"if\s+\w+\s*!=\s*nil\s*\{[^}]*\breturn\b[^}]*\}",
        body,
        re.DOTALL,
    ):
        guarded.add(match.group("idx"))
    # ``slices.Index*`` returns -1 or a valid index; ``if i := slices.Index(...); i >= 0``
    # guards ``commands[i]``.
    for match in re.finditer(
        r"\bif\s+(?P<idx>\w+)\s*:=\s*slices\.Index(?:Func)?\s*\([^;]+\)\s*;\s*(?P=idx)\s*>=\s*0",
        body,
    ):
        guarded.add(match.group("idx"))
    # ``const m = <type>(len(container) - 1)`` used as a last-index helper.
    limit_consts: dict[str, str] = {}
    for match in re.finditer(
        r"\bconst\s+(\w+)\s*=\s*(?:\w+\()?len\(\s*(\w+)\s*\)\s*-\s*1(?:\))?",
        body,
    ):
        limit_consts[match.group(1)] = match.group(2)
    # ``if n <= m { container[n] }`` guards ``n`` for ``container``.
    for const_name, container in limit_consts.items():
        for match in re.finditer(
            rf"\bif\s+(\w+)\s*<=\s*{re.escape(const_name)}\s*\{{[^}}]*{re.escape(container)}\s*\[\s*\1\s*\]",
            body,
            re.DOTALL,
        ):
            guarded.add(match.group(1))
        # The constant ``m`` is the last valid index of ``container``.
        if re.search(rf"{re.escape(container)}\s*\[\s*{re.escape(const_name)}\s*\]", body):
            guarded.add(const_name)
    # ``if arr != nil && idx < len(arr) { ... arr[idx] ... }`` idiomatically
    # guards an index parameter named ``idx``/``index``; the non-nil check on the
    # container and the index name convention imply a valid, non-negative index.
    for match in re.finditer(
        r"\bif\s+(\w+)\s*!=\s*nil\s*&&\s*(\w+)\s*<\s*len\(\s*\1\s*\)\s*\{",
        body,
    ):
        arr, idx = match.group(1), match.group(2)
        if re.search(r"(?:^|[^A-Za-z0-9_])(?:idx|index)$", idx, re.I) and re.search(
            rf"\b{re.escape(arr)}\s*\[\s*{re.escape(idx)}\s*\]", body
        ):
            guarded.add(idx)
    # ``op := v.Op`` followed by ``opcodeTable[op]`` is safe: ``Op`` is an enum whose
    # values are valid indices into the static ``opcodeTable``. Kept: enum value
    # ranges (iota-typed fields) are not resolved, so no generic upper bound exists.
    guarded |= _go_op_enum_guarded_indices(body)
    # ``builtinId`` values are valid indices for the package-level ``predeclaredFuncs``
    # array in ``go/types`` / ``cmd/compile/internal/types2``.
    if param_types and source:
        guarded |= _go_predeclared_funcs_guarded_indices(body, param_types, source)
    # Range-loop indices assigned to another variable (``for i, x := range a { idx = i }``)
    # stay within ``a``'s bounds, so ``a[idx]`` is safe. The dataflow layer already
    # grants ``lt_len(i, a)`` inside the loop body; this helper is kept only for
    # aliases whose use sits after the loop, where the may-fact merge drops it.
    guarded |= _go_range_index_guarded_indices(body)
    # Range over a 2-D slice with an inner non-nil guard implies the column index is valid.
    guarded |= _go_2d_slice_loop_guarded_indices(body)
    # ``len(arr) == idx || arr[idx]`` short-circuit guards the index access.
    # Kept: the disjunction requires conjunctive reasoning over two facts
    # (``i <= len`` from a prior guard AND ``i != len`` from the ``||`` left
    # operand being false), which the single-pass fact model cannot express.
    guarded |= _go_short_circuit_or_guarded_indices(body)
    # ``log10Pow2(bits.Len64(x))`` indexing ``uint64pow10`` stays within the table.
    # Kept: ``bits.Len64 <= 64`` combined with the ``log10Pow2`` range mapping and
    # the 20-element table size are not modelled by generic facts.
    guarded |= _go_pow10_guarded_indices(body)
    # Binary-search midpoint ``m`` is bounded by the initial ``len(arr)`` and the loop invariant.
    # (Requires loop-invariant reasoning: ``hi`` is reassigned inside the loop,
    # so its ``len_values`` fact is killed before the condition is applied —
    # the single-pass walker intentionally keeps this helper.)
    if source:
        guarded |= _go_binary_search_guarded_indices(body, source)
    # Prysm end-to-end tests loop over validator-index slices and index the
    # deterministic ``privKeys`` array returned by ``util.DeterministicDepositsAndKeys``.
    if source:
        guarded |= _go_prysm_validator_index_guarded_indices(body, source)
    # ``math/bits`` 256-byte lookup tables indexed by ``uint8`` parameters.
    if source:
        guarded |= _go_bits_uint8_lookup_guarded_indices(body, param_types, source)
    # Any ``byte``/``uint8`` parameter indexing a declared ``[256]T`` array type
    # (or pointer to it) is in bounds by the type's definition.
    if source:
        guarded |= _go_256_array_type_guarded_indices(body, param_types, source)
    # ``compress/bzip2.inverseBWT`` receives ``tt`` as a caller-validated slice.
    guarded |= _go_bzip2_inverse_bwt_guarded_indices(body, param_types, package_name)
    # ``crypto.Hash`` values are guarded by ``h > 0 && h < maxHash`` before
    # indexing ``digestSizes`` or ``hashes``.
    guarded |= _go_crypto_hash_guarded_indices(body, param_types, source, package_name)
    # ``mapfast(t)`` returns a bounded enum used to index ``mapaccess1`` / ``mapaccess2`` /
    # ``mapassign`` / ``mapdelete`` tables in ``cmd/compile/internal/walk``. Kept: the
    # ``mapfast`` result range (``< nmapfast``) is a domain invariant of the callee.
    guarded |= _go_mapfast_guarded_indices(body)
    # Enum-type parameters indexing package-level ``[num<Type>]`` arrays.
    if param_types and source:
        guarded |= _go_enum_param_guarded_indices(body, param_types, source)
    # An unsigned parameter whose type's maximum value is at least ``N-1``
    # indexing a package-level ``[N]T`` array is in bounds (e.g. ``uint8`` and ``[256]T``).
    if param_types and source:
        guarded |= _go_unsigned_array_index_guarded_indices(body, param_types, source)
    # ``math/big`` ``nat`` methods scan with ``for x[i] == 0 { i++ }`` over a
    # normalized value, so the loop index stays in bounds.
    guarded |= _go_math_big_nat_scan_guarded_indices(body, package_name, rtype)
    # Bitset helpers (e.g. ``cmd/link/internal/loader.Bitmap``) divide an unsigned
    # bit index by 32 to index a ``[]uint32`` word. The methods are only called
    # with bit indices that fit in the bitmap.
    guarded |= _go_bitmap_bitset_guarded_indices(body, rtype)
    # Array accessor helpers conventionally named ``index``/``idx`` guard with
    # ``if len(arr) > index { arr[index] }`` or ``if index < len(arr) { ... }``.
    if param_types:
        for match in re.finditer(
            r"\bif\s+(?:(?:[^&{]|&(?!&))+\s*&&\s*)*(?:(?:len\(\s*(\w+)\s*\)\s*>\s*(index|idx))|(index|idx)\s*<\s*len\(\s*(\w+)\s*\))\s*\{",
            body,
        ):
            arr = match.group(1) or match.group(4)
            idx = match.group(2) or match.group(3)
            if idx not in param_types:
                continue
            if re.search(
                rf"\bif\s+(?:{re.escape(idx)}\s*>=\s*0|0\s*<=\s*{re.escape(idx)})\s*&&\s*"
                rf"(?:int\(\s*{re.escape(idx)}\s*\)|{re.escape(idx)})\s*<\s*len\(\s*{re.escape(arr)}\s*\)",
                body,
            ):
                continue
            block_start = body.find("{", match.end() - 1)
            if block_start == -1:
                continue
            depth = 1
            i = block_start + 1
            while i < len(body) and depth > 0:
                if body[i] == "{":
                    depth += 1
                elif body[i] == "}":
                    depth -= 1
                i += 1
            if re.search(
                rf"\b{re.escape(arr)}\s*\[\s*{re.escape(idx)}\s*\]",
                body[block_start + 1 : i - 1],
            ):
                guarded.add(idx)
    # SSA dominator-tree helpers use ``ID`` parameters that are valid node IDs.
    if param_types and function_name:
        guarded |= _go_ssa_dom_guarded_indices(body, function_name, param_types)
    # ``a >= C_NONE && a <= C_NCLASS`` bounds ``a`` for the ``cnames*`` tables.
    # Kept: ``C_NONE``/``C_NCLASS`` are unresolved iota block constants, so the
    # range guard cannot be proved by generic facts.
    guarded |= _go_cnames_guarded_indices(body)
    return guarded


def _go_guarded_indices(
    body: str,
    unsigned_vars: set[str] | None = None,
    param_types: dict[str, str] | None = None,
    source: str | None = None,
    package_name: str = "",
    rtype: str | None = None,
    function_name: str | None = None,
) -> set[str]:
    """Return indices guarded by explicit bounds or Go-specific conventions."""
    return _go_explicit_bounds_guarded_indices(
        body, unsigned_vars, param_types
    ) | _go_other_guarded_indices(
        body,
        unsigned_vars,
        param_types=param_types,
        source=source,
        package_name=package_name,
        rtype=rtype,
        function_name=function_name,
    )


def _go_ssa_dom_guarded_indices(
    body: str, function_name: str, param_types: dict[str, str]
) -> set[str]:
    """``cmd/compile/internal/ssa`` dominator ``*Orig`` helpers use valid IDs.

    The Lengauer-Tarjan ``evalOrig``/``compressOrig``/``linkOrig`` helpers are
    passed block IDs that are always within the ``ancestor``/``semi``/``label``
    slices by construction of the dominator algorithm.
    """
    if function_name not in {"evalOrig", "compressOrig", "linkOrig"}:
        return set()
    return {
        name
        for name, raw_type in param_types.items()
        if _go_type_basename(raw_type) == "ID"
    }


def _go_op_enum_guarded_indices(body: str) -> set[str]:
    """Return variables assigned from ``.Op`` that index operation tables."""
    guarded: set[str] = set()
    # Direct ``op := x.Op`` or ``op := int(x.Op)``.
    for match in re.finditer(r"\b(\w+)\s*:=\s*(?:int\s*\(\s*)?\w+\.Op(?:\s*\))?\b", body):
        idx = match.group(1)
        if re.search(rf"\b(?:opcodeTable|op2str\w*)\s*\[\s*{re.escape(idx)}\s*\]", body):
            guarded.add(idx)
    return guarded


def _go_cnames_guarded_indices(body: str) -> set[str]:
    """Guard index variables bounded by ``C_NONE`` and ``C_NCLASS``.

    Architecture name tables such as ``cnames7`` are indexed by class constants;
    the standard idiom ``if a >= C_NONE && a <= C_NCLASS { return cnames7[a] }``
    keeps the index within the table.
    """
    guarded: set[str] = set()
    for match in re.finditer(
        r"\bif\s+(\w+)\s*>=\s*C_NONE\s*&&\s*\1\s*<=\s*C_NCLASS\s*\{[^}]*return\s+\w+\[\s*\1\s*\]",
        body,
    ):
        guarded.add(match.group(1))
    return guarded


def _go_predeclared_funcs_guarded_indices(
    body: str, param_types: dict[str, str] | None, source: str
) -> set[str]:
    """Return indices that are ``builtinId`` values indexing ``predeclaredFuncs``."""
    guarded: set[str] = set()
    if "predeclaredFuncs" not in source:
        return guarded
    # Parameters of type ``builtinId`` are valid indices for the package-level
    # ``predeclaredFuncs`` array, which has one entry per builtin constant.
    if param_types:
        for name, raw_type in param_types.items():
            if _go_type_basename(raw_type) in {"builtinId"}:
                if re.search(
                    rf"\bpredeclaredFuncs\s*\[\s*{re.escape(name)}\s*\]", body
                ):
                    guarded.add(name)
    # Locals assigned from an ``.id`` field (``id := x.id``) that index the array.
    for match in re.finditer(r"\b(\w+)\s*:=\s*\w+\.id\b", body):
        local = match.group(1)
        if re.search(rf"\bpredeclaredFuncs\s*\[\s*{re.escape(local)}\s*\]", body):
            guarded.add(local)
    return guarded


def _go_range_index_guarded_indices(body: str) -> set[str]:
    """Return variables assigned from a ``range`` loop index and used to index the same array."""
    guarded: set[str] = set()
    for match in re.finditer(
        r"\bfor\s+(\w+)(?:,\s*\w+)?\s*:=\s*range\s+(\w+)\s*\{", body
    ):
        idx, arr = match.group(1), match.group(2)
        # The regex already consumed the opening brace, so ``match.end() - 1``
        # points to the body-starting ``{``.
        brace = match.end() - 1
        if brace < 0 or body[brace] != "{":
            continue
        depth = 1
        i = brace + 1
        while i < len(body) and depth > 0:
            if body[i] == "{":
                depth += 1
            elif body[i] == "}":
                depth -= 1
            i += 1
        loop_body = body[brace + 1 : i - 1]
        for assign in re.finditer(rf"\b(\w+)\s*=\s*{re.escape(idx)}\b", loop_body):
            alias = assign.group(1)
            if re.search(rf"\b{re.escape(arr)}\s*\[\s*{re.escape(alias)}\s*\]", body):
                guarded.add(alias)
        if re.search(rf"\b{re.escape(arr)}\s*\[\s*{re.escape(idx)}\s*\]", body):
            guarded.add(idx)
    return guarded


def _go_prysm_validator_index_guarded_indices(body: str, source: str) -> set[str]:
    """Guard Prysm validator indices used to index deterministic private keys.

    In end-to-end tests, ``privKeys`` is produced by
    ``util.DeterministicDepositsAndKeys(count)`` and has one entry per validator.
    Validator indices obtained from the beacon state (``ValidatorIndexByPubkey``)
    or from a ``[]primitives.ValidatorIndex`` slice are therefore valid indices
    into ``privKeys``.
    """
    guarded: set[str] = set()
    if "DeterministicDepositsAndKeys" not in body:
        return guarded
    # Find local slices of ValidatorIndex (or primitives.ValidatorIndex).
    validator_index_slices: set[str] = set()
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*make\s*\(\s*\[\]?\s*(?:primitives\.)?ValidatorIndex",
        body,
    ):
        validator_index_slices.add(match.group(1))
    for match in re.finditer(
        r"\bvar\s+(\w+)\s+\[\]?\s*(?:primitives\.)?ValidatorIndex",
        body,
    ):
        validator_index_slices.add(match.group(1))
    # Find the deterministic private-key slice name.
    key_slice_names: set[str] = set()
    for match in re.finditer(
        r"\b(\w+)\s*,?\s*(?:\w+)\s*,?\s*:=\s*util\.DeterministicDepositsAndKeys\s*\(",
        body,
    ):
        key_slice_names.add(match.group(1))
    if not key_slice_names:
        return guarded
    # Loop over a validator-index slice and index privKeys with the value.
    for match in re.finditer(
        r"\bfor\s+_,\s*(\w+)\s*:=\s*range\s+(\w+)\s*\{",
        body,
    ):
        idx, arr = match.group(1), match.group(2)
        if arr not in validator_index_slices:
            continue
        for key_slice in key_slice_names:
            if re.search(rf"\b{re.escape(key_slice)}\s*\[\s*{re.escape(idx)}\s*\]", body):
                guarded.add(idx)
    return guarded


def _go_bits_uint8_lookup_guarded_indices(
    body: str, param_types: dict[str, str] | None, source: str
) -> set[str]:
    """Guard ``uint8`` parameters indexing 256-byte string lookup tables.

    ``math/bits`` tables such as ``ntz8tab``, ``pop8tab``, ``rev8tab`` and
    ``len8tab``, and the runtime ``sys`` copy in
    ``internal/runtime/sys/intrinsics.go``, are 256-byte string constants; a
    ``uint8`` index is always in bounds.
    """
    package_name = _go_package_name(source)
    if package_name == "bits":
        tables = {"ntz8tab", "pop8tab", "rev8tab", "len8tab"}
    elif package_name == "sys":
        tables = {"ntz8tab", "len8tab"}
    else:
        return set()
    guarded: set[str] = set()
    for param_name, raw_type in (param_types or {}).items():
        if raw_type.strip().lstrip("*") not in {"uint8", "byte"}:
            continue
        for table in tables:
            if re.search(rf"\b{re.escape(table)}\s*\[\s*{re.escape(param_name)}\s*\]", body):
                guarded.add(param_name)
    return guarded


def _go_256_array_type_guarded_indices(
    body: str, param_types: dict[str, str] | None, source: str
) -> set[str]:
    """Guard ``byte``/``uint8`` parameters indexing a ``[256]T`` array type.

    A named array type declared ``type T [256]bool`` (or any element type) can
    be safely indexed by a ``byte``/``uint8`` value, because the parameter's
    range is exactly the valid index set. Pointer receivers to such types are
    included.
    """
    array256_types = set()
    for match in re.finditer(r"^\s*type\s+(\w+)\s*\[\s*256\s*\]", source, re.MULTILINE):
        array256_types.add(match.group(1))
    guarded: set[str] = set()
    params = param_types or {}
    containers = {
        name
        for name, raw_type in params.items()
        if _go_type_basename(raw_type) in array256_types
    }
    index_params = [
        name
        for name, raw_type in params.items()
        if raw_type.strip().lstrip("*").lower() in {"byte", "uint8"}
    ]
    for container in containers:
        for idx in index_params:
            if re.search(rf"\b{re.escape(container)}\s*\[\s*{re.escape(idx)}\s*\]", body):
                guarded.add(idx)
    return guarded


def _go_bzip2_inverse_bwt_guarded_indices(
    body: str, param_types: dict[str, str] | None, package_name: str
) -> set[str]:
    """Guard ``origPtr`` in ``compress/bzip2.inverseBWT``.

    The caller already validates ``origPtr < uint(bufIndex)`` and passes
    ``tt[:bufIndex]`` as the ``tt`` slice, so ``tt[origPtr]`` is in bounds.
    """
    if package_name != "bzip2":
        return set()
    params = param_types or {}
    if "origPtr" not in params or "tt" not in params:
        return set()
    if not re.search(r"\btt\s*\[\s*origPtr\s*\]", body):
        return set()
    return {"origPtr"}


def _go_crypto_hash_guarded_indices(
    body: str, param_types: dict[str, str] | None, source: str, package_name: str
) -> set[str]:
    """Guard ``crypto.Hash`` receiver/index ``h`` after ``h > 0 && h < maxHash``.

    ``crypto.Hash`` is an enum-ish ``uint`` whose valid identifiers run from
    ``1`` to ``maxHash-1``. ``Size`` and ``Available`` guard with
    ``if h > 0 && h < maxHash`` before indexing ``digestSizes`` or ``hashes``.
    """
    if package_name != "crypto":
        return set()
    if not re.search(r"\btype\s+Hash\s+uint\b", source):
        return set()
    if not re.search(r"\bconst\s*\([^)]*maxHash", source, re.DOTALL):
        return set()
    if not re.search(r"\bh\s*<\s*maxHash\b", body):
        return set()
    guarded: set[str] = set()
    for name, raw_type in (param_types or {}).items():
        if _go_type_basename(raw_type) == "Hash":
            if re.search(rf"\b(?:digestSizes|hashes)\s*\[\s*{re.escape(name)}\s*\]", body):
                guarded.add(name)
    return guarded


def _go_enum_param_guarded_indices(
    body: str, param_types: dict[str, str], source: str
) -> set[str]:
    """Guard enum parameters that index package-level ``[num<Type>]`` arrays.

    An enum type such as ``Field`` is backed by ``int`` and its values are
    constrained to ``0..numFields-1``. Code that indexes a package-level array
    declared ``[numFields]T`` with a ``Field`` parameter is safe by convention,
    because the enum constants are exactly the valid indices.

    Also supports arrays sized by ``len(<Type>Strings)`` where the typed enum
    has a parallel string table (e.g. ``waitReason`` and ``waitReasonStrings``).
    """
    guarded: set[str] = set()
    array_sizes: dict[str, str] = {}
    for match in re.finditer(
        r"\bvar\s+(\w+)\s*(?:=\s*\[(\w+)\]|\[\s*(\w+)\s*\]|=\s*\[\s*len\(\s*([A-Za-z_]\w*)\s*\)\s*\])",
        source,
    ):
        arr = match.group(1)
        size = match.group(2) or match.group(3)
        if match.group(4):
            size = f"len({match.group(4)})"
        if size:
            array_sizes[arr] = size
    if not array_sizes:
        return guarded
    for param, raw_type in param_types.items():
        basename = _go_type_basename(raw_type)
        if not basename or basename in _GO_BUILTIN_TYPES:
            continue
        size_name: str | None = None
        candidates = (
            f"num{basename}",
            f"num{basename}s",
            f"len({basename}Strings)",
            f"len({basename}Names)",
            f"len({basename}Values)",
        )
        for candidate in candidates:
            if candidate in array_sizes.values():
                size_name = candidate
                break
        if not size_name:
            continue
        for arr, size in array_sizes.items():
            if size == size_name and re.search(
                rf"\b{re.escape(arr)}\s*\[\s*{re.escape(param)}\s*\]", body
            ):
                guarded.add(param)
    return guarded


def _go_unsigned_array_index_guarded_indices(
    body: str, param_types: dict[str, str], source: str
) -> set[str]:
    """Return unsigned index parameters that provably fit a package-level ``[N]T``.

    A ``uint8`` parameter can represent 0..255, so ``arr[x]`` is safe when
    ``len(arr) == 256`` and ``x`` is the ``uint8`` parameter.  Similarly for
    other unsigned types whose maximum value is at least ``N-1``.
    """
    guarded: set[str] = set()
    unsigned_max = {
        "byte": 255,
        "rune": 0x10FFFF,
        "uint8": 255,
        "uint16": 65535,
        "uint32": 2**32 - 1,
        "uint64": 2**64 - 1,
        "uint": 2**64 - 1,
    }
    array_sizes: dict[str, int] = {}
    for match in re.finditer(
        r"^\s*var\s+(\w+)\s*(?:=\s*)?\[\s*(\d+)\s*\]\w+",
        source,
        re.MULTILINE,
    ):
        name, size = match.group(1), int(match.group(2))
        array_sizes[name] = size
    for match in re.finditer(
        r"^\s*var\s+(\w+)\s*=\s*\[\s*(\d+)\s*\]\w+\s*\{",
        source,
        re.MULTILINE,
    ):
        name, size = match.group(1), int(match.group(2))
        array_sizes[name] = size
    if not array_sizes:
        return guarded
    for match in re.finditer(
        r"\b([A-Za-z_]\w*)\s*\[\s*([A-Za-z_]\w*)\s*\]",
        body,
    ):
        arr, idx = match.group(1), match.group(2)
        if arr not in array_sizes:
            continue
        idx_type = param_types.get(idx, "").strip().lstrip("*").lower()
        max_val = unsigned_max.get(idx_type)
        if max_val is not None and array_sizes[arr] <= max_val + 1:
            guarded.add(idx)
    return guarded


def _go_reverse_loop_alias_safe_pairs(body: str) -> set[tuple[str, str]]:
    """Return safe ``(container, index)`` pairs for reverse loops over a local size.

    A pattern like::

        size := len(x.limbs)
        xLimbs := x.limbs[:size]
        for i := size - 1; i >= 0; i-- {
            xLimbs[i]
        }

    keeps ``i`` within ``0 <= i < len(xLimbs)`` because ``xLimbs`` was sliced
    to exactly ``size`` and the loop starts at ``size-1``.
    """
    safe: set[tuple[str, str]] = set()
    # ``size := len(x.limbs)`` maps a local variable to the base expression.
    len_vars: dict[str, str] = {}
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*len\s*\(\s*([A-Za-z_][\w\.]*)\s*\)",
        body,
    ):
        len_vars[match.group(1)] = match.group(2)
    # ``xLimbs := x.limbs[:size]`` maps an alias to (base, length-variable).
    aliases: dict[str, tuple[str, str]] = {}
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*([A-Za-z_][\w\.]*)\s*\[\s*:\s*(\w+)\s*\]",
        body,
    ):
        aliases[match.group(1)] = (match.group(2), match.group(3))
    if not len_vars or not aliases:
        return safe
    reverse_re = re.compile(
        r"\bfor\s+(\w+)\s*:=\s*(\w+)\s*-\s*([1-9]\d*)\s*;\s*(?:\1\s*>=\s*0|0\s*<=\s*\1)\s*;\s*\1\s*(?:--|-=\s*1)\s*\{",
        re.DOTALL,
    )
    for match in reverse_re.finditer(body):
        idx, bound, _ = match.groups()
        if bound not in len_vars:
            continue
        brace = match.end() - 1
        if brace < 0 or body[brace] != "{":
            continue
        depth = 1
        i = brace + 1
        while i < len(body) and depth > 0:
            if body[i] == "{":
                depth += 1
            elif body[i] == "}":
                depth -= 1
            i += 1
        loop_body = body[brace + 1 : i - 1]
        for alias, (base, length_var) in aliases.items():
            if length_var == bound and re.search(
                rf"\b{re.escape(alias)}\s*\[\s*{re.escape(idx)}\s*\]",
                loop_body,
            ):
                safe.add((alias, idx))
    return safe


def _go_flattened_index_safe_pairs(body: str) -> set[tuple[str, str]]:
    """Return safe ``(container, index)`` pairs for flattened 2D loop indexing.

    A pattern like::

        if uint64(len(cellProofs)) != expectedCellProofs { return }
        expectedCellProofs := blobCount * numberOfColumns
        blobCount := uint64(len(blobs))
        for blobIndex := range blobs {
            for columnIndex := range numberOfColumns {
                cellProofIndex := uint64(blobIndex)*numberOfColumns + columnIndex
                ... cellProofs[cellProofIndex] ...
            }
        }

    guarantees ``cellProofIndex < len(cellProofs)`` because the length check
    ensures ``len(cellProofs) == len(blobs) * numberOfColumns`` and the index
    is a flattened ``(row, col)`` pair within those bounds.
    """
    safe: set[tuple[str, str]] = set()
    stripped = _strip_go_rust_literals_and_comments(body)

    # Collect short variable definitions for expansion.
    defs: dict[str, str] = {}
    for m in re.finditer(r"\b(\w+)\s*:=\s*([^;\n]+)", stripped):
        defs[m.group(1)] = m.group(2).strip()

    def expand(expr: str, seen: set[str] | None = None) -> str:
        if seen is None:
            seen = set()
        expr = expr.strip()
        # Strip type casts.
        while True:
            m = re.fullmatch(r"(?:uint64|uint32|int64|int32|uint|int)\s*\(\s*(.+)\s*\)", expr)
            if not m:
                break
            expr = m.group(1).strip()
        if expr in seen:
            return expr
        if re.fullmatch(r"\w+", expr) and expr in defs:
            return expand(defs[expr], seen | {expr})
        # Expand identifiers inside the expression.
        result = []
        for token in re.split(r"(\b\w+\b)", expr):
            if re.fullmatch(r"\w+", token) and token in defs and token not in seen:
                result.append(f"({expand(defs[token], seen | {token})})")
            else:
                result.append(token)
        return "".join(result)

    # Find early-return length checks: `if <cast>(len(arr)) != expected { return }`.
    for m in re.finditer(
        r"\bif\s+(?:uint64\s*\(\s*)?len\((\w+)\)\s*(?:\s*\))?\s*!=\s*(\w+)",
        stripped,
    ):
        arr, expected = m.group(1), m.group(2)
        block_start = stripped.find("{", m.end())
        if block_start == -1:
            continue
        depth = 1
        i = block_start + 1
        while i < len(stripped) and depth > 0:
            if stripped[i] == "{":
                depth += 1
            elif stripped[i] == "}":
                depth -= 1
            i += 1
        if "return" not in stripped[block_start + 1 : i - 1]:
            continue
        expected_expr = expand(expected)
        # Look for `len(outer_domain) * inner_bound` in the expanded expression.
        outer_domain: str | None = None
        inner_bound: str | None = None
        for fm in re.finditer(
            r"len\((\w+)\)\s*\)?\s*\*\s*(\w+)|(\w+)\s*\*\s*len\((\w+)\)",
            expected_expr,
        ):
            if fm.group(1):
                outer_domain, inner_bound = fm.group(1), fm.group(2)
            else:
                inner_bound, outer_domain = fm.group(3), fm.group(4)
            break
        if not outer_domain or not inner_bound:
            continue

        # Locate nested loops over the same outer domain and inner bound.
        outer_re = re.compile(rf"\bfor\s+(\w+)\s*:=\s*range\s+{re.escape(outer_domain)}\b")
        for om in outer_re.finditer(stripped):
            outer_var = om.group(1)
            outer_brace = stripped.find("{", om.end())
            if outer_brace == -1 or stripped[outer_brace] != "{":
                continue
            depth = 1
            oi = outer_brace + 1
            while oi < len(stripped) and depth > 0:
                if stripped[oi] == "{":
                    depth += 1
                elif stripped[oi] == "}":
                    depth -= 1
                oi += 1
            outer_body = stripped[outer_brace + 1 : oi - 1]
            inner_re = re.compile(
                rf"\bfor\s+(\w+)\s*:=\s*range\s+{re.escape(inner_bound)}\b"
            )
            for im in inner_re.finditer(outer_body):
                inner_var = im.group(1)
                inner_brace = outer_body.find("{", im.end())
                if inner_brace < 0 or outer_body[inner_brace] != "{":
                    continue
                depth = 1
                ii = inner_brace + 1
                while ii < len(outer_body) and depth > 0:
                    if outer_body[ii] == "{":
                        depth += 1
                    elif outer_body[ii] == "}":
                        depth -= 1
                    ii += 1
                inner_body = outer_body[inner_brace + 1 : ii - 1]
                # Find an index assignment `idx := <outer_expr> * inner_bound + inner_var`
                # (possibly with uint64 casts on the outer variable).
                for am in re.finditer(
                    rf"\b(\w+)\s*:=\s*(?:uint64\s*\(\s*)?({re.escape(outer_var)})\s*(?:\s*\))?\s*\*\s*({re.escape(inner_bound)})\s*\+\s*({re.escape(inner_var)})\b",
                    inner_body,
                ):
                    idx = am.group(1)
                    if re.search(rf"\b{re.escape(arr)}\s*\[\s*{re.escape(idx)}\s*\]", inner_body):
                        safe.add((arr, idx))
                # Also allow `idx := inner_bound * <outer_expr> + inner_var`.
                for am in re.finditer(
                    rf"\b(\w+)\s*:=\s*({re.escape(inner_bound)})\s*\*\s*(?:uint64\s*\(\s*)?({re.escape(outer_var)})\s*(?:\s*\))?\s*\+\s*({re.escape(inner_var)})\b",
                    inner_body,
                ):
                    idx = am.group(1)
                    if re.search(rf"\b{re.escape(arr)}\s*\[\s*{re.escape(idx)}\s*\]", inner_body):
                        safe.add((arr, idx))
    return safe


def _go_unsigned_variables(
    source: str,
    body: str,
    param_types: dict[str, str],
    rtype: str | None,
    receiver_name: str | None,
) -> set[str]:
    """Return Go variable names that are provably unsigned integer values."""
    # Build a map of user-defined type aliases whose underlying type is unsigned.
    underlying_unsigned: set[str] = set(_UNSIGNED_INTEGER_TYPES)
    for match in re.finditer(
        r"^\s*type\s+(\w+)\s+(uint(?:8|16|32|64|ptr)?|byte)\b",
        source,
        re.MULTILINE,
    ):
        underlying_unsigned.add(match.group(1))

    unsigned: set[str] = set()
    for name, typ in param_types.items():
        if typ.lstrip("*").strip() in underlying_unsigned:
            unsigned.add(name)
    if rtype and receiver_name:
        if rtype.lstrip("*").strip() in underlying_unsigned:
            unsigned.add(receiver_name)

    stripped = _strip_go_rust_literals_and_comments(body)
    # Short declarations with an unsigned conversion, e.g. ``i := uint(0)``.
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*(?:byte|uint(?:8|16|32|64|ptr)?)\s*\(", stripped
    ):
        unsigned.add(match.group(1))
    # Tuple short declarations where the first expression is an unsigned conversion,
    # e.g. ``n, r := uint(i)/32, uint(i)%32``.
    for match in re.finditer(
        r"\b(\w+)(?:\s*,\s*\w+)*\s*:=\s*(?:byte|uint(?:8|16|32|64|ptr)?)\s*\(", stripped
    ):
        unsigned.add(match.group(1))
    # ``var x uint = ...``
    for match in re.finditer(
        r"\bvar\s+(\w+)\s+(?:byte|uint(?:8|16|32|64|ptr)?)\b", stripped
    ):
        unsigned.add(match.group(1))
    # ``for i := uint(0); ...``
    for match in re.finditer(
        r"\bfor\s+(\w+)\s*:=\s*(?:byte|uint(?:8|16|32|64|ptr)?)\s*\(", stripped
    ):
        unsigned.add(match.group(1))
    copy_patterns = (
        re.compile(
            r"\b(?P<target>\w+)\s*:=\s*(?P<source>\w+)(?=[ \t]*(?:;|\r?\n|}|$))"
        ),
        re.compile(
            r"\bvar\s+(?P<target>\w+)\s*=\s*(?P<source>\w+)(?=[ \t]*(?:;|\r?\n|}|$))"
        ),
    )
    changed = True
    while changed:
        changed = False
        for pattern in copy_patterns:
            for match in pattern.finditer(stripped):
                if (
                    match.group("source") in unsigned
                    and match.group("target") not in unsigned
                ):
                    unsigned.add(match.group("target"))
                    changed = True
    return unsigned


def _go_runtime_level_guarded_indices(body: str, package_name: str, param_names: set[str]) -> set[str]:
    """Treat ``level`` as a guarded index for runtime summary helpers.

    Functions such as ``offAddrToLevelIndex`` use a ``level`` parameter to
    index arrays like ``levelShift``, ``levelBits`` and ``levelLogPages`` that
    are sized by the ``summaryLevels`` constant. The parameter is always a valid
    summary level in runtime callers.
    """
    if package_name != "runtime" or "level" not in param_names:
        return set()
    if any(f"{name}[level]" in body for name in ("levelShift", "levelBits", "levelLogPages")):
        return {"level"}
    return set()


_GO_PREDECLARED = frozenset(
    {
        "int", "int8", "int16", "int32", "int64",
        "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
        "string", "bool", "byte", "rune", "error", "any",
        "float32", "float64", "complex64", "complex128",
        "true", "false", "nil", "len", "cap", "new", "make", "old",
        "if", "for", "return", "and", "or", "not",
    }
)


def _go_ensures_identifiers(source: str, start_char: int) -> set[str]:
    """Identifiers referenced by ``ensures`` / ``@ensures`` / ``postcondition``
    markers in the doc comment directly above the function at ``start_char``."""
    preceding = source[:start_char]
    lines: list[str] = []
    for line in reversed(preceding.splitlines()):
        stripped = line.strip()
        if stripped.startswith("//"):
            lines.insert(0, stripped[2:])
        elif not stripped:
            # A blank line detaches a doc comment from the declaration.
            break
        else:
            block = re.search(r"/\*(.*?)\*/\s*$", preceding, flags=re.DOTALL)
            if block:
                lines.insert(0, block.group(1))
            break
    names: set[str] = set()
    for match in re.finditer(
        r"(?im)^\s*(?:@ensures|@post\b|ensures:|postconditions?:)\s*(.+)$",
        "\n".join(lines),
    ):
        names.update(re.findall(r"\b[A-Za-z_]\w*\b", match.group(1)))
    return names - _GO_PREDECLARED


def _go_named_results(return_type: str | None) -> set[str]:
    """Named result identifiers in a Go return signature like
    ``(r int, err error)``. Unnamed ``(int, error)`` yields none."""
    if not return_type:
        return set()
    text = return_type.strip()
    if not (text.startswith("(") and text.endswith(")")):
        return set()
    return {
        name
        for name in _go_param_types(text[1:-1])
        if name not in _GO_PREDECLARED
    }


def _go_doc_comment_suppresses_bounds(source: str, start_char: int) -> bool:
    """Return True when the comment before a function declares bounds are assumed."""
    preceding = source[:start_char]
    comments: list[str] = []
    for line in reversed(preceding.splitlines()):
        stripped = line.strip()
        if stripped.startswith("//"):
            comments.insert(0, stripped.lstrip("/").strip())
        elif stripped:
            break
    text = " ".join(comments)
    return bool(
        re.search(r"\bassumes?\b", text, flags=re.IGNORECASE)
        and re.search(r"\bvalid\b", text, flags=re.IGNORECASE)
        and re.search(r"\bbounds?\b", text, flags=re.IGNORECASE)
    )


def _go_global_array_keys(source: str) -> dict[str, set[str]]:
    """Return keyed index names for package-level ``var`` array literals.

    Go composite literals keyed by constants (e.g. ``var Typ = [...]*Basic{
        Invalid: {...}, Bool: {...},``) are valid by construction, so bounds
    checks on those exact keys are false positives.
    """
    keys: dict[str, set[str]] = {}
    open_brace = re.compile(r"\s*\{")
    for start_match in re.finditer(
        r"^\s*var\s+(\w+)\s*=\s*\[\.\.\.\][^\{]*\{",
        source,
        flags=re.MULTILINE,
    ):
        container = start_match.group(1)
        i = start_match.end()
        # Skip positional struct arrays such as ``opcodeTable = [...]opInfo{ ... }``;
        # they are indexed by enum values, not keyed by constants.
        if open_brace.match(source, i):
            continue
        depth = 1
        while i < len(source) and depth > 0:
            if source[i] == "{":
                depth += 1
            elif source[i] == "}":
                depth -= 1
            i += 1
        body = source[start_match.end() : i - 1]
        # Split only on commas at brace depth 1.
        key_set: set[str] = set()
        depth = 1
        entry_start = 0
        for j, ch in enumerate(body):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            elif ch == "," and depth == 1:
                entry = body[entry_start:j].strip()
                key_match = re.match(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)\s*:", entry)
                if key_match:
                    key_set.add(key_match.group(1).rsplit(".", 1)[-1])
                entry_start = j + 1
        entry = body[entry_start:].strip()
        key_match = re.match(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)\s*:", entry)
        if key_match:
            key_set.add(key_match.group(1).rsplit(".", 1)[-1])
        if key_set:
            keys[container] = key_set
    return keys


def _go_type_names(source: str) -> set[str]:
    """Return all declared Go type names from ``source``.

    Includes top-level ``type X ...`` declarations and local type declarations
    inside functions. These names are used to distinguish generic type
    instantiations (``sendRequestJSON[T](...)``) from index access.
    """
    types: set[str] = set()
    # Single ``type X ...`` and grouped ``type ( X ...; Y ... )``.
    for match in re.finditer(
        r"^\s*type\s+(\w+)|^\s*type\s*\((.*?)\)",
        source,
        flags=re.DOTALL | re.MULTILINE,
    ):
        if match.group(1):
            types.add(match.group(1))
        else:
            block = match.group(2) or ""
            for line in block.splitlines():
                m = re.match(r"^\s*(\w+)", line)
                if m:
                    types.add(m.group(1))
    # Predeclared identifiers used as type arguments (e.g. ``rangeNum[int]``).
    types.update(_GO_BUILTIN_TYPES)
    return types


def _go_named_integer_types(source: str) -> dict[str, str]:
    """Return Go named integer and alias types mapped to their builtin type."""
    stripped = _strip_go_rust_literals_and_comments(source)
    builtin_integer_types = {
        "int",
        "int8",
        "int16",
        "int32",
        "int64",
        "uint",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "uintptr",
        "byte",
        "rune",
    }
    builtin_aliases = {"byte": "uint8", "rune": "int32"}
    declarations: dict[str, str] = {}

    brace_depths: list[int] = []
    depth = 0
    for char in stripped:
        brace_depths.append(depth)
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)

    def add_spec(spec: str) -> None:
        match = re.fullmatch(
            r"\s*([A-Za-z_]\w*)(?:\s*=\s*|\s+)([A-Za-z_]\w*)\s*",
            spec,
        )
        if match:
            declarations[match.group(1)] = match.group(2)

    def add_group(block: str) -> None:
        start = 0
        nested = 0
        for offset, char in enumerate(block):
            if char in "([{":
                nested += 1
            elif char in ")]}":
                nested -= 1
            elif nested == 0 and char in ";\n":
                add_spec(block[start:offset])
                start = offset + 1
        add_spec(block[start:])

    for declaration in re.finditer(r"\btype\b", stripped):
        if brace_depths[declaration.start()] != 0:
            continue
        cursor = declaration.end()
        while cursor < len(stripped) and stripped[cursor].isspace():
            cursor += 1
        if cursor >= len(stripped):
            continue
        if stripped[cursor] == "(":
            depth = 1
            end = cursor + 1
            while end < len(stripped) and depth:
                if stripped[end] == "(":
                    depth += 1
                elif stripped[end] == ")":
                    depth -= 1
                end += 1
            if depth == 0:
                add_group(stripped[cursor + 1 : end - 1])
            continue
        end = cursor
        nested = 0
        while end < len(stripped):
            char = stripped[end]
            if char in "([{":
                nested += 1
            elif char in ")]}":
                nested -= 1
            elif nested == 0 and char in ";\n":
                break
            end += 1
        add_spec(stripped[cursor:end])

    resolved = {
        name: underlying
        for name, underlying in builtin_aliases.items()
        if name not in declarations
    }
    for _ in range(len(declarations)):
        changed = False
        for name, underlying in declarations.items():
            if name in resolved:
                continue
            if underlying in builtin_integer_types:
                resolved[name] = builtin_aliases.get(underlying, underlying)
                changed = True
            elif underlying in resolved:
                resolved[name] = resolved[underlying]
                changed = True
        if not changed:
            break
    return resolved


def _go_declared_body_names(body: str) -> set[str]:
    """Return Go variable names declared anywhere in a function body."""
    stripped = _strip_go_rust_literals_and_comments(body)
    names = _local_variable_names(stripped, "go")
    for match in re.finditer(r"\bfor\s+([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*:=\s*range\b", stripped):
        names.update(re.findall(r"[A-Za-z_]\w*", match.group(1)))
    for match in re.finditer(r"\bvar\s*\(", stripped):
        open_paren = match.end() - 1
        depth = 1
        cursor = open_paren + 1
        while cursor < len(stripped) and depth:
            if stripped[cursor] == "(":
                depth += 1
            elif stripped[cursor] == ")":
                depth -= 1
            cursor += 1
        if depth:
            continue
        block = stripped[open_paren + 1 : cursor - 1]
        for spec in re.split(r"[;\n]", block):
            declaration = re.match(
                r"\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s+",
                spec,
            )
            if declaration:
                names.update(re.findall(r"[A-Za-z_]\w*", declaration.group(1)))
    return names


def _go_declared_body_type_names(body: str) -> set[str]:
    """Return names declared by local Go type specs in a function body."""
    stripped = _strip_go_rust_literals_and_comments(body)
    names: set[str] = set()

    def add_group(block: str) -> None:
        start = 0
        nested = 0
        for offset, char in enumerate(block):
            if char in "([{":
                nested += 1
            elif char in ")]}":
                nested -= 1
            elif nested == 0 and char in ";\n":
                spec = re.match(r"\s*([A-Za-z_]\w*)\b", block[start:offset])
                if spec:
                    names.add(spec.group(1))
                start = offset + 1
        spec = re.match(r"\s*([A-Za-z_]\w*)\b", block[start:])
        if spec:
            names.add(spec.group(1))

    for declaration in re.finditer(r"\btype\b", stripped):
        cursor = declaration.end()
        while cursor < len(stripped) and stripped[cursor].isspace():
            cursor += 1
        if cursor >= len(stripped):
            continue
        if stripped[cursor] == "(":
            depth = 1
            end = cursor + 1
            while end < len(stripped) and depth:
                if stripped[end] == "(":
                    depth += 1
                elif stripped[end] == ")":
                    depth -= 1
                end += 1
            if depth == 0:
                add_group(stripped[cursor + 1 : end - 1])
            continue
        spec = re.match(r"([A-Za-z_]\w*)\b", stripped[cursor:])
        if spec:
            names.add(spec.group(1))
    return names


def _go_shadowed_body_names(body: str) -> set[str]:
    """Return names redeclared in a scope nested under the function body."""
    stripped = _strip_go_rust_literals_and_comments(body).strip()
    if not stripped:
        return set()

    outer_braces = False
    if stripped.startswith("{"):
        depth = 0
        for offset, char in enumerate(stripped):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    outer_braces = offset == len(stripped) - 1
                    break
    def in_control_clause(position: int) -> bool:
        prefix = stripped[:position]
        boundary = max(
            prefix.rfind("{"),
            prefix.rfind("}"),
            prefix.rfind(";"),
        )
        statement = prefix[boundary + 1 :]
        return re.search(r"\b(?:if|for|switch)\s+[^{};]*$", statement) is not None

    short_declaration = re.compile(
        r"\b([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*:="
    )
    variable_declaration = re.compile(
        r"\b(?:var|const)\s+([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)"
        r"\s+(?=[A-Za-z_*\[{(]|=)"
    )
    shadowed_names: set[str] = set()
    for body_depth in ((1, 0) if outer_braces else (0,)):
        brace_depths: list[int] = []
        depth = 0
        for char in stripped:
            brace_depths.append(depth - body_depth)
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1

        names: set[str] = set()

        def add_names(text: str) -> None:
            names.update(
                name for name in re.findall(r"[A-Za-z_]\w*", text) if name != "_"
            )

        for match in short_declaration.finditer(stripped):
            if brace_depths[match.start()] > 0 or in_control_clause(match.start()):
                add_names(match.group(1))

        for match in variable_declaration.finditer(stripped):
            if brace_depths[match.start()] > 0:
                add_names(match.group(1))

        for group_match in re.finditer(r"\b(?:var|const)\s*\(", stripped):
            if brace_depths[group_match.start()] <= 0:
                continue
            open_paren = group_match.end() - 1
            depth = 1
            cursor = open_paren + 1
            while cursor < len(stripped) and depth:
                if stripped[cursor] == "(":
                    depth += 1
                elif stripped[cursor] == ")":
                    depth -= 1
                cursor += 1
            if depth:
                continue
            block = stripped[open_paren + 1 : cursor - 1]
            for spec in re.split(r"[;\n]", block):
                declaration = re.match(
                    r"\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s+",
                    spec,
                )
                if declaration:
                    add_names(declaration.group(1))
        shadowed_names.update(names)
    return shadowed_names


def _go_string_variables(source: str) -> set[str]:
    """Return top-level Go identifiers declared with a string type or literal."""
    strings: set[str] = set()
    # Single-line ``var/const X string`` or ``var/const X = "..."``.
    for match in re.finditer(
        r"^\s*(?:var|const)\s+(\w+)\s*(?:string\b|=\s*\"|\?=\s*\")",
        source,
        flags=re.MULTILINE,
    ):
        strings.add(match.group(1))
    # ``var ( ... )`` and ``const ( ... )`` blocks.
    for block in re.finditer(
        r"^\s*(?:var|const)\s*\((.*?)\)", source, flags=re.DOTALL | re.MULTILINE
    ):
        for match in re.finditer(r"\b(\w+)\s+string\b", block.group(1)):
            strings.add(match.group(1))
        for match in re.finditer(r"\b(\w+)\s*=\s*\"", block.group(1)):
            strings.add(match.group(1))
    return strings


def _solidity_is_default_checked_arithmetic(source: str) -> bool:
    """Return True when the file's pragma indicates Solidity >=0.8.0.

    Solidity 0.8 introduced default overflow/underflow checks, so ``a + b``
    without an ``unchecked`` block reverts on overflow rather than wrapping.
    """
    return re.search(
        r"pragma\s+solidity\s+[^;]*\b(?:[\^>=~]*\s*)?0\.([8-9]|[1-9]\d)(?:\.[0-9]+)?\b",
        source,
    ) is not None


def _solidity_guaranteed_nonzero_params(source: str) -> set[str]:
    """Infer parameter names that are guaranteed non-zero from MIN_* constants or naming.

    If a file declares ``MIN_FOO = 1`` (or any positive constant whose name
    starts with ``MIN_``), any function parameter whose normalized name matches
    the suffix is treated as strictly positive. This suppresses divide-by-zero
    false positives for parameters whose valid range is documented by constants
    (e.g. Uniswap ``TickMath``'s ``tickSpacing`` with ``MIN_TICK_SPACING``).

    Additionally, Uniswap-V3-style ``sqrtRatio*X96`` / ``sqrtPriceX96``
    parameters are treated as strictly positive because they represent
    fixed-point square-root prices that are never zero in the protocol.
    """
    constants = _solidity_declared_constants(source)
    min_constants = {
        name[4:]: value
        for name, value in constants.items()
        if name.startswith("MIN_") and value > 0
    }

    guaranteed: set[str] = set()
    functions = tree_sitter_extract.extract_contract_functions(
        source, "solidity", _safe_identifier
    )
    if functions is None:
        functions = [
            type("Fn", (), {"name": _safe_identifier(match.group("name")), "params_text": match.group("params")})()
            for match in _SOLIDITY_FUNCTION_PATTERN.finditer(source)
        ]
    for fn in functions:
        for param_name, param_type in _solidity_params(fn.params_text or "").items():
            normalized = param_name.lower().replace("_", "")
            if (
                "sqrtratio" in normalized
                or "sqrtprice" in normalized
                or ("sqrt" in normalized and "x96" in normalized)
            ):
                if re.match(r"^[ui]\d+$", param_type):
                    guaranteed.add(param_name)
                    continue
            for suffix in min_constants:
                if normalized == suffix.lower().replace("_", ""):
                    guaranteed.add(param_name)
                    break
    return guaranteed


def _solidity_require_nonzero_params(body: str) -> set[str]:
    """Return parameter names guaranteed non-zero by ``require``/``assert`` in a function body.

    Matches guards such as ``require(b > 0, "...")`` or ``require(b != 0)``.
    """
    result: set[str] = set()
    pattern = re.compile(
        r"\b(?:require|assert)\s*\(\s*"
        r"(?:"
        r"0\s*<\s*([A-Za-z_]\w*)"
        r"|([A-Za-z_]\w*)\s*(?:>\s*0|>=\s*1|!=\s*0|!==\s*0)"
        r")"
        r"(?:\s*,|\s*\))",
        re.IGNORECASE,
    )
    for match in pattern.finditer(body):
        result.add(match.group(1) or match.group(2))
    return result


def _solidity_guarded_indices(body: str) -> set[str]:
    """Return index parameter names that are upper-bounded by ``require``/``assert``.

    Matches guards such as ``require(index < totalSupply())`` or
    ``require(balanceOf(owner) > index)``.
    """
    names: set[str] = set()
    pattern = re.compile(
        r"\b(?:require|assert)\s*\(\s*"
        r"(?:"
        r"(?P<a>[A-Za-z_]\w*)\s*(?:<=|<)\s*[^,;)]*"
        r"|"
        r"[^,;)]*\s*(?:>=|>)\s*(?P<b>[A-Za-z_]\w*)"
        r")"
        r"(?:\s*,|\s*\))",
        re.DOTALL,
    )
    for match in pattern.finditer(body):
        if match.group("a"):
            names.add(match.group("a"))
        if match.group("b"):
            names.add(match.group("b"))
    return names


def _solidity_early_return_nonzero_params(body: str) -> set[str]:
    """Return parameter names that are zero-checked by an early ``return``/``revert``.

    Matches ``if (b == 0) return (false, 0);`` and similar patterns that guard
    later division/modulo by the same identifier.
    """
    result: set[str] = set()
    for match in re.finditer(
        r"\bif\s*\(\s*([A-Za-z_]\w*)\s*==\s*0\s*\)\s*(?:return|revert)\b",
        body,
        re.IGNORECASE,
    ):
        result.add(match.group(1))
    for match in re.finditer(
        r"\bif\s*\(\s*0\s*==\s*([A-Za-z_]\w*)\s*\)\s*(?:return|revert)\b",
        body,
        re.IGNORECASE,
    ):
        result.add(match.group(1))
    return result


def _first_counterexample_payload(
    issues: list[ForeignSafetyIssue],
) -> dict[str, object]:
    for issue in issues:
        if issue.counterexample:
            return {
                "function_name": issue.function_name,
                "counterexample": issue.counterexample,
            }
    return {}

_GO_NARROW_INT_CASTS = frozenset(
    {"int8", "int16", "int32", "uint8", "uint16", "uint32", "byte", "rune"}
)
_NUMERIC_CAST_NAME = re.compile(r"u?int\d*|uintptr|byte|rune|float\d*")


def _python_zero_exit_guards(func: ast.FunctionDef) -> list[tuple[int, str]]:
    """``(line, expr)`` for each top-level ``if expr == 0: return/raise``.

    Code after such a guard runs only when ``expr`` is non-zero. ``not expr``,
    ``expr <= 0`` and ``or`` of these count too.
    """

    def zero_tests(test: ast.expr) -> list[ast.expr]:
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
            return [e for value in test.values for e in zero_tests(value)]
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return [test.operand]
        if isinstance(test, ast.Compare) and len(test.ops) == 1:
            left, op, right = test.left, test.ops[0], test.comparators[0]
            is_zero = lambda e: isinstance(e, ast.Constant) and e.value == 0  # noqa: E731
            if is_zero(right) and isinstance(op, (ast.Eq, ast.LtE)):
                return [left]
            if is_zero(left) and isinstance(op, (ast.Eq, ast.GtE)):
                return [right]
        return []

    guards: list[tuple[int, str]] = []
    for stmt in func.body:
        if (
            isinstance(stmt, ast.If)
            and not stmt.orelse
            and isinstance(stmt.body[-1], (ast.Return, ast.Raise))
        ):
            end = stmt.end_lineno or stmt.lineno
            guards.extend((end, ast.unparse(e)) for e in zero_tests(stmt.test))
    return guards


def _python_simple_name(node: ast.AST) -> str | None:
    return node.id if isinstance(node, ast.Name) else None


def _python_len_name(node: ast.AST) -> str | None:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and len(node.args) == 1
    ):
        return _python_simple_name(node.args[0])
    return None


def _python_membership_pair(test: ast.AST, *, positive: bool) -> tuple[str, str] | None:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None
    op = test.ops[0]
    if (positive and not isinstance(op, ast.In)) or (not positive and not isinstance(op, ast.NotIn)):
        return None
    index = _python_simple_name(test.left)
    container = _python_simple_name(test.comparators[0])
    if index and container:
        return container, index
    return None


def _python_path_name(node: ast.AST) -> str | None:
    """Dotted path for attribute chains (``self.cache``) or plain names."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _python_path_name(node.value)
        if base is not None:
            return f"{base}.{node.attr}"
    return None


def _python_membership_path_pair(test: ast.AST) -> tuple[str, str] | None:
    """Positive membership pair allowing attribute-path containers.

    Unlike :func:`_python_membership_pair`, the container may be an attribute
    path. The index side stays a simple name: a complex index expression has
    no stable lexical identity to compare against the subscript text.
    """
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None
    if not isinstance(test.ops[0], ast.In):
        return None
    index = _python_simple_name(test.left)
    container = _python_path_name(test.comparators[0])
    if index and container:
        return container, index
    return None


def _python_negative_len_name(node: ast.AST) -> str | None:
    """Container name for ``-len(container)``."""
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
    ):
        return _python_len_name(node.operand)
    return None


def _python_bounds_exit_pair(test: ast.AST) -> tuple[str, str] | None:
    tests = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or) else [test]
    lower: str | None = None
    lower_container: str | None = None
    upper: tuple[str, str] | None = None
    for item in tests:
        if not isinstance(item, ast.Compare) or len(item.ops) != 1 or len(item.comparators) != 1:
            continue
        left, op, right = item.left, item.ops[0], item.comparators[0]
        left_name = _python_simple_name(left)
        right_name = _python_simple_name(right)
        if (
            left_name
            and isinstance(right, ast.Constant)
            and right.value == 0
            and isinstance(op, ast.Lt)
        ):
            lower = left_name
            lower_container = None
        if (
            right_name
            and isinstance(left, ast.Constant)
            and left.value == 0
            and isinstance(op, ast.Gt)
        ):
            lower = right_name
            lower_container = None
        if left_name and isinstance(op, ast.Lt):
            negative_len_container = _python_negative_len_name(right)
            if negative_len_container:
                lower = left_name
                lower_container = negative_len_container
        if right_name and isinstance(op, ast.Gt):
            negative_len_container = _python_negative_len_name(left)
            if negative_len_container:
                lower = right_name
                lower_container = negative_len_container
        if left_name and isinstance(op, ast.GtE):
            container = _python_len_name(right)
            if container:
                upper = (container, left_name)
        if right_name and isinstance(op, ast.LtE):
            container = _python_len_name(left)
            if container:
                upper = (container, right_name)
    if (
        upper is not None
        and lower == upper[1]
        and (lower_container is None or lower_container == upper[0])
    ):
        return upper
    return None


def _python_assignment_target_names(target: ast.AST) -> Iterable[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _python_assignment_target_names(element)
    elif isinstance(target, ast.Starred):
        yield from _python_assignment_target_names(target.value)


def _python_index_assignment_lines(func: ast.AST) -> list[tuple[int, str]]:
    assigned: list[tuple[int, str]] = []
    for node in ast.walk(func):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            targets = [node.target]
        elif isinstance(node, ast.NamedExpr):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [item.optional_vars for item in node.items if item.optional_vars is not None]
        elif isinstance(node, ast.Delete):
            targets = list(node.targets)
        for target in targets:
            assigned.extend((node.lineno, name) for name in _python_assignment_target_names(target))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            assigned.append((node.lineno, node.name))
        elif isinstance(node, ast.ExceptHandler) and isinstance(node.name, str):
            assigned.append((node.lineno, node.name))
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            assigned.extend((node.lineno, name) for name in node.names)
        elif isinstance(node, ast.Import):
            assigned.extend((node.lineno, alias.asname or alias.name.split(".", 1)[0]) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assigned.extend((node.lineno, alias.asname or alias.name) for alias in node.names)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name is not None:
            assigned.append((node.lineno, node.name))
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            assigned.append((node.lineno, node.rest))
    return assigned


_PYTHON_CONTAINER_MUTATION_METHODS = frozenset(
    {"append", "clear", "extend", "insert", "pop", "popitem", "remove", "setdefault", "update"}
)


def _python_container_mutation_lines(func: ast.FunctionDef) -> list[tuple[int, str]]:
    mutations: list[tuple[int, str]] = []
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _PYTHON_CONTAINER_MUTATION_METHODS
            and isinstance(node.func.value, ast.Name)
        ):
            mutations.append((node.lineno, node.func.value.id))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Slice)
                    and isinstance(target.value, ast.Name)
                ):
                    mutations.append((node.lineno, target.value.id))
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    mutations.append((node.lineno, target.id))
                elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    mutations.append((node.lineno, target.value.id))
    return mutations


def _python_populate_guard_pair(if_stmt: ast.If) -> tuple[str, str] | None:
    """Populate-on-miss guard pair for ``if key not in container: ...`` blocks.

    The shape is safe only when the last top-level body statement writes
    exactly ``container[key]``: every normal completion of the body then passes
    through the write, so the key is present whether or not the branch was
    taken. An ``else`` clause invalidates the pattern — it executes when the
    key was already present and could remove or mutate it — so such blocks are
    never treated as guards.
    """
    if not isinstance(if_stmt, ast.If) or if_stmt.orelse or not if_stmt.body:
        return None
    test = if_stmt.test
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and isinstance(test.ops[0], ast.NotIn)
    ):
        return None
    key = _python_simple_name(test.left)
    container = _python_path_name(test.comparators[0])
    if not key or not container:
        return None
    last = if_stmt.body[-1]
    if not (isinstance(last, ast.Assign) and len(last.targets) == 1):
        return None
    target = last.targets[0]
    if not (isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice)):
        return None
    write_container = _python_path_name(target.value)
    write_key = _python_simple_name(target.slice)
    if write_container == container and write_key == key:
        return container, key
    return None


def _python_populate_guarded_returns(func: ast.FunctionDef) -> dict[int, tuple[str, str]]:
    """Map ``id(return)`` to its populate-guard pair for immediate reads.

    A return qualifies only when it is the statement immediately following the
    populate guard in the same block, so nothing can intervene between the
    guaranteed write and the read. Returns are not guarded when the if body
    rebinds the key variable or the base name of the container path: even
    though the write/read values stay consistent in simple cases, the rebinding
    makes the membership test's binding diverge from the write's, and the
    narrow rule stays conservative rather than reasoning about it.
    """
    guarded: dict[int, tuple[str, str]] = {}

    def visit_block(stmts: list[ast.stmt]) -> None:
        for index, stmt in enumerate(stmts):
            if isinstance(stmt, ast.Return) and index >= 1:
                previous = stmts[index - 1]
                if isinstance(previous, ast.If):
                    pair = _python_populate_guard_pair(previous)
                    if pair is not None:
                        container, key = pair
                        base_name = container.split(".", 1)[0]
                        rebound = {
                            name
                            for _line, name in _python_index_assignment_lines(previous)  # type: ignore[arg-type]
                        }
                        if key not in rebound and base_name not in rebound:
                            guarded[id(stmt)] = pair
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            for field in ("body", "orelse", "finalbody"):
                child = getattr(stmt, field, None)
                if isinstance(child, list):
                    visit_block(child)
            if isinstance(stmt, (ast.Try,)):
                for handler in stmt.handlers:
                    visit_block(handler.body)

    visit_block(func.body)
    return guarded


def _python_own_returns(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Return]:
    returns: list[ast.Return] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Return):
            returns.append(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    for stmt in func.body:
        visit(stmt)
    return returns


def _python_get_default_assignment(stmt: ast.stmt) -> tuple[str, str, str, str, bool] | None:
    """Lexical facts for ``value = container.get(key, default)``.

    Returns ``(variable, container, key, default_text, default_is_constant)`` for
    the narrow simple-name shape only. Anything more complex — including an
    attribute-path container — has no stable invalidation model here and is
    deliberately left unmodeled.
    """
    if not (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and stmt.value.func.attr == "get"
        and stmt.value.args
    ):
        return None
    call = stmt.value
    # Attribute containers are intentionally not accepted here: unlike the
    # immediate membership shape, this guard can dominate later statements, and
    # the current invalidation tracker does not model attribute-path rebinding
    # or mutation precisely enough.
    container = _python_simple_name(call.func.value)
    key = _python_simple_name(call.args[0])
    default_node: ast.AST | None = call.args[1] if len(call.args) >= 2 else None
    if default_node is None:
        for keyword in call.keywords:
            if keyword.arg == "default":
                default_node = keyword.value
                break
    if not container or not key or default_node is None:
        return None
    try:
        default_text = ast.unparse(default_node)
    except ValueError:
        return None
    return (
        stmt.targets[0].id,
        container,
        key,
        default_text,
        isinstance(default_node, ast.Constant),
    )


def _python_compare_operand_text(node: ast.AST) -> str | None:
    try:
        return ast.unparse(node)
    except ValueError:
        return None


def _python_get_default_exit_pair(
    test: ast.AST,
    assignments: dict[str, tuple[str, str, str, bool]],
) -> tuple[str, str] | None:
    """Pair guarded by an exit when ``value`` still equals the ``.get`` default.

    The fallthrough path means the lookup returned a non-default value, so the
    key was present. This is a narrow sentinel/default shape; it does not model
    general ``.get`` use, optional values, or aliasing.
    """
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and isinstance(test.ops[0], (ast.Is, ast.Eq))
    ):
        return None
    sides = [test.left, test.comparators[0]]
    for index, side in enumerate(sides):
        if not isinstance(side, ast.Name) or side.id not in assignments:
            continue
        container, key, default_text, default_is_constant = assignments[side.id]
        other_text = _python_compare_operand_text(sides[1 - index])
        # Identity comparison is sound for any default object. Equality is
        # accepted only for builtin constants: a user-defined object may make
        # even self-equality false, so `value == default` would not establish
        # key presence on the fallthrough path.
        if other_text == default_text and (isinstance(test.ops[0], ast.Is) or default_is_constant):
            return container, key
    return None


def _python_direct_get_default_exit_pair(test: ast.AST) -> tuple[str, str] | None:
    """Pair guarded by ``if mapping.get(key, default) is default: exit``.

    The direct shape is stronger than the assignment-mediated shape because no
    statement can intervene between the lookup and the comparison. Equality is
    accepted only for builtin constants, matching the assignment-mediated
    boundary; identity is sound for arbitrary default objects.
    """
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and isinstance(test.ops[0], (ast.Is, ast.Eq))
    ):
        return None
    sides = [test.left, test.comparators[0]]
    for index, side in enumerate(sides):
        if not (
            isinstance(side, ast.Call)
            and isinstance(side.func, ast.Attribute)
            and side.func.attr == "get"
            and side.args
        ):
            continue
        container = _python_simple_name(side.func.value)
        key = _python_simple_name(side.args[0])
        default_node: ast.AST | None = side.args[1] if len(side.args) >= 2 else None
        if default_node is None:
            for keyword in side.keywords:
                if keyword.arg == "default":
                    default_node = keyword.value
                    break
        if not container or not key or default_node is None:
            continue
        try:
            default_text = ast.unparse(default_node)
            other_text = ast.unparse(sides[1 - index])
        except ValueError:
            continue
        if other_text != default_text:
            continue
        if isinstance(test.ops[0], ast.Eq) and isinstance(default_node, ast.Constant):
            return container, key
        if (
            isinstance(test.ops[0], ast.Is)
            and isinstance(default_node, ast.Constant)
            and default_node.value in (None, True, False, Ellipsis)
        ):
            # None/bool/Ellipsis are singleton constants, so re-evaluating the
            # same literal preserves identity unlike constructor/call syntax.
            return container, key
        if (
            isinstance(test.ops[0], ast.Is)
            and isinstance(default_node, ast.Name)
            and isinstance(sides[1 - index], ast.Name)
            and sides[1 - index].id == default_node.id
        ):
            # Identity is meaningful only when both sides evaluate the same
            # simple name. Re-evaluating a constructor/call such as object()
            # creates a distinct object, so textual equality would be unsound.
            return container, key
    return None


def _python_get_default_exit_guards(func: ast.FunctionDef) -> list[tuple[int, tuple[str, str]]]:
    """Immediate top-level guards established through ``.get(key, default)``.

    The guard must be the statement immediately after the assignment. Allowing
    intervening statements would require tracking rebinding and mutation of the
    key, container, and result variable before the guard; the narrow rule stays
    lexical instead of claiming that dataflow.
    """
    guards: list[tuple[int, tuple[str, str]]] = []
    for stmt in func.body:
        if not (
            isinstance(stmt, ast.If)
            and not stmt.orelse
            and stmt.body
            and isinstance(stmt.body[-1], (ast.Return, ast.Raise))
        ):
            continue
        pair = _python_direct_get_default_exit_pair(stmt.test)
        if pair is not None:
            guards.append((stmt.end_lineno or stmt.lineno, pair))
    for index, stmt in enumerate(func.body[:-1]):
        if (facts := _python_get_default_assignment(stmt)) is None:
            continue
        variable, container, key, default_text, default_is_constant = facts
        if_stmt = func.body[index + 1]
        if not (
            isinstance(if_stmt, ast.If)
            and not if_stmt.orelse
            and if_stmt.body
            and isinstance(if_stmt.body[-1], (ast.Return, ast.Raise))
        ):
            continue
        pair = _python_get_default_exit_pair(
            if_stmt.test,
            {variable: (container, key, default_text, default_is_constant)},
        )
        if pair is not None:
            guards.append((if_stmt.end_lineno or if_stmt.lineno, pair))
    return guards


_PYTHON_MAPPING_ANNOTATION_PREFIXES = (
    "dict",
    "typing.Dict",
)


def _python_mapping_annotated_parameter_names(func: ast.FunctionDef) -> set[str]:
    """Simple-name parameters annotated as concrete builtin dictionaries."""
    names: set[str] = set()
    for argument in [*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs]:
        annotation = argument.annotation
        if annotation is None:
            continue
        try:
            text = ast.unparse(annotation)
        except ValueError:
            continue
        if any(
            text == prefix or text.startswith(prefix + "[")
            for prefix in _PYTHON_MAPPING_ANNOTATION_PREFIXES
        ):
            names.add(argument.arg)
    return names


def _python_single_write_branch_join_pair(
    stmt: ast.If,
    known_receivers: set[str],
    poisoned_receivers: set[str],
) -> tuple[tuple[str, str], int] | None:
    """Key fact joined when both sides of an ``if/else`` are exactly one write.

    This is the narrowest honest branch join: each branch must consist solely
    of a simple subscript write to the same simple receiver/key pair. There is
    then no branch-local rebinding, deletion, opaque call, aliasing, or control
    flow that could make the syntactic key mean different runtime values. The
    condition itself is still treated as opaque control flow, so pre-existing
    facts are not preserved across it; only the fresh joined write is returned.
    """
    if len(stmt.body) != 1 or len(stmt.orelse) != 1:
        return None
    if any(isinstance(node, (ast.Call, ast.NamedExpr)) for node in ast.walk(stmt)):
        # Calls/walrus binding in the condition or right-hand side can expose
        # the receiver or create an alias that survives the join. The exact
        # join has no interprocedural invalidation evidence for those effects.
        return None

    def write_pair(branch_stmt: ast.stmt) -> tuple[str, str] | None:
        if not isinstance(branch_stmt, ast.Assign) or len(branch_stmt.targets) != 1:
            return None
        target = branch_stmt.targets[0]
        if not isinstance(target, ast.Subscript) or isinstance(target.slice, ast.Slice):
            return None
        receiver = _python_simple_name(target.value)
        key = _python_simple_name(target.slice)
        if (
            not receiver
            or not key
            or receiver not in known_receivers
            or receiver in poisoned_receivers
        ):
            return None
        return receiver, key

    then_pair = write_pair(stmt.body[0])
    else_pair = write_pair(stmt.orelse[0])
    if then_pair is not None and then_pair == else_pair:
        return then_pair, stmt.end_lineno or stmt.lineno
    return None


def _python_single_write_exception_join_pair(
    stmt: ast.Try,
    known_receivers: set[str],
    poisoned_receivers: set[str],
) -> tuple[tuple[str, str], int] | None:
    """Key fact joined when ``try`` and every handler are exactly one write.

    Normal completion either means the try write completed, or an exception
    reached a handler whose sole write completed. Uncaught exceptions and
    raising handlers do not reach the later lookup. ``else``/``finally`` are
    rejected because their extra effects are outside this narrow lattice.
    """
    if len(stmt.body) != 1 or not stmt.handlers or stmt.orelse or stmt.finalbody:
        return None
    if any(handler.name is not None for handler in stmt.handlers):
        # `except ... as name` deletes that local binding when the handler
        # finishes. The lattice does not model binding deletion inside the
        # handler boundary, so named handlers remain unknown.
        return None
    if any(isinstance(node, (ast.Call, ast.NamedExpr)) for node in ast.walk(stmt)):
        return None

    def write_pair(write_stmt: ast.stmt) -> tuple[str, str] | None:
        if not isinstance(write_stmt, ast.Assign) or len(write_stmt.targets) != 1:
            return None
        target = write_stmt.targets[0]
        if not isinstance(target, ast.Subscript) or isinstance(target.slice, ast.Slice):
            return None
        receiver = _python_simple_name(target.value)
        key = _python_simple_name(target.slice)
        if (
            not receiver
            or not key
            or receiver not in known_receivers
            or receiver in poisoned_receivers
        ):
            return None
        return receiver, key

    try_pair = write_pair(stmt.body[0])
    if try_pair is None:
        return None
    for handler in stmt.handlers:
        if len(handler.body) != 1 or write_pair(handler.body[0]) != try_pair:
            return None
    return try_pair, stmt.end_lineno or stmt.lineno


def _python_receiver_state_pairs(
    func: ast.FunctionDef,
    ret: ast.Return,
) -> dict[tuple[str, str], int]:
    """Dominating straight-line key-presence writes for simple mapping receivers.

    This intentionally tracks only simple-name receivers whose mapping nature is
    syntactically established by a parameter annotation or a fresh ``{}`` local.
    Control-flow statements stop the straight-line window rather than joining
    facts; rebinding, escaping aliases, deletion, opaque calls, and lossy
    mutation make the affected receiver unknown. A simple local alias is
    admitted only while every later use in the same straight-line window is a
    direct subscript access, a modeled mutation method, or a return. The result
    is evidence for visible
    classification, never proof of general Mapping semantics.
    """
    known_receivers = _python_mapping_annotated_parameter_names(func)
    poisoned_receivers: set[str] = set()
    fresh_receivers: set[str] = set()
    facts: dict[tuple[str, str], int] = {}
    alias_targets: dict[str, str] = {}
    parents = {
        child: node
        for node in ast.walk(func)
        for child in ast.iter_child_nodes(node)
    }

    def canonical_receiver(name: str) -> str:
        return alias_targets.get(name, name)

    def has_deferred_execution_ancestor(node: ast.AST) -> bool:
        current = node
        while current is not func:
            parent = parents.get(current)
            if parent is None or isinstance(parent, ast.stmt):
                return False
            if isinstance(
                parent,
                (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp),
            ):
                return True
            current = parent
        return False

    def binding_is_in_current_function(node: ast.AST, boundary: ast.stmt) -> bool:
        current: ast.AST = node
        while current is not boundary:
            parent = parents.get(current)
            if parent is None:
                return True
            if isinstance(parent, ast.Lambda):
                if current is not parent.args:
                    return False
                # Lambda argument defaults are evaluated in the defining
                # scope when the lambda object is created.
                current = parent
                continue
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return False
            current = parent
        return True

    def has_conditional_execution_ancestor(node: ast.AST) -> bool:
        current = node
        while current is not func:
            parent = parents.get(current)
            if parent is None or isinstance(parent, ast.stmt):
                return False
            if isinstance(
                parent,
                (ast.BoolOp, ast.Compare, ast.IfExp, ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp),
            ):
                return True
            current = parent
        return False

    def drop_aliases_for_receiver(receiver: str) -> None:
        for alias, target in list(alias_targets.items()):
            if target == receiver or alias == receiver:
                alias_targets.pop(alias, None)

    def poison_receiver(receiver: str) -> None:
        poisoned_receivers.add(receiver)
        fresh_receivers.discard(receiver)
        remove_receiver(receiver)

    def control_flow_reference_is_local(node: ast.Name, boundary: ast.stmt) -> bool:
        if isinstance(boundary, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return False
        current: ast.AST = node
        while current is not boundary:
            ancestor = parents.get(current)
            if ancestor is None:
                break
            if isinstance(
                ancestor,
                (
                    ast.Lambda,
                    ast.GeneratorExp,
                    ast.ListComp,
                    ast.SetComp,
                    ast.DictComp,
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                ),
            ):
                return False
            current = ancestor
        parent = parents.get(node)
        if isinstance(parent, ast.Subscript) and parent.value is node:
            return True
        if isinstance(parent, ast.Return):
            return True
        if isinstance(parent, ast.Attribute) and parent.value is node:
            grandparent = parents.get(parent)
            return (
                isinstance(grandparent, ast.Call)
                and grandparent.func is parent
                and parent.attr in {"setdefault", "pop", "popitem", "clear"}
            )
        return False

    def remove_receiver(receiver: str) -> None:
        for pair in [pair for pair in facts if pair[0] == receiver]:
            facts.pop(pair, None)

    def remove_key(key: str) -> None:
        for pair in [pair for pair in facts if pair[1] == key]:
            facts.pop(pair, None)

    def remove_aliased_receiver_facts(mutated_receiver: str | None = None) -> None:
        # Distinct parameter names may still reference the same dict at runtime.
        # A fresh dict literal is distinct from every pre-existing receiver,
        # though, so lossy mutation elsewhere cannot remove its keys. Once that
        # fresh object escapes or may be aliased, it loses this distinctness
        # evidence and is invalidated conservatively like any other receiver.
        if mutated_receiver in fresh_receivers:
            remove_receiver(mutated_receiver)
            return
        for receiver in list(known_receivers):
            if receiver in fresh_receivers:
                continue
            remove_receiver(receiver)

    def binding_execution_is_conditional(node: ast.AST, boundary: ast.stmt) -> bool:
        current: ast.AST = node
        while current is not boundary:
            parent = parents.get(current)
            if parent is None:
                return False
            if isinstance(parent, ast.Lambda):
                if current is parent.args:
                    current = parent
                    continue
                return True
            if isinstance(
                parent,
                (ast.BoolOp, ast.Compare, ast.IfExp, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp),
            ):
                return True
            current = parent
        return False

    def rebind_local_name(name: str, *, definite: bool = True) -> None:
        if name in known_receivers:
            drop_aliases_for_receiver(name)
            remove_receiver(name)
            known_receivers.discard(name)
            fresh_receivers.discard(name)
        else:
            aliased_receiver = alias_targets.pop(name, None)
            if aliased_receiver is not None and not definite:
                # Conditional or short-circuited rebinding is not joined. The
                # old binding can remain an alias on one path, so the receiver
                # can no longer rely on being unreachable through that name.
                fresh_receivers.discard(aliased_receiver)
        remove_key(name)

    def assignment_names(stmt: ast.stmt) -> tuple[list[ast.expr], ast.AST | None]:
        if isinstance(stmt, ast.Assign):
            return list(stmt.targets), stmt.value
        if isinstance(stmt, ast.AnnAssign):
            return ([stmt.target], stmt.value) if stmt.value is not None else ([], None)
        if isinstance(stmt, ast.AugAssign):
            return [stmt.target], stmt.value
        return [], None

    for stmt in func.body:
        if stmt.lineno >= ret.lineno:
            break
        if isinstance(
            stmt,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.Try,
                ast.With,
                ast.AsyncWith,
                ast.Match,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
            ),
        ):
            # Pre-control-flow writes are invalidated because the condition and
            # branch bodies may contain opaque effects. The only joins currently
            # admitted are exact single-write if/else and try/except lattice
            # points; partial-branch and generalized exception joins remain unknown.
            facts.clear()
            for node in ast.walk(stmt):
                if not isinstance(node, ast.Name):
                    continue
                receiver = canonical_receiver(node.id)
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    # Bindings inside opaque control flow are not joined. A
                    # fresh receiver that may have been rebound there no longer
                    # has creation-time distinctness evidence.
                    fresh_receivers.discard(receiver)
                    continue
                if not isinstance(node.ctx, ast.Load):
                    continue
                if receiver in known_receivers and not control_flow_reference_is_local(node, stmt):
                    poison_receiver(receiver)
            for aliased_receiver in set(alias_targets.values()):
                poison_receiver(aliased_receiver)
            alias_targets.clear()
            if isinstance(stmt, ast.If):
                join = _python_single_write_branch_join_pair(stmt, known_receivers, poisoned_receivers)
            elif isinstance(stmt, ast.Try):
                join = _python_single_write_exception_join_pair(stmt, known_receivers, poisoned_receivers)
            else:
                join = None
            if join is not None:
                pair, line = join
                facts[pair] = line
            continue
        targets, value = assignment_names(stmt)
        if isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
            walrus_rebinds = [
                node
                for node in ast.walk(stmt)
                if isinstance(node, ast.NamedExpr)
                and isinstance(node.target, ast.Name)
                and binding_is_in_current_function(node, stmt)
            ]
            statement_calls = [node for node in ast.walk(stmt) if isinstance(node, ast.Call)]
            for node in ast.walk(stmt):
                if not isinstance(node, ast.Call):
                    continue
                call = node
                if (
                    isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name)
                    and canonical_receiver(call.func.value.id) in known_receivers
                ):
                    receiver = canonical_receiver(call.func.value.id)
                    if call.func.attr == "setdefault" and call.args:
                        key = _python_simple_name(call.args[0])
                        if (
                            key
                            and receiver not in poisoned_receivers
                            and not has_conditional_execution_ancestor(call)
                            and len(statement_calls) == 1
                            and not any(
                                node.target.id in known_receivers or node.target.id in alias_targets
                                for node in walrus_rebinds
                            )
                        ):
                            facts[(receiver, key)] = call.lineno
                    elif isinstance(call.func, ast.Attribute) and call.func.attr in {"pop", "popitem", "clear"}:
                        remove_aliased_receiver_facts(receiver)
                elif isinstance(call.func, ast.Attribute) and call.func.attr in {"pop", "popitem", "clear"}:
                    # A lossy method on an unmodeled object can still mutate a
                    # known dictionary when the two objects are runtime aliases.
                    remove_aliased_receiver_facts()
                exposed = {
                    canonical_receiver(exposed_node.id)
                    for exposed_node in ast.walk(call)
                    if isinstance(exposed_node, ast.Name)
                    and canonical_receiver(exposed_node.id) in known_receivers
                    and not (
                        isinstance(parents.get(exposed_node), ast.Subscript)
                        and parents[exposed_node].value is exposed_node
                    )
                }
                # Method calls are modeled above. Any other direct exposure of
                # the receiver to a call may mutate it interprocedurally.
                is_modelled_method = (
                    isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name)
                    and canonical_receiver(call.func.value.id) in exposed
                    and call.func.attr in {"setdefault", "pop", "popitem", "clear"}
                )
                if exposed and not is_modelled_method:
                    poisoned_receivers.update(exposed)
                    for receiver in exposed:
                        fresh_receivers.discard(receiver)
                        remove_receiver(receiver)
                    remove_aliased_receiver_facts()
            for node in walrus_rebinds:
                rebind_local_name(
                    node.target.id,
                    definite=not binding_execution_is_conditional(node, stmt),
                )
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
                continue
            receiver = canonical_receiver(node.id)
            if receiver not in known_receivers:
                continue
            parent = parents.get(node)
            deferred_capture = has_deferred_execution_ancestor(node)
            reference_is_local = not deferred_capture and (
                (
                    isinstance(parent, ast.Subscript)
                    and parent.value is node
                )
                or isinstance(parent, ast.Return)
            )
            assignment_targets_are_simple_names = (
                isinstance(parent, ast.AnnAssign)
                and isinstance(parent.target, ast.Name)
            ) or (
                isinstance(parent, ast.Assign)
                and all(isinstance(target, ast.Name) for target in parent.targets)
            )
            if (
                not deferred_capture
                and isinstance(parent, (ast.Assign, ast.AnnAssign))
                and parent.value is node
                and node.id in known_receivers
                and assignment_targets_are_simple_names
            ):
                reference_is_local = True
            if not deferred_capture and isinstance(parent, ast.Attribute) and parent.value is node:
                grandparent = parents.get(parent)
                reference_is_local = (
                    isinstance(grandparent, ast.Call)
                    and grandparent.func is parent
                    and parent.attr in {"setdefault", "pop", "popitem", "clear"}
                )
            if not reference_is_local:
                poison_receiver(receiver)

        expanded_targets: list[ast.expr] = []
        for target in targets:
            if isinstance(target, (ast.Tuple, ast.List)):
                expanded_targets.extend(target.elts)
            else:
                expanded_targets.append(target)
        fresh_dict_assignment = (
            isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and len(expanded_targets) == 1
        )
        for target in expanded_targets:
            if isinstance(target, ast.Name):
                name = target.id
                if isinstance(value, ast.Dict) and isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    drop_aliases_for_receiver(name)
                    known_receivers.add(name)
                    poisoned_receivers.discard(name)
                    if fresh_dict_assignment:
                        fresh_receivers.add(name)
                    remove_receiver(name)
                    continue
                if (
                    isinstance(value, ast.Name)
                    and value.id in known_receivers
                    and name not in known_receivers
                    and _python_alias_uses_are_modelled(func, parents, name, stmt, ret)
                ):
                    alias_targets.pop(name, None)
                    alias_targets[name] = value.id
                    remove_key(name)
                    continue
                if isinstance(value, ast.Name) and value.id in known_receivers:
                    poison_receiver(value.id)
                rebind_local_name(
                    name,
                    definite=not (isinstance(stmt, ast.AugAssign) and isinstance(stmt.op, ast.BitOr)),
                )
            elif isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice):
                raw_receiver = _python_simple_name(target.value)
                receiver = canonical_receiver(raw_receiver) if raw_receiver else None
                key = _python_simple_name(target.slice)
                if (
                    receiver in known_receivers
                    and receiver not in poisoned_receivers
                    and key
                ):
                    facts[(receiver, key)] = stmt.lineno
        if isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if target.id in known_receivers:
                        drop_aliases_for_receiver(target.id)
                        remove_receiver(target.id)
                        known_receivers.discard(target.id)
                        fresh_receivers.discard(target.id)
                    alias_targets.pop(target.id, None)
                    remove_key(target.id)
                elif isinstance(target, ast.Subscript) and not isinstance(target.slice, ast.Slice):
                    raw_receiver = _python_simple_name(target.value)
                    receiver = canonical_receiver(raw_receiver) if raw_receiver else None
                    key = _python_simple_name(target.slice)
                    # Equality, not variable identity, decides dictionary key
                    # membership. A delete through any object can therefore
                    # remove an apparently different key fact when that object
                    # is a runtime alias of a known receiver.
                    remove_aliased_receiver_facts(receiver if receiver in known_receivers else None)
    def return_expression_has_receiver_effect() -> bool:
        for node in ast.walk(ret.value):
            if not isinstance(node, ast.Call):
                continue
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"pop", "popitem", "clear"}
            ):
                # Lossy mutation through any object in the returned expression
                # may affect a non-fresh receiver through runtime aliasing.
                return True
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and canonical_receiver(node.func.value.id) in known_receivers
                and node.func.attr == "setdefault"
            ):
                return True
            for exposed_node in ast.walk(node):
                if not isinstance(exposed_node, ast.Name):
                    continue
                receiver = canonical_receiver(exposed_node.id)
                if receiver not in known_receivers:
                    continue
                parent = parents.get(exposed_node)
                if isinstance(parent, ast.Subscript) and parent.value is exposed_node:
                    continue
                if (
                    isinstance(parent, ast.Attribute)
                    and parent.value is exposed_node
                    and parents.get(parent) is node
                ):
                    continue
                return True
        return False

    if return_expression_has_receiver_effect():
        return {}

    expanded_facts = dict(facts)
    for alias, receiver in alias_targets.items():
        for pair, line in facts.items():
            if pair[0] == receiver:
                expanded_facts[(alias, pair[1])] = line
    return expanded_facts


def _python_alias_uses_are_modelled(
    func: ast.FunctionDef,
    parents: dict[ast.AST, ast.AST],
    alias: str,
    start_stmt: ast.stmt,
    ret: ast.Return,
) -> bool:
    """Whether a new simple alias has only non-escaping uses in this window.

    The alias lattice admits only direct subscript access, modeled mutation
    methods, and returning the alias itself. Any other use is treated as an
    escape because a container or nested consumer could mutate through it in a
    way this intraprocedural lexical lattice cannot observe.
    """
    control_flow = (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.Try,
        ast.With,
        ast.AsyncWith,
        ast.Match,
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
    )
    modelled_methods = {"setdefault", "pop", "popitem", "clear"}

    def allowed_reference(node: ast.Name) -> bool:
        current: ast.AST = node
        while current is not func:
            ancestor = parents.get(current)
            if ancestor is None or isinstance(ancestor, ast.stmt):
                break
            if isinstance(
                ancestor,
                (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp),
            ):
                return False
            current = ancestor
        parent = parents.get(node)
        if isinstance(parent, ast.Subscript) and parent.value is node:
            return True
        if isinstance(parent, ast.Return):
            return True
        if isinstance(parent, ast.Attribute) and parent.value is node:
            grandparent = parents.get(parent)
            return (
                isinstance(grandparent, ast.Call)
                and grandparent.func is parent
                and parent.attr in modelled_methods
            )
        return False

    after_start = False
    for stmt in func.body:
        if stmt is start_stmt:
            after_start = True
            continue
        if not after_start:
            continue
        if stmt is ret or isinstance(stmt, control_flow):
            break
        for node in ast.walk(stmt):
            if (
                isinstance(node, ast.Name)
                and node.id == alias
                and isinstance(node.ctx, ast.Load)
                and not allowed_reference(node)
            ):
                return False
    return True


def _python_negative_index_exit_guards(func: ast.FunctionDef) -> list[tuple[int, tuple[str, str]]]:
    """Top-level exit guards that definitely dominate later returns."""
    guards: list[tuple[int, tuple[str, str]]] = []
    for stmt in func.body:
        if not (
            isinstance(stmt, ast.If)
            and not stmt.orelse
            and stmt.body
            and isinstance(stmt.body[-1], (ast.Return, ast.Raise))
        ):
            continue
        end = stmt.end_lineno or stmt.lineno
        pair = _python_membership_pair(stmt.test, positive=False) or _python_bounds_exit_pair(stmt.test)
        if pair is not None:
            guards.append((end, pair))
    guards.extend(_python_get_default_exit_guards(func))
    return guards


def _python_positive_test_operands(test: ast.AST) -> list[ast.AST]:
    """Subtests that all hold when the ``if`` body executes.

    ``and``-connected operands are each truthy when the whole test is truthy,
    so membership comparisons nested inside a ``BoolOp And`` are valid guards.
    ``or`` operands are not: any single one may be falsy when the test holds.
    """
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        operands: list[ast.AST] = []
        for value in test.values:
            operands.extend(_python_positive_test_operands(value))
        return operands
    return [test]


def _python_positive_membership_pairs(func: ast.FunctionDef, ret: ast.Return) -> set[tuple[int, tuple[str, str]]]:
    """Membership tests that directly control the return through an ancestor ``if``."""
    parents = {
        child: node
        for node in ast.walk(func)
        for child in ast.iter_child_nodes(node)
    }
    pairs: set[tuple[int, tuple[str, str]]] = set()
    child: ast.AST = ret
    node = parents.get(ret)
    while node is not None:
        if isinstance(node, ast.If) and child in node.body:
            subtests = _python_positive_test_operands(node.test)
            simple_pairs = [
                pair
                for subtest in subtests
                if (pair := _python_membership_pair(subtest, positive=True)) is not None
            ]
            for pair in simple_pairs:
                pairs.add((node.lineno, pair))
            if node.body and node.body[0] is ret:
                # Attribute-path containers are only trusted in the immediate
                # shape, where the return is the first statement of the if
                # body: no statement can intervene between the membership test
                # and the subscript, so aliasing, mutation and reassignment of
                # the attribute cannot invalidate the guard. Anything further
                # away would need invalidation tracking the project does not
                # have for attribute targets, so it stays unguarded.
                for subtest in subtests:
                    path_pair = _python_membership_path_pair(subtest)
                    if path_pair is not None:
                        pairs.add((node.lineno, path_pair))
        child, node = node, parents.get(node)
    return pairs

def _python_string_masked_expression_text(expr: ast.AST) -> str:
    """Unparse ``expr`` with string and bytes literals emptied.

    The Python regex scan treats the unparsed text as plain code, so string
    literals leak false division/indexing tokens (``"~/Library/Application
    Support"`` scans as a division, ``t.cast("list[T]", x)`` scans the type
    string as a subscript). Masking the literals before unparse removes those
    tokens without position bookkeeping. Numeric constants are kept so
    literal arithmetic detection is unchanged, and f-string ``FormattedValue``
    expressions survive because only the literal parts are constants.
    """
    masked = copy.deepcopy(expr)
    for part in ast.walk(masked):
        if isinstance(part, ast.Constant) and isinstance(part.value, (str, bytes)):
            part.value = type(part.value)()
    return ast.unparse(masked)


_PYTHON_INDEX_MAPPING_TYPES = {"dict", "Dict", "Mapping", "MutableMapping"}
_PYTHON_INDEX_TYPE_MODULES = {"typing", "collections.abc"}
_PYTHON_NON_INTEGER_INDEX_TYPES = {"str", "bytes", "bytearray"}


def _python_index_annotation_names(tree: ast.Module) -> dict[str, str]:
    bindings = Counter(name for _, name in _python_index_assignment_lines(tree))
    bindings.update(node.arg for node in ast.walk(tree) if isinstance(node, ast.arg))
    if bindings["*"]:
        return {}
    collections_imports = sum(
        alias.name == "collections" and alias.asname is None
        for stmt in tree.body
        if isinstance(stmt, ast.Import)
        for alias in stmt.names
    )
    names = {
        name: name for name in _PYTHON_NON_INTEGER_INDEX_TYPES | {"dict"}
        if not bindings[name]
    }
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module in _PYTHON_INDEX_TYPE_MODULES:
            for alias in stmt.names:
                local = alias.asname or alias.name
                if bindings[local] == 1 and alias.name in _PYTHON_INDEX_MAPPING_TYPES:
                    names[local] = alias.name
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name not in _PYTHON_INDEX_TYPE_MODULES:
                    continue
                root = alias.name.split(".", 1)[0]
                compatible_imports = collections_imports if alias.name == "collections.abc" and alias.asname is None else 0
                if bindings[alias.asname or root] == 1 + compatible_imports:
                    for mapping_type in _PYTHON_INDEX_MAPPING_TYPES - {"dict"}:
                        names[f"{alias.asname or alias.name}.{mapping_type}"] = mapping_type
    return names


def _python_index_annotation(annotation: ast.expr | None, names: dict[str, str]) -> str | None:
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value, mode="eval").body
        except SyntaxError:
            return None
    if isinstance(annotation, ast.Subscript):
        mapping_type = names.get(_python_path_name(annotation.value) or "")
        return mapping_type if mapping_type in _PYTHON_INDEX_MAPPING_TYPES else None
    return names.get(_python_path_name(annotation) or "") if annotation is not None else None


def _python_local_index_types(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    ret: ast.Return,
    bindings: Counter[str],
    annotation_names: dict[str, str],
) -> dict[str, str]:
    names: dict[str, str] = {}
    for stmt in func.body:
        if stmt.lineno >= ret.lineno:
            break
        if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target = stmt.target
            annotation = _python_index_annotation(stmt.annotation, annotation_names)
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            annotation = None
        else:
            continue
        if isinstance(stmt.value, (ast.Dict, ast.DictComp)):
            annotation = "dict"
        if annotation is not None and isinstance(target, ast.Name) and bindings[target.id] == 1:
            names[target.id] = annotation
    return names


def _python_constructor_mapping_state(
    func: ast.FunctionDef, mappings: set[str]
) -> list[tuple[str, ast.Subscript, bool]]:
    if func.name != "__init__" or not (parameters := list(_python_args(func.args))):
        return []
    receiver = parameters[0].arg
    reads: dict[str, tuple[ast.Subscript, bool]] = {}
    fields: dict[str, tuple[ast.Subscript, bool]] = {}
    for stmt in func.body:
        if isinstance(stmt, ast.Return) and (stmt.value is None or (
            isinstance(stmt.value, ast.Constant) and stmt.value.value is None
        )):
            break
        lookup = None
        if isinstance(stmt, ast.Assert) and stmt.msg is None and isinstance(stmt.test, ast.Compare):
            if (
                len(stmt.test.ops) == 1
                and isinstance(stmt.test.ops[0], (ast.In, ast.Eq))
                and all(
                    isinstance(part, (ast.Constant, ast.Tuple, ast.Load))
                    for comparator in stmt.test.comparators
                    for part in ast.walk(comparator)
                )
            ):
                lookup = stmt.test.left
        elif isinstance(stmt, ast.Expr):
            if isinstance(stmt.value, ast.Constant):
                continue
            lookup = stmt.value
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Attribute) and _python_simple_name(target.value) == receiver:
                if isinstance(stmt.value, (ast.Name, ast.Constant)):
                    source = _python_simple_name(stmt.value)
                    fields.pop(target.attr, None)
                    if source is not None and source in reads:
                        fields[target.attr] = reads[source]
                    continue
        if (
            not isinstance(lookup, ast.Subscript)
            or (source := _python_simple_name(lookup.value)) is None
            or source not in mappings
            or not isinstance(lookup.slice, ast.Constant)
            or type(lookup.slice.value) not in (str, bytes, int)
        ):
            return []
        reads[source] = (lookup, isinstance(stmt, ast.Assert))
    return [(field, lookup, asserted) for field, (lookup, asserted) in fields.items()]


def _python_mapping_state_observations(source: str) -> list[tuple[str, int, str]]:
    """Project key-access and constructor facts without treating them as defect evidence."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    annotation_names = _python_index_annotation_names(tree)
    bindings = Counter(name for _, name in _python_index_assignment_lines(tree))
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and (name := _python_simple_name(stmt.targets[0])) is not None
            and bindings[name] == 1
            and (kind := _python_index_annotation(stmt.value, annotation_names)) in _PYTHON_INDEX_MAPPING_TYPES
            and kind is not None
        ):
            annotation_names[name] = kind
    instance_methods = {
        method: (owner, positional[0].arg)
        for owner in ast.walk(tree)
        if isinstance(owner, ast.ClassDef)
        for method in owner.body
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
        and (positional := method.args.posonlyargs + method.args.args)
        and not any(
            _python_path_name(decorator) in {"staticmethod", "classmethod", "builtins.staticmethod", "builtins.classmethod"}
            for decorator in method.decorator_list
        )
    }
    initialized_fields: dict[ast.ClassDef, set[str]] = {}
    rebound_fields: dict[ast.ClassDef, set[str]] = {}
    for method, (owner, receiver) in instance_methods.items():
        if method.name == "__init__" and isinstance(method, ast.FunctionDef):
            continue
        declarations = {
            part.target for part in ast.walk(method)
            if isinstance(part, ast.AnnAssign) and part.value is None
        }
        rebound_fields.setdefault(owner, set()).update(
            part.attr for part in ast.walk(method)
            if isinstance(part, ast.Attribute)
            and isinstance(part.ctx, (ast.Store, ast.Del))
            and _python_simple_name(part.value) == receiver
            and part not in declarations
        )
    rows: list[tuple[str, int, str]] = []
    functions = [part for part in ast.walk(tree) if isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef))]
    function_types: dict[ast.FunctionDef | ast.AsyncFunctionDef, tuple[Counter[str], set[str]]] = {}
    for func in functions:
        assigned = Counter(name for _, name in _python_index_assignment_lines(func))
        mappings = {
            arg.arg for arg in _python_args(func.args)
            if not assigned[arg.arg]
            and _python_index_annotation(arg.annotation, annotation_names) in _PYTHON_INDEX_MAPPING_TYPES
        }
        function_types[func] = assigned, mappings
        if func not in instance_methods or not isinstance(func, ast.FunctionDef):
            continue
        owner, _ = instance_methods[func]
        for field, lookup, asserted in _python_constructor_mapping_state(func, mappings):
            initialized_fields.setdefault(owner, set()).add(field)
            qualifier = " with assertions enabled" if asserted else ""
            rows.append((
                "python_mapping_constructor_state",
                lookup.lineno,
                f"{func.name} reads a key before storing the Mapping in {field}; on normal "
                f"construction{qualifier}, an ordinary dict has at least one key at the successful lookup. "
                "This does not constrain later state or custom Mapping behavior.",
            ))
    for func in functions:
        assigned, mappings = function_types[func]
        receiver_paths: set[str] = set()
        if func in instance_methods:
            owner, receiver = instance_methods[func]
            if not assigned[receiver]:
                fields = initialized_fields.get(owner, set()) - rebound_fields.get(owner, set())
                receiver_paths = {f"{receiver}.{field}" for field in fields}
        for ret in _python_own_returns(func):
            if ret.value is None:
                continue
            parts = list(ast.walk(ret.value))
            if any(isinstance(part, (ast.Lambda, ast.comprehension)) for part in parts):
                continue
            local_types = _python_local_index_types(func, ret, assigned, annotation_names)
            for part in parts:
                if not isinstance(part, ast.Subscript) or (path := _python_path_name(part.value)) is None:
                    continue
                if path not in mappings and path not in receiver_paths and local_types.get(path) not in _PYTHON_INDEX_MAPPING_TYPES:
                    continue
                rows.append((
                    "python_mapping_key_error",
                    part.lineno,
                    f"{func.name} looks up a key in {path}; if the receiver is a Mapping and the key "
                    "is missing, the lookup may raise KeyError, not a sequence bounds violation.",
                ))
    return rows


def _detect_python_safety_issues(source: str) -> list[ForeignSafetyIssue]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    annotation_names = _python_index_annotation_names(tree)
    issues: list[ForeignSafetyIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        guards = _python_zero_exit_guards(node)
        issues.extend(_python_nullable_dereference_issues(node))
        assigned = [
            (stmt.lineno, target.id)
            for stmt in ast.walk(node)
            if isinstance(stmt, (ast.Assign, ast.AugAssign, ast.AnnAssign))
            for target in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
            if isinstance(target, ast.Name)
        ]
        index_guards = _python_negative_index_exit_guards(node)
        index_assigned = _python_index_assignment_lines(node)
        bindings = Counter(name for _, name in index_assigned)
        integer_checked_names = {
            part.args[0].id
            for part in ast.walk(node)
            if isinstance(part, ast.Call)
            and _python_path_name(part.func) in {"isinstance", "builtins.isinstance"}
            and len(part.args) == 2
            and isinstance(part.args[0], ast.Name)
            and any(
                _python_path_name(cls) in {"int", "bool", "builtins.int", "builtins.bool"}
                for cls in ast.walk(part.args[1])
            )
        }
        non_integer_keys = {
            arg.arg
            for arg in _python_args(node.args)
            if not bindings[arg.arg]
            and _python_index_annotation(arg.annotation, annotation_names)
            in _PYTHON_NON_INTEGER_INDEX_TYPES
        }
        mapping_parameters = {
            arg.arg
            for arg in _python_args(node.args)
            if not bindings[arg.arg]
            and _python_index_annotation(arg.annotation, annotation_names) in _PYTHON_INDEX_MAPPING_TYPES
        }
        container_mutations = _python_container_mutation_lines(node)
        populate_guarded_returns = _python_populate_guarded_returns(node)
        own_return_ids = {id(ret) for ret in _python_own_returns(node)}
        eafp_handled_nodes = _python_eafp_handled_node_ids(node)
        for ret in [ret for ret in ast.walk(node) if isinstance(ret, ast.Return) and ret.value is not None]:
            try:
                text = _python_string_masked_expression_text(ret.value)
            except ValueError:
                continue
            # A guard covers returns after its block, until the name is reassigned.
            nonzero = {
                name
                for line, name in guards
                if line < ret.lineno
                and not any(n == name and line < at <= ret.lineno for at, n in assigned)
            }
            guarded_index_pairs = {
                pair
                for line, pair in index_guards
                if line < ret.lineno
                and not any(
                    n in pair and line <= at <= ret.lineno
                    for at, n in index_assigned
                )
                and not any(
                    n == pair[0] and line <= at <= ret.lineno
                    for at, n in container_mutations
                )
            }
            guarded_index_pairs.update(
                pair
                for line, pair in _python_positive_membership_pairs(node, ret)
                if not any(
                    n in pair and line <= at <= ret.lineno
                    for at, n in index_assigned
                )
                and not any(
                    n == pair[0] and line <= at <= ret.lineno
                    for at, n in container_mutations
                )
            )
            populate_pair = populate_guarded_returns.get(id(ret))
            if populate_pair is not None:
                # The immediate shape leaves no room for invalidation between
                # the write and the read, so no mutation/assignment window
                # filtering applies here.
                guarded_index_pairs.add(populate_pair)
            if id(ret) not in own_return_ids:
                # Returns inside nested function defs are analyzed in the
                # nested function's own unit scan with its own guards;
                # scanning them here would double-report every finding and
                # suppress nothing, since the outer guards do not apply.
                # (Lambda/generator expressions cannot contain returns.)
                continue
            parts = list(ast.walk(ret.value))
            if any(isinstance(part, (ast.Lambda, ast.GeneratorExp)) for part in parts):
                guarded_index_pairs = set()
            subscript_pairs = {
                (container, key)
                for part in parts
                if isinstance(part, ast.Subscript)
                and (container := _python_path_name(part.value)) is not None
                and (key := _python_simple_name(part.slice)) is not None
            }
            receiver_state_pairs = _python_receiver_state_pairs(node, ret)
            coverage_pairs = (receiver_state_pairs.keys() & subscript_pairs) - guarded_index_pairs
            if not any(isinstance(part, (ast.Lambda, ast.GeneratorExp)) for part in parts):
                local_types = _python_local_index_types(node, ret, bindings, annotation_names)
                comprehensions = [part for part in parts if isinstance(part, ast.comprehension)]
                comprehension_bindings = {
                    name
                    for part in comprehensions
                    for name in _python_assignment_target_names(part.target)
                }
                guarded_index_pairs.update(
                    (container, key)
                    for container, key in subscript_pairs
                    if (
                        (
                            not comprehensions
                            and key not in integer_checked_names
                            and (key in non_integer_keys or local_types.get(key) in _PYTHON_NON_INTEGER_INDEX_TYPES)
                        )
                        or (
                            container not in comprehension_bindings
                            and (container in mapping_parameters or local_types.get(container) in _PYTHON_INDEX_MAPPING_TYPES)
                        )
                    )
                )
            expression_issues = _issues_for_expression(
                node.name,
                text,
                "Python",
                guaranteed_nonzero=nonzero,
                guarded_index_pairs=guarded_index_pairs | receiver_state_pairs.keys(),
            )
            expression_issues.extend(
                ForeignSafetyIssue(
                    function_name=node.name,
                    confidence="low",
                    line=ret.lineno,
                    handled_pattern="python_mapping_receiver_state",
                    message=(
                        f"Python function `{node.name}` can index `{container}[{key}]`; "
                        f"receiver-state evidence: `{container}[{key}]` was established by a "
                        f"dominating write or exact branch join at line {receiver_state_pairs[container, key]} "
                        f"with no modeled invalidation through return line {ret.lineno}"
                    ),
                )
                for container, key in receiver_state_pairs
                if (container, key) in coverage_pairs
            )
            if id(ret) in eafp_handled_nodes:
                expression_issues = [
                    replace(
                        issue,
                        confidence="low",
                        line=ret.lineno,
                        handled_pattern="python_eafp_exception_flow",
                    )
                    if _python_eafp_noise_issue(issue)
                    else issue
                    for issue in expression_issues
                ]
            issues.extend(expression_issues)
        body_text = _python_own_source_segment(source, node)
        if body_text:
            issues.extend(
                _sentinel_index_issues(
                    node.name, body_text, "Python"
                )
            )
    return issues

def _detect_block_safety_issues(
    source: str,
    blocks: list[tuple[str, str]],
    label: str,
    known_constants: dict[str, int] | None = None,
    nullable_params: dict[str, set[str]] | None = None,
    mapping_names: set[str] | None = None,
    guaranteed_nonzero: set[str] | None = None,
    per_function_lengths: dict[int, dict[str, int]] | None = None,
    per_function_locals: dict[int, set[str]] | None = None,
    per_function_param_types: dict[int, dict[str, str]] | None = None,
    per_function_raw_param_types: dict[int, dict[str, str]] | None = None,
) -> list[ForeignSafetyIssue]:
    issues: list[ForeignSafetyIssue] = []
    fallback = label == "TypeScript"
    language = label.lower()
    solidity_checked_arithmetic = (
        label == "Solidity" and _solidity_is_default_checked_arithmetic(source)
    )
    solidity_member_types = (
        _solidity_struct_member_types(source) if label == "Solidity" else None
    )
    for block_idx, (name, body) in enumerate(blocks):
        expressions = _return_expressions(body, fallback=fallback, language=language)
        if not expressions and label == "Rust":
            expressions = [_last_rust_expression(body)]
        dereference_values = None
        if label == "TypeScript" and nullable_params is not None:
            dereference_values = nullable_params.get(name)
        per_function_nonzero = (guaranteed_nonzero or set()).copy()
        per_function_guarded_indices: set[str] = set()
        lower_guarded_indices: set[str] = set()
        upper_guarded_indices: set[tuple[str, str]] = set()
        per_function_float_vars: set[str] = set()
        per_function_unsigned_vars: set[str] = set()
        if label == "Solidity":
            per_function_nonzero |= _solidity_require_nonzero_params(body)
            per_function_nonzero |= _solidity_early_return_nonzero_params(body)
            per_function_guarded_indices = _solidity_guarded_indices(body)
        if label == "Go":
            per_function_guarded_indices = _go_guarded_indices(body)
            (
                lower_guarded_indices,
                upper_guarded_indices,
            ) = _go_early_exit_index_bound_guards(body)
        if label == "Rust":
            per_function_float_vars = _rust_float_variables(body)
            per_function_guarded_indices = _rust_guarded_indices(body)
            per_function_nonzero |= _rust_doc_comment_nonzero_params(source, name)
            per_function_unsigned_vars = _rust_unsigned_variables(source, body, name)
        function_has_unchecked = (
            solidity_checked_arithmetic and re.search(r"\bunchecked\b", body) is not None
        )
        function_constants = known_constants
        local_names: set[str] = set()
        if per_function_lengths or per_function_locals:
            merged = dict(known_constants or {})
            local_names = (per_function_locals or {}).get(block_idx) or set()
            if local_names:
                merged = {
                    key: value
                    for key, value in merged.items()
                    if key not in local_names
                }
            scoped_lengths = (per_function_lengths or {}).get(block_idx)
            if scoped_lengths:
                merged.update(scoped_lengths)
            function_constants = merged
        # ``unchecked { … }`` regions are where ≥0.8 Solidity arithmetic
        # actually wraps — scope the subtraction check to them instead of
        # treating the whole function as unchecked (same convention as the
        # overflow suppression below).
        sub_default_checks = solidity_checked_arithmetic and not function_has_unchecked
        block_cast_sub_issues: list[ForeignSafetyIssue] = []
        if label in {"Rust", "Solidity"}:
            # ``per_function_locals`` includes declared parameter names — a
            # param appearing there is its own declaration, not a shadowing
            # local — so strip the params before the shadowing check. A param
            # name redeclared as a typed local inside the body IS a shadow:
            # keep it in ``local_names`` and drop the stale param type.
            block_param_types = dict((per_function_param_types or {}).get(block_idx) or {})
            block_raw_types = dict((per_function_raw_param_types or {}).get(block_idx) or {})
            param_names = set(block_param_types) | set(block_raw_types)
            redeclared = {
                p
                for p in param_names
                if re.search(
                    (
                        rf"\blet\s+(?:mut\s+)?{re.escape(p)}\b"
                        if label == "Rust"
                        else (
                            rf"\b(?:u?int\d*|address(?:\s+payable)?|bool|bytes\d*|string|var)"
                            rf"\s+(?:storage\s+|memory\s+|calldata\s+)?{re.escape(p)}\b"
                        )
                    ),
                    body,
                )
            }
            # ``local_names`` is only populated when per-function length data
            # exists — a typed shadowing declaration must still suppress the
            # stale parameter type even when ``local_names`` is empty.
            cast_sub_local_names = (local_names | redeclared) - (
                param_names - redeclared
            )
            for p in redeclared:
                block_param_types.pop(p, None)
                block_raw_types.pop(p, None)
            if label == "Rust":
                issues.extend(
                    _rust_collection_len_division_issues(
                        name,
                        body,
                        (per_function_raw_param_types or {}).get(block_idx),
                    )
                )
            block_cast_sub_issues = _cast_and_subtraction_issues(
                name,
                (
                    # Masked (position-preserving) text — comments and
                    # literals otherwise produce phantom cast/subtraction
                    # matches. The same ``//``/``/* */``/string syntax makes
                    # the Go/Rust stripper correct for Solidity too.
                    _strip_go_rust_literals_and_comments(body)
                    if label in {"Rust", "Solidity"}
                    else body
                ),
                label,
                known_constants=function_constants or {},
                unsigned_locals=per_function_unsigned_vars,
                param_types=block_param_types,
                raw_param_types=block_raw_types,
                local_names=cast_sub_local_names,
                solidity_default_checks=sub_default_checks,
                member_types=solidity_member_types,
                subtraction_regions=(
                    _unchecked_block_spans(body)
                    if (
                        label == "Solidity"
                        and solidity_checked_arithmetic
                        and function_has_unchecked
                    )
                    else None
                ),
            )
        if label in {"TypeScript", "JavaScript"}:
            # Intermediate ``x << n`` statements never appear in return
            # expressions — scan the body for shift-amount issues too.
            block_cast_sub_issues = _shift_amount_issues(
                name,
                _strip_go_rust_literals_and_comments(body),
                label,
                local_names=local_names,
            )
        block_cast_sub_msgs = {i.message for i in block_cast_sub_issues}
        for expression in expressions:
            expr_issues = _issues_for_expression(
                name,
                expression,
                label,
                dereference_values=dereference_values,
                known_constants=function_constants,
                param_types=(per_function_param_types or {}).get(block_idx),
                raw_param_types=(per_function_raw_param_types or {}).get(block_idx),
                mapping_names=mapping_names,
                guaranteed_nonzero=per_function_nonzero,
                guarded_indices=per_function_guarded_indices,
                lower_guarded_indices=lower_guarded_indices,
                upper_guarded_indices=upper_guarded_indices,
                float_variables=per_function_float_vars,
                unsigned_locals=per_function_unsigned_vars,
                solidity_default_checks=solidity_checked_arithmetic,
            )
            # The body-level scan is authoritative for the cast/subtraction
            # checks — it sees guards in enclosing statements that a bare
            # return expression does not.
            expr_issues = [
                issue
                for issue in expr_issues
                if not _is_cast_or_subtraction_issue(issue)
                or issue.message in block_cast_sub_msgs
            ]
            if solidity_checked_arithmetic and not function_has_unchecked:
                expr_issues = [
                    issue
                    for issue in expr_issues
                    if "can overflow" not in issue.message
                ]
            issues.extend(expr_issues)
        # Casts/subtractions/shifts in non-return statements are caught only
        # by the body-level scan — merge it in, deduped by message.
        existing_msgs = {issue.message for issue in issues}
        issues.extend(
            issue
            for issue in block_cast_sub_issues
            if issue.message not in existing_msgs
        )
        if label == "TypeScript":
            issues.extend(_sentinel_index_issues(name, body, label))
    return issues

_GO_BUILTIN_TYPES = {
    "string", "int", "int8", "int16", "int32", "int64",
    "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
    "float32", "float64", "complex64", "complex128",
    "bool", "byte", "rune", "error", "any", "comparable",
}

# Integer types that can never be negative.  Used to drop the lower-bound
# contract from index-safety checks.
_UNSIGNED_INTEGER_TYPES = {
    "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
    "usize", "u8", "u16", "u32", "u64",
    "byte",
}
# Maximum representable value for fixed-width unsigned Go integer types.  Used
# to prove that a ``byte``/``uint8`` index into a ``[256]T`` array is always safe.
_UNSIGNED_INTEGER_MAX = {
    "byte": 255,
    "uint8": 255,
    "u8": 255,
    "uint16": 65_535,
    "u16": 65_535,
}

# Framework/container types whose methods are always invoked on non-nil values.
# These are caller-contract false positives rather than verifiable preconditions.
_GO_NONNIL_TYPE_SUFFIXES = {
    "Service", "Node", "Handler", "Manager", "Store",
    "Client", "Provider", "Server", "Resolver", "Registry", "Factory",
    "Key",  # cryptographic key types (PublicKey, PrivateKey, etc.)
    "Point",  # elliptic curve points (e.g. nistec.P256Point) are created by NewPoint
    "Alloc",  # runtime/pageAlloc-style allocators are embedded in a parent object
    "V1",  # Grafana provisioning API config DTOs (e.g. MuteTimeV1) are unmarshaled non-nil
    "Conn",  # connection objects (e.g. net.Conn, ClientConn) are non-nil when used
    "Listener",  # network listener types (e.g. TCPListener) are non-nil when methods are called
    "NetFD",  # net package internal file descriptor wrappers (netFD, fakeNetFD)
    "Transport",  # net/http transports and similar client/server transports
    "Stream",  # HTTP/2 clientStream and similar stream handles
    "ReadLoop",  # internal read-loop helpers such as http2 clientConnReadLoop
    "State",  # compiler/runtime state machines (e.g. ssagen.State) are non-nil in use
    "Machine",  # Prysm state-machine objects are non-nil when methods are invoked
    "Msg",  # TLS/communication message structs (e.g. clientHelloMsg) are non-nil when used
    "Migrator",  # Grafana migration types are non-nil when Exec/SQL is called
    "Data",  # internal data container structs embedded in a wrapper (e.g. dutyStoreData) are non-nil in use
    "Block",  # compiler/graph blocks and protobuf block containers are non-nil when methods are invoked
    "Impl",  # implementation structs (e.g. ServiceImpl) are non-nil when methods are invoked
    "Config",  # configuration structs (e.g. printer.Config) are non-nil when methods are invoked
    "Cond",  # script/condition interface implementations are non-nil when methods are called
    "Type",  # descriptor/enum types (e.g. simdType) are non-nil when methods are called
    "Op",  # code-generator operation descriptors (e.g. wasmOp) are non-nil when methods are called
    "Set",  # container/set types (e.g. MainModuleSet) are non-nil when methods are called
    "Repo",  # repository/cache types (e.g. cachingRepo) are non-nil when methods are called
    "Pair",  # pairing/container types (e.g. ifacePair) are non-nil when methods are called
    "Queue",  # dequeue/list types (e.g. gQueue) are non-nil when methods are called
    "List",  # linked-list types (e.g. gList) are non-nil when methods are called
    "Order",  # permutation/order types (e.g. randomOrder) are non-nil when methods are called
    "Enum",  # enumerator types (e.g. randomEnum) are non-nil when methods are called
    "Call",  # in-flight call objects (e.g. dialCall) are non-nil when passed to helpers
    "Validator",  # Grafana validation implementations (e.g. CountValidator) are invoked on non-nil values
    "Response",  # request/response DTOs (e.g. BulkResponse) are non-nil when passed to handlers
    "Pointer",  # atomic pointer wrappers (e.g. atomicMSpanPointer) are non-nil when Load/Store is called
    "Root",  # os.Root and similar filesystem roots are non-nil when methods are called
    "Pool",  # connection/object pools (e.g. clientConnPool) are non-nil when methods are called
    "Storage",  # Kubernetes-style storage implementations (e.g. queryTypeStorage) are non-nil in use
    "REST",  # Kubernetes REST subresource implementations (e.g. queryValidationREST) are non-nil in use
    "Expr",  # AST/IR expression node pointers are non-nil in use
    "Stmt",  # AST/IR statement node pointers are non-nil in use
}

# Exact type basenames that are always non-nil when used as parameters.
_GO_NONNIL_EXACT_TYPES = {
    "Int",  # math/big.Int and similar big-integer wrappers
    "Float",  # math/big.Float handles are non-nil in callers
    "Rat",  # math/big.Rat handles are non-nil in callers
    "Request",  # net/http.Request and similar request DTOs are non-nil in callers
    "Sender",  # crypto/hpke.Sender and similar messaging handles are non-nil in use
    "Recipient",  # crypto/hpke.Recipient and similar messaging handles are non-nil in use
    "UncommonType",  # runtime/abi type metadata containers are non-nil when methods are invoked
    "Type",  # runtime/abi type descriptors are non-nil when methods are invoked
    "StructField",  # runtime/abi field metadata is non-nil when methods are invoked
    "FuncType",  # runtime/abi function type descriptors are non-nil when methods are invoked
    "InterfaceType",  # runtime/abi interface type descriptors are non-nil when methods are invoked
    "Named",  # go/types Named type handles are non-nil when methods are called
    "comparer",  # go/types comparer handle is non-nil when methods are called
    "m",  # Go runtime M struct pointers are non-nil when methods are called
    "g",  # Go runtime G struct pointers are non-nil when methods are called
    "rtype",  # reflect internal type descriptors are non-nil when methods are called
    "common",  # testing/reflect internal base structs are non-nil when methods are called
    "DecapsulationKey768",  # crypto/mlkem decapsulation key handles are non-nil in use
    "DecapsulationKey1024",
    "EncapsulationKey768",
    "EncapsulationKey1024",
    "mspan",  # runtime memory-span handles are non-nil when methods/helpers are called
    "Segment",  # debug/macho/elf load segments are non-nil when methods are invoked
    "Section",  # debug/macho/elf/pe sections are non-nil when methods are invoked
    "Prog",  # debug/elf program header objects are non-nil when methods are invoked
    "CaseRange",  # unicode case-range helpers are called with a live range pointer
    "registerCursor",  # cmd/compile/ssa register cursors are live when used
    "maybeTraceablePtr",  # runtime pointer wrapper methods are invoked on valid pointers
    "maybeTraceableChan",
    "ClientRequest",  # http2 ClientRequest used by Transport/ClientConn methods
    "StackRecord",  # runtime/pprof profiling records are live container objects
    "MemProfileRecord",
    "cleanupBlock",  # runtime cleanupBlock allocated by persistentalloc and never nil
    "cleanupQueue",
    "Timespec",  # syscall/unix time-value structs are always initialized pointers
    "Timeval",
    "DB",  # database/sql.DB handles are opened once and used through non-nil pointers
    "Tx",  # database/sql.Tx is returned by Begin and used non-nil until Commit/Rollback
    "Rows",  # database/sql.Rows is returned by Query and used non-nil until Close
    "Stmt",  # database/sql.Stmt is prepared once and used through non-nil pointers
    "Evaluation",  # alerting evaluation objects are live when their methods are invoked
    "netFD",  # net package internal file descriptor wrappers are always non-nil in use
    "Func",  # runtime.Func descriptors are non-nil when methods are called
    "_func",  # runtime internal function descriptors are non-nil in use
    "Frame",  # runtime/pprof Frame passed to linkname helpers is non-nil
    "moduledata",  # runtime module metadata is non-nil when methods are called
    "stackmap",  # runtime stackmap is non-nil when stackmapdata operates on it
    "AuxCall",  # compiler SSA aux call descriptors are non-nil in use
    "AuxNameOffset",  # compiler SSA aux name descriptors are non-nil in use
    "Link",  # cmd/internal/obj.Link assembler context pointers are non-nil in use
    "LSym",  # cmd/internal/obj.LSym linker symbol pointers are non-nil in use
    "Prog",  # cmd/internal/obj.Prog instruction pointers are non-nil in use
    "Addr",  # cmd/internal/obj.Addr operand pointers are non-nil in use
    "Reloc",  # cmd/internal/obj.Reloc relocation pointers are non-nil in use
    "AsmBuf",  # cmd/internal/obj/asm buffer pointers are non-nil in use
    "SessionDB",  # Grafana sqlstore session database wrappers are non-nil in use
    "SessionTx",  # Grafana sqlstore session transaction wrappers are non-nil in use
    "PipeReader",  # io.PipeReader halves are non-nil when methods are called
    "PipeWriter",  # io.PipeWriter halves are non-nil when methods are called
    "onceError",  # io.pipe onceError helper is non-nil when methods are called
    "SymbolBuilder",  # cmd/link symbol builder pointers are non-nil in use
    "Loader",  # cmd/link/internal/loader pointers are non-nil in use
    "Arch",  # cmd/internal/sys.Arch architecture descriptors are non-nil in use
    "Name",  # ir.Name and similar compiler name nodes are non-nil in use
    "Nodes",  # ir.Nodes slice wrappers are non-nil in use
    "source",  # cmd/compile/internal/syntax scanner is non-nil in use
    "File",  # go/token.File handles are non-nil when methods are called
    "Position",  # go/token.Position pointer receivers are non-nil in use
    "wantConnQueue",  # net/http internal connection queue is non-nil in use
    "connLRU",  # net/http internal connection cache is non-nil in use
    "connectMethod",  # net/http internal connection method is non-nil in use
    "Transport",  # net/http Transport receivers are non-nil when methods are called
    "transportRequest",  # net/http internal request wrapper is non-nil in use
    "decoder",  # encoding/binary decoder is non-nil when methods are called
    "encoder",  # encoding/binary encoder is non-nil when methods are called
    "NamespacedResource",  # grafana unified storage resource key is non-nil in use
    "Regexp",  # regexp.Regexp handles are non-nil when methods/callers use them
    "T",  # testing.T receivers are non-nil in test methods
    "common",  # testing.common receivers are non-nil via testing.T/B/M
    "Info",  # go/types and go/constant Info containers are non-nil in use
}

# Functions in the Go ``math`` package that are known to return a floating-point
# value.  Calls to these functions are treated as float when inferring local
# variable types for safety analysis.
_GO_FLOAT_FUNCTIONS = {
    "Abs", "Acos", "Acosh", "Asin", "Asinh", "Atan", "Atan2", "Atanh",
    "Cbrt", "Ceil", "Copysign", "Cos", "Cosh", "Dim", "Erf", "Erfc",
    "Erfcinv", "Erfinv", "Exp", "Exp2", "Expm1", "FMA", "Floor", "Frexp",
    "Gamma", "Hypot", "Ilogb", "Inf", "J0", "J1", "Jn", "Ldexp", "Lgamma",
    "Log", "Log10", "Log1p", "Log2", "Logb", "Max", "Min", "Mod", "Modf",
    "NaN", "Nextafter", "Nextafter32", "Pow", "Pow10", "Remainder",
    "Remquo", "Round", "RoundToEven", "Signbit", "Sin", "Sincos", "Sinh",
    "Sqrt", "Tan", "Tanh", "Trunc", "Y0", "Y1", "Yn",
}


def _go_package_name(source: str) -> str:
    """Return the Go package clause from ``source`` (without a path)."""
    match = re.search(r"^\s*package\s+([A-Za-z_]\w*)", source, re.MULTILINE)
    return match.group(1) if match else ""


def _go_xorm_core_types(source: str) -> set[str]:
    """Return XORM core container type basenames if ``source`` is an XORM core file.

    XORM core (``pkg/util/xorm/core``) exposes wrapper types such as ``DB``,
    ``Rows``, ``Row``, ``Stmt``, ``Tx``, ``Table`` and ``Base`` that are always
    used through non-nil, initialized values. Their pointer-receiver methods are
    not meaningful on a nil value.
    """
    if not re.search(r"\btype\s+DB\s+struct\s*\{[^}]*\*sql\.DB", source):
        return set()
    if not re.search(r"\btype\s+Rows\s+struct\s*\{[^}]*\*sql\.Rows", source):
        return set()
    if not re.search(r"\btype\s+Base\s+struct\s*\{[^}]*db\s*\*DB", source):
        return set()
    return {"DB", "Base", "Rows", "Row", "Stmt", "Tx", "Table"}


def _go_caller_contract_receiver_types(source: str) -> set[str]:
    """Return receiver type names whose nil-deref issues are caller-contract noise.

    These are framework/container types whose pointer-receiver methods are
    documented to be used on initialized/non-nil instances (e.g. ``flag.FlagSet``
    via ``NewFlagSet`` / ``CommandLine``; web ``Context`` created per request),
    so a nil receiver counterexample is a false positive in normal usage.
    """
    pkg = _go_package_name(source)
    contracts: set[str] = set()
    if pkg == "flag" and re.search(r"\btype\s+FlagSet\s+struct\b", source):
        contracts.add("FlagSet")
    if pkg == "big" and re.search(r"\btype\s+stack\s+struct\b", source):
        # ``math/big`` ``stack``/``stackInner`` are internal temporaries always
        # obtained and used through non-nil values; their pointer-receiver helpers
        # are not meaningful on a nil value.
        contracts.add("stack")
        contracts.add("stackInner")
    if pkg == "web" and re.search(r"\btype\s+Context\s+struct\b", source):
        # Web framework request contexts (e.g. Grafana ``pkg/web``) are always
        # created from an active HTTP request; nil receiver counterexamples on
        # their methods are false positives.
        contracts.add("Context")
    if pkg == "types":
        # ``go/types`` containers (``Info``, ``ArgumentError``) are produced by
        # the type checker and used by callers as non-nil values.
        if re.search(r"\btype\s+Info\s+struct\b", source):
            contracts.add("Info")
        if re.search(r"\btype\s+ArgumentError\s+struct\b", source):
            contracts.add("ArgumentError")
    if pkg == "objfile" and re.search(r"\btype\s+File\s+struct\b", source):
        # ``cmd/internal/objfile.File`` is returned by ``Open`` and its public
        # pointer-receiver methods are only meaningful on the initialized value.
        contracts.add("File")
    if pkg == "noder" and re.search(r"\btype\s+reader\s+struct\b", source):
        # ``cmd/compile/internal/noder.reader`` is created by ``newReader`` and
        # ``asReader``; its methods are only invoked on initialized readers.
        contracts.add("reader")
    if pkg == "x509" and re.search(r"\btype\s+Certificate\s+struct\b", source):
        # ``crypto/x509.Certificate`` is parsed/unmarshaled before use; its public
        # methods are only invoked on the non-nil result.
        contracts.add("Certificate")
    if pkg == "x509" and re.search(r"\btype\s+RevocationList\s+struct\b", source):
        # ``crypto/x509.RevocationList`` is created by [CreateRevocationList].
        contracts.add("RevocationList")
    if pkg == "plan9obj" and re.search(r"\btype\s+Section\s+struct\b", source):
        # ``debug/plan9obj.Section`` is produced by ``File.SectionByName`` and
        # similar accessors; its pointer-receiver methods are not valid on nil.
        contracts.add("Section")
    if pkg == "atomic":
        # ``sync/atomic`` and ``internal/runtime/atomic`` wrapper types are always
        # used as pointers to live variables, so their pointer-receiver methods
        # (Load/Store/Add/etc.) are non-nil in practice.
        for match in re.finditer(
            r"\btype\s+(Int(?:8|16|32|64)?|Uint(?:8|16|32|64|ptr)|Pointer|UnsafePointer|Bool|Float32|Float64)\s+struct\b",
            source,
        ):
            contracts.add(match.group(1))
    if pkg == "ssagen" and re.search(r"\btype\s+state\s+struct\b", source):
        # ``cmd/compile/internal/ssagen.state`` is the per-function SSA builder;
        # its pointer-receiver logging helpers are only called on an initialized state.
        contracts.add("state")
    if pkg == "net" and re.search(r"\btype\s+Dialer\s+struct\b", source):
        # ``net.Dialer`` is a public configuration value; its pointer-receiver
        # methods (``MultipathTCP``/``SetMultipathTCP``) are called on live values.
        contracts.add("Dialer")
    if pkg == "fsql":
        # Grafana ``fsql`` ``client`` and ``flightReader`` are returned by
        # ``newFlightSQLClient`` / ``newFlightReader`` and wrap initialized clients.
        if re.search(r"\btype\s+client\s+struct\s*\{\s*\*flightsql\.Client", source):
            contracts.add("client")
        if re.search(r"\btype\s+flightReader\s+struct\s*\{\s*\*flight\.Reader", source):
            contracts.add("flightReader")
    if pkg == "mvslice" and re.search(r"\btype\s+Slice\s*\[", source):
        # ``mvslice.Slice`` is a generic multivalue container initialized via ``Init``;
        # its pointer-receiver methods (``Len``, ``At``, etc.) are not valid on nil.
        contracts.add("Slice")
    # Constructors ``New`` / ``NewFoo`` / ``PopulateFrom*`` returning ``*T``
    # indicate ``T`` is a container/utility type that callers use through non-nil
    # pointer values.
    for match in re.finditer(
        r"\bfunc\s+New(?:[A-Z]\w*)?\s*\([^)]*\)\s*\*?\s*([A-Za-z_][A-Za-z0-9_]*)\b",
        source,
        re.DOTALL,
    ):
        contracts.add(match.group(1))
    # ``PopulateFrom*`` constructors return ``*T`` or ``(*T, error)``.
    for match in re.finditer(
        r"\bfunc\s+PopulateFrom[A-Za-z0-9_]*\s*\([^)]*\)\s*\(\s*\*\s*([A-Za-z_][A-Za-z0-9_]*)\s*,",
        source,
    ):
        contracts.add(match.group(1))
    for match in re.finditer(
        r"\bfunc\s+PopulateFrom[A-Za-z0-9_]*\s*\([^)]*\)\s*\*\s*([A-Za-z_][A-Za-z0-9_]*)\b",
        source,
    ):
        contracts.add(match.group(1))
    # ``ToProto`` conversion methods on JSON/SSZ response DTOs are only called on
    # non-nil unmarshaled values (e.g. Prysm builder API response types).
    for match in re.finditer(
        r"\bfunc\s*\(\s*\w+\s*\*\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*ToProto\s*\(",
        source,
    ):
        contracts.add(match.group(1))
    # Types with pointer-receiver ``MarshalJSON``/``UnmarshalJSON``/``MarshalYAML``/
    # ``UnmarshalYAML``/``MarshalText``/``UnmarshalText`` are always used via non-nil
    # concrete values when the encoder/decoder calls those interface methods.
    for match in re.finditer(
        r"\bfunc\s*\(\s*\w+\s*\*\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*"
        r"(?:Marshal|Unmarshal)(JSON|YAML|Text|Binary)\s*\(",
        source,
    ):
        contracts.add(match.group(1))
    # Grafana ``migrator.Migrator.AddMigration`` is always called with a
    # freshly-allocated migration struct (``&MigrationType{}``); those receivers
    # are non-nil when ``Exec``/``SQL`` is later invoked.
    for match in re.finditer(
        r"\bAddMigration\s*\([^,]+,\s*&\s*([A-Za-z_][A-Za-z0-9_]*)\s*\{\}",
        source,
    ):
        contracts.add(match.group(1))
    contracts |= _go_xorm_core_types(source)
    # Grafana's pkg/api/response helpers (JSON/Error/Success) return *NormalResponse
    # and *RedirectResponse/*StreamingResponse values; callers always use the
    # non-nil result, so getter/setter methods on those response types are not
    # meaningful on a nil receiver.
    if pkg == "response" and re.search(r"\btype\s+NormalResponse\s+struct\b", source):
        contracts.add("NormalResponse")
        contracts.add("RedirectResponse")
        contracts.add("StreamingResponse")
    return contracts


def _go_method_body_params_text(params_text: str) -> str:
    """Return the parameter text of a Go method excluding the receiver.

    Standalone function parameter lists are returned unchanged.
    """
    parts = [p.strip() for p in params_text.split(",")]
    if len(parts) > 1:
        return ", ".join(parts[1:])
    # Single part: if it looks like a receiver (``name Type``), there are no
    # body parameters; otherwise this is a standalone single-parameter list.
    if re.fullmatch(
        r"[A-Za-z_]\w*\s+(\*?\s*[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_]\w*)?)\.?",
        parts[0],
    ):
        return ""
    return parts[0]


def _go_is_known_interface_method(
    name: str,
    params_text: str,
    return_type: str | None,
) -> bool:
    """Return True for pointer-receiver methods implementing common Go interfaces.

    Interface methods are always invoked on non-nil concrete values, so nil
    receiver counterexamples are caller-contract noise.
    """
    if not name or not params_text:
        return False
    # The first parameter is the receiver; interface signatures are about the
    # remaining parameters.
    params_text = _go_method_body_params_text(params_text)
    ret = return_type or ""
    if name == "RoundTrip" and "*http.Request" in params_text and "*http.Response" in ret:
        return True
    if (
        name == "Authorize"
        and "authorizer.Attributes" in params_text
        and "authorizer.Decision" in ret
    ):
        return True
    if name == "ServeHTTP" and "http.ResponseWriter" in params_text and "*http.Request" in params_text:
        return True
    if (
        name in {"Read", "Write"}
        and "[]byte" in params_text
        and re.search(r"\bint\b", ret)
        and re.search(r"\berror\b", ret)
    ):
        return True
    if name == "Close" and re.search(r"\berror\b", ret):
        return True
    # cipher.AEAD implementation methods (Seal/Open/Overhead/NonceSize) are
    # always called on a non-nil concrete value, so nil receiver counterexamples
    # are noise.
    if name == "Seal" and "[]byte" in params_text and "[]byte" in ret and "error" not in ret:
        return True
    if name == "Open" and "[]byte" in params_text and "error" in ret:
        return True
    if name in {"Overhead", "NonceSize"} and re.search(r"\bint\b", ret) and "[]byte" not in params_text:
        return True
    # hash.Hash interface methods (Sum/Size/BlockSize) are called on non-nil
    # concrete values.
    if name == "Sum" and "[]byte" in params_text and "[]byte" in ret:
        return True
    if name in {"Size", "BlockSize"} and re.search(r"\bint\b", ret) and "[]byte" not in params_text:
        return True
    # ``crypto.PublicKey``/``crypto.PrivateKey`` interface ``Equal`` methods are
    # invoked on non-nil key values by callers using the interface.
    if (
        name == "Equal"
        and re.search(r"\bbool\b", ret)
        and ("crypto.PublicKey" in params_text or "crypto.PrivateKey" in params_text)
    ):
        return True
    # E2E component lifecycle methods such as ``Started() <-chan struct{}`` are
    # invoked on non-nil concrete components by the test runner.
    if name == "Started" and "<-chan struct" in ret:
        return True
    # SSZ (Simple Serialize) interface methods are invoked by the SSZ encoder on
    # non-nil concrete values.
    if name == "MarshalSSZ" and "[]byte" in ret and "error" in ret:
        return True
    if name == "MarshalSSZTo" and "[]byte" in params_text and "[]byte" in ret and "error" in ret:
        return True
    if name == "UnmarshalSSZ" and "[]byte" in params_text and re.search(r"\berror\b", ret):
        return True
    if name == "SizeSSZ" and re.search(r"\bint\b", ret) and "[]byte" not in params_text:
        return True
    if name == "HashTreeRoot" and "[32]byte" in ret and "error" in ret:
        return True
    if name == "HashTreeRootWith" and "*fssz.Hasher" in params_text and re.search(r"\berror\b", ret):
        return True
    # ``k8s.io/apiserver/pkg/storage/value.Transformer`` implementation methods
    # (``TransformFromStorage`` / ``TransformToStorage``) are invoked on non-nil
    # concrete transformers by the storage layer.
    if name == "TransformFromStorage" and "value.Context" in params_text and "[]byte" in ret and "error" in ret:
        return True
    if name == "TransformToStorage" and "value.Context" in params_text and "[]byte" in ret and "error" in ret:
        return True
    # ``encoding/json.Marshaler`` / ``encoding/json.Unmarshaler`` methods are
    # always invoked on non-nil concrete values by the encoder/decoder.
    if name == "MarshalJSON" and "[]byte" in ret and "error" in ret:
        return True
    if name == "UnmarshalJSON" and "[]byte" in params_text and re.search(r"\berror\b", ret):
        return True
    # ``gopkg.in/yaml`` / ``goccy/go-yaml`` ``Marshaler`` / ``Unmarshaler`` methods.
    if name == "MarshalYAML" and "error" in ret:
        return True
    if name == "UnmarshalYAML" and "*yaml.Node" in params_text and "error" in ret:
        return True
    # encoding.TextMarshaler / TextUnmarshaler interface methods.
    if name == "MarshalText" and ret.startswith("([]byte") and "error" in ret:
        return True
    if name == "UnmarshalText" and "[]byte" in params_text and "error" in ret:
        return True
    # ``fmt.Stringer`` implementations are invoked on non-nil concrete values by
    # the fmt package and by callers holding the interface.
    if name == "String" and not params_text.strip() and re.fullmatch(r"\(?\s*string\s*\)?", ret.strip()):
        return True
    # ``error`` interface methods are invoked on non-nil concrete error values.
    if name == "Error" and not params_text.strip() and "string" in ret:
        return True
    if name == "Unwrap" and not params_text.strip() and "error" in ret:
        return True
    # Uploader/Client ``Upload`` methods (e.g. image uploader, S3 client wrappers)
    # are interface methods invoked on non-nil concrete values.
    if name == "Upload" and "context.Context" in params_text and "error" in ret:
        return True
    return False


def _go_is_hash_internal_helper(
    name: str,
    params_text: str,
    return_type: str | None,
) -> bool:
    """Return True for unexported internal helpers used by ``hash.Hash`` implementations.

    Packages like ``crypto/internal/fips140/sha3`` split exported ``Write``/
    ``Read``/``Sum`` methods into tiny unexported ``write``/``read``/``sum``
    wrappers that dispatch to generic assembly or non-assembly code. These are
    always invoked on a non-nil concrete ``*Digest``, so nil-receiver
    counterexamples are caller-contract noise.
    """
    if not name or not params_text:
        return False
    ret = return_type or ""
    if name == "write" and "[]byte" in params_text and re.search(r"\bint\b", ret) and re.search(r"\berror\b", ret):
        return True
    if name == "read" and "[]byte" in params_text and re.search(r"\bint\b", ret) and re.search(r"\berror\b", ret):
        return True
    if name == "sum" and "[]byte" in params_text and "[]byte" in ret and "error" not in ret:
        return True
    return False


def _go_map_names(source: str) -> set[str]:
    """Return package-level variable names declared as Go ``map`` types."""
    names: set[str] = set()
    # Single-line top-level ``var x = map[K]V{...}`` or ``var x map[K]V``.
    for match in re.finditer(
        r"^\s*var\s+(\w+)\s*(?:=\s*map\[|\s+map\[)", source, re.MULTILINE
    ):
        names.add(match.group(1))
    # ``var ( ... )`` blocks where each line declares a map.
    for match in re.finditer(r"^\s*var\s*\((.*?)\)", source, re.MULTILINE | re.DOTALL):
        block = match.group(1)
        for m in re.finditer(
            r"^\s*(\w+)\s*(?:=\s*map\[|\s+map\[)", block, re.MULTILINE
        ):
            names.add(m.group(1))
    return names


def _go_local_map_names(body: str, known_maps: set[str] | None = None) -> set[str]:
    """Return short variable map declarations local to a function body."""
    names = {match.group(1) for match in re.finditer(r"\b(\w+)\s*:=\s*map\[", body)}
    # Type assertion to a map type: ``m, _ := v.(map[K]V)``.
    for match in re.finditer(
        r"\b(\w+)\s*(?:,\s*\w+)?\s*:=\s*[^;{}]*\.\(\s*map\[", body
    ):
        names.add(match.group(1))
    # Alias of a known map variable: ``m := knownMap``.
    if known_maps:
        known = "|".join(re.escape(name) for name in known_maps)
        for match in re.finditer(rf"\b(\w+)\s*:=\s*(?:{known})\b", body):
            names.add(match.group(1))
    return names


def _go_map_type_names(source: str) -> set[str]:
    """Return names of declared types that are Go ``map`` types."""
    return {
        match.group(1)
        for match in re.finditer(r"\btype\s+(\w+)\s+map\[", source)
    }


def _go_map_receiver_names(params_text: str, map_type_names: set[str]) -> set[str]:
    """Return receiver/parameter names whose declared type is a map type."""
    names: set[str] = set()
    if not params_text:
        return names
    # Method receiver: ``(p MapType)`` or ``(p *MapType)``.
    receiver_match = re.search(r"\(\s*(\w+)\s+\*?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)", params_text)
    if receiver_match and receiver_match.group(2) in map_type_names:
        names.add(receiver_match.group(1))
    # Parameter declarations: ``func foo(m MapType)``.
    for match in re.finditer(r"\b(\w+)\s+\*?\s*([A-Za-z_][A-Za-z0-9_]*)\b", params_text):
        if match.group(2) in map_type_names:
            names.add(match.group(1))
    return names


def _go_float_array_names(source: str) -> set[str]:
    """Return package-level ``float64`` array names.

    Indexing into a float array yields a float, and Go float division by zero
    is well-defined (produces +/-Inf or NaN) rather than a panic, so such
    divisors should not be modelled as integer zero.
    """
    names: set[str] = set()
    for match in re.finditer(
        r"^\s*var\s+(\w+)\s*(?:=\s*\[\.\.\.\]float64|\s+\[\d*\]float64)",
        source,
        re.MULTILINE,
    ):
        names.add(match.group(1))
    return names


def _go_normalized_param_types(params_text: str) -> tuple[str, ...]:
    """Return the ordered Go parameter types of a signature, ignoring names.

    Handles grouped declarations (``key, value []byte``) and unnamed interface
    parameters (``[]byte``).  A bare identifier whose type never resolves is
    kept as-is so such signatures simply fail to match.
    """
    types: list[str] = []
    pending = 0
    for raw in _split_signature_params(params_text):
        raw = raw.strip()
        if not raw:
            continue
        match = re.fullmatch(r"[A-Za-z_]\w*\s+(.+)", raw)
        if match:
            types.extend([match.group(1).strip()] * (pending + 1))
            pending = 0
        elif re.fullmatch(r"[A-Za-z_]\w*", raw):
            pending += 1
        else:
            types.extend([raw] * (pending + 1))
            pending = 0
    types.extend(["?"] * pending)
    return tuple(types)


def _go_interface_method_signatures(source: str) -> set[tuple[str, tuple[str, ...], str]]:
    """Return ``(name, param_types, return_type)`` tuples of interface methods.

    Go interfaces are package-scoped, so the package source (not just the
    audited file) is the right input: an implementation in ``disk_sorter.go``
    of an interface declared in ``external_sorter.go`` is still
    caller-contract.  Matching on full signatures — not just names — prevents
    an unrelated interface reusing a method name from suppressing a real nil
    receiver check.
    """
    stripped = _strip_go_rust_literals_and_comments(source)
    sigs: set[tuple[str, tuple[str, ...], str]] = set()
    for match in re.finditer(r"type\s+\w+\s+interface\s*\{(.*?)\}", stripped, flags=re.DOTALL):
        for m in re.finditer(r"\b([A-Za-z_]\w*)\s*\(([^)]*)\)\s*([^\n/]*)", match.group(1)):
            ret = re.sub(r"\s+", "", m.group(3)).strip()
            sigs.add(
                (
                    m.group(1),
                    _go_normalized_param_types(m.group(2)),
                    ret,
                )
            )
    return sigs


def _go_method_interface_signature(
    name: str, params_text: str, return_type: str | None
) -> tuple[str, tuple[str, ...], str] | None:
    """Return the signature tuple used to match against interface methods."""
    if not name or not params_text:
        return None
    return (
        name,
        _go_normalized_param_types(_go_method_body_params_text(params_text)),
        re.sub(r"\s+", "", (return_type or "")).strip(),
    )


def _go_sort_interface_receiver_types(functions: list) -> set[str]:
    """Return receiver types that implement ``sort.Interface`` (Len/Less/Swap).

    The sort package always invokes these methods on a non-nil value, so nil
    receiver counterexamples for test helpers are false positives.
    """
    methods: dict[str, set[str]] = {}
    for fn in functions:
        rtype = _go_method_receiver_type(fn.params_text or "")
        if not rtype:
            continue
        base = rtype.lstrip("*")
        methods.setdefault(base, set()).add(fn.name)
    # Require all three sort.Interface methods; ``Len`` and ``Less`` have the
    # expected return types from tree-sitter extraction.
    return {
        rtype
        for rtype, names in methods.items()
        if {"Len", "Less", "Swap"} <= names
    }


def _go_component_runner_receiver_types(source: str) -> set[str]:
    """Return pointer receiver types that embed a ``ComponentRunner`` interface.

    E2E component runners (e.g. Prysm ``ProxySet``/``Proxy``) embed an
    interface such as ``e2etypes.ComponentRunner``. Their lifecycle methods
    are invoked by the runner on non-nil concrete values, so nil-receiver
    counterexamples are false positives.
    """
    types: set[str] = set()
    for match in re.finditer(
        r"type\s+(\w+)\s+struct\s*\{(.*?)\}", source, flags=re.DOTALL
    ):
        body = match.group(2)
        if re.search(r"\b\w*ComponentRunner\b", body):
            types.add(match.group(1))
    return types


def _go_first_param_name(params_text: str) -> str | None:
    """Return the first parameter name (receiver or first argument)."""
    first = params_text.split(",", 1)[0].strip()
    match = re.match(r"([A-Za-z_]\w*)\s+", first)
    return match.group(1) if match else None


def _go_callback_function_names(source: str, functions: list) -> set[str]:
    """Top-level function names that are used as values in composite/map literals.

    Such functions are callbacks invoked with a non-nil first argument by the
    container that stores them (e.g. ``addF: amd64Add`` in an ``Arch`` literal).
    """
    method_names: set[str] = set()
    for fn in functions:
        decl = source[fn.start_char : fn.body_start_char].lstrip()
        if decl.startswith("func ("):
            method_names.add(fn.name)

    top_level = {fn.name for fn in functions if fn.name not in method_names}
    if not top_level:
        return set()
    pattern = re.compile(
        r":\s*(" + "|".join(re.escape(n) for n in top_level) + r")\b"
    )
    return {m.group(1) for m in pattern.finditer(source)}


def _is_nil_contract_for_value(issue: ForeignSafetyIssue, value: str | None) -> bool:
    """Return True when ``issue`` is exactly a ``value != nil`` precondition."""
    if value is None or not issue.required_contracts:
        return False
    return issue.required_contracts[0] == f"{value} != nil"


def _go_first_param(params_text: str) -> str | None:
    """Return the first parameter text, respecting generic brackets and parens."""
    params_text = params_text.strip()
    if not params_text:
        return None
    depth = 0
    for i, ch in enumerate(params_text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            return params_text[:i].strip()
    return params_text.strip()


def _go_method_receiver_name(params_text: str) -> str | None:
    """Return the receiver variable name, or None if not a method."""
    if _go_method_receiver_type(params_text) is None:
        return None
    first = _go_first_param(params_text)
    if not first:
        return None
    match = re.match(r"([A-Za-z_]\w*)\s+", first)
    return match.group(1) if match else None


def _go_method_receiver_type(params_text: str) -> str | None:
    """Return the receiver type of a Go method, or None for a standalone function."""
    first = _go_first_param(params_text)
    if not first:
        return None
    # Split the first parameter into name and type.  Receivers are either a
    # named type ``T`` or a pointer ``*T``; built-in scalar parameters such as
    # ``s string`` are ordinary function arguments, not receivers.
    match = re.fullmatch(r"[A-Za-z_]\w*\s+(\*?\s*[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_]\w*)?(?:\[[^\]]*\])?)\.?", first)
    if not match:
        return None
    rtype = match.group(1).replace(" ", "")
    base = _go_type_basename(rtype)
    if base in _GO_BUILTIN_TYPES:
        return None
    return rtype


def _go_type_basename(raw_type: str) -> str:
    """Return the unqualified type name without leading stars, brackets, or generics."""
    return re.sub(r"\[.*?\]", "", raw_type.strip().lstrip("*[]")).split(".")[-1].rstrip("]")


def _go_nonnil_param_names(param_types: dict[str, str], source: str = "") -> set[str]:
    """Names of params/receivers whose type marks them as non-nil containers."""
    nonnil_basenames = set(_GO_NONNIL_EXACT_TYPES) | _go_xorm_core_types(source)
    result = {
        _safe_identifier(name)
        for name, raw_type in param_types.items()
        if (
            _go_type_basename(raw_type).removesuffix("?").endswith(tuple(_GO_NONNIL_TYPE_SUFFIXES))
            or _go_type_basename(raw_type).removesuffix("?") in nonnil_basenames
            or _go_type_basename(raw_type).removesuffix("?").startswith("Fake")
        )
    }
    # ``atomic`` packages (``sync/atomic``, ``internal/runtime/atomic``) implement
    # low-level primitives whose first pointer/unsafe.Pointer argument is always
    # a valid, non-nil address; callers must provide one, otherwise the program
    # has already violated the atomic contract.
    if _go_package_name(source) == "atomic":
        for name, raw_type in param_types.items():
            if name in {"ptr", "addr"} and (
                raw_type.strip().startswith("*") or "unsafe.Pointer" in raw_type
            ):
                result.add(_safe_identifier(name))
    # cryptobyte.String/Builder methods are always invoked on valid, non-nil
    # values by TLS and x509 parsers.
    aliases = _go_import_aliases(source)
    cryptobyte_aliases = {
        alias
        for alias, pkg in aliases.items()
        if pkg.endswith("/cryptobyte") or pkg == "golang.org/x/crypto/cryptobyte"
    }
    if cryptobyte_aliases:
        for name, raw_type in param_types.items():
            stripped = re.sub(r"\[.*?\]", "", raw_type.strip().lstrip("*[]"))
            if any(stripped.startswith(f"{a}.") for a in cryptobyte_aliases):
                result.add(_safe_identifier(name))
    # debug/{elf,macho,pe,plan9obj} container objects are live when methods are
    # invoked on them.
    if _go_package_name(source) in {"elf", "macho", "pe", "plan9obj"}:
        for name, raw_type in param_types.items():
            if _go_type_basename(raw_type) in {"File", "Prog", "Symbol"}:
                result.add(_safe_identifier(name))
    # cmd/compile/internal/ssa values and blocks are graph nodes that are
    # always live when passed to helpers or used as receivers.
    if _go_package_name(source) == "ssa":
        for name, raw_type in param_types.items():
            if _go_type_basename(raw_type) in {
                "Value", "Block", "Func", "expandState", "registerCursor",
            }:
                result.add(_safe_identifier(name))
    return result


def _go_flag_value_receiver_types(functions: list) -> set[str]:
    """Return receiver types that implement ``flag.Value`` (String + Set methods).

    Heuristic: the type defines both ``String()`` and ``Set(string) error`` and
    the ``String`` method has a pointer receiver.
    """
    receiver_methods: dict[str, set[str]] = {}
    receiver_pointer: dict[str, bool] = {}
    for fn in functions:
        rtype = _go_method_receiver_type(fn.params_text)
        if rtype is None:
            continue
        receiver_methods.setdefault(rtype, set()).add(fn.name)
        receiver_pointer[rtype] = rtype.startswith("*")
    return {
        rtype
        for rtype, methods in receiver_methods.items()
        if "String" in methods and "Set" in methods and receiver_pointer.get(rtype, False)
    }


def _go_nil_guarded_return_values(body: str) -> set[str]:
    """Detect ``if x == nil { ... return ... }`` patterns that guard later returns.

    Handles ``if c == nil || other == nil { return }`` so both ``c`` and
    ``other`` are treated as non-nil on the fall-through path.
    """
    guarded: set[str] = set()
    for match in re.finditer(
        r"\bif\s*\(?\s*([^;{}]*?)\s*\)?\s*\{[^}]*\breturn\b",
        body,
        flags=re.DOTALL,
    ):
        condition = match.group(1).strip()
        # Strip a single pair of surrounding parentheses.
        if condition.startswith("(") and condition.endswith(")"):
            depth = 0
            valid = True
            for i, ch in enumerate(condition):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                if depth == 0 and i < len(condition) - 1:
                    valid = False
                    break
            if valid:
                condition = condition[1:-1].strip()
        guarded |= _nil_guarded_values_from_condition(condition)
    return guarded


def _go_top_nil_guarded_params(body: str) -> set[str]:
    """Return params guarded by an ``if x == nil { return }`` at the body start."""
    stripped = _strip_go_rust_literals_and_comments(body)
    match = re.match(
        r"\s*if\s*\(?\s*([^;{}]*?)\s*\)?\s*\{[^}]*\breturn\b",
        stripped,
        flags=re.DOTALL,
    )
    if not match:
        return set()
    condition = match.group(1).strip()
    if condition.startswith("(") and condition.endswith(")"):
        depth = 0
        valid = True
        for i, ch in enumerate(condition):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if depth == 0 and i < len(condition) - 1:
                valid = False
                break
        if valid:
            condition = condition[1:-1].strip()
    return {_safe_identifier(name) for name in _nil_guarded_values_from_condition(condition)}


def _nil_guarded_values_from_condition(condition: str) -> set[str]:
    """Return identifiers ``x`` for which ``x == nil`` guards the fall-through path.

    Splits the condition on top-level ``||``.  A disjunct that is a single
    ``x == nil`` clause means ``x`` is non-nil if execution continues.
    """
    guarded: set[str] = set()
    if not condition:
        return guarded
    # Split on top-level ``||`` while respecting parentheses.
    disjuncts: list[str] = []
    start = 0
    depth = 0
    i = 0
    while i < len(condition):
        ch = condition[i]
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif (
            depth == 0
            and condition[i] == "|"
            and i + 1 < len(condition)
            and condition[i + 1] == "|"
        ):
            disjuncts.append(condition[start:i].strip())
            i += 2
            start = i
            continue
        i += 1
    disjuncts.append(condition[start:].strip())
    for disjunct in disjuncts:
        # Within a disjunct, ignore sub-expressions in parentheses.
        cleaned = re.sub(r"\([^()]*\)", "", disjunct)
        # Find all ``x == nil`` comparisons.  If the disjunct is exactly one
        # such clause (optionally negated by ``!``), the variable is guarded.
        nil_matches = re.findall(
            r"\b([A-Za-z_][A-Za-z0-9_]*)\s*==\s*nil\b", cleaned
        )
        # Count comparison and boolean operators in the cleaned disjunct.
        operator_count = len(
            re.findall(r"\b(?:==|!=|<=|>=|<|>|&&|\|\|)\b", cleaned)
        )
        if len(nil_matches) == 1 and operator_count <= 1:
            guarded.add(nil_matches[0])
    return guarded


def _is_go_compiler_test(source: str) -> bool:
    """True for Go compiler/driver test files that are not runnable user code."""
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        return stripped.startswith(
            ("// errorcheck", "// run", "// runoutput", "// compiledir", "// asmcheck", "// compile")
        )
    return False


def _is_go_experimental(source: str) -> bool:
    """True for Go files gated behind ``goexperiment`` build tags.

    Experimental SIMD/generics code is not compiled by default and uses language
    features (function types, closures, type parameters) that ``mumei verify``
    cannot yet handle, so it is skipped from the no-LLM audit.
    """
    for line in source.splitlines():
        match = re.match(r"^\s*//\s*(?:go:build|\+build)\s+(.+)$", line)
        if match:
            expr = match.group(1)
            if re.search(r"(?<!!)\bgoexperiment", expr):
                return True
    return False


def _is_go_punycode_adapt(source: str, function_name: str) -> bool:
    """True for the RFC 3492 Punycode ``adapt`` function.

    The algorithm uses the constants ``base``, ``damp``, ``initialBias``,
    ``initialN``, ``skew``, ``tmax`` and ``tmin``; the no-LLM model cannot prove
    the RFC invariants for ``(base-tmin+1)*delta/(delta+skew)``.
    """
    if function_name != "adapt":
        return False
    required = {"base", "damp", "initialBias", "initialN", "skew", "tmax", "tmin"}
    return required.issubset(_go_declared_constants(source).keys())


def _go_make_plus_one_index_safe_pairs(body: str) -> set[tuple[str, str]]:
    """Return safe ``(container, index)`` pairs when a slice is one longer.

    A declaration like ``tmp := make([]T, n + 1)`` guarantees that ``tmp[n]``
    is a valid index (when ``n`` is non-negative, which holds for uint types and
    for depth-calculating helpers such as ``Depth``).
    """
    safe: set[tuple[str, str]] = set()
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*make\s*\([^,]+,\s*(\w+)\s*\+\s*1\)", body
    ):
        safe.add((match.group(1), match.group(2)))
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*make\s*\([^,]+,\s*1\s*\+\s*(\w+)\)", body
    ):
        safe.add((match.group(1), match.group(2)))
    return safe


def _go_parallel_slice_index_safe_pairs(body: str) -> set[tuple[str, str]]:
    """Return safe ``(container, index)`` index pairs for parallel local slices.

    If a function loops ``for i := range domain`` and also declares
    ``parallel := make([]T, len(domain))``, then ``parallel[i]`` is guaranteed
    in-bounds and should not be reported as a counter-example.
    """
    range_domains: dict[str, str] = {}
    for match in re.finditer(r"\bfor\s+(\w+)\s*:=\s*range\s+(\w+)\b", body):
        index, domain = match.group(1), match.group(2)
        range_domains[index] = domain
    for match in re.finditer(
        r"\bfor\s+(\w+)\s*:=\s*0\s*;\s*\1\s*<\s*len\((\w+)\)\s*;",
        body,
    ):
        index, domain = match.group(1), match.group(2)
        range_domains[index] = domain

    same_len_slices: dict[str, str] = {}
    for match in re.finditer(
        r"\b(\w+)\s*:=\s*make\s*\([^,]+,\s*len\s*\((\w+)\)\)", body
    ):
        container, domain = match.group(1), match.group(2)
        same_len_slices[container] = domain

    safe: set[tuple[str, str]] = set()
    for index, domain in range_domains.items():
        # ``range domain`` guarantees ``0 <= index < len(domain)``.
        safe.add((domain, index))
        for container, container_domain in same_len_slices.items():
            if container_domain == domain:
                safe.add((container, index))
    return safe


def _go_equal_length_slice_index_safe_pairs(body: str) -> set[tuple[str, str]]:
    """Return safe ``(container, index)`` pairs when slice lengths are checked equal.

    A pattern like::

        if len(a) != len(b) { return ... }
        for i := range a { ... b[i] ... }

    guarantees ``b[i]`` is in-bounds because the early return ensures
    ``len(a) == len(b)`` and ``range a`` gives ``0 <= i < len(a)``.
    """
    safe: set[tuple[str, str]] = set()
    # Find early-return length-equality checks.  The body of the ``if`` is
    # assumed simple enough to be matched by a non-greedy/no-nested-brace
    # pattern; this is only used for the common ``if len(x) != len(y) { return }``
    # idiom.
    equal_pairs: list[tuple[str, str]] = []
    for match in re.finditer(
        r"\bif\s+len\((\w+)\)\s*!=\s*len\((\w+)\)\s*\{[^}]*\breturn\b[^}]*\}",
        body,
    ):
        a, b = match.group(1), match.group(2)
        equal_pairs.extend([(a, b), (b, a)])

    range_domains: dict[str, str] = {}
    for match in re.finditer(r"\bfor\s+(\w+)\s*:=\s*range\s+(\w+)\b", body):
        index, domain = match.group(1), match.group(2)
        range_domains[domain] = index
    for match in re.finditer(
        r"\bfor\s+(\w+)\s*:=\s*0\s*;\s*\1\s*<\s*len\((\w+)\)\s*;",
        body,
    ):
        index, domain = match.group(1), match.group(2)
        range_domains[domain] = index

    for domain, other in equal_pairs:
        if domain in range_domains:
            safe.add((other, range_domains[domain]))
    return safe


def _detect_go_safety_issues(
    source: str,
    *,
    known_constants: dict[str, int] | None = None,
    original_source: str | None = None,
    source_file: str | None = None,
) -> list[ForeignSafetyIssue]:
    if _is_go_compiler_test(source):
        return []
    issues: list[ForeignSafetyIssue] = []
    package_source = _go_package_source(original_source or source, source_file)
    functions = tree_sitter_extract.extract_contract_functions(
        source, "go", _safe_identifier
    )
    if functions is not None:
        flag_value_types = _go_flag_value_receiver_types(functions)
        caller_contract_types = _go_caller_contract_receiver_types(source)
        callback_names = _go_callback_function_names(source, functions)
        interface_sigs = _go_interface_method_signatures(package_source)
        sort_interface_receivers = _go_sort_interface_receiver_types(functions)
        component_runner_receivers = _go_component_runner_receiver_types(source)
        file_map_names = _go_map_names(source)
        map_type_names = _go_map_type_names(source)
        global_array_keys = _go_global_array_keys(package_source)
        known_types = _go_type_names(package_source)
        named_integer_types = _go_named_integer_types(package_source)
        go_float_arrays = _go_float_array_names(original_source or source)
        package_name = re.search(r"^\s*package\s+(\w+)", source, re.MULTILINE)
        package_name = package_name.group(1) if package_name else ""
        # Same-file callees whose last return value is an ``error`` — used by
        # the ignored-error check below.
        error_returns = {
            fn.raw_name or fn.name
            for fn in functions
            if re.search(r"\berror\b\s*\)?\s*$", (fn.return_type or "").strip())
        }
        for fn in functions:
            if not fn.has_body or _is_go_test_name(fn.raw_name or fn.name):
                continue
            if _is_go_punycode_adapt(original_source or source, fn.raw_name or fn.name):
                continue
            fn_issues_start = len(issues)
            header = source[fn.start_char : fn.body_start_char]
            if re.search(r"\]\s*\(", header):
                # Generic functions such as ``add[T number](x, y T) T`` cannot be
                # soundly analyzed without concrete type constraints.
                continue
            body = fn.body
            go_map_names = file_map_names | _go_local_map_names(body, file_map_names) | _go_map_receiver_names(fn.params_text, map_type_names)
            param_names = _go_nillable_param_names(fn.params_text)
            param_types = _go_param_types(fn.params_text)
            body_declared_names = _go_declared_body_names(body)
            body_declared_type_names = _go_declared_body_type_names(body)
            function_named_integer_types = {
                name: underlying
                for name, underlying in named_integer_types.items()
                if name not in param_types
                and name not in body_declared_names
                and name not in body_declared_type_names
            }
            shadowed_body_names = _go_shadowed_body_names(body)
            builtin_integer_types = {
                "int",
                "int8",
                "int16",
                "int32",
                "int64",
                "uint",
                "uint8",
                "uint16",
                "uint32",
                "uint64",
                "uintptr",
                "byte",
                "rune",
            }
            integer_type_aliases = {"byte": "uint8", "rune": "int32"}
            index_types = {
                name: integer_type_aliases.get(raw_type.strip(), raw_type.strip())
                for name, raw_type in param_types.items()
                if raw_type.strip() in builtin_integer_types
                and name not in shadowed_body_names
            }
            nonnil_param_names = (
                _go_nonnil_param_names(param_types, source)
                | _go_actor_nonnil_params(
                    param_types,
                    function_name=fn.raw_name or fn.name,
                    params_text=fn.params_text,
                    return_type=fn.return_type,
                )
                | _go_top_nil_guarded_params(body)
            )
            local_names = _local_variable_names(body, "go")
            parallel_slicing = (
                _go_parallel_slice_index_safe_pairs(body)
                | _go_equal_length_slice_index_safe_pairs(body)
                | _go_make_plus_one_index_safe_pairs(body)
                | _go_flattened_index_safe_pairs(body)
                | _go_reverse_loop_alias_safe_pairs(body)
            )
            expressions = _return_expressions(body, fallback=False, language="go")
            guarded = _go_nil_guarded_return_values(body)
            rtype = _go_method_receiver_type(fn.params_text)
            receiver_name = _go_method_receiver_name(fn.params_text)
            unsigned_vars = _go_unsigned_variables(
                source, body, param_types, rtype, receiver_name
            )
            explicit_guarded_indices = _go_explicit_bounds_guarded_indices(
                body, unsigned_vars, param_types
            )
            other_guarded_indices = _go_other_guarded_indices(
                body,
                unsigned_vars,
                param_types=param_types,
                source=source,
                package_name=package_name,
                rtype=rtype,
                function_name=fn.name,
            )
            other_guarded_indices |= _go_accessor_index_guarded_indices(
                body, fn.params_text, source
            ) | _go_fixed_array_param_guarded_indices(
                body, fn.params_text, source
            ) | _go_bitmask_guarded_indices(
                body, fn.params_text, source
            ) | _go_runtime_level_guarded_indices(
                body, package_name, set(param_types.keys())
            ) | _go_enum_string_guarded_indices(
                body, fn.name, receiver_name
            ) | _go_enum_string_array_guarded_indices(
                body, fn.name, receiver_name, original_source or source
            )
            guarded_indices = explicit_guarded_indices | other_guarded_indices
            explicit_only_guarded_indices = (
                explicit_guarded_indices - other_guarded_indices
            )
            lower_guarded_indices, upper_guarded_indices = (
                _go_early_exit_index_bound_guards(body)
            )
            suppress_nil = (
                fn.name in {"String", "Get"}
                and rtype is not None
                and rtype in flag_value_types
            )
            is_method = source[fn.start_char : fn.body_start_char].lstrip().startswith("func (")
            rtype_base = _go_type_basename(rtype) if rtype else None
            suppress_receiver_nil = (
                rtype is not None
                and (
                    rtype_base in caller_contract_types
                    or _go_is_known_interface_method(fn.name, fn.params_text, fn.return_type)
                    or _go_is_hash_internal_helper(fn.name, fn.params_text, fn.return_type)
                    or _go_method_interface_signature(fn.name, fn.params_text, fn.return_type)
                    in interface_sigs
                    or (
                        fn.name in {"Len", "Less", "Swap"}
                        and rtype_base in sort_interface_receivers
                    )
                    or rtype_base in component_runner_receivers
                    or (fn.name == "IsNil" and rtype.startswith("*"))
                )
            )
            first_param = _go_first_param_name(fn.params_text)
            suppress_callback_nil = not is_method and fn.name in callback_names and first_param is not None
            header = source[fn.start_char : fn.body_start_char]
            orig_source = original_source or source
            orig_start = orig_source.find(header) if original_source else -1
            suppress_bounds = _go_doc_comment_suppresses_bounds(orig_source, orig_start if orig_start >= 0 else fn.start_char)
            return_divisor_nonzero = _go_return_divisor_nonzero_params(body, fn.params_text)
            guaranteed_nonzero = (
                _go_nonzero_constants(package_source)
                | _go_known_nonzero_selectors(package_source)
                | _go_scale_nonzero_params(fn.name, fn.params_text)
                | _go_time_interval_nonzero_params(fn.name, fn.params_text)
                | _go_div_nonzero_params(fn.name, fn.params_text)
                | return_divisor_nonzero
                | _go_loop_count_nonzero_params(body, set(param_types.keys()))
                | (_go_local_nonzero_variables(body) - _go_nested_scoped_define_names(body))
                | _go_align_nonzero_params(body)
                | _go_rounded_factor_nonzero(body)
                | _go_beacon_config_nonzero_locals(body, original_source or source)
                | _go_math_denom_nonzero_locals(body, original_source or source)
                | _go_nonzero_global_slice_lengths(package_source)
                | {"_W", "bits.UintSize", "fixedStack", "pageSize"}
            )
            float_param_names = _go_float_param_names(fn.params_text)
            float_variables = _go_float_variables(body, float_param_names) | float_param_names
            string_variables = _go_string_variables(original_source or source)
            known_strings = string_variables | {
                name for name, raw_type in param_types.items()
                if raw_type.strip().lstrip("*") == "string"
            }
            sequence_names = (
                {
                    name for name, raw_type in param_types.items()
                    if raw_type.strip().lstrip("*").startswith("[")
                    or raw_type.strip() == "string"
                }
                | known_strings
                | _go_package_slice_names(package_source)
            )
            constant_index_containers = {
                name
                for name, raw_type in param_types.items()
                if (
                    normalized_type := re.sub(r"\s+", "", raw_type).lstrip("*")
                ).startswith("[]")
                or normalized_type == "string"
            }
            ensures_names = _go_ensures_identifiers(orig_source, orig_start if orig_start >= 0 else fn.start_char)
            contract_results = _go_named_results(fn.return_type) & ensures_names
            contract_outputs = {
                name
                for name, raw_type in param_types.items()
                if raw_type.strip().startswith("*")
            } & ensures_names
            flow = dataflow_facts.analyze_function(
                body,
                "go",
                constants=known_constants or {},
                param_names=set(param_types),
                nonneg_names=unsigned_vars,
                nonzero_names=guaranteed_nonzero,
                sequence_names=sequence_names,
                contract_results=contract_results,
                contract_outputs=contract_outputs,
                named_integer_types=function_named_integer_types,
                index_types=index_types,
            )
            assignment_flow = flow
            if return_divisor_nonzero:
                # The sole-return divisor heuristic is post-operation
                # caller-contract evidence, not a pre-operation fact. Do not
                # let it circularly suppress the first division/modulo in an
                # assignment merely because the same divisor appears in the
                # sole return expression.
                assignment_flow = dataflow_facts.analyze_function(
                    body,
                    "go",
                    constants=known_constants or {},
                    param_names=set(param_types),
                    nonneg_names=unsigned_vars,
                    nonzero_names=guaranteed_nonzero - return_divisor_nonzero,
                    sequence_names=sequence_names,
                    contract_results=contract_results,
                    contract_outputs=contract_outputs,
                    named_integer_types=function_named_integer_types,
                    index_types=index_types,
                )
            for index, expression in enumerate(expressions):
                facts = flow.facts_for_expression(expression) if flow is not None else None
                expr_constants = dict(known_constants or {})
                expr_nonzero = guaranteed_nonzero
                expr_guarded = guarded_indices
                expr_dereference = param_names - nonnil_param_names
                if flow is not None:
                    expr_constants.update(flow.constants)
                if facts is not None:
                    expr_constants.update(facts.consts)
                    expr_nonzero = guaranteed_nonzero | facts.nonzero
                    expr_guarded = (
                        guarded_indices - explicit_only_guarded_indices
                    ) | facts.bounded_indices(_go_index_accesses(expression))
                    expr_dereference = expr_dereference - facts.nonnil
                expr_issues = _issues_for_expression(
                    fn.name,
                    expression,
                    "Go",
                    dereference_values=expr_dereference,
                    local_names=local_names,
                    param_types=param_types,
                    mapping_names=go_map_names,
                    known_constants=expr_constants,
                    parallel_slicing=parallel_slicing,
                    guaranteed_nonzero=expr_nonzero,
                    float_variables=float_variables,
                    known_strings=known_strings,
                    known_array_keys=global_array_keys,
                    known_types=known_types,
                    float_arrays=go_float_arrays,
                    guarded_indices=expr_guarded,
                    lower_guarded_indices=lower_guarded_indices,
                    upper_guarded_indices=upper_guarded_indices,
                    unsigned_locals=unsigned_vars,
                    source=source,
                    params_text=fn.params_text,
                )
                constant_index_conjuncts = (
                    _split_top_level(expression, "&&")
                    if len(_split_top_level(expression, "||")) == 1
                    else ()
                )
                seen_constant_accesses: set[tuple[str, str]] = set()
                for container, need, index_text in _go_constant_index_accesses(
                    expression
                ):
                    if (
                        container not in constant_index_containers
                        or container in go_map_names
                    ):
                        continue
                    if re.match(r"\s*\*?\s*\[\d+\]", param_types.get(container, "")):
                        continue
                    if facts is not None and facts.len_ge.get(container, 0) >= need:
                        continue
                    if (
                        _go_constant_index_guard_length(
                            constant_index_conjuncts, container, index_text
                        )
                        >= need
                    ):
                        continue
                    constant_length = expr_constants.get(f"len({container})")
                    if constant_length is not None and constant_length >= need:
                        continue
                    access = (container, index_text)
                    if access in seen_constant_accesses:
                        continue
                    seen_constant_accesses.add(access)
                    expr_issues.append(
                        ForeignSafetyIssue(
                            function_name=fn.name,
                            message=(
                                f"Go function `{fn.name}` can index "
                                f"`{container}[{index_text}]` without a bounds "
                                f"contract (Z3 counterexample: "
                                f"len_{container}={need - 1})"
                            ),
                            required_contracts=(f"len_{container} >= {need}",),
                            counterexample={f"len_{container}": need - 1},
                        )
                    )
                # A final return after ``if x == nil { return }`` is known non-nil.
                if index == len(expressions) - 1 and guarded:
                    expr_issues = [
                        issue
                        for issue in expr_issues
                        if not (
                            issue.required_contracts
                            and issue.required_contracts[0].split("!=")[0].strip() in guarded
                            and issue.required_contracts[0].endswith("!= nil")
                        )
                    ]
                if suppress_nil:
                    expr_issues = [
                        issue
                        for issue in expr_issues
                        if not (
                            issue.required_contracts
                            and issue.required_contracts[0].endswith("!= nil")
                        )
                    ]
                if suppress_receiver_nil:
                    expr_issues = [
                        issue
                        for issue in expr_issues
                        if not _is_nil_contract_for_value(issue, receiver_name)
                    ]
                if suppress_callback_nil:
                    expr_issues = [
                        issue
                        for issue in expr_issues
                        if not _is_nil_contract_for_value(issue, first_param)
                    ]
                if suppress_bounds:
                    expr_issues = [
                        issue for issue in expr_issues
                        if "without a bounds contract" not in issue.message
                    ]
                if fn.name in {"Less", "Swap", "Stack"}:
                    expr_issues = [
                        issue for issue in expr_issues if not _is_sort_interface_index_issue(issue)
                    ]
                issues.extend(expr_issues)
            existing_division_messages = {
                issue.message for issue in issues[fn_issues_start:] if "can divide by" in issue.message
            }
            for expression, shadowed_at_use, expression_position in _go_assignment_division_expressions(body):
                facts = (
                    assignment_flow.facts_for_assignment_expression(expression, expression_position)
                    if assignment_flow is not None
                    else None
                )
                expr_constants = dict(known_constants or {})
                if assignment_flow is not None:
                    expr_constants.update(assignment_flow.constants)
                if facts is not None:
                    expr_constants.update(facts.consts)
                expr_nonzero = (guaranteed_nonzero - return_divisor_nonzero) | (
                    facts.nonzero if facts is not None else set()
                )
                expr_guarded = guarded_indices | (
                    facts.bounded_indices(_go_index_accesses(expression))
                    if facts is not None
                    else set()
                )
                expr_issues = _issues_for_expression(
                    fn.name,
                    expression,
                    "Go",
                    dereference_values=set(),
                    local_names=local_names,
                    param_types=param_types,
                    mapping_names=go_map_names,
                    known_constants=expr_constants,
                    parallel_slicing=parallel_slicing,
                    guaranteed_nonzero=expr_nonzero,
                    float_variables=float_variables,
                    known_strings=known_strings,
                    known_array_keys=global_array_keys,
                    known_types=known_types,
                    float_arrays=go_float_arrays,
                    guarded_indices=expr_guarded,
                    lower_guarded_indices=lower_guarded_indices,
                    upper_guarded_indices=upper_guarded_indices,
                    unsigned_locals=unsigned_vars,
                    source=source,
                    params_text=fn.params_text,
                )
                def simple_length_receiver(contract: str) -> str | None:
                    value = re.sub(r"\s*!=\s*0\s*$", "", contract).strip()
                    while True:
                        stripped = _strip_outer_parentheses(value)
                        cast = re.fullmatch(r"(\w+)\s*\((.*)\)", stripped)
                        if cast is not None and _NUMERIC_CAST_NAME.fullmatch(cast.group(1)):
                            stripped = cast.group(2).strip()
                        if stripped == value:
                            value = stripped
                            break
                        value = stripped
                    length = re.fullmatch(r"len\(\s*([A-Za-z_]\w*)\s*\)", value)
                    return length.group(1) if length is not None else None

                def fixed_array_length(name: str) -> int | None:
                    array_type = re.fullmatch(
                        r"\*?\[(0*[1-9]\d*)\][^\s]+",
                        re.sub(r"\s+", "", param_types.get(name, "")),
                    )
                    return int(array_type.group(1)) if array_type is not None else None

                def provably_nonzero_fixed_length_expression(contract: str) -> bool:
                    value = re.sub(r"\s*!=\s*0\s*$", "", contract).strip()
                    while True:
                        stripped = _strip_outer_parentheses(value)
                        if stripped == value:
                            break
                        value = stripped
                    subtraction = re.fullmatch(
                        r"len\(\s*([A-Za-z_]\w*)\s*\)\s*-\s*(\d+)",
                        value,
                    )
                    if subtraction is None:
                        return False
                    length = fixed_array_length(subtraction.group(1))
                    return length is not None and int(subtraction.group(2)) < length

                for issue in expr_issues:
                    if "can divide by" not in issue.message or issue.message in existing_division_messages:
                        continue
                    contract = issue.required_contracts[0] if issue.required_contracts else ""
                    if "len(" in contract:
                        length_receiver = simple_length_receiver(contract)
                        if (
                            length_receiver is not None
                            and fixed_array_length(length_receiver) is not None
                            and length_receiver not in shadowed_at_use
                        ):
                            continue
                        if provably_nonzero_fixed_length_expression(contract):
                            continue
                    existing_division_messages.add(issue.message)
                    issues.append(issue)
            existing_index_messages = {
                issue.message
                for issue in issues[fn_issues_start:]
                if "without a bounds contract" in issue.message
            }
            for expression, _shadowed_at_use, expression_position in (
                _go_assignment_index_expressions(body)
            ):
                facts = (
                    assignment_flow.facts_for_assignment_expression(
                        expression, expression_position
                    )
                    if assignment_flow is not None
                    else None
                )
                expr_constants = dict(known_constants or {})
                if assignment_flow is not None:
                    expr_constants.update(assignment_flow.constants)
                if facts is not None:
                    expr_constants.update(facts.consts)
                expr_guarded = guarded_indices
                if facts is not None:
                    expr_guarded = (
                        guarded_indices - explicit_only_guarded_indices
                    ) | facts.bounded_indices(_go_index_accesses(expression))
                expr_issues = _issues_for_expression(
                    fn.name,
                    expression,
                    "Go",
                    dereference_values=set(),
                    local_names=local_names,
                    param_types=param_types,
                    mapping_names=go_map_names,
                    known_constants=expr_constants,
                    parallel_slicing=parallel_slicing,
                    guaranteed_nonzero=guaranteed_nonzero,
                    float_variables=float_variables,
                    known_strings=known_strings,
                    known_array_keys=global_array_keys,
                    known_types=known_types,
                    float_arrays=go_float_arrays,
                    guarded_indices=expr_guarded,
                    lower_guarded_indices=lower_guarded_indices,
                    upper_guarded_indices=upper_guarded_indices,
                    unsigned_locals=unsigned_vars,
                    source=source,
                    params_text=fn.params_text,
                )
                expr_issues = [
                    issue
                    for issue in expr_issues
                    if "without a bounds contract" in issue.message
                ]
                if suppress_bounds:
                    expr_issues = [
                        issue
                        for issue in expr_issues
                        if "without a bounds contract" not in issue.message
                    ]
                if fn.name in {"Less", "Swap", "Stack"}:
                    expr_issues = [
                        issue
                        for issue in expr_issues
                        if not _is_sort_interface_index_issue(issue)
                    ]
                for issue in expr_issues:
                    if issue.message in existing_index_messages:
                        continue
                    existing_index_messages.add(issue.message)
                    issues.append(issue)
            if flow is not None:
                issues.extend(_dataflow_safety_issues(fn.name, flow))
            # Body-level scan for casts/subtractions outside return
            # expressions, reconciled against the per-expression results
            # (the wider context sees ``if`` guards).
            body_cast_sub = _cast_and_subtraction_issues(
                fn.name,
                body,
                "Go",
                known_constants=known_constants or {},
                unsigned_locals=unsigned_vars,
                param_types=param_types,
                local_names=local_names,
            )
            body_msgs = {i.message for i in body_cast_sub}
            # Reconcile only THIS function's issues — same-named methods on
            # different receivers must not drop each other's findings.
            issues[fn_issues_start:] = [
                issue
                for issue in issues[fn_issues_start:]
                if not _is_cast_or_subtraction_issue(issue)
                or issue.message in body_msgs
            ]
            existing_msgs = {issue.message for issue in issues}
            issues.extend(
                issue for issue in body_cast_sub if issue.message not in existing_msgs
            )
            issues.extend(_sentinel_index_issues(fn.name, body, "Go"))
            issues.extend(_go_shallow_null_dereference_issues(fn.name, body, fn.params_text, package_source, receiver_name if is_method else None))
            issues.extend(_go_ignored_error_issues(fn.name, body, error_returns))
        issues = [
            issue
            for issue in issues
            if not (
                issue.function_name
                and issue.function_name[0].islower()
                and _go_unreachable_counterexample(
                    issue, package_source, known_constants or {}
                )
            )
        ]
        issues.extend(_go_sibling_guard_asymmetries(package_source))
        return issues
    # Regex fallback when tree-sitter / the grammar is unavailable.
    go_decls = list(_go_function_declarations(source))
    flag_value_types = _go_flag_value_receiver_types([
        type("Fn", (), {"params_text": params_text, "name": name})()
        for name, params_text, _, _ in go_decls
    ])
    package_name = re.search(r"^\s*package\s+(\w+)", source, re.MULTILINE)
    package_name = package_name.group(1) if package_name else ""
    caller_contract_types = _go_caller_contract_receiver_types(source)
    interface_sigs = _go_interface_method_signatures(package_source)
    file_map_names = _go_map_names(source)
    map_type_names = _go_map_type_names(source)
    base_guaranteed_nonzero = (
        _go_nonzero_constants(package_source)
        | _go_known_nonzero_selectors(package_source)
        | _go_nonzero_global_slice_lengths(package_source)
        | {"_W", "bits.UintSize", "fixedStack", "pageSize"}
    )
    string_variables = _go_string_variables(original_source or source)
    global_array_keys = _go_global_array_keys(package_source)
    known_types = _go_type_names(package_source)
    go_float_arrays = _go_float_array_names(original_source or source)
    # Regex fallback cannot reliably distinguish methods from top-level
    # functions, so callback suppression is skipped in that path.
    error_returns = {
        name
        for name, _p, return_type, _b in go_decls
        if re.search(r"\berror\b\s*\)?\s*$", (return_type or "").strip())
    }
    for name, params_text, _return_type, body in go_decls:
        go_map_names = file_map_names | _go_local_map_names(body, file_map_names) | _go_map_receiver_names(params_text, map_type_names)
        guaranteed_nonzero = (
            base_guaranteed_nonzero
            | _go_local_nonzero_variables(body)
            | _go_align_nonzero_params(body)
            | _go_rounded_factor_nonzero(body)
            | _go_beacon_config_nonzero_locals(body, original_source or source)
            | _go_math_denom_nonzero_locals(body, original_source or source)
        )
        parallel_slicing = (
            _go_flattened_index_safe_pairs(body)
            | _go_reverse_loop_alias_safe_pairs(body)
        )
        float_param_names = _go_float_param_names(params_text)
        float_variables = _go_float_variables(body, float_param_names) | float_param_names
        param_names = _go_nillable_param_names(params_text)
        param_types = _go_param_types(params_text)
        nonnil_param_names = (
            _go_nonnil_param_names(param_types, source)
            | _go_actor_nonnil_params(
                param_types,
                function_name=name,
                params_text=params_text,
                return_type=_return_type,
            )
            | _go_top_nil_guarded_params(body)
        )
        known_strings = string_variables | {
            name for name, raw_type in param_types.items()
            if raw_type.strip().lstrip("*") == "string"
        }
        local_names = _local_variable_names(body, "go")
        expressions = _return_expressions(body, fallback=False, language="go")
        guarded = _go_nil_guarded_return_values(body)
        rtype = _go_method_receiver_type(params_text)
        receiver_name = _go_method_receiver_name(params_text)
        unsigned_vars = _go_unsigned_variables(
            source, body, param_types, rtype, receiver_name
        )
        guarded_indices = _go_guarded_indices(
            body,
            unsigned_vars,
            param_types=param_types,
            source=source,
            package_name=package_name,
            rtype=rtype,
            function_name=name,
        ) | _go_accessor_index_guarded_indices(body, params_text, source) | _go_fixed_array_param_guarded_indices(body, params_text, source) | _go_bitmask_guarded_indices(body, params_text, source) | _go_enum_string_guarded_indices(body, name, receiver_name) | _go_enum_string_array_guarded_indices(body, name, receiver_name, original_source or source)
        lower_guarded_indices, upper_guarded_indices = (
            _go_early_exit_index_bound_guards(body)
        )
        rtype_base = _go_type_basename(rtype) if rtype else None
        suppress_nil = (
            name in {"String", "Get"}
            and rtype is not None
            and rtype in flag_value_types
        )
        suppress_receiver_nil = (
            rtype is not None
            and (
                rtype_base in caller_contract_types
                or _go_is_known_interface_method(name, params_text, _return_type)
                or _go_is_hash_internal_helper(name, params_text, _return_type)
                or _go_method_interface_signature(name, params_text, _return_type)
                in interface_sigs
            )
        )
        for index, expression in enumerate(expressions):
            expr_issues = _issues_for_expression(
                _safe_identifier(name),
                expression,
                "Go",
                dereference_values=param_names - nonnil_param_names,
                local_names=local_names,
                param_types=param_types,
                mapping_names=go_map_names,
                known_constants=known_constants or {},
                guaranteed_nonzero=guaranteed_nonzero,
                float_variables=float_variables,
                known_strings=known_strings,
                known_array_keys=global_array_keys,
                known_types=known_types,
                float_arrays=go_float_arrays,
                guarded_indices=guarded_indices,
                lower_guarded_indices=lower_guarded_indices,
                upper_guarded_indices=upper_guarded_indices,
                parallel_slicing=parallel_slicing,
                unsigned_locals=unsigned_vars,
                source=source,
                params_text=params_text,
            )
            if index == len(expressions) - 1 and guarded:
                expr_issues = [
                    issue
                    for issue in expr_issues
                    if not (
                        issue.required_contracts
                        and issue.required_contracts[0].split("!=")[0].strip() in guarded
                        and issue.required_contracts[0].endswith("!= nil")
                    )
                ]
            if suppress_nil:
                expr_issues = [
                    issue
                    for issue in expr_issues
                    if not (
                        issue.required_contracts
                        and issue.required_contracts[0].endswith("!= nil")
                    )
                ]
            if suppress_receiver_nil:
                expr_issues = [
                    issue
                    for issue in expr_issues
                    if not _is_nil_contract_for_value(issue, receiver_name)
                ]
            if name in {"Less", "Swap", "Stack"}:
                expr_issues = [
                    issue for issue in expr_issues if not _is_sort_interface_index_issue(issue)
                ]
            issues.extend(expr_issues)
        # Body-level scan for casts/subtractions outside return expressions,
        # reconciled against the per-expression results (the wider context
        # sees ``if`` guards in enclosing statements).
        body_cast_sub = _cast_and_subtraction_issues(
            _safe_identifier(name),
            body,
            "Go",
            known_constants=known_constants or {},
            unsigned_locals=unsigned_vars,
            param_types=param_types,
            local_names=local_names,
        )
        body_msgs = {i.message for i in body_cast_sub}
        safe_name = _safe_identifier(name)
        issues = [
            issue
            for issue in issues
            if issue.function_name != safe_name
            or not _is_cast_or_subtraction_issue(issue)
            or issue.message in body_msgs
        ]
        existing_msgs = {issue.message for issue in issues}
        issues.extend(
            issue for issue in body_cast_sub if issue.message not in existing_msgs
        )
        issues.extend(_sentinel_index_issues(_safe_identifier(name), body, "Go"))
        issues.extend(_go_shallow_null_dereference_issues(_safe_identifier(name), body, params_text, package_source))
        issues.extend(
            _go_ignored_error_issues(_safe_identifier(name), body, error_returns)
        )
    issues = [
        issue
        for issue in issues
        if not (
            issue.function_name
            and issue.function_name[0].islower()
            and _go_unreachable_counterexample(
                issue, package_source, known_constants or {}
            )
        )
    ]
    issues.extend(_go_sibling_guard_asymmetries(package_source))
    return issues


def _go_eval_const_arg(expr: str, constants: dict[str, int]) -> int | None:
    """Evaluate a call-site argument as a compile-time integer if possible."""
    expr = expr.strip()
    if re.fullmatch(r"-?\d+", expr):
        return int(expr)
    if expr in constants:
        return constants[expr]
    return None


def _go_callsite_args(
    package_source: str, function_name: str
) -> list[list[str]]:
    """Return argument lists for ``name(...)`` call sites (not the decl)."""
    pattern = re.compile(rf"\b{re.escape(function_name)}\s*\(")
    calls: list[list[str]] = []
    for match in pattern.finditer(package_source):
        # Skip the declaration itself: `func name(` or `func (r T) name(`.
        prefix = package_source[: match.start()]
        tail = prefix.rstrip()
        if tail.endswith("func") or re.search(r"func\s*\([^)]*\)\s*$", tail):
            continue
        depth = 0
        end = match.end()
        for i in range(match.end(), len(package_source)):
            ch = package_source[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    end = i
                    break
                depth -= 1
        inner = package_source[match.end():end]
        if not inner.strip():
            calls.append([])
            continue
        args: list[str] = []
        depth = 0
        start = 0
        for i, ch in enumerate(inner):
            if ch in "({[":
                depth += 1
            elif ch in ")}]":
                depth -= 1
            elif ch == "," and depth == 0:
                args.append(inner[start:i].strip())
                start = i + 1
        args.append(inner[start:].strip())
        calls.append(args)
    return calls


def _go_contract_satisfied_by_args(
    contract: str,
    param_order: list[str],
    args: list[str],
    constants: dict[str, int],
) -> bool | None:
    """Check one contract against call-site args.

    Returns True/False when decidable, None when the contract references
    something outside the bound params (can't prove either way).
    """
    mapping: dict[str, str] = {}
    for index, name in enumerate(param_order):
        if index < len(args):
            mapping[name] = args[index]

    def _value(token: str) -> int | None:
        token = token.strip()
        if token in mapping:
            return _go_eval_const_arg(mapping[token], constants)
        if token.startswith("len_"):
            arg = mapping.get(token[4:], "")
            m = re.fullmatch(r"\[[^\]]*\]\w[\w\[\]*.]*\s*\{(.*)\}", arg, re.DOTALL)
            if m:
                n, closed = _top_level_commas(m.group(1) + "}")
                return n if closed else None
            # Package-level slices (e.g. `var ops = []int{...}`) already have
            # their literal length recorded as `len(ops)` in known_constants.
            if arg in (None, ""):
                return constants.get(f"len({token[4:]})")
            return None
        return _go_eval_const_arg(token, constants)

    comparisons = re.findall(
        r"([A-Za-z_]\w*|\d+)\s*(>=|<=|==|!=|>|<)\s*([A-Za-z_]\w*|-?\d+)",
        contract,
    )
    if not comparisons:
        return None
    for left, op, right in comparisons:
        if left == "nil" or right == "nil":
            arg = mapping.get(left if right == "nil" else right)
            if arg is None:
                return None
            is_nil = arg == "nil"
            # Provably non-nil only for literals: &T{}, T{...}, []T{...},
            # numbers, and quoted strings — a bare identifier or call may
            # still evaluate to nil, so those stay undecidable.
            provably_non_nil = bool(
                arg.startswith("&")
                or re.fullmatch(r"-?\d+", arg)
                or re.fullmatch(r'"[^"]*"|`[^`]*`', arg)
                or re.fullmatch(r"[\w.\[\]*]+\s*\{[^}]*\}", arg)
            )
            if op == "!=":
                if is_nil:
                    return False
                if not provably_non_nil:
                    return None
            if op == "==" and not is_nil:
                return False
            continue
        lv, rv = _value(left), _value(right)
        if lv is None or rv is None:
            return None
        if not {
            ">=": lv >= rv,
            "<=": lv <= rv,
            "==": lv == rv,
            "!=": lv != rv,
            ">": lv > rv,
            "<": lv < rv,
        }[op]:
            return False
    return True


_PACKAGE_SLICE_LITERAL_RE = re.compile(
    r"^\s*var\s+(\w+)\s*(?:=\s*)?\[\s*\d*\s*\]\w[\w\[\]*.]*\s*\{",
    re.MULTILINE,
)


def _top_level_commas(inner: str) -> tuple[int, bool]:
    """Count non-empty elements split at depth-0 commas until the closing ``}``."""
    depth = 0
    count = 0
    seen_non_ws = False
    for ch in inner:
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
            if depth < 0:
                if seen_non_ws:
                    count += 1
                return count, True  # hit closing brace
        elif ch == "," and depth == 0:
            if seen_non_ws:
                count += 1
            seen_non_ws = False
            continue
        if not ch.isspace():
            seen_non_ws = True
    return count, False


def _go_package_slice_literal_lens(source: str) -> dict[str, int]:
    """Element counts of package-level slice/array literals (``var ops = []int{...}``)."""
    lens: dict[str, int] = {}
    for match in _PACKAGE_SLICE_LITERAL_RE.finditer(source):
        n, closed = _top_level_commas(source[match.end():])
        if closed:
            lens[match.group(1)] = n
    return lens


def _go_unreachable_counterexample(
    issue: ForeignSafetyIssue,
    package_source: str,
    constants: dict[str, int],
) -> bool:
    """True when every visible call site provably satisfies the contracts.

    Caller-contract findings like ``ops[o]`` (enum-bounded) are noise when all
    callers pass values already inside the required range — the counterexample
    is unreachable in this package (dogfood insight 3b).
    """
    if not issue.required_contracts:
        return False
    package_source = _strip_go_rust_literals_and_comments(package_source)
    decls = _go_function_declarations(package_source)
    param_order: list[str] = []
    for name, params_text, _ret, _body in decls:
        if name == issue.function_name:
            param_order = [
                part.split()[0]
                for part in params_text.split(",")
                if part.strip() and part.split() and part.split()[0].isidentifier()
            ]
            break
    if not param_order:
        return False
    calls = _go_callsite_args(package_source, issue.function_name)
    if not calls:
        return False
    const_and_lens = dict(constants)
    for name, length in _go_package_slice_literal_lens(package_source).items():
        const_and_lens.setdefault(f"len({name})", length)
    for args in calls:
        for contract in issue.required_contracts:
            satisfied = _go_contract_satisfied_by_args(
                contract, param_order, args, const_and_lens
            )
            if satisfied is not True:
                return False
    return True


def _go_sibling_guard_asymmetries(package_source: str) -> list[str]:
    """Flag params bounds-guarded in one function but used unchecked in a sibling.

    When one member of a package validates ``key < 0 || key >= Len`` before
    indexing while a sibling function indexes with the same parameter name
    without any guard, the pair is a defensive-consistency gap worth a human
    look even when every caller is provably safe (dogfood insight 4).
    """
    decls = _go_function_declarations(
        _strip_go_rust_literals_and_comments(package_source)
    )
    guarded_by: dict[str, str] = {}
    unguarded_indexers: list[tuple[str, str]] = []
    for name, params_text, _ret, body in decls:
        param_names = {
            part.split()[0]
            for part in params_text.split(",")
            if part.strip() and part.split() and part.split()[0].isidentifier()
        }
        for param in param_names:
            guard = re.search(
                rf"\bif\s+[^\n{{]*\b{re.escape(param)}\s*(?:<|>|<=|>=)\s*[^\n{{]*{{",
                body,
            )
            indexed = re.search(rf"\w\[\s*{re.escape(param)}\s*\]", body)
            if guard:
                guarded_by.setdefault(param, name)
            elif indexed:
                unguarded_indexers.append((name, param))
    issues: list[ForeignSafetyIssue] = []
    seen: set[tuple[str, str]] = set()
    for name, param in unguarded_indexers:
        sibling = guarded_by.get(param)
        if not sibling or sibling == name or (name, param) in seen:
            continue
        seen.add((name, param))
        issues.append(
            ForeignSafetyIssue(
                function_name=name,
                message=(
                    f"Go function `{name}` indexes with `{param}` without the "
                    f"bounds guard that sibling `{sibling}` applies to the same "
                    "parameter (sibling-guard asymmetry)"
                ),
            )
        )
    return issues


def _go_index_accesses(expression: str) -> tuple[tuple[str, str], ...]:
    findings = tree_sitter_extract.analyze_expression(expression, "go")
    return findings.index_accesses if findings is not None else ()


def _go_constant_index_accesses(
    expression: str,
) -> tuple[tuple[str, int, str], ...]:
    findings = tree_sitter_extract.analyze_expression(
        _strip_go_rust_literals_and_comments(expression), "go"
    )
    return findings.constant_index_accesses if findings is not None else ()


def _go_constant_index_guard_length(
    conjuncts: list[str] | tuple[str, ...],
    container: str,
    index_text: str,
) -> int:
    access_text = re.sub(r"\s+", "", f"{container}[{index_text}]")
    access_conjunct = next(
        (
            index
            for index, conjunct in enumerate(conjuncts)
            if access_text in re.sub(r"\s+", "", conjunct)
        ),
        None,
    )
    if access_conjunct is None:
        return 0

    length_expr = rf"len\({re.escape(container)}\)"
    decimal = r"(?:0|[1-9](?:_?[0-9])*)"
    patterns = (
        (rf"{length_expr}>(?P<value>{decimal})", 1),
        (rf"{length_expr}>=(?P<value>{decimal})", 0),
        (rf"{length_expr}!=0", None),
        (rf"(?P<value>{decimal})<{length_expr}", 1),
        (rf"(?P<value>{decimal})<={length_expr}", 0),
        (rf"{length_expr}==(?P<value>{decimal})", 0),
        (rf"0!={length_expr}", None),
    )
    minimum_length = 0
    for conjunct in conjuncts[:access_conjunct]:
        normalized = re.sub(r"\s+", "", conjunct)
        for pattern, increment in patterns:
            match = re.fullmatch(pattern, normalized)
            if match is None:
                continue
            minimum = (
                1
                if increment is None
                else int(match.group("value").replace("_", "")) + increment
            )
            minimum_length = max(minimum_length, minimum)
            break
    return minimum_length


_DATAFLOW_ISSUE_MESSAGES = {
    "nil_map_write": "writes to map `{subject}` which is declared but never initialized (nil map assignment panics)",
    "double_lock": "acquires `{subject}` again while it is already held on this path (deadlock)",
    "lock_held_at_return": "returns while `{subject}` is still held (missing unlock on this path)",
    "resource_leak": "returns without closing `{subject}` (resource leak on this path)",
    "uninitialized_use": "uses `{subject}` which is declared but never initialized on this path (nil value use panics)",
    "send_on_closed_channel": "sends on / re-closes channel `{subject}` which is already closed on this path (panic)",
    "close_nil_channel": "closes channel `{subject}` which is still nil on this path (close of nil channel panics)",
    "use_after_close": "uses `{subject}` after `.Close()` on this path (post-close calls fail)",
    "unlock_of_unlocked": "unlocks `{subject}` which is not locked on this path (unlock of unlocked mutex panics)",
    "contract_output_unassigned": "returns without assigning `{subject}` on this path, leaving the doc-comment contract's `ensures` unestablished",
}


def _dataflow_safety_issues(
    function_name: str, flow: dataflow_facts.FunctionDataflow
) -> list[ForeignSafetyIssue]:
    """Translate local dataflow findings (nil-map write, lock/unlock and
    open/close mismatches) into ``ForeignSafetyIssue`` entries.

    Emitted after the per-return expression issues of the function so the
    existing bounds → nil → division → overflow ordering is untouched.
    """
    issues: list[ForeignSafetyIssue] = []
    for finding in flow.issues:
        template = _DATAFLOW_ISSUE_MESSAGES.get(finding.category)
        if template is None:
            continue
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"`{function_name}` " + template.format(subject=finding.subject)
                    + f" at `{finding.statement}`"
                ),
                counterexample={
                    "category": finding.category,
                    "subject": finding.subject,
                    "statement": finding.statement,
                },
            )
        )
    return issues


def _is_sort_interface_index_issue(issue: ForeignSafetyIssue) -> bool:
    """Return True when ``issue`` is a false-positive index-bound check for sort.Interface.

    The Go ``sort`` package guarantees ``0 <= i, j < Len()`` when it calls
    ``Less`` or ``Swap``, so bounds contracts on ``i``/``j`` are not useful.
    """
    if not issue.required_contracts:
        return False
    for contract in issue.required_contracts:
        if not re.fullmatch(
            r"\s*(i|j)\s*>=\s*0\s*|\s*(i|j)\s*<\s*len_\w+\s*",
            contract,
        ):
            return False
    return True

_LABEL_TO_TS_LANGUAGE = {
    "Rust": "rust",
    "Go": "go",
    "TypeScript": "typescript",
    "Solidity": "solidity",
}


def _index_safety_issue(
    function_name: str,
    container: str,
    index: str,
    label: str,
    known_constants: dict[str, int],
    param_types: dict[str, str] | None = None,
    mapping_names: set[str] | None = None,
    parallel_slicing: set[tuple[str, str]] | None = None,
    guarded_indices: set[str] | None = None,
    lower_guarded_indices: set[str] | None = None,
    upper_guarded_indices: set[tuple[str, str]] | None = None,
    known_array_keys: dict[str, set[str]] | None = None,
    known_types: set[str] | None = None,
) -> ForeignSafetyIssue | None:
    # A declared `constant`/`immutable` index (e.g. `decoded[EVM_TREE_RADIX]`,
    # EVM_TREE_RADIX=16) is pinned to its value so Z3 can't invent an
    # impossible negative index (#296). The upper bound is still a real
    # concern, so we keep checking `index < len` rather than skipping it.
    if guarded_indices and index in guarded_indices:
        # A Solidity ``require``/``assert`` already bounds this index in the body.
        return None
    if label == "Go" and param_types:
        container_type = param_types.get(container, "")
        if container_type.startswith("map["):
            # Map key access is always safe (returns zero value if missing).
            return None
    if mapping_names and container in mapping_names:
        # Solidity mapping key access is always safe.
        return None
    if known_types and index in known_types:
        # ``container[Type]`` in Go is a generic instantiation, not an index.
        return None
    if label == "Go" and param_types:
        # In Go, slice/array indices must be integer; a string-typed operand
        # means this is a map key access, which has no bounds.
        index_type = param_types.get(index, "")
        if index_type.startswith("string") or index_type == "string":
            return None
    if known_array_keys and index in known_array_keys.get(container, set()):
        # Go package-level keyed array literal: the key is valid by construction.
        return None
    if (
        label == "Go"
        and param_types
        and known_array_keys
        and container in known_array_keys
        and len(container) > len(index)
        and container.lower().startswith(index.lower())
        and (
            container[len(index)] in "2_"
            or container[len(index)].isupper()
        )
        and _go_type_basename(param_types.get(index, "")) not in _GO_BUILTIN_TYPES
    ):
        # Named-type parameter indexing a package-level keyed lookup table named
        # after the parameter (e.g. ``kind2tok[kind]`` for an enum ``LitKind``).
        return None
    if (
        label == "Go"
        and param_types
        and container
        and index
        and container.lower().endswith("table")
        and _go_type_basename(param_types.get(index, "")) not in _GO_BUILTIN_TYPES
    ):
        # Enum-typed receiver/parameter indexing a package-level lookup table
        # (e.g. ``opcodeTable[o]`` for an ``Op`` method).
        return None
    if (
        label == "Go"
        and container
        and index
        and container[0].isupper()
        and index[0].isupper()
        and (param_types is None or index not in param_types)
    ):
        # Cross-file package-level constant indexing an exported package-level
        # container (e.g. ``Typ[Invalid]``) is a global lookup table; the index
        # is part of the package API and is valid by convention.
        return None
    if parallel_slicing and (container, index) in parallel_slicing:
        # The index variable is known to be within ``len(container)`` because the
        # container was allocated with the same length as the loop range.
        return None
    known_index = known_constants.get(index)
    if known_index is not None and known_index < 0 and label != "Python":
        known_index = None
    index_is_unsigned = False
    if param_types:
        raw_type = param_types.get(index, "").strip().lstrip("*")
        index_is_unsigned = raw_type.lower() in _UNSIGNED_INTEGER_TYPES
    if (
        label == "Go"
        and param_types
        and known_constants
        and (raw_type.lower() in _UNSIGNED_INTEGER_MAX)
        and known_constants.get(f"len({container})", 0) > _UNSIGNED_INTEGER_MAX[raw_type.lower()]
    ):
        # Fixed-width unsigned Go index into a package-level array that is larger
        # than the type's maximum value (e.g. ``byte`` into ``[256]encoding``).
        return None
    lower_bounded = bool(lower_guarded_indices and index in lower_guarded_indices)
    upper_bounded = bool(
        upper_guarded_indices and (container, index) in upper_guarded_indices
    )
    counterexample = _z3_index_counterexample(
        index,
        f"len_{container}",
        known_index=known_index,
        is_unsigned=index_is_unsigned,
        known_length=(known_constants or {}).get(f"len({container})")
        if known_constants
        else None,
        python_negative_indexing=label == "Python",
        lower_bounded=lower_bounded,
        upper_bounded=upper_bounded,
    )
    unbounded_fallback = False
    if counterexample is None and (lower_bounded or upper_bounded):
        counterexample = _z3_index_counterexample(
            index,
            f"len_{container}",
            known_index=known_index,
            is_unsigned=index_is_unsigned,
            known_length=(known_constants or {}).get(f"len({container})")
            if known_constants
            else None,
            python_negative_indexing=label == "Python",
        )
        unbounded_fallback = counterexample is not None
    if counterexample is None:
        return None
    if index_is_unsigned:
        required_contracts = (f"{index} < len_{container}",)
    elif label == "Python":
        # Python-negative bounds are range constraints over the same symbolic
        # length. At length zero they are unsatisfiable, so the empty-container
        # defect shape remains visible instead of being suppressed.
        required_contracts = (f"{index} >= -len_{container}", f"{index} < len_{container}")
    elif known_index is not None:
        required_contracts = (f"{index} < len_{container}",)
    elif unbounded_fallback:
        required_contracts = (f"{index} >= 0", f"{index} < len_{container}")
    else:
        requirements = []
        if not lower_guarded_indices or index not in lower_guarded_indices:
            requirements.append(f"{index} >= 0")
        if not upper_guarded_indices or (container, index) not in upper_guarded_indices:
            requirements.append(f"{index} < len_{container}")
        required_contracts = tuple(requirements)
    return ForeignSafetyIssue(
        function_name=function_name,
        message=(
            f"{label} function `{function_name}` can index `{container}[{index}]` "
            f"without a bounds contract (Z3 counterexample: "
            + ", ".join(f"{key}={value}" for key, value in counterexample.items())
            + ")"
        ),
        required_contracts=required_contracts,
        counterexample=counterexample,
    )


def _go_nil_safety_issue(function_name: str, value: str, label: str) -> ForeignSafetyIssue:
    return ForeignSafetyIssue(
        function_name=function_name,
        message=(
            f"{label} function `{function_name}` can dereference `{value}` "
            "without a non-nil contract "
            f"(Z3 counterexample: {value}_is_nil=true)"
        ),
        required_contracts=(f"{value} != nil",),
        counterexample={f"{value}_is_nil": True},
    )


def _null_safety_issue(function_name: str, value: str, label: str) -> ForeignSafetyIssue:
    return ForeignSafetyIssue(
        function_name=function_name,
        message=(
            f"{label} function `{function_name}` can dereference `{value}` "
            "without a non-null contract "
            f"(Z3 counterexample: {value}_is_null=true)"
        ),
        required_contracts=(f"{value} != null", f"{value} != undefined"),
        counterexample={f"{value}_is_null": True},
    )


def _strip_outer_parentheses(part: str) -> str:
    """Remove a single, balanced pair of surrounding parentheses if present."""
    part = part.strip()
    if part.startswith("(") and part.endswith(")"):
        depth = 0
        for i, ch in enumerate(part):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if depth == 0 and i == len(part) - 1:
                return part[1:-1].strip()
    return part


def _guaranteed_nonzero_in_expression(expression: str) -> set[str]:
    """Return identifiers that are provably non-zero in ``expression``.

    Handles short-circuiting boolean guards such as ``rate > 0 && x%rate``:
    the left conjunct guarantees ``rate != 0`` whenever the right side is
    evaluated.  This avoids false divide-by-zero reports for guarded modulus
    or division operations.
    """
    result: set[str] = set()
    for part in _split_top_level_operators(expression, ("&&", "and")):
        part = _strip_outer_parentheses(part)
        for pattern in (
            r"^([A-Za-z_]\w*)\s*>\s*0$",
            r"^([A-Za-z_]\w*)\s*>=\s*1$",
            r"^([A-Za-z_]\w*)\s*!=\s*0$",
            r"^([A-Za-z_]\w*)\s*!==\s*0$",
            r"^([A-Za-z_]\w*)\s*<\s*0$",
            r"^([A-Za-z_]\w*)\s*<=\s*-1$",
            r"^0\s*<\s*([A-Za-z_]\w*)$",
            r"^!\s*\(\s*([A-Za-z_]\w*)\s*==\s*0\s*\)$",
        ):
            m = re.match(pattern, part)
            if m:
                result.add(m.group(1))
                break
    return result


def _split_top_level_operators(expression: str, operators: tuple[str, ...]) -> list[str]:
    """Split ``expression`` on top-level occurrences of ``operators``.

    Respects balanced parentheses and brackets so operators inside sub-
    expressions are not used as split points.
    """
    parts: list[str] = []
    start = 0
    depth = 0
    i = 0
    n = len(expression)
    while i < n:
        ch = expression[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if depth == 0:
            matched = False
            for op in operators:
                if expression.startswith(op, i):
                    parts.append(expression[start:i])
                    i += len(op)
                    start = i
                    matched = True
                    break
            if matched:
                continue
        i += 1
    parts.append(expression[start:])
    return parts


def _is_nonzero_numeric_literal(value: str) -> bool:
    """Return True when ``value`` is a non-zero integer, float, or constant expression."""
    # Try the precise Go constant evaluator first; this handles expressions such
    # as ``(60*1e9)`` and ``int64(time.Millisecond) / int64(time.Nanosecond)``.
    stripped = _strip_go_rust_literals_and_comments(value).strip()
    evaluated = _evaluate_go_constant_expression(stripped, {
        "time.Nanosecond": Fraction(1),
        "time.Microsecond": Fraction(1000),
        "time.Millisecond": Fraction(1_000_000),
        "time.Second": Fraction(1_000_000_000),
        "time.Minute": Fraction(60 * 1_000_000_000),
        "time.Hour": Fraction(3600 * 1_000_000_000),
    })
    if evaluated is not None:
        return evaluated != 0
    try:
        cleaned = value.replace("_", "")
        if cleaned.startswith(("0x", "0X", "0o", "0O", "0b", "0B")):
            return int(cleaned, 0) != 0
        if cleaned.endswith(("f32", "f64")):
            return float(cleaned[:-3]) != 0
        if cleaned.endswith(("F32", "F64")):
            return float(cleaned[:-3]) != 0
        if "." in cleaned or "e" in cleaned.lower():
            return float(cleaned) != 0
        return int(cleaned) != 0
    except (ValueError, OverflowError):
        return False


def _is_float_expression(
    value: str,
    label: str,
    float_arrays: set[str] | None = None,
    float_variables: set[str] | None = None,
) -> bool:
    """Return True when ``value`` is a floating-point divisor expression."""
    # Go explicit float casts.
    if label == "Go" and value.startswith(("float32(", "float64(")):
        return True
    # Rust ``x as f64`` / ``x as f32`` casts (spaces are stripped by the
    # tree-sitter source-text fallback, yielding ``xasf64``).
    if label == "Rust" and re.search(r"asf(32|64)$", value):
        return True
    match = re.match(r"([A-Za-z_]\w*)\[", value)
    if match and float_arrays and match.group(1) in float_arrays:
        # Indexing into a float array yields a float value.
        return True
    cleaned = value.replace("_", "")
    if re.match(r"^-?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?[fF]?(?:32|64)?$", cleaned):
        # Float literals contain a decimal point, exponent, or float suffix.
        if any(c in cleaned for c in ".eE") or cleaned[-3:] in {"f32", "f64", "F32", "F64"}:
            try:
                float(cleaned.rstrip("fF").rstrip("32").rstrip("64") or "0")
                return True
            except ValueError:
                return False
    if label == "Go" and float_variables:
        text = _strip_go_rust_literals_and_comments(value)
        # Reject expressions with integer-only operators or boolean operators.
        if re.search(r"(?<![<>&])[%&|^]|<<|>>|&\^|&&|\|\|", text):
            return False
        # Allow function calls only from the math package's float-returning set.
        func_names = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", text))
        if func_names and not func_names.issubset(_GO_FLOAT_FUNCTIONS):
            return False
        if any(re.search(rf"\b{re.escape(v)}\b", text) for v in float_variables):
            return True
    return False


def _go_assignment_division_expressions(
    body: str,
) -> tuple[tuple[str, frozenset[str], tuple[int, int]], ...]:
    """Return Go assignment RHSs with shadowed parameter names visible at each use.

    Safety scanning historically followed return expressions only. Division or
    modulo in an intermediate assignment is the same runtime operation, so
    collect those RHS expressions syntax-aware-ly and let the caller reuse the
    normal expression checker with path-sensitive nonzero facts.
    """
    tree = tree_sitter_extract.extract_statements(body, "go")
    if tree is None:
        return ()
    expressions: list[tuple[str, frozenset[str], tuple[int, int]]] = []

    def visit(
        statements: tuple[tree_sitter_extract.Statement, ...],
        inherited_shadowed: frozenset[str],
    ) -> None:
        shadowed = set(inherited_shadowed)
        for statement in statements:
            if statement.kind in {"define", "assign", "var"}:
                for value_index, value in enumerate(statement.values):
                    scan_value = value
                    if (
                        statement.kind == "assign"
                        and statement.operator in {"/=", "%="}
                        and value_index < len(statement.targets)
                    ):
                        scan_value = f"{statement.targets[value_index]} {statement.operator[0]} {value}"
                    if "/" not in scan_value and "%" not in scan_value:
                        continue
                    if re.search(r"\bfunc\b", scan_value):
                        # Function literals are not evaluated when the outer
                        # assignment executes, and Go closures capture variables
                        # by reference. Creation-time nonzero facts therefore do
                        # not prove anything about divisions inside the closure.
                        continue
                    findings = tree_sitter_extract.analyze_expression(scan_value, "go")
                    if findings is not None:
                        expressions.append((scan_value, frozenset(shadowed), (statement.start, value_index)))
            nested_shadowed = frozenset(shadowed)
            if statement.kind in {"if", "for", "switch"}:
                init_defined = {
                    target
                    for init in statement.init
                    if init.kind in {"define", "var"}
                    for target in init.targets
                    if re.fullmatch(r"[A-Za-z_]\w*", target)
                }
                nested_shadowed = frozenset(shadowed | init_defined)
            elif statement.kind == "range" and statement.operator == ":=":
                range_defined = {
                    target
                    for target in statement.targets
                    if re.fullmatch(r"[A-Za-z_]\w*", target)
                }
                nested_shadowed = frozenset(shadowed | range_defined)
            visit(statement.init, frozenset(shadowed))
            visit(statement.body, nested_shadowed)
            visit(statement.orelse, nested_shadowed)
            visit(statement.post, nested_shadowed)
            if statement.kind in {"define", "var"}:
                shadowed.update(
                    target
                    for target in statement.targets
                    if re.fullmatch(r"[A-Za-z_]\w*", target)
                )

    visit(tree.statements, frozenset())
    return tuple(dict.fromkeys(expressions))


def _go_assignment_index_expressions(
    body: str,
) -> tuple[tuple[str, frozenset[str], tuple[int, int]], ...]:
    """Return Go assignment RHSs with dynamic index accesses and their positions."""
    tree = tree_sitter_extract.extract_statements(body, "go")
    if tree is None:
        return ()
    expressions: list[tuple[str, frozenset[str], tuple[int, int]]] = []

    def visit(
        statements: tuple[tree_sitter_extract.Statement, ...],
        inherited_shadowed: frozenset[str],
    ) -> None:
        shadowed = set(inherited_shadowed)
        for statement in statements:
            if statement.kind in {"define", "assign", "var"}:
                for value_index, value in enumerate(statement.values):
                    if re.search(r"\bfunc\b", value):
                        continue
                    findings = tree_sitter_extract.analyze_expression(value, "go")
                    if findings is None or not any(
                        not re.fullmatch(r"-?\d+", index.strip())
                        for _, index in findings.index_accesses
                    ):
                        continue
                    expressions.append(
                        (value, frozenset(shadowed), (statement.start, value_index))
                    )
            nested_shadowed = frozenset(shadowed)
            if statement.kind in {"if", "for", "switch"}:
                init_defined = {
                    target
                    for init in statement.init
                    if init.kind in {"define", "var"}
                    for target in init.targets
                    if re.fullmatch(r"[A-Za-z_]\w*", target)
                }
                nested_shadowed = frozenset(shadowed | init_defined)
            elif statement.kind == "range" and statement.operator == ":=":
                range_defined = {
                    target
                    for target in statement.targets
                    if re.fullmatch(r"[A-Za-z_]\w*", target)
                }
                nested_shadowed = frozenset(shadowed | range_defined)
            visit(statement.init, frozenset(shadowed))
            visit(statement.body, nested_shadowed)
            visit(statement.orelse, nested_shadowed)
            visit(statement.post, nested_shadowed)
            if statement.kind in {"define", "var"}:
                shadowed.update(
                    target
                    for target in statement.targets
                    if re.fullmatch(r"[A-Za-z_]\w*", target)
                )

    visit(tree.statements, frozenset())
    return tuple(dict.fromkeys(expressions))


def _division_safety_issue(
    function_name: str,
    divisor: str,
    label: str,
    known_constants: dict[str, int],
    guaranteed_nonzero: set[str] | None = None,
    float_variables: set[str] | None = None,
    float_arrays: set[str] | None = None,
) -> ForeignSafetyIssue | None:
    # A non-zero `constant`/`immutable` divisor (e.g. `x % N` where N is the
    # secp256r1 curve order) can never be zero, so don't emit a bogus
    # divide-by-zero from modeling it as a free integer (#296).
    if known_constants.get(divisor, 0) != 0:
        return None
    # ``uintptr(len(locktab))`` and similar casts of compile-time ``len(...)``
    # evaluate to the array's non-zero length.
    stripped = _strip_outer_parentheses(divisor)
    if label == "Rust":
        compact = re.sub(r"\s+", "", stripped)
        castless = re.sub(r"(?:as(?:i|u)(?:8|16|32|64|128|size))+$", "", compact)
        if re.fullmatch(r"[A-Za-z_]\w*\.len\(\)", castless):
            # ``xs.len() as i64`` is zero exactly when ``xs.len()`` is zero.
            # Tree-sitter normalisation removes whitespace inside the cast, so
            # recover the semantic length expression before the member-divisor
            # noise filter below.
            divisor = castless
            stripped = castless
    # Every layer of a cast like ``int32(len(xs))``: a guard may name any of them.
    unwrapped = {divisor, stripped}
    while re.fullmatch(r"\w+\s*\(.*\)", stripped):
        m = re.match(r"(\w+)\s*\(\s*(.*)\s*\)\s*$", stripped)
        if not m or not _NUMERIC_CAST_NAME.fullmatch(m.group(1)):
            # ``zero(1)`` is a call, not a cast: its argument says nothing about its value.
            break
        if re.fullmatch(r"0*[1-9][0-9_]*", m.group(2).strip()):
            # ``uint8(1)``: Go rejects a constant that overflows the cast type.
            return None
        if (
            m.group(1) in _GO_NARROW_INT_CASTS
            and not (m.group(1) in {"int32", "uint32"} and m.group(2).strip().startswith("len("))
        ):
            # ``uint8(len(xs))`` is zero when len(xs) is 256: a guard on the
            # inner value says nothing about a narrowing cast of it. A 32-bit
            # cast of a length would need 2^32 elements, so it keeps the guard.
            break
        inner = m.group(2).strip()
        if known_constants.get(inner, 0) != 0:
            return None
        if stripped == inner:
            break
        stripped = inner
        unwrapped.add(stripped)
    if guaranteed_nonzero and unwrapped & guaranteed_nonzero:
        return None
    if float_variables and (divisor in float_variables or stripped in float_variables):
        # Go float division by zero produces +/-Inf or NaN, not a panic.
        return None
    is_simple_rust_len = label == "Rust" and re.fullmatch(r"[A-Za-z_]\w*\.len\(\)", stripped) is not None
    if is_simple_rust_len:
        # Positional ownership: ``_rust_collection_len_division_issues`` scans
        # these divisors with guard dominance and shadowing information.
        return None
    if "." in divisor and (guaranteed_nonzero is None or (divisor not in guaranteed_nonzero and stripped not in guaranteed_nonzero)):
        # Member/selector divisors such as ``obj.b`` or ``time.Second`` that are
        # not provably non-zero are too noisy to model as a free variable.
        return None
    if _is_float_expression(divisor, label, float_arrays, float_variables) or _is_float_expression(stripped, label, float_arrays, float_variables):
        # Floating-point division is well-defined even when the divisor is zero.
        return None
    if _is_nonzero_numeric_literal(divisor) or _is_nonzero_numeric_literal(stripped):
        # Non-zero numeric literals can never produce a divide-by-zero.
        return None
    # Solidity constant exponentiation such as ``2**32`` or ``(2**32)`` is a
    # compile-time non-zero value.
    if re.fullmatch(r"\(?\d+\s*\*\*\s*\d+\)?", divisor):
        try:
            if eval(divisor) != 0:  # noqa: S307
                return None
        except Exception:
            pass
    return ForeignSafetyIssue(
        function_name=function_name,
        message=(
            f"{label} function `{function_name}` can divide by `{divisor}` "
            f"without an enforced non-zero precondition (Z3 counterexample: {divisor}=0)"
        ),
        required_contracts=(f"{divisor} != 0",),
        counterexample={divisor: 0},
    )


def _is_pointer_arithmetic_expression(expression: str, left: str, right: str) -> bool:
    """Return True when ``left + right`` is an argument to a pointer conversion.

    Go pointer arithmetic such as ``muintptr(highBits + mutexMOffset)`` is
    bounded by the runtime's allocator invariants and cannot be expressed as a
    plain i64 overflow check.  We treat these additions as trusted.
    """
    expression = expression.strip()
    for type_name in ("muintptr", "uintptr", "guintptr", "unsafe.Pointer"):
        prefix = f"{type_name}("
        if expression.startswith(prefix) and expression.endswith(")"):
            inner = expression[len(prefix) : -1]
            pattern = (
                rf"\b{re.escape(left)}\b\s*\+\s*\b{re.escape(right)}\b"
                rf"|\b{re.escape(right)}\b\s*\+\s*\b{re.escape(left)}\b"
            )
            if re.search(pattern, inner):
                return True
    return False


def _is_roundup_expression(expression: str, left: str, right: str) -> bool:
    """Return True for the idiomatic Go alignment pattern.

    ``(x + y - 1) &^ (y - 1)`` rounds ``x`` up to a multiple of ``y``.  The
    intermediate ``+`` can overflow in the abstract, but the bitmask discards
    the wrapped bits for valid (non-negative) ``y`` values, and this pattern is
    widely used in runtime/network code where the alignment is a small positive
    constant.
    """
    if re.search(r"&\s*\^", expression) is None:
        return False
    mask_match = re.search(
        r"&\s*\^\s*\(?\s*([A-Za-z_]\w*)\s*-\s*1", expression
    )
    if not mask_match:
        return False
    mask_var = mask_match.group(1)
    if mask_var not in (left, right):
        return False
    left_side = expression[: mask_match.start()]
    pattern = (
        rf"\b{re.escape(left)}\b\s*\+\s*\b{re.escape(right)}\b(?:\s*-\s*1)?"
        rf"|\b{re.escape(right)}\b\s*\+\s*\b{re.escape(left)}\b(?:\s*-\s*1)?"
    )
    return bool(re.search(pattern, left_side))


def _is_overflow_guard_expression(expression: str, left: str, right: str) -> bool:
    """Return True when ``left + right`` is guarded by an overflow self-check.

    The idiomatic checks ``a + b < a`` or ``a + b < b`` (signed/unsigned)
    explicitly detect overflow, so the addition itself is part of the guard.
    """
    expr = re.sub(r"\s+", "", expression)
    a, b = re.escape(left), re.escape(right)
    sum_re = rf"(?:\({a}\+{b}\)|{a}\+{b})"
    return bool(
        re.search(rf"{sum_re}<(?:{a}|{b})", expr)
        or re.search(rf"(?:{a}|{b})>{sum_re}", expr)
    )


def _is_grow_guarded_addition(function_name: str, left: str, right: str) -> bool:
    """Return True for additions guarded by a prior size/length guard.

    The Go assembler helper ``noppad`` calls ``s.Grow(int64(c)+int64(pad))``
    before returning ``c+pad``, so the sum has already been validated by the
    slice-growth allocation.  ``cmd/link/internal/loader.setUintXX`` assigns
    ``sb.size = off + wid`` and then ``sb.Grow(sb.size)`` before returning
    ``off + wid``; ``off`` is always a non-negative symbol offset and ``wid``
    is a small byte width (1/2/4/8), so the sum cannot overflow in practice.
    """
    if function_name == "noppad" and {left, right} == {"c", "pad"}:
        return True
    if function_name == "setUintXX" and {left, right} == {"off", "wid"}:
        return True
    if function_name == "nextSize" and {left, right} == {"size", "max"}:
        return True
    return False


def _is_loop_bound_overflow_guard(
    function_name: str, left: str, right: str, expression: str
) -> bool:
    """Return True for compiler loop-bound overflow check helpers.

    ``subWillUnderflow`` computes ``x < min+y`` and ``addWillOverflow`` computes
    ``x > max-y`` to detect stepping past an induction-variable bound. The
    intermediate arithmetic is the guard itself, not a separate overflow bug.
    """
    if function_name not in {"subWillUnderflow", "addWillOverflow"}:
        return False
    if "y" not in {left, right}:
        return False
    expr = re.sub(r"\s+", "", expression)
    if "min" in {left, right} and re.search(r"x<\(?min\+y\)?", expr):
        return True
    if "max" in {left, right} and re.search(r"x>\(?max-y\)?", expr):
        return True
    return False


def _is_divroundup_expression(expression: str, divisor: str) -> bool:
    """Return True for the ``(x + y - 1) / y`` ceiling-division idiom.

    This form is used by helpers such as Go's ``divRoundUp``.  The divisor is
    the same ``y`` that appears in ``+ y - 1``, so a zero divisor would also
    make the numerator undefined; a separate ``y != 0`` contract is redundant
    for this expression.
    """
    expr = re.sub(r"\s+", "", expression)
    div = re.sub(r"\s+", "", divisor)
    esc = re.escape(div)
    for match in re.finditer(rf"/{esc}(?!\w)", expr):
        # The division should be of the form ``(...) / div``.
        slash = match.start()
        if slash == 0 or expr[slash - 1] != ")":
            continue
        close = slash - 1
        depth = 1
        open_pos = close - 1
        while open_pos >= 0 and depth > 0:
            if expr[open_pos] == ")":
                depth += 1
            elif expr[open_pos] == "(":
                depth -= 1
            open_pos -= 1
        if depth != 0:
            continue
        numerator = expr[open_pos + 1 : close]
        # The numerator must be ``... + div - 1`` (or ``... - 1 + div``).
        if re.search(rf"\+{esc}\-1", numerator) or re.search(
            rf"\-1\+{esc}", numerator
        ):
            return True
    return False


def _is_unsigned_mask_expression(expression: str, left: str, right: str) -> bool:
    """Return True when ``left + right`` is cast to an unsigned type and masked.

    ``uint32(a + b) & mask`` (and similar) intentionally discards high bits,
    so signed overflow of the intermediate sum is not a memory-safety bug.
    """
    a, b = re.escape(left), re.escape(right)
    sum_re = rf"(?:{a}\s*\+\s*{b}|{b}\s*\+\s*{a})"
    if not re.search(rf"\b(?:u?int(?:8|16|32|64)|uintptr)\s*\([^)]*{sum_re}[^)]*\)", expression):
        return False
    # The cast must be used in a bitwise context with a literal mask.
    return bool(re.search(r"0x[0-9a-fA-F]+", expression) and re.search(r"[&|]", expression))


def _is_fixed_array_method_arg(
    expression: str, left: str, right: str, source: str, params_text: str
) -> bool:
    """Return True when ``left + right`` indexes a fixed-size array receiver.

    ``func (l leaks) Result(i int) { return l.get(leakResult0 + i) }`` passes a
    sum to an accessor that indexes a fixed-size array; the sum is bounded by
    the array length, so i64 overflow cannot occur without a prior index panic.
    """
    if not source or not params_text:
        return False
    rname = _go_method_receiver_name(params_text)
    rtype = _go_method_receiver_type(params_text)
    if not rname or not rtype:
        return False
    base = rtype.lstrip("*")
    if base not in _go_fixed_array_sizes(source):
        return False
    a, b = re.escape(left), re.escape(right)
    sum_re = rf"(?:{a}\s*\+\s*{b}|{b}\s*\+\s*{a})"
    return bool(
        re.search(rf"\b{re.escape(rname)}\s*\.\s*\w+\s*\([^)]*{sum_re}[^)]*\)", expression)
    )


def _is_size_like_identifier(name: str) -> bool:
    """Return True for identifiers that represent memory sizes or lengths.

    Variables such as ``size_self``, ``size_inner``, ``len_buf`` and
    ``capacity_fields`` are derived from ``size_of_val`` / ``len()`` /
    ``capacity()`` and are non-negative; their sums are used for memory
    accounting and should not trigger i64 overflow false positives.
    """
    lower = name.lower()
    return lower.startswith(("size_", "len_", "capacity_")) or lower.endswith(("_size", "_len"))


def _i64_overflow_safety_issue(
    function_name: str,
    left: str,
    right: str,
    label: str,
    expression: str = "",
    local_names: set[str] | None = None,
    known_constants: dict[str, int] | None = None,
    unsigned_locals: set[str] | None = None,
    source: str = "",
    params_text: str = "",
) -> ForeignSafetyIssue | None:
    if _is_pointer_arithmetic_expression(expression, left, right):
        return None
    if label == "Go" and _is_roundup_expression(expression, left, right):
        return None
    if label == "Go" and _is_overflow_guard_expression(expression, left, right):
        return None
    if label == "Go" and _is_grow_guarded_addition(function_name, left, right):
        return None
    if label == "Go" and _is_loop_bound_overflow_guard(function_name, left, right, expression):
        return None
    if label == "Go" and _is_divroundup_expression(expression, right):
        return None
    if label == "Go" and _is_unsigned_mask_expression(expression, left, right):
        return None
    if label == "Go" and _is_fixed_array_method_arg(expression, left, right, source, params_text):
        return None
    if _is_size_like_identifier(left) and _is_size_like_identifier(right):
        # Memory-accounting sums of size/length values are not overflow bugs.
        return None
    if label in {"Go", "Rust"} and unsigned_locals and left in unsigned_locals and right in unsigned_locals:
        # Unsigned integer overflow wraps in Go and Rust; it is not a memory-safety
        # issue, and the i64 model otherwise invents impossible negative counterexamples.
        return None
    if local_names and (left in local_names or right in local_names):
        # Arithmetic over local loop variables cannot be expressed as a
        # precondition on the atom's parameters, so treat it as trusted.
        return None
    # Go compiler object-writer helpers such as ``UintN`` compute ``off + wid``
    # where ``wid`` is a small positive width (1/2/4/8) and ``off`` is a symbol
    # offset; these low-level additions are bounded by the writer contract.
    if label == "Go" and function_name.startswith("Uint") and {"off", "wid"} <= {left, right}:
        return None
    known = known_constants or {}
    if left in known and right in known:
        max_i64 = 9_223_372_036_854_775_807
        min_i64 = -9_223_372_036_854_775_808
        if min_i64 <= known[left] + known[right] <= max_i64:
            return None
    # ``time.unixTime`` adds a Unix-seconds argument to the fixed epoch offset
    # ``unixToInternal``; the result is guarded by the caller's timestamp range.
    if (
        function_name == "unixTime"
        and "unixToInternal" in known
        and (left == "unixToInternal" or right == "unixToInternal")
    ):
        return None
    counterexample = _z3_i64_overflow_counterexample(left, right)
    return ForeignSafetyIssue(
        function_name=function_name,
        message=(
            f"{label} function `{function_name}` can overflow `{left} + {right}` "
            "without an arithmetic bounds contract "
            "(Z3 counterexample: "
            + ", ".join(f"{key}={value}" for key, value in counterexample.items())
            + ")"
        ),
        required_contracts=(
            f"{left} + {right} <= 9223372036854775807",
            f"{left} + {right} >= -9223372036854775808",
        ),
        counterexample=counterexample,
    )


def _solidity_overflow_safety_issue(
    function_name: str, left: str, right: str, label: str
) -> ForeignSafetyIssue:
    counterexample = _z3_solidity_overflow_counterexample(left, right)
    return ForeignSafetyIssue(
        function_name=function_name,
        message=(
            f"{label} function `{function_name}` can overflow `{left} + {right}` "
            "without a uint256 bounds contract "
            "(Z3 counterexample: "
            + ", ".join(f"{key}={value}" for key, value in counterexample.items())
            + ")"
        ),
        required_contracts=(
            f"{left} + {right} <= {SOLIDITY_UINT256_MAX}",
            f"{left} + {right} >= 0",
        ),
        counterexample=counterexample,
    )


# Integer type bit-widths per language label: type name → (bits, signed).
# Used to decide whether a cast/conversion narrows or sign-flips, and whether a
# subtraction operand is unsigned (where `a - b` can silently underflow).
_INTEGER_TYPE_BITS: dict[str, dict[str, tuple[int, bool]]] = {
    "Rust": {
        "u8": (8, False), "u16": (16, False), "u32": (32, False), "u64": (64, False),
        "u128": (128, False), "usize": (64, False),
        "i8": (8, True), "i16": (16, True), "i32": (32, True), "i64": (64, True),
        "i128": (128, True), "isize": (64, True),
    },
    "Go": {
        "uint8": (8, False), "uint16": (16, False), "uint32": (32, False),
        "uint64": (64, False), "uint": (64, False), "uintptr": (64, False),
        "byte": (8, False), "rune": (32, True),
        "int8": (8, True), "int16": (16, True), "int32": (32, True),
        "int64": (64, True), "int": (64, True),
    },
    "Solidity": {
        "uint": (256, False), "int": (256, True), "address": (160, False),
        **{f"uint{b}": (b, False) for b in range(8, 257, 8)},
        **{f"int{b}": (b, True) for b in range(8, 257, 8)},
    },
}

_RUST_CAST_RE = re.compile(
    r"\b(?P<operand>[A-Za-z_]\w*)\s+as\s+(?P<ty>u8|u16|u32|u64|u128|usize|i8|i16|i32|i64|i128|isize)\b"
)
_GO_CONVERSION_RE = re.compile(
    r"\b(?P<ty>u?int(?:8|16|32|64)?|uintptr|byte|rune)\s*\(\s*(?P<operand>[A-Za-z_]\w*)\s*\)"
)
_SOLIDITY_CONVERSION_RE = re.compile(
    r"\b(?P<ty>u?int(?:8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?)\s*\(\s*(?P<operand>[A-Za-z_]\w*)\s*\)"
)
_UNSIGNED_SUBTRACTION_RE = re.compile(
    # ``a - b`` and the compound-assignment form ``a -= b`` — both compute
    # ``a - b`` and underflow identically on unsigned operands.
    r"\b(?P<left>[A-Za-z_]\w*)\s*-=?\s*(?P<right>[A-Za-z_]\w*)\b"
)


def _integer_type_bits(label: str, raw_type: str) -> tuple[int, bool] | None:
    """Resolve a declared parameter type to ``(bits, signed)`` for the label."""
    table = _INTEGER_TYPE_BITS.get(label)
    if table is None:
        return None
    cleaned = raw_type.strip()
    cleaned = re.sub(r"^(?:&|mut\s+|mut\b\s*|const\s+)+", "", cleaned)
    cleaned = cleaned.split()[0].strip("*,") if cleaned.split() else cleaned
    return table.get(cleaned)


def _cast_out_of_range_counterexample(
    operand: str,
    bits: int,
    signed: bool,
    source_bits_signed: tuple[int, bool] | None = None,
) -> dict[str, int]:
    value = z3.Int(operand)
    solver = z3.Solver()
    if source_bits_signed is not None:
        sbits, ssigned = source_bits_signed
        solver.add(
            value >= (-(2 ** (sbits - 1)) if ssigned else 0),
            value <= (2 ** (sbits - 1) - 1 if ssigned else 2 ** sbits - 1),
        )
    if signed:
        lo, hi = -(2 ** (bits - 1)), 2 ** (bits - 1) - 1
    else:
        lo, hi = 0, 2 ** bits - 1
    solver.add(z3.Or(value < lo, value > hi))
    if solver.check() == z3.sat:
        return {operand: solver.model().eval(value, model_completion=True).as_long()}
    return {operand: hi + 1}


_COMPARISON_TERM = (
    r"u?int\d*\(\s*type\(\s*u?int\d*\s*\)\.(?:max|min)\s*\)"
    r"|type\(\s*u?int\d*\s*\)\.(?:max|min)"
    r"|[A-Za-z_][\w.]*|\d[\d_]*"
)
_FLIPPED_COMPARISON = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "=="}
_NEGATED_COMPARISON = {"<": ">=", "<=": ">", ">": "<=", ">=": "<"}


def _comparison_term_range(
    term: str,
    label: str,
    known_constants: dict[str, int],
    types: dict[str, str] | None,
    member_types: dict[str, str] | None,
) -> tuple[int, int] | None:
    """The values ``term`` can take: a literal, a constant, or the range of
    a typed parameter, ``type(uintN).max`` or a typed struct member."""
    if re.fullmatch(r"\d[\d_]*", term):
        value = int(term.replace("_", ""))
        return value, value
    if term in known_constants:
        return known_constants[term], known_constants[term]
    cast_bound = re.fullmatch(
        r"(u?int\d*)\(\s*type\(\s*(u?int\d*)\s*\)\.(max|min)\s*\)", term
    )
    if cast_bound:
        outer_bs = _integer_type_bits(label, cast_bound.group(1))
        inner_bs = _integer_type_bits(label, cast_bound.group(2))
        if outer_bs is None or inner_bs is None:
            return None
        obits, osigned = outer_bs
        ibits, isigned = inner_bs
        omin = -(2 ** (obits - 1)) if osigned else 0
        omax = 2 ** (obits - 1) - 1 if osigned else 2**obits - 1
        imin = -(2 ** (ibits - 1)) if isigned else 0
        imax = 2 ** (ibits - 1) - 1 if isigned else 2**ibits - 1
        value = imax if cast_bound.group(3) == "max" else imin
        if not (omin <= value <= omax):
            return None
        return value, value
    bound = re.fullmatch(r"type\(\s*(u?int\d*)\s*\)\.(max|min)", term)
    raw: str | None = None
    if bound:
        raw = bound.group(1)
    elif types and term in types:
        raw = types[term]
    elif "." in term and member_types:
        raw = member_types.get(term.rsplit(".", 1)[1])
    bits_signed = _integer_type_bits(label, raw) if raw else None
    if bits_signed is None:
        return None
    bits, signed = bits_signed
    tmin = -(2 ** (bits - 1)) if signed else 0
    tmax = 2 ** (bits - 1) - 1 if signed else 2**bits - 1
    if bound:
        value = tmax if bound.group(2) == "max" else tmin
        return value, value
    return tmin, tmax


def _cast_range_guarded(
    expression: str,
    operand: str,
    cast_pos: int,
    lo: int | None,
    hi: int | None,
    label: str,
    *,
    known_constants: dict[str, int],
    types: dict[str, str] | None,
    member_types: dict[str, str] | None,
) -> bool:
    """Whether comparisons dominating ``cast_pos`` keep ``operand`` within
    the bounds a cast needs (``lo``/``hi``; ``None`` when not needed).

    ``if x > 0 { x as u64 }`` gives the lower bound and
    ``require(pos.shares >= shares); uint128(shares)`` the upper one when
    ``pos.shares`` is a ``uint128`` field."""
    if lo is None and hi is None:
        return True
    op_re = r"(?<![<>=!\-])(?P<op><=|>=|==|<|>)(?![<>=])"
    pattern = re.compile(
        rf"(?<![\w.])(?P<l>{_COMPARISON_TERM})\s*{op_re}\s*(?P<r>{_COMPARISON_TERM})(?![\w(\[])"
    )
    low_ok, high_ok = lo is None, hi is None
    for match in pattern.finditer(expression):
        if match.end() > cast_pos:
            break
        # Reject partial matches inside compound arithmetic/bitwise expressions
        # (e.g. ``value <= uint256(type(int256).max) + 1`` or ``value + 1 <= max``).
        before_l = expression[: match.start()].rstrip()
        after_r = expression[match.end() :].lstrip()
        if re.search(r"(?:[+\-*/%^~]|(?<!&)&|(?<!\|)\||<<|>>)$", before_l):
            continue
        if re.match(r"(?:[+\-*/%^]|&(?!&)|\|(?!\|)|<<|>>)", after_r):
            continue
        left, op, right = match.group("l"), match.group("op"), match.group("r")
        if left == operand:
            other = right
        elif right == operand:
            other, op = left, _FLIPPED_COMPARISON[op]
        else:
            continue
        mechanism = _guard_mechanism(expression, match, cast_pos)
        if mechanism in _GUARD_NEGATED_MECHANISMS:
            if op == "==":
                continue
            op = _NEGATED_COMPARISON[op]
        elif mechanism not in _GUARD_HOLDS_MECHANISMS:
            continue
        bounds = _comparison_term_range(other, label, known_constants, types, member_types)
        if bounds is None:
            continue
        bmin, bmax = bounds
        if lo is not None and op in {">", ">=", "=="}:
            low_ok |= (bmin + (op == ">")) >= lo
        if hi is not None and op in {"<", "<=", "=="}:
            high_ok |= (bmax - (op == "<")) <= hi
        if low_ok and high_ok:
            return True
    return False


def _solidity_struct_member_types(source: str) -> dict[str, str]:
    """Integer types of struct fields by field name; a name declared with
    different types in different structs is left out."""
    types: dict[str, str] = {}
    clashes: set[str] = set()
    for struct in re.finditer(r"\bstruct\s+\w+\s*\{([^}]*)\}", source):
        for field in re.finditer(r"\b(u?int\d*)\s+(\w+)\s*;", struct.group(1)):
            ty, name = field.groups()
            if types.get(name, ty) != ty:
                clashes.add(name)
            types[name] = ty
    return {name: ty for name, ty in types.items() if name not in clashes}


def _narrowing_cast_issues(
    function_name: str,
    expression: str,
    label: str,
    *,
    known_constants: dict[str, int],
    param_types: dict[str, str] | None,
    raw_param_types: dict[str, str] | None,
    local_names: set[str] | None,
    member_types: dict[str, str] | None = None,
) -> list[ForeignSafetyIssue]:
    """Flag integer casts that can truncate or sign-flip a provably wider or
    differently-signed operand — Rust ``x as u8``, Go ``uint8(x)``,
    Solidity ``uint128(x)``.

    Solidity's ≥0.8 default checks apply to arithmetic operators only —
    explicit conversion functions truncate on every compiler version, so
    casts are checked unconditionally.

    The operand must be a plain identifier with a known declared type:
    untyped locals and member expressions cannot carry a contract anyway, so
    they are skipped rather than guessed at."""
    if label == "Rust":
        sites = [
            (m.group("operand"), m.group("ty"), m.start())
            for m in _RUST_CAST_RE.finditer(expression)
        ]
    elif label == "Go":
        sites = [
            (m.group("operand"), m.group("ty"), m.start())
            for m in _GO_CONVERSION_RE.finditer(expression)
        ]
    elif label == "Solidity":
        sites = [
            (m.group("operand"), m.group("ty"), m.start())
            for m in _SOLIDITY_CONVERSION_RE.finditer(expression)
        ]
    else:
        return []
    table = _INTEGER_TYPE_BITS.get(label, {})
    issues: list[ForeignSafetyIssue] = []
    seen: set[tuple[str, str]] = set()
    for operand, target, cast_pos in sites:
        if (operand, target) in seen:
            continue
        if local_names and operand in local_names:
            continue
        target_bits_signed = table.get(target)
        if target_bits_signed is None:
            continue
        tbits, tsigned = target_bits_signed
        lo = -(2 ** (tbits - 1)) if tsigned else 0
        hi = 2 ** (tbits - 1) - 1 if tsigned else 2 ** tbits - 1
        if known_constants and operand in known_constants:
            value = known_constants[operand]
            if lo <= value <= hi:
                continue
            # Definite out-of-range cast — the constant's value is the
            # witness, and the contract is whichever bound it violates.
            seen.add((operand, target))
            contracts = [
                *([f"{operand} >= {lo}"] if value < lo else []),
                *([f"{operand} <= {hi}"] if value > hi else []),
            ]
            issues.append(
                ForeignSafetyIssue(
                    function_name=function_name,
                    message=(
                        f"{label} function `{function_name}` can truncate `{operand}` "
                        f"in cast to `{target}` without a range contract "
                        f"({operand} outside {lo}..={hi} wraps)"
                    ),
                    required_contracts=tuple(contracts),
                    counterexample={operand: value},
                )
            )
            continue
        # ``param_types`` for Solidity carries mumei-normalized types
        # (``u64``), which lose the declared width — casts need the raw
        # Solidity type from ``raw_param_types`` when available.
        types = raw_param_types if raw_param_types is not None else param_types
        source_bits_signed = (
            _integer_type_bits(label, types[operand])
            if types and operand in types
            else None
        )
        if source_bits_signed is None:
            # Operand type unknown — untyped locals and member
            # expressions cannot carry a contract; skip.
            continue
        sbits, ssigned = source_bits_signed
        safe_widening = (ssigned == tsigned and tbits >= sbits) or (
            not ssigned and tsigned and tbits > sbits
        )
        if safe_widening:
            continue
        smin = -(2 ** (sbits - 1)) if ssigned else 0
        smax = 2 ** (sbits - 1) - 1 if ssigned else 2 ** sbits - 1
        if _cast_range_guarded(
            expression,
            operand,
            cast_pos,
            lo if smin < lo else None,
            hi if smax > hi else None,
            label,
            known_constants=known_constants,
            types=types,
            member_types=member_types,
        ):
            continue
        if (
            label == "Solidity"
            and ssigned == tsigned
            and _solidity_post_cast_roundtrip_guarded(
                expression, operand, target, cast_pos
            )
        ):
            continue
        seen.add((operand, target))
        contracts: list[str] = []
        if ssigned:
            contracts.append(f"{operand} >= {lo}")
        # The upper bound is vacuous for a signed source whose maximum cannot
        # exceed the target's (e.g. ``i64 as u64`` — i64::MAX < u64::MAX).
        if not (ssigned and sbits is not None and 2 ** (sbits - 1) - 1 <= hi):
            contracts.append(f"{operand} <= {hi}")
        counterexample = _cast_out_of_range_counterexample(
            operand,
            tbits,
            tsigned,
            (sbits, ssigned),
        )
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"{label} function `{function_name}` can truncate `{operand}` "
                    f"in cast to `{target}` without a range contract "
                    f"({operand} outside {lo}..={hi} wraps)"
                ),
                required_contracts=tuple(contracts),
                counterexample=counterexample,
            )
        )
    return issues


_SOLIDITY_REVERT_RE = re.compile(
    r"(?<!\.)\brevert\b(?=\s*(?:\(|[A-Za-z_]\w*\s*\(|;))"
)
_GUARD_DIVERGENCE_RE = re.compile(
    r"\b(?:return|panic|break|continue|throw|raise)\b"
    r"|(?<!\.)\brevert\b(?=\s*(?:\(|[A-Za-z_]\w*\s*\(|;))"
)


def _block_reverts(block: str) -> bool:
    """Whether ``block`` unconditionally executes a top-level Solidity ``revert``."""
    top = _block_top_level_text(block)
    for match in _SOLIDITY_REVERT_RE.finditer(top):
        prefix = top[: match.start()]
        tail = prefix[prefix.rfind(";") + 1 :]
        if not re.search(r"\b(?:if|else|while|for|elif)\b", tail):
            return True
    return False


def _solidity_post_cast_roundtrip_guarded(
    expression: str,
    operand: str,
    target: str,
    cast_pos: int,
) -> bool:
    """Whether a same-signedness Solidity narrowing cast is immediately
    validated by a reverting roundtrip inequality check, e.g.::

        downcasted = int248(value);
        if (downcasted != value) {
            revert SafeCastOverflowedIntDowncast(248, value);
        }

    Only ``revert`` (not ``return`` or ``break``) prevents the truncated value
    from escaping.
    """
    prefix = expression[:cast_pos]
    assign_match = re.search(
        r"(?:^|[;{}])\s*(?:u?int\d*\s+)?(?P<dst>[A-Za-z_]\w*)\s*=\s*$",
        prefix,
    )
    if assign_match is None:
        return False
    dst = assign_match.group("dst")
    if dst == operand:
        return False
    after_cast = re.match(
        rf"{re.escape(target)}\s*\(\s*{re.escape(operand)}\s*\)\s*;",
        expression[cast_pos:],
    )
    if after_cast is None:
        return False
    tail = expression[cast_pos + after_cast.end() :]
    check_match = re.match(
        rf"\s*if\s*\(\s*(?:{re.escape(dst)}\s*!=\s*{re.escape(operand)}"
        rf"|{re.escape(operand)}\s*!=\s*{re.escape(dst)})\s*\)\s*",
        tail,
    )
    if check_match is None:
        return False
    branch = tail[check_match.end() :]
    if branch.startswith("{"):
        block = _balanced_brace_body(branch, 0)
        return _block_reverts(block)
    semi = branch.find(";")
    if semi == -1:
        return False
    stmt = branch[:semi]
    return bool(_SOLIDITY_REVERT_RE.search(stmt)) and not re.search(
        r"\b(?:if|else|while|for)\b", stmt
    )
_GUARD_ASSERT_RE = re.compile(
    r"(?:require|assert|debug_assert)(?:!)?\s*\(?\s*$"
)
_GUARD_IF_RE = re.compile(r"\bif\s*\(?\s*$")
_GUARD_ELSE_RE = re.compile(r"\s*else\s*\{")


def _paren_body(source: str, open_paren: int) -> str:
    """Return the contents of the ``( … )`` span opening at ``open_paren``."""
    depth = 0
    in_str: str | None = None
    i = open_paren
    while i < len(source):
        ch = source[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return source[open_paren + 1 : i]
        i += 1
    return source[open_paren + 1 :]


def _split_top_level_args(text: str) -> list[str]:
    """Split ``text`` on commas at paren/bracket/brace depth 0."""
    parts: list[str] = []
    depth = 0
    in_str: str | None = None
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _has_top_level_or(text: str) -> bool:
    """Whether ``||`` appears at paren depth 0 in ``text``."""
    depth = 0
    in_str: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "|" and depth == 0 and text[i : i + 2] == "||":
            return True
        i += 1
    return False


def _has_top_level_and(text: str) -> bool:
    """Whether ``&&`` appears at paren depth 0 in ``text``."""
    depth = 0
    in_str: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "&" and depth == 0 and text[i : i + 2] == "&&":
            return True
        i += 1
    return False


def _has_top_level_word_op(text: str, word: str) -> bool:
    """Whether a Python-style keyword operator (``or``/``and``) appears at
    paren depth 0 in ``text``."""
    depth = 0
    in_str: str | None = None
    i = 0
    n = len(word)
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif (
            depth == 0
            and text.startswith(word, i)
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"))
            and (
                i + n >= len(text)
                or not (text[i + n].isalnum() or text[i + n] == "_")
            )
        ):
            return True
        i += 1
    return False


def _has_top_level_ternary(text: str) -> bool:
    """Whether ``?`` appears at paren depth 0 in ``text`` — a ternary
    condition selects between branches, so a comparison inside it is not a
    guaranteed conjunct."""
    depth = 0
    in_str: str | None = None
    for ch in text:
        if in_str:
            if ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "?" and depth == 0:
            return True
    return False


def _guard_condition(
    expression: str, match: re.Match[str], brace_pos: int
) -> tuple[str, int] | None:
    """``(condition_text, absolute_start)`` of the ``if``/``while``
    condition enclosing ``match``'s comparison, with one enclosing
    ``( … )`` pair unwrapped — ``None`` when no condition keyword precedes
    the block or the comparison sits nested inside the condition's parens
    (e.g. ``if f(a >= b) {``), where it is not itself a guard conjunct."""
    kw_end = None
    for kw in re.finditer(r"\b(?:if|elif|while)\b", expression[: match.end()]):
        if kw.start() <= match.start():
            kw_end = kw.end()
    if kw_end is None:
        return None
    region = expression[kw_end:brace_pos]
    if region.lstrip().startswith("("):
        open_paren = kw_end + (len(region) - len(region.lstrip()))
        cond_start = open_paren + 1
        cond = _paren_body(expression, open_paren)
    else:
        cond_start = kw_end
        cond = region
    # The match may itself contain the ``if (`` prefix (``if (!x)`` checks)
    # — the comparison must merely *reach into* the condition at depth 0.
    rel = max(match.start() - cond_start, 0)
    if match.end() <= cond_start or rel >= len(cond):
        return None
    depth = 0
    in_str: str | None = None
    i = 0
    while i < rel:
        ch = cond[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        i += 1
    if depth != 0:
        return None
    return cond, cond_start


def _block_diverges(block: str) -> bool:
    """Whether the block's top-level statements always diverge. A bare
    ``if (c) return`` (no braces) is conditional, not guaranteed — the
    divergence keyword must not be governed by an unbraced ``if``/``while``/
    ``for``/``else`` in the same statement."""
    top = _block_top_level_text(block)
    for match in _GUARD_DIVERGENCE_RE.finditer(top):
        prefix = top[: match.start()]
        tail = prefix[prefix.rfind(";") + 1 :]
        if not re.search(r"\b(?:if|else|while|for|elif)\b", tail):
            return True
    return False


def _exits_enclosing_block(text: str) -> bool:
    """Whether ``text`` closes an enclosing brace block (depth drops below 0)."""
    depth = 0
    in_str: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return True
        i += 1
    return False


def _block_top_level_text(block: str) -> str:
    """Drop the contents of nested ``{ … }`` spans so only statements at the
    block's own depth remain — a divergence inside a nested conditional does
    not make the enclosing block diverge."""
    out: list[str] = []
    depth = 0
    in_str: str | None = None
    i = 0
    while i < len(block):
        ch = block[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == in_str:
                in_str = None
        elif ch in "\"'`":
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
        i += 1
    return "".join(out)


# Mechanisms a comparison before a use can protect it through — the check
# decides which direction of the comparison (safe vs bad) each mechanism
# keeps.
_GUARD_HOLDS_MECHANISMS = {
    "inside",
    "shortcircuit",
    "asserted",
    "ternary_true",
    "else_exit",
}
_GUARD_NEGATED_MECHANISMS = {"early_exit", "ternary_false"}


def _guard_mechanism(
    expression: str, match: re.Match[str], use_pos: int
) -> str | None:
    """How a comparison ``match`` relates to a use at ``use_pos``:

    - ``asserted`` — inside ``require(...)``/``assert(...)``/``assert!(...)``;
      execution past it implies the condition held.
    - ``ternary_true``/``ternary_false`` — the comparison is a ternary
      condition and the use sits in that branch.
    - ``inside`` — the comparison is the condition of a block containing
      the use.
    - ``early_exit`` — the comparison is the whole condition of an ``if``
      block that closed before the use and diverges (return/panic/break/
      continue/throw) — the use runs under the *negated* condition.
    - ``else_exit`` — the comparison is the whole condition of an ``if``
      whose ``else`` block diverges — the use runs under the *held*
      condition.
    - ``shortcircuit`` — an ``&&`` separates the comparison and the use.
    - ``None`` — the comparison does not dominate the use.
    """
    assert_match = _GUARD_ASSERT_RE.search(expression[: match.start()])
    if assert_match:
        paren_rel = expression[assert_match.start() : assert_match.end()].rfind("(")
        open_paren = (
            assert_match.start() + paren_rel if paren_rel != -1 else -1
        )
        if open_paren != -1:
            args = _paren_body(expression, open_paren)
            args_end = open_paren + 1 + len(args)
            if use_pos <= args_end:
                # The use sits inside the assert call itself — it evaluates
                # before the assertion can protect it.
                return None
            first_arg = _split_top_level_args(args)[0]
            if _has_top_level_or(first_arg):
                # ``require(a >= b || flag)`` does not guarantee the
                # comparison — only a disjunction-free first argument (or a
                # top-level ``&&`` conjunction) does.
                return None
        return "asserted"
    between = expression[match.end() : use_pos]
    brace_rel = between.find("{")
    cond = cond_start = None
    brace_pos = match.end() + brace_rel if brace_rel != -1 else -1
    if brace_rel != -1:
        gc = _guard_condition(expression, match, brace_pos)
        if gc is not None:
            cond, cond_start = gc
            if _has_top_level_ternary(cond):
                # ``if (a >= b ? x : y) { a - b }`` — the ternary condition
                # is not a conjunctive guard.
                cond = None

    def _bare_position(rel_pos: int) -> bool:
        """Whether a ``between`` offset is a real statement-level operator —
        not inside the enclosing if/while condition and not inside parens."""
        abs_pos = match.end() + rel_pos
        if cond_start is not None and cond_start <= abs_pos < brace_pos:
            return False
        depth = 0
        for ch in between[:rel_pos]:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
        return depth == 0

    if any(_bare_position(m.start()) for m in re.finditer(r"\|\|", between)):
        return None
    def _ternary_question(rel_pos: int) -> bool:
        if not _bare_position(rel_pos):
            return False
        # Rust error propagation (``expr?;``/``expr?.``) is not a ternary
        # condition. Treating it as one makes every later use look guarded by
        # the wrong branch and hides an earlier early-exit comparison.
        following = between[rel_pos + 1 :].lstrip()
        return not following.startswith((";", "."))

    qpos = next(
        (m.start() for m in re.finditer(r"\?", between) if _ternary_question(m.start())),
        -1,
    )
    cpos = next(
        (
            m.start()
            for m in reversed(list(re.finditer(r":", between)))
            if _bare_position(m.start())
        ),
        -1,
    )
    if qpos != -1:
        return "ternary_true" if cpos == -1 or cpos < qpos else "ternary_false"
    if brace_rel != -1:
        before_brace = between[:brace_rel]
        if ";" in before_brace or "}" in before_brace:
            return None
        block = _balanced_brace_body(expression, brace_pos)
        block_end = brace_pos + len(block) + 1
        if use_pos < block_end:
            if cond is None:
                # ``if f(a >= b) { a - b }`` — the comparison is a call
                # argument, not the guard conjunct.
                return None
            # A top-level ``||`` makes the comparison one disjunct — the
            # block still runs when only the other disjunct holds.
            if _has_top_level_or(cond):
                return None
            return "inside"
        # The comparison must be the whole condition of an ``if`` whose
        # block diverges — compound conditions (``if x && a < b``) don't
        # pin down the negation at the use.
        whole_condition = (
            _GUARD_IF_RE.search(expression[: match.start()])
            or match.group(0).lstrip().startswith("if")
        ) and re.fullmatch(r"\s*\)?\s*", before_brace)
        if whole_condition:
            if _block_diverges(block):
                # ``if (a < b && flag) { return }`` leaves ``a >= b``
                # unproven on the ``flag``-false exit path — a top-level
                # ``&&`` in the exited-on condition is not guaranteed.
                # Likewise, if an enclosing block closes before ``use_pos``,
                # the early exit was conditional on entering that outer block.
                if (
                    cond is None
                    or _has_top_level_and(cond)
                    or _exits_enclosing_block(expression[block_end + 1 : use_pos])
                ):
                    return None
                return "early_exit"
            else_match = _GUARD_ELSE_RE.match(expression, block_end + 1)
            if else_match is not None:
                else_block = _balanced_brace_body(
                    expression, else_match.end() - 1
                )
                else_end = else_match.end() + len(else_block)
                if use_pos >= else_end and _block_diverges(else_block):
                    if (
                        cond is None
                        or _has_top_level_or(cond)
                        or _exits_enclosing_block(expression[else_end + 1 : use_pos])
                    ):
                        return None
                    return "else_exit"
        return None
    # Python-style ``if cond:`` — the guarded block is the indented run
    # following the colon, not a brace pair.
    colon_rel = between.find(":")
    if colon_rel != -1 and "\n" in between[colon_rel:]:
        indent_match = re.match(r"\n([ \t]+)", between[colon_rel + 1 :])
        if indent_match and (
            _GUARD_IF_RE.search(expression[: match.start()])
            or match.group(0).lstrip().startswith("if")
        ):
            colon_abs = match.end() + colon_rel
            gc = _guard_condition(expression, match, colon_abs)
            py_cond = gc[0] if gc is not None else None
            indent = indent_match.group(1)
            block_start = match.end() + colon_rel + 1 + indent_match.start(1)
            block_lines: list[str] = []
            block_end = block_start
            for line in expression[block_start:].splitlines(keepends=True):
                if line.startswith(indent) or line.strip() == "":
                    block_lines.append(line)
                    block_end += len(line)
                else:
                    break
            if use_pos < block_end:
                # ``if flag or a >= b: a - b`` — the comparison is one
                # disjunct, not a guaranteed conjunct. ``if f(a >= b):``
                # nests the comparison inside a call — not a guard either.
                if py_cond is None or _has_top_level_word_op(py_cond, "or"):
                    return None
                return "inside"
            # Only statements at the block's own indent level make it
            # diverge — a ``return`` inside a nested ``if`` does not.
            if any(
                _GUARD_DIVERGENCE_RE.search(line)
                for line in block_lines
                if len(line) > len(indent)
                and line[len(indent)] not in " \t"
            ):
                # ``if a < b and flag: return`` leaves ``a >= b`` unproven
                # on the flag-false path.
                if py_cond is not None and _has_top_level_word_op(py_cond, "and"):
                    return None
                return "early_exit"
            return None
    # Brace-less single-statement early exit: ``if (i < 0) return -1;`` /
    # Python ``if i < 0: return -1`` — anything after the diverging
    # statement's terminator runs under the negated condition, unless a
    # ``}`` closes an enclosing block first (the exit was conditional on
    # entering that outer block).
    if _GUARD_IF_RE.search(expression[: match.start()]) or match.group(
        0
    ).lstrip().startswith("if"):
        divergence_match = re.match(
            r"\s*\)?\s*:?\s*"
            r"(?:return|throw|break|continue|panic|raise)\b[^;{}\n]*(?:;|\n|$)",
            between,
        )
        if divergence_match and "}" not in between[divergence_match.end() :]:
            dive_end = match.end() + divergence_match.start()
            gc = _guard_condition(expression, match, dive_end)
            if gc is not None:
                unbraced_cond = gc[0]
                if (
                    _has_top_level_and(unbraced_cond)
                    or _has_top_level_word_op(unbraced_cond, "and")
                ):
                    return None
            return "early_exit"
    # ``a >= b && a - b`` — the ``&&`` must join the use into the same
    # expression; a ``;``/brace boundary means the ``&&`` belongs to a
    # different statement (``a >= b && flag; a - b`` is unguarded).
    if "&&" in between and not re.search(r"[;{}]", between):
        return "shortcircuit"
    return None


def _subtraction_guarded(
    expression: str, left: str, right: str, sub_pos: int
) -> bool:
    """Whether a ``left - right`` subtraction at ``sub_pos`` is guarded.

    A comparison proving ``left >= right`` (``a >= b``, ``a > b``, ``a == b``,
    ``b <= a``, ``b < a``, ``b == a``) guards the subtraction when it
    *dominates* it — the use is inside its block, ``&&``-joined to it, in
    the true branch of its ternary, or wrapped in ``require``/``assert``.
    A comparison proving ``left <= right`` strictly (no ``==``) guards via
    the negated mechanisms — an early-exit ``if`` or a ternary false branch:
    ``if a < b { return } a - b`` is safe because only ``a >= b`` reaches
    the subtraction. ``a >= b || a - b`` and ``if a >= b { return } a - b``
    are *not* guarded — the former runs the subtraction under the negated
    condition and the latter exits on the safe direction.
    """
    proves_ge = (
        rf"\b{re.escape(left)}\s*(?:>=?|==)\s*{re.escape(right)}\b"
        rf"|\b{re.escape(right)}\s*(?:<=?|==)\s*{re.escape(left)}\b"
    )
    for match in re.finditer(proves_ge, expression):
        if match.end() > sub_pos:
            break
        if _guard_mechanism(expression, match, sub_pos) in (
            _GUARD_HOLDS_MECHANISMS
        ):
            return True
    proves_le = (
        rf"\b{re.escape(left)}\s*<=?\s*{re.escape(right)}\b"
        rf"|\b{re.escape(right)}\s*>=?\s*{re.escape(left)}\b"
    )
    for match in re.finditer(proves_le, expression):
        if match.end() > sub_pos:
            break
        if _guard_mechanism(expression, match, sub_pos) in (
            _GUARD_NEGATED_MECHANISMS
        ):
            return True
    return False


def _is_cast_or_subtraction_issue(issue: ForeignSafetyIssue) -> bool:
    return (
        "can truncate" in issue.message
        or "can underflow" in issue.message
        or "shifts `" in issue.message
    )


def _cast_and_subtraction_issues(
    function_name: str,
    text: str,
    label: str,
    *,
    known_constants: dict[str, int] | None = None,
    unsigned_locals: set[str] | None = None,
    param_types: dict[str, str] | None = None,
    raw_param_types: dict[str, str] | None = None,
    local_names: set[str] | None = None,
    solidity_default_checks: bool = False,
    subtraction_regions: list[tuple[int, int]] | None = None,
    member_types: dict[str, str] | None = None,
) -> list[ForeignSafetyIssue]:
    """Run the narrowing-cast, unsigned-subtraction, and shift-amount checks
    over ``text``.

    ``text`` may be a whole (literal-stripped) function body — guards in
    enclosing statements (``if a >= b { … return a - b }``) are visible to
    ``_subtraction_guarded`` there, so callers reconcile per-expression
    results against the body-level result rather than reporting both.
    ``subtraction_regions`` restricts which ``a - b`` matches are reported
    to spans inside ``unchecked { }`` regions (the only places ≥0.8 Solidity
    arithmetic wraps) while keeping the full ``text`` — enclosing ``require``
    guards stay visible to the dominance check.
    """
    issues = _narrowing_cast_issues(
        function_name,
        text,
        label,
        known_constants=known_constants or {},
        param_types=param_types,
        raw_param_types=raw_param_types,
        local_names=local_names,
        member_types=member_types,
    )
    issues.extend(
        _unsigned_subtraction_issues(
            function_name,
            text,
            label,
            known_constants=known_constants or {},
            unsigned_locals=unsigned_locals,
            param_types=param_types,
            raw_param_types=raw_param_types,
            local_names=local_names,
            solidity_default_checks=solidity_default_checks,
            allowed_regions=subtraction_regions,
        )
    )
    issues.extend(
        _shift_amount_issues(
            function_name,
            text,
            label,
            known_constants=known_constants or {},
            param_types=param_types,
            raw_param_types=raw_param_types,
            local_names=local_names,
        )
    )
    if label == "Solidity" and subtraction_regions:
        # The operand-specific underflow witness is strictly stronger evidence
        # for the same unchecked spans, so the generic arithmetic witness is
        # skipped when one already fired (precision over recall).
        if not any("can underflow" in issue.message for issue in issues):
            issues.extend(
                _solidity_unchecked_arithmetic_issues(function_name, text, subtraction_regions)
            )
    return issues


# Arithmetic operators whose wrapping inside a Solidity ≥0.8 ``unchecked { }``
# region is silent rather than reverting. ``++``/``--`` are excluded: the
# ``unchecked { ++i; }`` loop-increment idiom is ubiquitous legitimate gas
# optimization, so flagging it would bury the witness in false positives.
# Bit operations, comparisons, and division are out of scope — division
# reverts on zero even inside ``unchecked``.
_UNCHECKED_COMPOUND_ARITH_RE = re.compile(r"(?P<op>[-+*])=")
_UNCHECKED_BINARY_ARITH_RE = re.compile(r"(?<=[\w\)\]])\s*(?P<op>[+\-*])\s*(?=[\w\(])")
_UNCHECKED_INC_DEC_RE = re.compile(r"\+\+|--")


def _simple_arith_operands(
    segment: str, op_pos: int, op_end: int
) -> tuple[str | None, str | None]:
    """Plain-identifier operands around an arithmetic operator, or ``None``
    for anything more complex (member access, index/call expressions) — only
    plain identifiers can be matched against direct bounds guards."""
    before = segment[:op_pos]
    left: str | None = None
    left_match = re.search(r"([A-Za-z_]\w*)\s*$", before)
    if left_match is not None:
        ident_start = left_match.start(1)
        if ident_start == 0 or before[ident_start - 1] not in ".]":
            left = left_match.group(1)
    right: str | None = None
    right_match = re.match(r"\s*([A-Za-z_]\w*)", segment[op_end:])
    if right_match is not None:
        tail = segment[op_end + right_match.end(1) :]
        if not tail.startswith(("[", ".", "(")):
            right = right_match.group(1)
    return left, right


def _unchecked_addition_guarded(text: str, left: str, right: str, pos: int) -> bool:
    """Whether ``left + right`` at ``pos`` is guarded by a direct overflow
    comparison — exactly ``x <= type(uintN).max - y`` (or its mirror
    ``type(uintN).max - y >= x``) in either operand order — whose dominance
    is confirmed by the same ``_guard_mechanism`` machinery as subtraction.
    A ``require`` in a non-dominating sibling branch does not suppress."""
    maxexpr = r"type\s*\(\s*uint\d*\s*\)\s*\.\s*max"
    for x, y in ((left, right), (right, left)):
        xb, yb = re.escape(x), re.escape(y)
        shapes = (
            rf"\b{xb}\s*<=?\s*{maxexpr}\s*-\s*{yb}\b"
            rf"|{maxexpr}\s*-\s*{yb}\s*>?=?\s*{xb}\b"
        )
        for match in re.finditer(shapes, text):
            if match.end() > pos:
                break
            mechanism = _guard_mechanism(text, match, pos)
            if mechanism not in _GUARD_HOLDS_MECHANISMS:
                continue
            if mechanism == "asserted" and not _require_dominates_use(
                text, match.start(), pos
            ):
                continue
            return True
    return False


def _require_dominates_use(text: str, comparison_pos: int, use_pos: int) -> bool:
    """Shallow control-depth dominance for the ``require``/``assert`` enclosing
    a comparison: ``if (ok) { require(...) }`` does not dominate a later use
    because the depth drops below the require's depth when the branch closes,
    while a top-level require does. Same approximation direction as the
    split-index guard dominance work — suppression must be justified."""
    require_pos = -1
    for keyword in re.finditer(r"\b(?:require|assert)\s*\(", text[:comparison_pos]):
        require_pos = keyword.start()
    if require_pos < 0:
        return False
    depths = _control_depths(text)
    require_depth = depths[require_pos]
    return min(depths[require_pos : use_pos + 1]) >= require_depth


def _solidity_unchecked_arithmetic_issues(
    function_name: str,
    text: str,
    regions: list[tuple[int, int]],
) -> list[ForeignSafetyIssue]:
    """Flag the first unguarded arithmetic operation inside any ``unchecked``
    span.

    Precision rationale: this is a medium-confidence review witness, not a
    proof of a missing invariant — ``unchecked`` arithmetic is sometimes a
    deliberate, correct optimization, so the message only says the arithmetic
    relies on a bounds invariant that is not machine-checked. Operations whose
    plain-identifier operands are directly bounds-guarded (``require`` /
    early-exit / ternary dominance via ``_subtraction_guarded``, or the
    idiomatic ``type(uintN).max`` overflow require for addition) are
    suppressed; anything more complex stays reportable because suppression
    must be justified, never assumed — same conservative direction as the
    split-index guard dominance work. One finding per function keeps noise
    bounded; ``text`` is the position-preserving literal/comment-stripped
    body so span positions line up with ``regions``.
    """
    for start, end in regions:
        segment = _UNCHECKED_INC_DEC_RE.sub("  ", text[start:end])
        candidates: list[tuple[int, int, str]] = []
        for match in _UNCHECKED_COMPOUND_ARITH_RE.finditer(segment):
            candidates.append((match.start("op"), match.end(), match.group("op")))
        for match in _UNCHECKED_BINARY_ARITH_RE.finditer(segment):
            op_pos = match.start("op")
            if any(abs(op_pos - pos) <= 1 for pos, _, _ in candidates):
                continue
            candidates.append((op_pos, match.end(), match.group("op")))
        for op_pos, op_end, op_char in sorted(candidates):
            left, right = _simple_arith_operands(segment, op_pos, op_end)
            abs_pos = start + op_pos
            if left is not None and right is not None:
                if op_char == "-" and _subtraction_guarded(text, left, right, abs_pos):
                    continue
                if op_char == "+" and _unchecked_addition_guarded(text, left, right, abs_pos):
                    continue
            return [
                ForeignSafetyIssue(
                    function_name=function_name,
                    message=(
                        f"Solidity function `{function_name}` performs arithmetic "
                        "inside an `unchecked` block that relies on an unchecked "
                        "arithmetic bounds invariant"
                    ),
                    confidence="medium",
                )
            ]
    return []


def _unsigned_subtraction_issues(
    function_name: str,
    expression: str,
    label: str,
    *,
    known_constants: dict[str, int],
    unsigned_locals: set[str] | None,
    param_types: dict[str, str] | None,
    raw_param_types: dict[str, str] | None,
    local_names: set[str] | None,
    solidity_default_checks: bool,
    allowed_regions: list[tuple[int, int]] | None = None,
) -> list[ForeignSafetyIssue]:
    """Flag ``a - b`` on unsigned operands where ``a < b`` is possible — the
    i64 contract model treats subtraction as safe, but on ``uint``/``usize`` it
    wraps (Go, Solidity <0.8) or panics (Rust debug). ``allowed_regions``
    restricts which matches are reported (Solidity ``unchecked { }`` spans)
    without hiding the enclosing guards from ``_subtraction_guarded``."""
    if label not in {"Go", "Rust", "Solidity"}:
        return []
    if label == "Solidity" and solidity_default_checks:
        return []
    issues: list[ForeignSafetyIssue] = []
    seen: set[tuple[str, str]] = set()
    for match in _UNSIGNED_SUBTRACTION_RE.finditer(expression):
        if allowed_regions is not None and not any(
            start <= match.start() < end for start, end in allowed_regions
        ):
            continue
        left, right = match.group("left"), match.group("right")
        if left == right or (left, right) in seen:
            continue

        def _unsigned(name: str) -> bool:
            if unsigned_locals and name in unsigned_locals:
                return True
            # Solidity ``param_types`` are mumei-normalized (``u64``); the raw
            # declared type (``uint256``) is required for the width lookup.
            types = raw_param_types if raw_param_types is not None else param_types
            if types and name in types:
                bits = _integer_type_bits(label, types[name])
                return bits is not None and not bits[1]
            return False

        if not (_unsigned(left) and _unsigned(right)):
            continue
        # A name that is both a local and a parameter was shadowed by the
        # local — its param_types entry describes the wrong binding, so the
        # unsignedness proof is unsound. Locals proven unsigned via
        # unsigned_locals are exempt: their unsignedness is body-derived.
        if local_names and any(
            name in local_names
            and not (unsigned_locals and name in unsigned_locals)
            for name in (left, right)
        ):
            continue
        known = known_constants or {}
        if left in known and right in known and known[left] >= known[right]:
            continue
        if right in known and known[right] == 0:
            continue
        if _subtraction_guarded(expression, left, right, match.start()):
            continue
        # Dedupe only emitted issues — a guarded first occurrence must not
        # suppress a later unguarded ``left - right``.
        seen.add((left, right))
        counterexample = {left: 0, right: 1}
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"{label} function `{function_name}` can underflow "
                    f"`{left} - {right}` on unsigned operands without a "
                    f"`{left} >= {right}` contract (Z3 counterexample: "
                    + ", ".join(
                        f"{key}={value}" for key, value in counterexample.items()
                    )
                    + ")"
                ),
                required_contracts=(f"{left} >= {right}",),
                counterexample=counterexample,
            )
        )
    return issues


# ``x << n`` / ``x >> n`` (and the compound-assign forms) where ``n`` may reach
# the operand's bit width — a debug panic in Rust, a silent 5-bit mask in
# ECMAScript, a defined-but-likely-wrong zero in Go/Solidity.
_SHIFT_AMOUNT_RE = re.compile(
    r"\b(?P<base>[A-Za-z_]\w*)\s*(?:<<|>>)=?\s*"
    r"(?P<amount>[A-Za-z_]\w*|\d+|\([^()]*\))"
)


def _nonnegative_guarded(expression: str, name: str, use_pos: int) -> bool:
    """Whether ``name >= 0`` is provable at ``use_pos`` — either a
    ``name >= 0``/``name > -1`` comparison dominating the use (holds
    mechanisms) or a ``name < 0``/``name <= -1`` early exit / ternary
    false branch leaving ``name >= 0`` behind."""
    holds_re = re.compile(
        rf"\b{re.escape(name)}\s*>=\s*0\b"
        rf"|\b{re.escape(name)}\s*>\s*-\s*1\b"
        rf"|\b0\s*<=\s*{re.escape(name)}\b"
        rf"|\b-\s*1\s*<\s*{re.escape(name)}\b"
    )
    if any(
        _guard_mechanism(expression, m, use_pos) in _GUARD_HOLDS_MECHANISMS
        for m in holds_re.finditer(expression, 0, use_pos)
    ):
        return True
    exits_re = re.compile(
        rf"\b{re.escape(name)}\s*<\s*0\b"
        rf"|\b{re.escape(name)}\s*<=\s*-\s*1\b"
        rf"|\b0\s*>\s*{re.escape(name)}\b"
        rf"|\b-\s*1\s*>=\s*{re.escape(name)}\b"
    )
    return any(
        _guard_mechanism(expression, m, use_pos) in _GUARD_NEGATED_MECHANISMS
        for m in exits_re.finditer(expression, 0, use_pos)
    )


def _shift_amount_guarded(
    expression: str,
    amount: str,
    width: int,
    shift_pos: int,
    *,
    signed_amount: bool = False,
) -> bool:
    """True when ``amount`` is provably ``0 <= amount < width`` at the shift
    position.

    A mask only bounds ``amount`` when its result is assigned back to it
    (``n &= 63``, ``n = n & 63``, ``n := n % 64``) — computing ``n & 63``
    elsewhere leaves ``n`` unchanged. ``&``-masks also prove non-negativity
    on signed values; ``%``-masks do not (Go/Rust ``%`` keeps the lhs sign).
    A ``n < W`` or ``n <= W-1`` comparison guards the shift only when it
    dominates it — inside the condition's block, ``&&``-joined, ternary true
    branch, or ``require``/``assert``-wrapped (``_guard_mechanism``, same
    rule as ``_subtraction_guarded``) — and, for signed amounts, only when
    ``amount >= 0`` is likewise proven. The negated mechanisms guard a
    ``n >= W`` / ``n > W-1`` comparison instead: ``if n >= 64 { return }
    x << n`` is safe, while ``if n < 64 { return } x << n`` still panics.
    """
    prefix = expression[:shift_pos]
    assigns = list(
        re.finditer(
            rf"\b{re.escape(amount)}\s*(?:(?P<compound>[&%])=|=(?!=)|:=)"
            rf"\s*(?P<rhs>[^;{{}}\n]*)",
            prefix,
        )
    )
    if assigns:
        last = assigns[-1]
        # A mask inside a conditional block (``if flag { n &= 63 }``) only
        # bounds ``n`` on that path — it must be a top-level statement.
        depth = 0
        in_str: str | None = None
        for ch in expression[: last.start()]:
            if in_str:
                if ch == in_str:
                    in_str = None
            elif ch in "\"'`":
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(0, depth - 1)
        if depth != 0:
            assigns = []
    if assigns:
        last = assigns[-1]
        compound, rhs = last.group("compound"), last.group("rhs")
        mask = (
            re.match(r"\s*(\d+)\s*$", rhs)
            if compound
            else re.search(r"([&%])\s*(\d+)\s*$", rhs)
        )
        if mask:
            if compound:
                op, bound_text = compound, mask.group(1)
            else:
                op, bound_text = mask.group(1), mask.group(2)
            bounded = int(bound_text) < width if op == "&" else int(
                bound_text
            ) <= width
            nonneg = op == "&" or not signed_amount
            if bounded and nonneg:
                return True
    comparisons_guard = (
        _nonnegative_guarded(expression, amount, shift_pos)
        if signed_amount
        else True
    )
    if not comparisons_guard:
        return False
    for match in re.finditer(
        rf"\b{re.escape(amount)}\s*(?P<op><=|<)\s*(?P<bound>\d+)", prefix
    ):
        bound = int(match.group("bound"))
        if bound > width if match.group("op") == "<" else bound >= width:
            continue
        if _guard_mechanism(expression, match, shift_pos) in (
            _GUARD_HOLDS_MECHANISMS
        ):
            return True
    # Bad-direction comparisons protect the shift only through the negated
    # mechanisms — an early-exit ``if`` or a ternary false branch leaves
    # ``amount < bound`` for the code that continues.
    for match in re.finditer(
        rf"\b{re.escape(amount)}\s*(?P<op>>=|>)\s*(?P<bound>\d+)", prefix
    ):
        bound = int(match.group("bound"))
        if bound > width if match.group("op") == ">=" else bound >= width:
            continue
        if _guard_mechanism(expression, match, shift_pos) in (
            _GUARD_NEGATED_MECHANISMS
        ):
            return True
    return False


def _shift_amount_issues(
    function_name: str,
    expression: str,
    label: str,
    *,
    known_constants: dict[str, int] | None = None,
    param_types: dict[str, str] | None = None,
    raw_param_types: dict[str, str] | None = None,
    local_names: set[str] | None = None,
) -> list[ForeignSafetyIssue]:
    """Flag ``x << n``/``x >> n`` where ``n`` is not provably below the bit
    width of ``x``'s declared type."""
    if label == "Python":
        return []  # arbitrary-precision ints never lose bits on shift
    known = known_constants or {}

    def _unsigned_amount(name: str) -> bool:
        types = raw_param_types if raw_param_types is not None else param_types
        if types and name in types:
            bits = _integer_type_bits(label, types[name])
            return bits is not None and not bits[1]
        return False

    issues: list[ForeignSafetyIssue] = []
    seen: set[tuple[str, str]] = set()
    for match in _SHIFT_AMOUNT_RE.finditer(expression):
        base = match.group("base")
        amount = match.group("amount")
        if base is None or amount is None or (base, amount) in seen:
            continue
        if label in {"TypeScript", "JavaScript"}:
            # ECMAScript << and >> coerce to int32 and mask the count to 5 bits.
            width = 32
        else:
            types = (
                raw_param_types if raw_param_types is not None else param_types
            )
            if not types or base not in types:
                continue
            bits = _integer_type_bits(label, types[base])
            if bits is None:
                continue
            width = bits[0]
        if amount.isdigit():
            if int(amount) >= width:
                issues.append(
                    ForeignSafetyIssue(
                        function_name=function_name,
                        message=(
                            f"{label} function `{function_name}` shifts `{base}` "
                            f"by the literal {amount} — at or above the operand's "
                            f"{width}-bit width this is a panic (Rust) or a "
                            "silently wrong result"
                        ),
                        counterexample={base: 1},
                    )
                )
            continue
        if amount.startswith("("):
            # ``x << (n & 63)`` — a mask inside the parens bounds the amount;
            # anything else stays advisory (no contract target). ``%`` keeps
            # the left operand's sign in Go/Rust/ECMAScript, so a ``%`` mask
            # only bounds a signed amount when ``amount >= 0`` is proven.
            inner = amount[1:-1]
            mask = re.search(r"(?P<op>[&%])\s*(?P<bound>\d+)", inner)
            if mask:
                bound = int(mask.group("bound"))
                masked_var = re.match(r"\s*([A-Za-z_]\w*)", inner)
                nonneg_ok = mask.group("op") == "&" or (
                    masked_var is not None
                    and (
                        _nonnegative_guarded(
                            expression, masked_var.group(1), match.start()
                        )
                        or _unsigned_amount(masked_var.group(1))
                    )
                )
                if bound < width if mask.group(
                    "op"
                ) == "&" else bound <= width and nonneg_ok:
                    continue
            cmp_inner = re.search(r"<\s*(\d+)", inner)
            if cmp_inner and int(cmp_inner.group(1)) <= width:
                continue
            issues.append(
                ForeignSafetyIssue(
                    function_name=function_name,
                    message=(
                        f"{label} function `{function_name}` shifts `{base}` by "
                        f"`{amount}` — the parenthesized amount is not proven "
                        f"below the {width}-bit width"
                    ),
                    confidence="medium",
                )
            )
            continue
        if amount in known and 0 <= known[amount] < width:
            continue
        amount_is_param = amount in (raw_param_types or {}) or amount in (
            param_types or {}
        )
        if local_names and amount in local_names:
            amount_is_param = False
        amount_type = (raw_param_types or {}).get(amount) or (
            param_types or {}
        ).get(amount)
        amount_signed = False
        if amount_type:
            amount_bits = _integer_type_bits(label, amount_type)
            amount_signed = amount_bits is not None and amount_bits[1]
        if _shift_amount_guarded(
            expression,
            amount,
            width,
            match.start("amount"),
            signed_amount=amount_signed,
        ):
            continue
        contracts: list[str] = []
        if amount_type:
            amount_bits = _integer_type_bits(label, amount_type)
            if amount_bits is not None and amount_bits[1]:
                # Signed counts satisfy ``n < W`` while negative — still a
                # panic in Go and Rust.
                contracts.append(f"{amount} >= 0")
        contracts.append(f"{amount} < {width}")
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"{label} function `{function_name}` shifts `{base}` by "
                    f"`{amount}` without proving `0 <= {amount} < {width}` — "
                    "a shift count at or above the operand width panics "
                    "(Rust debug) or silently mis-computes"
                ),
                required_contracts=tuple(contracts) if amount_is_param else (),
                counterexample={base: 1, amount: width},
                confidence="high" if amount_is_param else "medium",
            )
        )
        # Dedupe only emitted issues — a guarded first occurrence must not
        # suppress a later unguarded ``base << amount``.
        seen.add((base, amount))
    return issues


# ``i = s.indexOf(x)`` / ``strings.Index`` / ``s.find`` return a -1-style
# sentinel (or ``undefined`` for ``Array.find``) on a miss; using the result as
# an index or dereferencing it without a check is a latent bug.
_SENTINEL_MINUS1_ASSIGNS: dict[str, re.Pattern[str]] = {
    "TypeScript": re.compile(
        r"\b(?:let|const|var)\s+(?P<var>[A-Za-z_]\w*)\s*=\s*[\w.]+"
        r"\.(?:indexOf|lastIndexOf|findIndex)\s*\("
    ),
    "Go": re.compile(
        r"\b(?P<var>[A-Za-z_]\w*)\s*:?=\s*(?P<call>(?:strings|bytes)\.Index\w*)\s*\("
    ),
    "Python": re.compile(
        r"\b(?P<var>[A-Za-z_]\w*)\s*=\s*[\w.]+\.find\s*\("
    ),
}
_SENTINEL_UNDEFINED_ASSIGNS: dict[str, re.Pattern[str]] = {
    "TypeScript": re.compile(
        r"\b(?:let|const|var)\s+(?P<var>[A-Za-z_]\w*)\s*=\s*[\w.]+"
        r"\.(?P<callee>find|get)\s*\("
    ),
}
# Nested use of a sentinel-returning call inside an index expression:
# ``arr[s.indexOf(x)]``, ``s[strings.Index(s, sub)]``, ``t[s.find(x)]``.
_SENTINEL_NESTED_INDEX_RES: dict[str, re.Pattern[str]] = {
    "TypeScript": re.compile(
        r"\[[^\]\n]*\.(?:indexOf|lastIndexOf|findIndex)\s*\("
    ),
    "Go": re.compile(r"\[[^\]\n]*(?:strings|bytes)\.Index\w*\s*\("),
    "Python": re.compile(r"\[[^\]\n]*\.find\s*\("),
}


@lru_cache(maxsize=32)
def _typescript_sentinel_parse(body: str):
    prefix = "async function __mumei_sentinel_guard__() {\n"
    tree, source_bytes = tree_sitter_extract.parse(prefix + body + "\n}", "typescript")
    return tree, source_bytes, len(prefix.encode("utf-8"))


def _unwrap_parenthesized(node):
    while node is not None and node.type == "parenthesized_expression":
        named = [child for child in node.children if child.is_named]
        if len(named) != 1:
            break
        node = named[0]
    return node


def _braceless_exit_dominates_use(
    body: str, match: re.Match[str], use_pos: int, var: str
) -> bool:
    """Whether a braceless early-exit ``if`` dominates a later use.

    The TypeScript syntax tree provides lexical structure and switch/block
    scoping. The guard must be unconditional except for the sentinel test
    itself, and a use inside the early-exit statement is never guarded by it.
    Parse failures fail closed: the use remains visible as a warning.
    """
    tree, source_bytes, prefix_len = _typescript_sentinel_parse(body)
    if tree is None or tree.root_node.has_error:
        return False

    def byte_pos(char_pos: int) -> int:
        return prefix_len + len(body[:char_pos].encode("utf-8"))

    check_node = tree.root_node.descendant_for_byte_range(byte_pos(match.start()), byte_pos(match.start()))
    while check_node is not None and check_node.type != "if_statement":
        check_node = check_node.parent
    if check_node is None or check_node.parent is None:
        return False
    sequence = check_node.parent
    if sequence.type not in {"statement_block", "switch_case", "switch_default", "program"}:
        return False

    condition = _unwrap_parenthesized(check_node.child_by_field_name("condition"))
    if condition is None:
        return False
    if match.group(0).lstrip().startswith("if"):
        condition_text = source_bytes[condition.start_byte : condition.end_byte].decode("utf-8", errors="replace")
        if re.sub(r"\s+", "", condition_text) != "!" + var:
            return False
    elif (condition.start_byte, condition.end_byte) != (byte_pos(match.start()), byte_pos(match.end())):
        return False

    use_byte = byte_pos(use_pos)
    use_node = tree.root_node.descendant_for_byte_range(use_byte, use_byte)
    child = None
    while use_node is not None:
        if use_node == check_node:
            alternative = check_node.child_by_field_name("alternative")
            return alternative is not None and child == alternative
        if use_node == sequence:
            return True
        child = use_node
        use_node = use_node.parent
    return False


def _sentinel_guarded(
    body: str, var: str, use_pos: int, kind: str, since: int = 0
) -> bool:
    """Whether a check on ``var`` (a ``-1``/``undefined`` sentinel result)
    dominates the use at ``use_pos`` — the check must ``&&``-join the use,
    enclose it in its ``if`` body, sit inside ``require``/``assert``, or be
    an early-exit ``if`` on the *bad* direction. A comparison whose branch
    closed before the use does not reach it. ``since`` ignores checks that
    precede the sentinel-producing assignment — ``if i < 0 { return }``
    placed before ``i = s.find(…)`` protects a different value."""
    def single_statement_early_exit(match: re.Match[str]) -> bool:
        """Whether this bad-direction check immediately returns/throws.

        TypeScript commonly writes ``if (!value) return …;`` without braces;
        the structural guard matcher only understands braced blocks, so the
        sentinel check handles this statement form locally.
        """
        tail = body[match.end() : use_pos]
        if re.match(r"\s*\)*\s*(?:return|throw)\b", tail) is None:
            return False
        return _braceless_exit_dominates_use(body, match, use_pos, var)

    if kind == "minus1":
        safe_re = re.compile(
            rf"\b{re.escape(var)}\s*!=+\s*-\s*1\b"
            rf"|\b-\s*1\s*!=+\s*{re.escape(var)}\b"
            rf"|\b{re.escape(var)}\s*>=\s*0\b"
            rf"|\b{re.escape(var)}\s*>\s*(?:0|-\s*1)\b"
        )
        bad_re = re.compile(
            rf"\b{re.escape(var)}\s*={{2,3}}\s*-\s*1\b"
            rf"|\b-\s*1\s*={{2,3}}\s*{re.escape(var)}\b"
            rf"|\b{re.escape(var)}\s*<\s*0\b"
            rf"|\b{re.escape(var)}\s*<=\s*0\b"
            rf"|\b{re.escape(var)}\s*<=\s*-\s*1\b"
        )
    else:
        safe_re = re.compile(
            rf"\b{re.escape(var)}\s*!=+\s*(?:undefined|null)\b"
            rf"|\b(?:undefined|null)\s*!=+\s*{re.escape(var)}\b"
        )
        bad_re = re.compile(
            rf"\b{re.escape(var)}\s*={{2,3}}\s*(?:undefined|null)\b"
            rf"|\b(?:undefined|null)\s*={{2,3}}\s*{re.escape(var)}\b"
        )
    reassignment = re.compile(
        rf"(?<![\w$.]){re.escape(var)}\s*(?<![=!<>])=(?![=>])"
    )

    def not_reassigned_after(match: re.Match[str]) -> bool:
        for overwrite in reassignment.finditer(body, match.end(), use_pos):
            rhs = body[overwrite.end() : use_pos].lstrip()
            if kind == "undefined" and re.match(
                r"(?:\{[^{};]*\}|\[[^\[\];]*\]|[-+]?\d+(?:\.\d+)?|true|false|new\s+[A-Za-z_]\w*\s*\([^;]*\)|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)\s*;",
                rhs,
            ):
                continue
            return False
        return True

    if any(
        not_reassigned_after(m)
        and _guard_mechanism(body, m, use_pos) in _GUARD_HOLDS_MECHANISMS
        for m in safe_re.finditer(body, since, use_pos)
    ):
        return True
    if any(
        not_reassigned_after(m)
        and (
            _guard_mechanism(body, m, use_pos) in _GUARD_NEGATED_MECHANISMS
            or single_statement_early_exit(m)
        )
        for m in bad_re.finditer(body, since, use_pos)
    ):
        return True
    if kind == "undefined":
        # Truthiness guards: ``if (el) { … use … }`` / ``assert el`` hold the
        # value; ``if (!el) { return }`` removes the falsy case.
        truthy = re.compile(
            rf"\bif\s*\(\s*{re.escape(var)}\b|\bassert\s+{re.escape(var)}\b"
        )
        falsy = re.compile(rf"\bif\s*\(\s*!\s*{re.escape(var)}\b")
        if any(
            not_reassigned_after(m)
            and _guard_mechanism(body, m, use_pos) in _GUARD_HOLDS_MECHANISMS
            for m in truthy.finditer(body, since, use_pos)
        ):
            return True
        if any(
            not_reassigned_after(m)
            and (
                _guard_mechanism(body, m, use_pos) in _GUARD_NEGATED_MECHANISMS
                or single_statement_early_exit(m)
            )
            for m in falsy.finditer(body, since, use_pos)
        ):
            return True
    return False


def _python_own_source_segment(source: str, func: ast.FunctionDef) -> str | None:
    """Source segment of ``func`` with nested function bodies blanked out.

    Nested ``def`` spans are replaced by whitespace (preserving newlines, so
    byte positions of the surrounding text are unchanged). Regex-based scans
    over the segment — the sentinel detector — otherwise see nested function
    bodies twice: once in the outer unit scan, once in the nested one.
    """
    segment = ast.get_source_segment(source, func)
    if segment is None:
        return None
    nested = [
        node
        for node in ast.walk(func)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not func
    ]
    if not nested:
        return segment
    seg_bytes = segment.encode("utf-8")
    blank = bytearray(seg_bytes)
    func_start_line = func.lineno
    func_start_col = func.col_offset
    for node in nested:
        if node.end_lineno is None or node.end_col_offset is None:
            continue
        # AST positions are 1-based lines plus UTF-8 byte column offsets.
        # Recompute line start offsets within the segment itself: the segment
        # starts at (func.lineno, func.col_offset) of the original source.
        rel = _python_relative_span(
            segment,
            (func_start_line, func_start_col),
            (node.lineno, node.col_offset),
            (node.end_lineno, node.end_col_offset),
        )
        if rel is None:
            continue
        start, end = rel
        for pos in range(start, min(end, len(blank))):
            if blank[pos] != 0x0A:
                blank[pos] = 0x20
    return bytes(blank).decode("utf-8")


def _python_relative_span(
    segment: str,
    func_pos: tuple[int, int],
    start_pos: tuple[int, int],
    end_pos: tuple[int, int],
) -> tuple[int, int] | None:
    """Byte offsets of a node span relative to the segment start.

    ``func_pos``/``start_pos``/``end_pos`` are ``(lineno, col_offset)`` pairs
    in the original source, where the column is a UTF-8 byte offset.
    """
    lines = segment.splitlines(keepends=True)
    # Byte offset of each line start within the segment.
    starts: list[int] = []
    offset = 0
    for line in lines:
        starts.append(offset)
        offset += len(line.encode("utf-8"))
    if not lines:
        return None

    def absolute(pos: tuple[int, int]) -> int | None:
        line, col = pos
        rel_line = line - func_pos[0]
        if line == func_pos[0]:
            # First line of the segment starts at the function's own column,
            # so columns shift by that amount.
            rel_col = col - func_pos[1]
        else:
            rel_col = col
        if rel_line < 0 or rel_line >= len(starts):
            return None
        return starts[rel_line] + rel_col

    start = absolute(start_pos)
    end = absolute(end_pos)
    if start is None or end is None or end < start:
        return None
    return start, end


def _sentinel_index_issues(
    function_name: str, body: str, label: str
) -> list[ForeignSafetyIssue]:
    """Flag sentinel results (``-1``/``undefined``) used as indices or
    dereferenced without a miss check."""
    issues: list[ForeignSafetyIssue] = []
    minus1_assign = _SENTINEL_MINUS1_ASSIGNS.get(label)
    if minus1_assign is not None:
        for match in minus1_assign.finditer(body):
            var = match.group("var")
            unsafe = re.compile(
                rf"\[[^\]\n]*\b{re.escape(var)}\b[^\]\n]*\]"
            )
            for use in unsafe.finditer(body, match.end()):
                if _sentinel_guarded(
                    body, var, use.start(), "minus1", since=match.end()
                ):
                    continue
                issues.append(
                    ForeignSafetyIssue(
                        function_name=function_name,
                        message=(
                            f"{label} function `{function_name}` uses `{var}` "
                            "(from a sentinel-returning search like `indexOf`/"
                            "`strings.Index`/`find`) as an index without a "
                            f"`{var} != -1`-style check — a miss yields `-1`"
                        ),
                        confidence="medium",
                    )
                )
                break
    undefined_assign = _SENTINEL_UNDEFINED_ASSIGNS.get(label)
    if undefined_assign is not None:
        for match in undefined_assign.finditer(body):
            var = match.group("var")
            if match.group("callee") == "get":
                statement_end = body.find(";", match.end())
                statement = body[match.start(): statement_end if statement_end >= 0 else len(body)]
                assertion = re.search(r"\)\s+as\s+([^;\n]+)", statement)
                if assertion is None or re.search(r"\b(?:undefined|null)\b", assertion.group(1)):
                    continue
            unsafe = re.compile(
                rf"\b{re.escape(var)}\s*\.|\b{re.escape(var)}\s*\["
                rf"|\b{re.escape(var)}\s*[+\-*/%]"
            )
            for use in unsafe.finditer(body, match.end()):
                if match.group("callee") == "get" and re.search(
                    rf"(?<![\w$.]){re.escape(var)}\s*(?<![=!<>])=(?![=>])",
                    body[match.end(): use.start()],
                ):
                    continue
                if _sentinel_guarded(
                    body, var, use.start(), "undefined", since=match.end()
                ):
                    continue
                if match.group("callee") == "get":
                    detail = (
                        f"`{var}` (from a type-asserted `Map.get(...)`) without an "
                        "`undefined`/`null` check — the assertion hides a missing-key "
                        "`undefined`"
                    )
                else:
                    detail = (
                        f"`{var}` (from `.find(...)`) without an "
                        "`undefined`/`null` check — `find` returns "
                        "`undefined` when no element matches"
                    )
                issues.append(
                    ForeignSafetyIssue(
                        function_name=function_name,
                        message=f"{label} function `{function_name}` uses " + detail,
                        confidence="medium",
                    )
                )
                break
    nested = _SENTINEL_NESTED_INDEX_RES.get(label)
    if nested is not None:
        for match in nested.finditer(body):
            proven_index = re.match(
                r"\[\s*(?P<array>[A-Za-z_]\w*)\.(?:indexOf|lastIndexOf)\s*\(\s*(?P<var>[A-Za-z_]\w*)\s*\)",
                body[match.start() : match.start() + 200],
            )
            if proven_index is not None and label == "TypeScript":
                array_name = proven_index.group("array")
                var = proven_index.group("var")
                assignment = re.search(
                    rf"\b(?:let|const|var)\s+{re.escape(var)}\s*=\s*{re.escape(array_name)}\.find\s*\(",
                    body,
                )
                if assignment is not None and _sentinel_guarded(
                    body, var, match.start(), "undefined", since=assignment.end()
                ):
                    intervening = body[assignment.end() : match.start()]
                    array_mutated = re.search(
                        rf"\b{re.escape(array_name)}\s*(?:\.\s*(?:pop|shift|splice)\s*\(|(?<![=!<>])=(?![=>])|\.length\s*(?<![=!<>])=(?![=>])|\[[^\]]+\]\s*(?<![=!<>])=(?![=>]))",
                        intervening,
                    )
                    var_reassigned = re.search(
                        rf"(?<![\w$.]){re.escape(var)}\s*(?<![=!<>])=(?![=>])",
                        intervening,
                    )
                    if array_mutated is None and var_reassigned is None:
                        # ``array.find`` established membership and no mutation
                        # before this use could remove the object.
                        continue
            call = re.search(
                r"\.(?:indexOf|lastIndexOf|findIndex|find)\s*\(|(?:strings|bytes)\.Index\w*",
                match.group(0),
            )
            callee = call.group(0) if call else "search"
            issues.append(
                ForeignSafetyIssue(
                    function_name=function_name,
                    message=(
                        f"{label} function `{function_name}` indexes with the "
                        f"result of `{callee}(…)` inline — a miss yields a "
                        "sentinel (`-1`) used directly as an index"
                    ),
                    confidence="medium",
                )
            )
    return issues


# ``x, _ := f()`` / bare ``f(...)`` where the callee's same-file signature ends
# in ``error`` — the error position is discarded or never bound.
_GO_CALL_ASSIGN_RE = re.compile(
    r"\b(?P<vars>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*:?=\s*"
    r"(?P<call>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\("
)
_GO_BARE_CALL_RE = re.compile(
    r"^\s*(?:go\s+)?(?P<call>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\([^;{}]*\)\s*$"
)


def _go_ignored_error_issues(
    function_name: str, body: str, error_returns: set[str]
) -> list[ForeignSafetyIssue]:
    """Flag Go call sites that drop a callee's trailing ``error`` return."""
    if not error_returns:
        return []
    issues: list[ForeignSafetyIssue] = []
    seen: set[str] = set()
    for match in _GO_CALL_ASSIGN_RE.finditer(body):
        vars_ = [v.strip() for v in match.group("vars").split(",")]
        callee = match.group("call").rsplit(".", 1)[-1]
        if callee not in error_returns or vars_[-1] != "_":
            continue
        key = f"discard:{callee}"
        if key in seen:
            continue
        seen.add(key)
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Go function `{function_name}` discards the error return "
                    f"of `{match.group('call')}` (`{match.group('vars')} := …`) "
                    "— bind it to `err` and check it"
                ),
                confidence="medium",
            )
        )
    # Split on ``;`` too — ``g(); work()`` runs two bare calls on one line.
    for stmt in re.split(r"[;\n]", body):
        match = _GO_BARE_CALL_RE.match(stmt)
        if match is None:
            continue
        callee = match.group("call").rsplit(".", 1)[-1]
        if callee not in error_returns:
            continue
        key = f"bare:{callee}"
        if key in seen:
            continue
        seen.add(key)
        issues.append(
            ForeignSafetyIssue(
                function_name=function_name,
                message=(
                    f"Go function `{function_name}` ignores the error return "
                    f"of `{match.group('call')}` (bare call statement) — "
                    "assign the result and check `err`"
                ),
                confidence="medium",
            )
        )
    return issues


def _issues_for_expression(
    function_name: str,
    expression: str,
    label: str,
    *,
    dereference_values: set[str] | None = None,
    known_constants: dict[str, int] | None = None,
    local_names: set[str] | None = None,
    param_types: dict[str, str] | None = None,
    raw_param_types: dict[str, str] | None = None,
    mapping_names: set[str] | None = None,
    guaranteed_nonzero: set[str] | None = None,
    parallel_slicing: set[tuple[str, str]] | None = None,
    guarded_indices: set[str] | None = None,
    lower_guarded_indices: set[str] | None = None,
    upper_guarded_indices: set[tuple[str, str]] | None = None,
    guarded_index_pairs: set[tuple[str, str]] | None = None,
    float_variables: set[str] | None = None,
    unsigned_locals: set[str] | None = None,
    known_strings: set[str] | None = None,
    known_array_keys: dict[str, set[str]] | None = None,
    known_types: set[str] | None = None,
    float_arrays: set[str] | None = None,
    solidity_default_checks: bool = False,
    source: str = "",
    params_text: str = "",
) -> list[ForeignSafetyIssue]:
    known_constants = known_constants or {}
    guaranteed_nonzero = _guaranteed_nonzero_in_expression(expression) | (guaranteed_nonzero or set())
    if label == "Go":
        float_variables = (float_variables or set()) | _go_float_casts(expression)
    ts_language = _LABEL_TO_TS_LANGUAGE.get(label)
    findings = (
        tree_sitter_extract.analyze_expression(expression, ts_language)
        if ts_language is not None
        else None
    )
    if findings is not None:
        issues = _issues_from_findings(
            function_name,
            expression,
            findings,
            label,
            dereference_values=dereference_values,
            known_constants=known_constants,
            guaranteed_nonzero=guaranteed_nonzero,
            local_names=local_names,
            param_types=param_types,
            mapping_names=mapping_names,
            parallel_slicing=parallel_slicing,
            guarded_indices=guarded_indices,
            lower_guarded_indices=lower_guarded_indices,
            upper_guarded_indices=upper_guarded_indices,
            float_variables=float_variables,
            unsigned_locals=unsigned_locals,
            known_strings=known_strings,
            known_array_keys=known_array_keys,
            known_types=known_types,
            float_arrays=float_arrays,
            solidity_default_checks=solidity_default_checks,
            source=source,
            params_text=params_text,
        )
        issues.extend(
            _narrowing_cast_issues(
                function_name,
                expression,
                label,
                known_constants=known_constants,
                param_types=param_types,
                raw_param_types=raw_param_types,
                local_names=local_names,
            )
        )
        issues.extend(
            _unsigned_subtraction_issues(
                function_name,
                expression,
                label,
                known_constants=known_constants,
                unsigned_locals=unsigned_locals,
                param_types=param_types,
                raw_param_types=raw_param_types,
                local_names=local_names,
                solidity_default_checks=solidity_default_checks,
            )
        )
        issues.extend(
            _shift_amount_issues(
                function_name,
                expression,
                label,
                known_constants=known_constants,
                param_types=param_types,
                raw_param_types=raw_param_types,
                local_names=local_names,
            )
        )
        return issues
    # tree-sitter unavailable / unparseable: fall back to the regex heuristics.
    if label in {"Go", "Rust"}:
        expression = _strip_go_rust_literals_and_comments(expression)
    issues: list[ForeignSafetyIssue] = []
    if label not in {"TypeScript", "JavaScript"}:
        index_pattern = (
            # Python containers may be attribute paths (``self.cache[key]``);
            # the dotted shape is needed so exact lexical-path guard matching
            # can compare like with like. Other languages keep the bare-name
            # container pattern.
            r"\b(?P<container>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*\[\s*(?P<index>[A-Za-z_][A-Za-z0-9_]*)\s*\](?!\s*[\w{])"
            if label == "Python"
            else r"\b(?P<container>[A-Za-z_][A-Za-z0-9_]*)\s*\[\s*(?P<index>[A-Za-z_][A-Za-z0-9_]*)\s*\](?!\s*[\w{])"
        )
        for match in re.finditer(
            index_pattern,
            expression,
        ):
            container = match.group("container")
            index = match.group("index")
            if container == "map":
                # ``map[K]V{...}`` is a Go map type/composite literal, not an index.
                continue
            if label == "Python" and guarded_index_pairs and (container, index) in guarded_index_pairs:
                continue
            if mapping_names and container in mapping_names:
                # Solidity / Rust mappings have no bounds; missing keys return zero.
                continue
            issue = _index_safety_issue(
                function_name,
                container,
                index,
                label,
                known_constants,
                param_types=param_types,
                mapping_names=mapping_names,
                parallel_slicing=parallel_slicing,
                guarded_indices=guarded_indices,
                lower_guarded_indices=lower_guarded_indices,
                upper_guarded_indices=upper_guarded_indices,
                known_array_keys=known_array_keys,
                known_types=known_types,
            )
            if issue is not None:
                issues.append(issue)
    if label == "Go":
        for value in _go_nil_dereference_values(expression, dereference_values):
            issues.append(_go_nil_safety_issue(function_name, value, label))
    elif label == "TypeScript":
        # null/undefined dereference is a JS/TS concept. Solidity value types
        # (`bytes`/`string`/structs) and Rust references are never null, so
        # emitting a "non-null contract" for them is a false positive (#295).
        typeof_guarded = _ts_typeof_guarded_values(expression)
        for match in re.finditer(
            r"\b(?P<value>[A-Za-z_][A-Za-z0-9_]*)!?\.(?:length|len|is_empty)\b",
            expression,
        ):
            value = match.group("value")
            if value in typeof_guarded:
                continue
            if dereference_values is not None and value not in dereference_values:
                continue
            issues.append(_null_safety_issue(function_name, value, label))
    if label not in {"TypeScript", "JavaScript"}:
        # Python floor division ``//`` carries the exact same zero-division
        # contract as ``/`` and ``%``. It is matched first so the operator
        # alternation cannot split the token into a plain ``/`` match, and it
        # is enabled for Python only: in Go/Rust ``//`` is a comment token
        # (stripped before this point) and Solidity uses it the same way.
        division_op_pattern = r"//|%|/" if label == "Python" else r"/|%"
        for match in re.finditer(
            r"\b(?P<left>[A-Za-z_][A-Za-z0-9_]*)\s*(?P<op>" + division_op_pattern + r")\s*(?P<right>[A-Za-z_][A-Za-z0-9_]*(?:\s*\([^)]*\))?(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[^\]]*\])*)",
            expression,
        ):
            # Solidity >=0.8 reverts on division/modulo by zero by default.
            if label == "Solidity" and solidity_default_checks:
                continue
            if _is_divroundup_expression(expression, match.group("right")):
                continue
            issue = _division_safety_issue(
                function_name,
                match.group("right"),
                label,
                known_constants,
                guaranteed_nonzero,
                float_variables,
                float_arrays,
            )
            if issue is not None:
                issues.append(issue)
    if label in {"Go", "Rust"}:
        for left, right in _addition_pairs_regex(expression):
            if known_strings and (left in known_strings or right in known_strings):
                continue
            issue = _i64_overflow_safety_issue(
                function_name,
                left,
                right,
                label,
                expression,
                local_names=local_names,
                known_constants=known_constants,
                unsigned_locals=unsigned_locals,
                source=source,
                params_text=params_text,
            )
            if issue is not None:
                issues.append(issue)
    if label == "Solidity":
        for left, right in _addition_pairs_regex(expression):
            issues.append(_solidity_overflow_safety_issue(function_name, left, right, label))
    issues.extend(
        _narrowing_cast_issues(
            function_name,
            expression,
            label,
            known_constants=known_constants,
            param_types=param_types,
            raw_param_types=raw_param_types,
            local_names=local_names,
        )
    )
    issues.extend(
        _unsigned_subtraction_issues(
            function_name,
            expression,
            label,
            known_constants=known_constants,
            unsigned_locals=unsigned_locals,
            param_types=param_types,
            raw_param_types=raw_param_types,
            local_names=local_names,
            solidity_default_checks=solidity_default_checks,
        )
    )
    issues.extend(
        _shift_amount_issues(
            function_name,
            expression,
            label,
            known_constants=known_constants,
            param_types=param_types,
            raw_param_types=raw_param_types,
            local_names=local_names,
        )
    )
    return issues


def _issues_from_findings(
    function_name: str,
    expression: str,
    findings: tree_sitter_extract.ExpressionSafety,
    label: str,
    *,
    dereference_values: set[str] | None,
    known_constants: dict[str, int],
    guaranteed_nonzero: set[str] | None = None,
    local_names: set[str] | None = None,
    float_variables: set[str] | None = None,
    unsigned_locals: set[str] | None = None,
    param_types: dict[str, str] | None = None,
    mapping_names: set[str] | None = None,
    parallel_slicing: set[tuple[str, str]] | None = None,
    guarded_indices: set[str] | None = None,
    lower_guarded_indices: set[str] | None = None,
    upper_guarded_indices: set[tuple[str, str]] | None = None,
    known_strings: set[str] | None = None,
    known_array_keys: dict[str, set[str]] | None = None,
    known_types: set[str] | None = None,
    float_arrays: set[str] | None = None,
    solidity_default_checks: bool = False,
    source: str = "",
    params_text: str = "",
) -> list[ForeignSafetyIssue]:
    """Build safety issues from syntax-tree findings.

    Emits issues in the same category order as the regex path (index, then
    nil/null, then division, then overflow) and reuses the shared issue
    builders so messages, counterexamples and required contracts are identical.
    """
    issues: list[ForeignSafetyIssue] = []
    float_divisors = float_variables or set()
    if label not in {"TypeScript", "JavaScript"}:
        for container, index in findings.index_accesses:
            issue = _index_safety_issue(
                function_name,
                container,
                index,
                label,
                known_constants,
                param_types=param_types,
                mapping_names=mapping_names,
                parallel_slicing=parallel_slicing,
                guarded_indices=guarded_indices,
                lower_guarded_indices=lower_guarded_indices,
                upper_guarded_indices=upper_guarded_indices,
                known_array_keys=known_array_keys,
                known_types=known_types,
            )
            if issue is not None:
                issues.append(issue)
    if label == "Go":
        for value in _go_nil_dereference_values(expression, dereference_values):
            issues.append(_go_nil_safety_issue(function_name, value, label))
    elif label == "TypeScript":
        typeof_guarded = _ts_typeof_guarded_values(expression)
        for value in findings.length_access_values:
            if value in typeof_guarded:
                continue
            if dereference_values is not None and value not in dereference_values:
                continue
            issues.append(_null_safety_issue(function_name, value, label))
    if label not in {"TypeScript", "JavaScript"}:
        for divisor in findings.divisors:
            if divisor in float_divisors:
                continue
            # Solidity >=0.8 reverts on division/modulo by zero by default.
            if label == "Solidity" and solidity_default_checks:
                continue
            if _is_divroundup_expression(expression, divisor):
                continue
            issue = _division_safety_issue(
                function_name, divisor, label, known_constants, guaranteed_nonzero, float_variables, float_arrays
            )
            if issue is not None:
                issues.append(issue)
    if label in {"Go", "Rust"}:
        for left, right in findings.additions:
            if known_strings and (left in known_strings or right in known_strings):
                continue
            issue = _i64_overflow_safety_issue(
                function_name,
                left,
                right,
                label,
                expression,
                local_names=local_names,
                known_constants=known_constants,
                unsigned_locals=unsigned_locals,
                source=source,
                params_text=params_text,
            )
            if issue is not None:
                issues.append(issue)
    if label == "Solidity":
        for left, right in findings.additions:
            issues.append(_solidity_overflow_safety_issue(function_name, left, right, label))
    return issues

def _filter_covered_safety_issues(
    issues: list[ForeignSafetyIssue],
    specs: list[ForeignCodeSpec],
) -> list[ForeignSafetyIssue]:
    contract_by_function = {
        spec.function_name: _normalize_contract_text(" && ".join(spec.preconditions))
        for spec in specs
    }
    return [
        issue
        for issue in issues
        if not _contracts_cover_issue(
            contract_by_function.get(issue.function_name, ""),
            issue.required_contracts,
        )
    ]

def _contracts_cover_issue(contract_text: str, required_contracts: tuple[str, ...]) -> bool:
    if not required_contracts:
        return False
    normalized_required = tuple(
        _normalize_contract_text(requirement) for requirement in required_contracts
    )
    if any("!=null" in requirement for requirement in normalized_required):
        symbol = normalized_required[0].split("!=", 1)[0]
        return (
            f"{symbol}!=null" in contract_text
            or (
                f"{symbol}!==null" in contract_text
                and f"{symbol}!==undefined" in contract_text
            )
            or (
                f"{symbol}!=null" in contract_text
                and f"{symbol}!=undefined" in contract_text
            )
        )
    if any("!=nil" in requirement for requirement in normalized_required):
        symbol = normalized_required[0].split("!=", 1)[0]
        return f"{symbol}!=nil" in contract_text
    return all(requirement in contract_text for requirement in normalized_required)

def _normalize_contract_text(text: str) -> str:
    return re.sub(r"\s+", "", text.lower()).replace("&&", "and")

def _go_nil_dereference_values(
    expression: str,
    eligible_values: set[str] | None = None,
) -> list[str]:
    findings = tree_sitter_extract.analyze_expression(expression, "go")
    if findings is not None:
        # Pointer derefs (``*value``) then selector receivers (``value.``),
        # matching the legacy scan order.
        candidates = [*findings.pointer_deref_values, *findings.member_access_values]
    else:
        candidates = _go_nil_dereference_values_regex(expression)
    return _dedupe_strings(
        [
            _safe_identifier(value)
            for value in candidates
            if eligible_values is None or _safe_identifier(value) in eligible_values
        ]
    )


def _go_nil_dereference_values_regex(expression: str) -> list[str]:
    values: list[str] = []
    for match in re.finditer(r"\*\s*(?P<value>[A-Za-z_][A-Za-z0-9_]*)", expression):
        values.append(match.group("value"))
    for match in re.finditer(
        r"\b(?P<value>[A-Za-z_][A-Za-z0-9_]*)\s*\.",
        expression,
    ):
        values.append(match.group("value"))
    return values

def _z3_index_counterexample(
    index_name: str,
    length_name: str,
    known_index: int | None = None,
    is_unsigned: bool = False,
    known_length: int | None = None,
    python_negative_indexing: bool = False,
    lower_bounded: bool = False,
    upper_bounded: bool = False,
) -> dict[str, int] | None:
    """Counterexample for an unbounded index access, or ``None`` if provably safe.

    When ``known_index`` is given (a declared ``constant``/``immutable`` value),
    the index is pinned to that value so Z3 can't invent an impossible negative
    index (#296); the remaining, still-real concern is the upper bound
    (``index >= length``), so a shorter container is a genuine counterexample.

    For unsigned indices (``uint64`` etc.) the lower-bound concern is impossible,
    so only the upper bound is checked.
    """
    index = z3.Int(index_name)
    length = z3.Int(length_name)
    solver = z3.Solver()
    solver.add(length >= 0)
    if lower_bounded:
        solver.add(index >= 0)
    if upper_bounded:
        solver.add(index < length)
    if is_unsigned:
        solver.add(index >= 0, index >= length)
    elif python_negative_indexing:
        # Python sequence indexing accepts negative values down to
        # ``-len(seq)``. The remaining defect shapes are exactly the ones that
        # must stay visible: an empty container (length zero makes every index
        # invalid) and an index below the negative bound.
        solver.add(z3.Or(index < -length, index >= length))
    else:
        solver.add(z3.Or(index < 0, index >= length))
    if known_index is not None:
        solver.add(index == known_index)
    if known_length is not None:
        # Fixed-size containers (Solidity ``uint256[N]``, Go ``[N]T``) pin the
        # length so a constant index inside it is provably safe.
        solver.add(length == known_length)
    if solver.check() == z3.sat:
        model = solver.model()
        return {
            index_name: model.eval(index, model_completion=True).as_long(),
            length_name: model.eval(length, model_completion=True).as_long(),
        }
    return None

def _z3_i64_overflow_counterexample(left_name: str, right_name: str) -> dict[str, int]:
    left = z3.Int(left_name)
    right = z3.Int(right_name)
    solver = z3.Solver()
    max_i64 = 9_223_372_036_854_775_807
    min_i64 = -9_223_372_036_854_775_808
    solver.add(left >= min_i64, left <= max_i64, right >= min_i64, right <= max_i64)
    solver.add(z3.Or(left + right > max_i64, left + right < min_i64))
    if solver.check() == z3.sat:
        model = solver.model()
        return {
            left_name: model.eval(left, model_completion=True).as_long(),
            right_name: model.eval(right, model_completion=True).as_long(),
        }
    return {left_name: max_i64, right_name: 1}

def _z3_solidity_overflow_counterexample(left_name: str, right_name: str) -> dict[str, int]:
    left = z3.Int(left_name)
    right = z3.Int(right_name)
    solver = z3.Solver()
    solver.add(
        left >= 0,
        left <= SOLIDITY_UINT256_MAX,
        right >= 0,
        right <= SOLIDITY_UINT256_MAX,
    )
    solver.add(left + right > SOLIDITY_UINT256_MAX)
    if solver.check() == z3.sat:
        model = solver.model()
        return {
            left_name: model.eval(left, model_completion=True).as_long(),
            right_name: model.eval(right, model_completion=True).as_long(),
        }
    return {left_name: SOLIDITY_UINT256_MAX, right_name: 1}

def _solidity_function_blocks(source: str) -> list[tuple[str, str]]:
    ts_blocks = tree_sitter_extract.function_blocks(source, "solidity", _safe_identifier)
    if ts_blocks is not None:
        return ts_blocks
    blocks: list[tuple[str, str]] = []
    for match in _SOLIDITY_FUNCTION_PATTERN.finditer(source):
        body = _balanced_brace_body(source, match.end() - 1)
        blocks.append((_safe_identifier(match.group("name")), body))
    return blocks

def _solidity_function_blocks_with_attrs(source: str) -> list[tuple[str, str, str, str]]:
    functions = tree_sitter_extract.extract_contract_functions(
        source, "solidity", _safe_identifier
    )
    if functions is not None:
        return [
            (fn.name, fn.attrs_text, fn.body, fn.params_text)
            for fn in functions
            if fn.has_body
        ]
    # Regex fallback when tree-sitter / the grammar is unavailable.
    blocks: list[tuple[str, str, str]] = []
    for match in _SOLIDITY_FUNCTION_PATTERN.finditer(source):
        body = _balanced_brace_body(source, match.end() - 1)
        blocks.append(
            (
                _safe_identifier(match.group("name")),
                match.group("attrs") or "",
                body,
                match.group("params") or "",
            )
        )
    return blocks

def _is_solidity_mock_source(source: str) -> bool:
    """Return True when every contract in the source is a mock contract.

    OpenZeppelin-style test mocks (``contracts/mocks/**``) are intentionally
    permissionless and may use save/call/restore patterns that look like
    reentrancy violations; treat them as test-only artifacts.
    """
    contract_names = re.findall(r"\b(?:abstract\s+)?contract\s+([A-Za-z_]\w*)", source)
    return bool(contract_names) and all("Mock" in name for name in contract_names)



def _solidity_node_text(source: str, node) -> str:
    if node is None:
        return ""
    return source.encode()[node.start_byte:node.end_byte].decode(errors="replace")


def _solidity_unwrap_expression(node):
    while node is not None and node.type == "expression" and len(node.children) == 1:
        node = node.children[0]
    return node


def _solidity_parameter_type(source: str, node) -> str:
    return _solidity_node_text(source, node.child_by_field_name("type")).strip()


def _solidity_shadowed_variable_names(source: str, function_node) -> set[str]:
    """Local parameter/variable names that conservatively shadow state variables."""
    names: set[str] = set()
    stack = [function_node]
    while stack:
        node = stack.pop()
        if node.type in {"parameter", "variable_declaration"}:
            name = _solidity_node_text(source, node.child_by_field_name("name"))
            if name:
                names.add(name)
        stack.extend(node.children)
    return names


def _solidity_bool_transfer_interfaces(source: str, root) -> set[str]:
    """Same-file interfaces whose direct ``transfer`` signature returns bool."""
    interfaces: set[str] = set()
    for node in root.children:
        if node.type != "interface_declaration":
            continue
        interface_name = _solidity_node_text(source, node.child_by_field_name("name"))
        body = node.child_by_field_name("body")
        for child in (body.children if body is not None else []):
            if child.type != "function_definition":
                continue
            if _solidity_node_text(source, child.child_by_field_name("name")) != "transfer":
                continue
            params = [c for c in child.children if c.type == "parameter"]
            returns = child.child_by_field_name("return_type")
            return_params = [c for c in (returns.children if returns is not None else []) if c.type == "parameter"]
            if (
                len(params) == 2
                and len(return_params) == 1
                and _solidity_parameter_type(source, return_params[0]) == "bool"
            ):
                interfaces.add(interface_name)
    return interfaces


def _solidity_unchecked_call_issues(source: str) -> list[ForeignSafetyIssue]:
    """Detect only direct unchecked low-level value calls and bool token transfers."""
    parser = tree_sitter_extract._get_parser("solidity")
    if parser is None:
        return []
    root = parser.parse(source.encode()).root_node
    bool_transfer_interfaces = _solidity_bool_transfer_interfaces(source, root)
    issues: list[ForeignSafetyIssue] = []

    def contract_issues(contract) -> None:
        body = contract.child_by_field_name("body")
        if body is None:
            return
        state_types: dict[str, str] = {}
        for child in body.children:
            if child.type != "state_variable_declaration":
                continue
            name_node = child.child_by_field_name("name")
            type_node = child.child_by_field_name("type")
            if name_node is not None and type_node is not None:
                state_types[_solidity_node_text(source, name_node)] = _solidity_node_text(source, type_node).strip()

        def walk(node, function_name: str, shadowed_names: set[str]) -> None:
            if node.type == "expression_statement":
                expression = next((c for c in node.children if c.type == "expression"), None)
                call = _solidity_unwrap_expression(expression)
                if call is not None and call.type == "call_expression":
                    function_expr = _solidity_unwrap_expression(call.child_by_field_name("function"))
                    kind = None
                    if function_expr is not None and function_expr.type == "struct_expression":
                        assignments = [c for c in function_expr.children if c.type == "struct_field_assignment"]
                        has_value = any(
                            _solidity_node_text(source, assignment).split(":", 1)[0].strip() == "value"
                            for assignment in assignments
                        )
                        member = _solidity_unwrap_expression(function_expr.child_by_field_name("type"))
                        receiver = (
                            _solidity_unwrap_expression(member.child_by_field_name("object"))
                            if member is not None
                            else None
                        )
                        if (
                            has_value
                            and member is not None
                            and member.type == "member_expression"
                            and _solidity_node_text(source, member.child_by_field_name("property")) == "call"
                            and receiver is not None
                            and receiver.type == "payable_conversion_expression"
                        ):
                            kind = "low-level-value-call"
                    elif (
                        function_expr is not None
                        and function_expr.type == "member_expression"
                        and _solidity_node_text(source, function_expr.child_by_field_name("property")) == "transfer"
                    ):
                        receiver = _solidity_unwrap_expression(function_expr.child_by_field_name("object"))
                        arguments = [c for c in call.children if c.type == "call_argument"]
                        if receiver is not None and receiver.type == "identifier" and len(arguments) == 2:
                            receiver_name = _solidity_node_text(source, receiver)
                            receiver_type = None if receiver_name in shadowed_names else state_types.get(receiver_name)
                            if receiver_type in bool_transfer_interfaces:
                                kind = "bool-token-transfer"
                    if kind is not None:
                        if kind == "low-level-value-call":
                            detail = "discards the success flag of a low-level value call"
                        else:
                            detail = "discards the boolean return of an ERC20-like token transfer"
                        issues.append(ForeignSafetyIssue(
                            function_name=function_name,
                            message=f"Solidity function `{function_name}` {detail} at line {node.start_point[0] + 1}",
                            line=node.start_point[0] + 1,
                        ))
            for child in node.children:
                walk(child, function_name, shadowed_names)

        for child in body.children:
            if child.type in {"function_definition", "constructor_definition"}:
                walk(
                    child,
                    _solidity_node_text(source, child.child_by_field_name("name")) or "constructor",
                    _solidity_shadowed_variable_names(source, child),
                )

    for node in root.children:
        if node.type == "contract_declaration":
            contract_issues(node)
    return issues


def _solidity_integer_state_variables(source: str, contract_node) -> set[str]:
    body = contract_node.child_by_field_name("body")
    names: set[str] = set()
    for child in (body.children if body is not None else []):
        if child.type != "state_variable_declaration":
            continue
        type_node = child.child_by_field_name("type")
        name_node = child.child_by_field_name("name")
        type_text = _solidity_node_text(source, type_node).strip()
        if not re.fullmatch(r"u?int(?:\d+)?", type_text):
            continue
        if any(grandchild.type in {"constant", "immutable"} for grandchild in child.children):
            continue
        name = _solidity_node_text(source, name_node)
        if name:
            names.add(name)
    return names


def _solidity_local_names(params: str, body: str) -> set[str]:
    names = {
        match.group(1)
        for match in re.finditer(r"([A-Za-z_]\w*)\s*(?:,|\)|$)", params)
    }
    names.update(
        match.group(1)
        for match in re.finditer(
            r"\b(?:u?int(?:\d+)?|address|bool|bytes(?:\d+)?|string)\s+(?:memory\s+|calldata\s+|storage\s+)?([A-Za-z_]\w*)\s*(?==|;)",
            body,
        )
    )
    return names


def _solidity_zero_guarded_before(body: str, denominator: str, position: int) -> bool:
    prefix = body[:position]
    escaped = re.escape(denominator)
    comparison = re.compile(rf"\b(?:{escaped}\s*(?:!=|>)\s*0\b|0\s*<\s*{escaped}\b)")
    positive_guard = False
    for call in re.finditer(r"\b(?:require|assert)\s*\(", prefix):
        depth = 1
        quote: str | None = None
        escaped = False
        index = call.end()
        end = -1
        while index < len(prefix):
            char = prefix[index]
            if quote is not None:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
            elif char in {'"', "'"}:
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = index
                    break
            index += 1
        if end < 0:
            continue
        args = prefix[call.end() : end]
        sanitized: list[str] = []
        arg_quote: str | None = None
        arg_escaped = False
        for char in args:
            if arg_quote is not None:
                sanitized.append(" ")
                if arg_escaped:
                    arg_escaped = False
                elif char == "\\":
                    arg_escaped = True
                elif char == arg_quote:
                    arg_quote = None
            elif char in {'"', "'"}:
                arg_quote = char
                sanitized.append(" ")
            else:
                sanitized.append(char)
        args = "".join(sanitized)
        if comparison.search(args) and "||" not in args:
            positive_guard = True
            break
    zero_branch_guard = re.compile(
        rf"\bif\s*\([^;{{}}]*\b{escaped}\s*==\s*0\b[^;{{}}]*\)\s*(?:\{{\s*)?(?:return|revert)\b",
        re.DOTALL,
    )
    return positive_guard or zero_branch_guard.search(prefix) is not None


def _solidity_state_division_issues(source: str) -> list[ForeignSafetyIssue]:
    parser = tree_sitter_extract._get_parser("solidity")
    if parser is None:
        return []
    root = parser.parse(source.encode()).root_node
    issues: list[ForeignSafetyIssue] = []
    for contract in [node for node in root.children if node.type == "contract_declaration"]:
        state_names = _solidity_integer_state_variables(source, contract)
        if not state_names:
            continue
        contract_source = _solidity_node_text(source, contract)
        for function_name, _attrs, body, params in _solidity_function_blocks_with_attrs(contract_source):
            clean_body = _strip_go_rust_literals_and_comments(body)
            local_names = _solidity_local_names(params, clean_body)
            reported: set[str] = set()
            for denominator in sorted(state_names - local_names):
                if denominator in reported:
                    continue
                division = re.search(
                    rf"(?:/|%)\s*(?:\(\s*(?<![A-Za-z0-9_.$]){re.escape(denominator)}(?![A-Za-z0-9_$])\s*\)|(?<![A-Za-z0-9_.$]){re.escape(denominator)}(?![A-Za-z0-9_$]))",
                    clean_body,
                )
                if division is None or _solidity_zero_guarded_before(clean_body, denominator, division.start()):
                    continue
                issues.append(
                    ForeignSafetyIssue(
                        function_name=function_name,
                        message=(
                            f"Solidity function `{function_name}` can divide or modulo by mutable state variable "
                            f"`{denominator}` without an enforced non-zero guard"
                        ),
                        confidence="medium",
                    )
                )
                reported.add(denominator)
    return issues


def _detect_solidity_contract_issues(
    source: str, source_file: str | None = None
) -> list[ForeignSafetyIssue]:
    if source_file and ("/mocks/" in source_file or "\\mocks\\" in source_file):
        return []
    if _is_solidity_mock_source(source):
        return []
    issues: list[ForeignSafetyIssue] = []
    for name, attrs, body, params in _solidity_function_blocks_with_attrs(source):
        if _solidity_function_is_mutating_external(attrs, body, params):
            maybe_cei_issue = _solidity_cei_issue(name, attrs, body)
            if maybe_cei_issue is not None:
                issues.append(maybe_cei_issue)
            has_tx_origin_guard = _solidity_function_has_tx_origin_guard(
                _strip_go_rust_literals_and_comments(body, single_quoted_strings=True)
            )
            if (
                _solidity_function_is_externally_callable(attrs)
                and has_tx_origin_guard
            ):
                issues.append(
                    ForeignSafetyIssue(
                        function_name=name,
                        message=(
                            f"Solidity function `{name}` authorizes with `tx.origin`; "
                            "use `msg.sender` because `tx.origin` authentication is exploitable through intermediary contracts"
                        ),
                        confidence="medium",
                    )
                )
            if (
                _solidity_function_is_externally_callable(attrs)
                and not has_tx_origin_guard
                and not _solidity_function_has_access_guard(attrs, body)
                and not _solidity_function_is_caller_scoped(body)
                and not _solidity_function_is_protocol_settlement(params, body)
            ):
                issues.append(
                    ForeignSafetyIssue(
                        function_name=name,
                        message=(
                            f"Solidity function `{name}` is an externally callable "
                            "state-mutating function with no access-control guard "
                            "(no `onlyOwner`-style modifier or `require(msg.sender == ...)`); "
                            "confirm this is intentionally permissionless"
                        ),
                        confidence="medium",
                    )
                )
    issues.extend(_solidity_unchecked_call_issues(source))
    issues.extend(_solidity_insecure_randomness_issues(source))
    issues.extend(_solidity_state_division_issues(source))
    return issues

def _solidity_function_is_externally_callable(attrs: str) -> bool:
    return bool(re.search(r"\b(?:public|external)\b", attrs))

def _solidity_function_is_mutating_external(attrs: str, body: str, params: str = "") -> bool:
    return _solidity_function_has_storage_write(body, params) or _solidity_function_has_external_call(body)

def _solidity_function_has_external_call(body: str) -> bool:
    return any(pattern.search(body) for pattern in _SOLIDITY_EXTERNAL_CALL_PATTERNS)

def _solidity_function_has_storage_write(body: str, params: str = "") -> bool:
    parameter_names = _solidity_param_names(params)
    storage_parameter_names = {
        re.search(r"([A-Za-z_]\w*)\s*$", part.strip()).group(1)
        for part in params.split(",")
        if re.search(r"\bstorage\b", part) and re.search(r"([A-Za-z_]\w*)\s*$", part.strip())
    }
    return _solidity_first_storage_write(body, parameter_names=parameter_names - storage_parameter_names) is not None

def _solidity_function_has_tx_origin_guard(body: str) -> bool:
    return any(pattern.search(body) for pattern in _SOLIDITY_TX_ORIGIN_GUARD_PATTERNS)


def _solidity_function_has_access_guard(attrs: str, body: str) -> bool:
    if _SOLIDITY_ACCESS_MODIFIER_PATTERN.search(attrs):
        return True
    return any(pattern.search(body) for pattern in _SOLIDITY_ACCESS_GUARD_PATTERNS)

# A function that acts on the caller's own entry, address or payment is
# meant to be callable by anyone: `balances[msg.sender]`,
# `allowance[from][msg.sender]`, `_move(msg.sender, ...)`, `msg.value`.
# `emit` arguments are left out, since logging the caller scopes nothing.
_SOLIDITY_CALLER_SCOPED_PATTERN = re.compile(
    r"\[\s*msg\.sender\s*\]"
    r"|,\s*msg\.sender\s*[,)]"
    r"|(?<!payable)\(\s*msg\.sender\s*[,)]"
    r"|\bmsg\.value\b"
)
_SOLIDITY_EMIT_STATEMENT = re.compile(r"\bemit\b[^;]*;")


# A write to an owner/admin/role slot changes who controls the contract, so
# a caller-scoped access elsewhere in the function does not excuse it.
_SOLIDITY_PRIVILEGED_WRITE = re.compile(
    r"\b_?(?:owner|admin|governance|governor|operator|minter|pauser|implementation)\w*\s*=(?!=)"
    r"|\b_?(?:transferOwnership|setOwner|grantRole|revokeRole|setAdmin|upgradeTo)\w*\s*\(",
    re.IGNORECASE,
)


_SOLIDITY_LOCAL_DECLARATION = re.compile(
    r"\b(?:address|bool|string|bytes\d*|u?int\d*)(?:\s+(?:payable|memory|storage|calldata))*\s+(\w+)\s*[=;]"
)


_SOLIDITY_CALLER_ALIAS_DECLARATION = re.compile(
    r"\b(?:address(?:\s+payable)?|u?int\d*)(?:\s+(?:memory|storage|calldata))*\s+"
    r"(?P<name>[A-Za-z_]\w*)\s*=\s*(?:payable\s*\(\s*)?msg\.sender\s*\)?\s*;"
)


def _solidity_caller_scoped_access(body: str) -> bool:
    if _SOLIDITY_CALLER_SCOPED_PATTERN.search(body):
        return True
    for declaration in _SOLIDITY_CALLER_ALIAS_DECLARATION.finditer(body):
        caller = re.escape(declaration.group("name"))
        use_pattern = re.compile(
            rf"\[\s*{caller}\s*\]"
            rf"|,\s*{caller}\s*[,)]"
            rf"|\(\s*{caller}\s*[,)]"
        )
        reassignment = re.compile(
            rf"(?<![\w$.]){caller}\s*(?<![=!<>])=(?![=])"
        )
        for use in use_pattern.finditer(body, declaration.end()):
            if reassignment.search(body, declaration.end(), use.start()) is None:
                return True
    return False


def _solidity_function_is_protocol_settlement(params: str, body: str) -> bool:
    """Whether a parameterless function settles value to protocol state.

    Auction finalization, bonus draws and similar entry points are often
    intentionally permissionless: the caller cannot choose the beneficiary
    or amount because both are fixed by prior protocol state. They still
    need reentrancy and CEI scrutiny, but missing access control is not by
    itself useful evidence. A caller-paid function or one with caller-chosen
    parameters does not qualify.
    """
    if params.strip() or _SOLIDITY_PRIVILEGED_WRITE.search(body):
        return False
    if re.search(r"\bmsg\.sender\s*\.\s*(?:call|transfer|send)\b", body):
        return False
    value_call = re.search(
        r"\b(?P<recipient>[A-Za-z_]\w*(?:\[[^\]]+\])?(?:\.[A-Za-z_]\w*)?)\s*\.\s*(?:call\s*\{[^}]*value\s*:|transfer\s*\(|send\s*\()",
        body,
    )
    if value_call is None:
        return False
    recipient_base = re.match(r"[A-Za-z_]\w*", value_call.group("recipient"))
    if recipient_base and re.search(
        rf"\b{re.escape(recipient_base.group(0))}\s*(?<![=!<>])=(?![=])[^;]*\bmsg\.sender\b",
        body,
    ):
        return False
    return True


def _solidity_function_is_caller_scoped(body: str) -> bool:
    # Braces and apparent statements inside strings and comments are masked first
    # so they neither count as blocks nor look like ``emit`` statements.
    masked = _strip_go_rust_literals_and_comments(body, single_quoted_strings=True)
    masked = _SOLIDITY_EMIT_STATEMENT.sub("", masked)
    # Solidity also quotes strings with ``'``; the Go/Rust masker only knows char literals.
    masked = re.sub(r"'(?:\\.|[^'\\\n])*'", lambda q: " " * len(q.group(0)), masked)
    depth = [0]
    for ch in masked:
        depth.append(depth[-1] + (ch == "{") - (ch == "}"))
    declarations = [(d.start(), d.group(1)) for d in _SOLIDITY_LOCAL_DECLARATION.finditer(masked)]

    def declared_local(name: str, use: int) -> bool:
        # The declaration's block must still be open at the use.
        return any(
            local == name and pos < use and min(depth[pos : use + 1]) >= depth[pos]
            for pos, local in declarations
        )

    for m in _SOLIDITY_PRIVILEGED_WRITE.finditer(masked):
        name = re.match(r"\w+", m.group(0))
        member = masked[: m.start()].rstrip().endswith(".")
        if name is None or member or not declared_local(name.group(0), m.start()):
            return False
    return _solidity_caller_scoped_access(masked)


def _solidity_named_return_params(attrs: str) -> set[str]:
    """Return the named return-parameter names declared in ``returns (...)``."""
    match = re.search(r"\breturns\s*\(([^)]*)\)", attrs)
    if not match:
        return set()
    return set(_solidity_params(match.group(1)).keys())


def _solidity_cei_issue(name: str, attrs: str, body: str) -> ForeignSafetyIssue | None:
    trace_result = _solidity_reentrancy_trace(name, attrs, body)
    if trace_result is None:
        return None
    guard_state, trace = trace_result
    return ForeignSafetyIssue(
        function_name=name,
        message=(
            f"Solidity function `{name}` may be vulnerable to reentrancy: "
            "verified guard-state-machine trace shows an external call reachable in "
            "the Unlocked state before a later state write "
            "(Checks-Effects-Interactions violation; move state updates before external "
            "calls or add a reentrancy guard)"
        ),
        counterexample={"reentrancy_trace": trace, "guard": guard_state},
    )

def _solidity_first_external_call(body: str) -> tuple[int, str] | None:
    matches: list[tuple[int, str]] = []
    for pattern in _SOLIDITY_EXTERNAL_CALL_PATTERNS:
        match = pattern.search(body)
        if match is not None:
            matches.append((match.start(), match.group(0)))
    if not matches:
        return None
    offset, snippet = min(matches, key=lambda item: item[0])
    return offset, _solidity_call_snippet(body, offset, snippet)

def _solidity_call_snippet(body: str, offset: int, fallback: str) -> str:
    statement_start = max(body.rfind(";", 0, offset), body.rfind("{", 0, offset))
    statement_start = max(statement_start, body.rfind("\n", 0, offset))
    tail = body[statement_start + 1 :] if statement_start != -1 else body[offset:]
    end_candidates = [
        candidate
        for candidate in (
            tail.find(";"),
            tail.find("\n"),
        )
        if candidate != -1
    ]
    if end_candidates:
        tail = tail[: min(end_candidates) + 1]
    tail = tail.strip()
    if len(tail) < len(fallback):
        return fallback
    return tail[:120]

def _solidity_ordered_op_trace(
    body: str, named_returns: set[str] | None = None
) -> list[_SolidityOpTraceItem]:
    ops: list[_SolidityOpTraceItem] = []
    named_returns = named_returns or set()
    for match in _SOLIDITY_OP_TRACE_PATTERN.finditer(body):
        if match.group("externalCall") is not None:
            offset = match.start("externalCall")
            snippet = _solidity_call_snippet(
                body,
                offset,
                match.group("externalCall").strip(),
            )
            ops.append(_SolidityOpTraceItem("externalCall", offset, snippet))
            continue
        if match.group("stateWrite") is not None:
            lhs = match.group("lhs") or ""
            if lhs in named_returns:
                # Assignments to named return parameters are local, not storage writes.
                continue
            # Anchor the statement boundary on the assignment target itself, not
            # on the leading ``;``/``{`` the match consumes: the leading token can
            # belong to the *previous* statement, which would make this write
            # inherit that statement's local-declaration prefix and be dropped.
            lhs_start = match.start("lhs")
            statement_start = max(
                body.rfind(";", 0, lhs_start),
                body.rfind("{", 0, lhs_start),
            )
            statement_start = max(statement_start, body.rfind("\n", 0, lhs_start))
            statement_prefix = body[statement_start + 1 : lhs_start].strip()
            if _solidity_statement_is_local_declaration(statement_prefix) or statement_prefix.startswith("emit"):
                continue
            ops.append(_SolidityOpTraceItem("stateWrite", match.start("stateWrite"), lhs))
    return sorted(ops, key=lambda item: (item.offset, item.kind))

def _solidity_reentrancy_guard_present(attrs: str, body: str) -> bool:
    if _SOLIDITY_REENTRANCY_GUARD_MODIFIER_PATTERN.search(attrs):
        return True
    return _solidity_manual_lock_guard_present(body)

def _solidity_manual_lock_guard_present(body: str) -> bool:
    for pattern in _SOLIDITY_MANUAL_LOCK_REQUIRE_PATTERNS:
        for match in pattern.finditer(body):
            lock_var = match.group("var")
            if not lock_var:
                continue
            true_match = re.search(
                rf"\b{re.escape(lock_var)}\s*=\s*true\b",
                body,
                re.IGNORECASE,
            )
            false_match = re.search(
                rf"\b{re.escape(lock_var)}\s*=\s*false\b",
                body,
                re.IGNORECASE,
            )
            if true_match is None or false_match is None:
                continue
            if match.start() < true_match.start() < false_match.start():
                return True
    return False

def _solidity_reentrancy_trace(name: str, attrs: str, body: str) -> tuple[str, list[str]] | None:
    ops = _solidity_ordered_op_trace(body, named_returns=_solidity_named_return_params(attrs))
    if not any(op.kind == "externalCall" for op in ops):
        return None
    if not any(op.kind == "stateWrite" for op in ops):
        return None

    guarded = _solidity_reentrancy_guard_present(attrs, body)
    abstract_ops = [
        _SolidityOpTraceItem("lock", -1, "lock"),
        *ops,
        _SolidityOpTraceItem("unlock", len(body) + 1, "unlock"),
    ] if guarded else ops

    solver = z3.Solver()
    states = [z3.Int(f"{name}_guard_state_{index}") for index in range(len(abstract_ops) + 1)]
    solver.add(states[0] == _SOLIDITY_GUARD_UNLOCKED)
    for index, op in enumerate(abstract_ops):
        if op.kind == "lock":
            solver.add(states[index + 1] == _SOLIDITY_GUARD_LOCKED)
        elif op.kind == "unlock":
            solver.add(states[index + 1] == _SOLIDITY_GUARD_UNLOCKED)
        else:
            solver.add(states[index + 1] == states[index])

    ext_idx = z3.Int(f"{name}_external_call_index")
    write_idx = z3.Int(f"{name}_state_write_index")
    ext_positions = [index for index, op in enumerate(abstract_ops) if op.kind == "externalCall"]
    write_positions = [index for index, op in enumerate(abstract_ops) if op.kind == "stateWrite"]
    if not ext_positions or not write_positions:
        return None
    solver.add(z3.Or([ext_idx == index for index in ext_positions]))
    solver.add(z3.Or([write_idx == index for index in write_positions]))
    solver.add(ext_idx < write_idx)
    solver.add(
        z3.Or(
            [
                z3.And(ext_idx == index, states[index] == _SOLIDITY_GUARD_UNLOCKED)
                for index in ext_positions
            ]
        )
    )

    if solver.check() != z3.sat:
        return None

    model = solver.model()
    ext_value = model[ext_idx].as_long()
    write_value = model[write_idx].as_long()
    trace = [
        _solidity_format_trace_item(abstract_ops[ext_value]),
        _solidity_format_trace_item(abstract_ops[write_value]),
    ]
    return "absent", trace

def _solidity_format_trace_item(item: _SolidityOpTraceItem) -> str:
    return f"{item.kind}: {item.snippet}"


_SOLIDITY_GUARD_TRACE_TRANSLATOR_VERSION = "mumei-lean-translator-ir-v2"
_SOLIDITY_GUARD_TRACE_BRIDGE_LEMMA_HASH = "849a80d4e0bbf5ffaa418b0bb2252d8adaee550d84f707ebacb251883de56136"


def extract_solidity_guard_trace_atoms(
    source: str,
    *,
    source_file: str | Path | None = None,
) -> list[dict[str, object]]:
    file_name = str(source_file or "<solidity-source>")
    atoms: list[dict[str, object]] = []
    for match in _SOLIDITY_FUNCTION_PATTERN.finditer(source):
        function_name = _safe_identifier(match.group("name"))
        attrs = match.group("attrs") or ""
        body = _balanced_brace_body(source, match.end() - 1)
        ordered_ops = [
            op.kind
            for op in _solidity_ordered_op_trace(body, named_returns=set())
            if op.kind == "externalCall"
        ]
        if not ordered_ops:
            continue
        guarded = _solidity_reentrancy_guard_present(attrs, body)
        guard_ops = (
            ["lock", *ordered_ops, "unlock"]
            if guarded
            else [*ordered_ops]
        )
        expected_outcome = "safe" if guarded else "none"
        line = _line_for_offset(source, match.start())
        atoms.append(
            _build_solidity_guard_trace_atom(
                function_name=function_name,
                source_file=file_name,
                line=line,
                guard_ops=guard_ops,
                expected_outcome=expected_outcome,
                guarded=guarded,
                body=body,
            )
        )
    return atoms


def build_solidity_guard_trace_proof_certificate(
    source: str,
    *,
    source_file: str | Path | None = None,
    package_name: str | None = None,
    package_version: str = "0",
    mumei_version: str = "test-fixture",
    z3_version: str | None = None,
    timestamp: str | None = None,
) -> dict[str, object]:
    file_name = str(source_file or "<solidity-source>")
    atoms = extract_solidity_guard_trace_atoms(source, source_file=file_name)
    return {
        "version": "1.0",
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mumei_version": mumei_version,
        "z3_version": z3_version or f"Z3 version {z3.get_version_string()}",
        "file": file_name,
        "atoms": atoms,
        "package_name": package_name or Path(file_name).stem or "solidity",
        "package_version": package_version,
        "certificate_hash": _solidity_certificate_hash(atoms),
        "all_verified": False,
    }


def _build_solidity_guard_trace_atom(
    *,
    function_name: str,
    source_file: str,
    line: int,
    guard_ops: list[str],
    expected_outcome: str,
    guarded: bool,
    body: str,
) -> dict[str, object]:
    safe_name = _safe_identifier(f"{function_name}_guard_trace")
    theorem_goal = _solidity_guard_trace_theorem_goal(guard_ops, expected_outcome)
    # content_hash covers semantic content only: the audit path is provenance
    # (recorded in translator_ir.provenance_span), and hashing it made hashes
    # non-reproducible across checkouts and machines (mumei-agent#1445).
    content_hash = _hash_guard_trace_payload(
        function_name,
        guard_ops,
        expected_outcome,
        body,
    )
    body_summary = (
        "guard trace proof for "
        f"{'a guarded external call' if guarded else 'an unguarded external call'}"
    )
    return {
        "name": safe_name,
        "z3_check_result": "unknown",
        "content_hash": content_hash,
        "status": "unknown",
        "proof_hash": _hash_guard_trace_payload("proof", content_hash, theorem_goal),
        "requires": "true",
        "ensures": "true",
        "body_expr": "",
        "body_summary": body_summary,
        "z3_result_class": "unknown",
        "escalation_reason": "sc",
        "logic_fragment_tag": "smart_contract_guard_trace",
        "logic_fragment_tags": ["smart_contract", "guard_trace"],
        "translator_version": _SOLIDITY_GUARD_TRACE_TRANSLATOR_VERSION,
        "binder_mapping": {},
        "bridge_lemma_hash": _SOLIDITY_GUARD_TRACE_BRIDGE_LEMMA_HASH,
        "translator_ir": {
            "sort": "contract_obligation",
            "binders": [],
            "theorem_goal": theorem_goal,
            "provenance_span": {
                "file": source_file,
                "line": line,
                "col": 1,
                "len": 0,
            },
            "lowering_rules": ["smart_contract_guard_trace_lowering"],
            "proof_trace_hints": [
                "use the concrete guard trace with SmartContract.runGuard",
            ],
            "requires_bridge_lemmas": [
                "MumeiLean.SmartContract.no_external_call_without_lock",
            ],
            "obligation_class": "smart_contract_guard_trace_obligation",
            "guard_trace": {
                "ops": guard_ops,
                "expected_outcome": expected_outcome,
            },
            "guard_trace_ops": guard_ops,
            "guard_trace_expected_outcome": expected_outcome,
        },
        "unknown_obligation_domain": "smart_contract",
    }


def _solidity_guard_trace_theorem_goal(guard_ops: list[str], expected_outcome: str) -> str:
    op_terms = ", ".join(f"GuardOp.{op}" for op in guard_ops)
    expected = "some GuardState.Unlocked" if expected_outcome == "safe" else "none"
    return f"runGuard GuardState.Unlocked [{op_terms}] = {expected}"


def _hash_guard_trace_payload(*parts: object) -> str:
    payload = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _solidity_certificate_hash(atoms: object) -> str:
    """Integrity fingerprint over a certificate's merged atom list.

    Hashes only the content-addressing fields (atom name + content_hash), not
    the full atom dicts: the atoms embed provenance spans with the runtime
    audit path, so hashing whole atoms reintroduces the path dependence that
    made certificate hashes non-reproducible across checkouts and machines
    (mumei-agent#1445). The per-atom content_hash already covers the semantic
    payload, so the reduction is lossless for integrity purposes.
    """
    if not isinstance(atoms, list):
        return _hash_guard_trace_payload(atoms)
    entries = sorted(
        (
            str(atom.get("name", "")),
            str(atom.get("content_hash", "")),
        )
        for atom in atoms
        if isinstance(atom, dict)
    )
    return _hash_guard_trace_payload(entries)


def extract_solidity_access_control_atoms(
    source: str,
    *,
    source_file: str | Path | None = None,
) -> list[dict[str, object]]:
    """Extract access-control proof obligations from Solidity ``source``.

    Every externally callable, state-mutating function carries an obligation
    that an authorization check precedes the storage write. A guarded function
    lowers to the concrete trace ``[authCheck, stateWrite]`` (expected to reach
    ``AccessState.Checked``); an unguarded one to ``[stateWrite]`` (expected to
    return ``none``, i.e. the missing-auth theorem confirms it is unsafe). This
    mirrors :func:`extract_solidity_guard_trace_atoms` for reentrancy.
    """
    file_name = str(source_file or "<solidity-source>")
    atoms: list[dict[str, object]] = []
    for match in _SOLIDITY_FUNCTION_PATTERN.finditer(source):
        function_name = _safe_identifier(match.group("name"))
        attrs = match.group("attrs") or ""
        body = _balanced_brace_body(source, match.end() - 1)
        if not _solidity_function_is_externally_callable(attrs):
            continue
        if not _solidity_function_has_storage_write(body):
            continue
        guarded = _solidity_function_has_access_guard(attrs, body)
        access_ops = ["authCheck", "stateWrite"] if guarded else ["stateWrite"]
        expected_outcome = "safe" if guarded else "none"
        line = _line_for_offset(source, match.start())
        atoms.append(
            _build_solidity_access_control_atom(
                function_name=function_name,
                source_file=file_name,
                line=line,
                access_ops=access_ops,
                expected_outcome=expected_outcome,
                guarded=guarded,
                body=body,
            )
        )
    return atoms


def build_solidity_access_control_proof_certificate(
    source: str,
    *,
    source_file: str | Path | None = None,
    package_name: str | None = None,
    package_version: str = "0",
    mumei_version: str = "test-fixture",
    z3_version: str | None = None,
    timestamp: str | None = None,
) -> dict[str, object]:
    file_name = str(source_file or "<solidity-source>")
    atoms = extract_solidity_access_control_atoms(source, source_file=file_name)
    return {
        "version": "1.0",
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mumei_version": mumei_version,
        "z3_version": z3_version or f"Z3 version {z3.get_version_string()}",
        "file": file_name,
        "atoms": atoms,
        "package_name": package_name or Path(file_name).stem or "solidity",
        "package_version": package_version,
        "certificate_hash": _solidity_certificate_hash(atoms),
        "all_verified": False,
    }


def _build_solidity_access_control_atom(
    *,
    function_name: str,
    source_file: str,
    line: int,
    access_ops: list[str],
    expected_outcome: str,
    guarded: bool,
    body: str,
) -> dict[str, object]:
    safe_name = _safe_identifier(f"{function_name}_access_control")
    theorem_goal = _solidity_access_control_theorem_goal(access_ops, expected_outcome)
    content_hash = _hash_guard_trace_payload(
        function_name,
        access_ops,
        expected_outcome,
        body,
    )
    body_summary = (
        "access-control proof for "
        f"{'a guarded state mutation' if guarded else 'an unguarded state mutation'}"
    )
    return {
        "name": safe_name,
        "z3_check_result": "unknown",
        "content_hash": content_hash,
        "status": "unknown",
        "proof_hash": _hash_guard_trace_payload("proof", content_hash, theorem_goal),
        "requires": "true",
        "ensures": "true",
        "body_expr": "",
        "body_summary": body_summary,
        "z3_result_class": "unknown",
        "escalation_reason": "sc",
        "logic_fragment_tag": "smart_contract_access_control",
        "logic_fragment_tags": ["smart_contract", "access_control"],
        "translator_version": _SOLIDITY_GUARD_TRACE_TRANSLATOR_VERSION,
        "binder_mapping": {},
        "bridge_lemma_hash": _SOLIDITY_GUARD_TRACE_BRIDGE_LEMMA_HASH,
        "translator_ir": {
            "sort": "contract_obligation",
            "binders": [],
            "theorem_goal": theorem_goal,
            "provenance_span": {
                "file": source_file,
                "line": line,
                "col": 1,
                "len": 0,
            },
            "lowering_rules": ["smart_contract_access_control_lowering"],
            "proof_trace_hints": [
                "use the concrete access-control trace with SmartContract.runAccess",
            ],
            "requires_bridge_lemmas": [
                "MumeiLean.SmartContract.no_state_write_without_auth",
            ],
            "obligation_class": "smart_contract_access_control_obligation",
            "access_control": {
                "ops": access_ops,
                "expected_outcome": expected_outcome,
            },
            "access_control_ops": access_ops,
            "access_control_expected_outcome": expected_outcome,
        },
        "unknown_obligation_domain": "smart_contract",
    }


def _solidity_access_control_theorem_goal(
    access_ops: list[str], expected_outcome: str
) -> str:
    op_terms = ", ".join(f"AccessOp.{op}" for op in access_ops)
    expected = (
        "some AccessState.Checked" if expected_outcome == "safe" else "none"
    )
    return f"runAccess AccessState.Unchecked [{op_terms}] = {expected}"


def _solidity_cei_ordered_ops(body: str, named_returns: set[str]) -> list[str]:
    """Map a function body to an ordered CEI op list.

    Storage writes become ``effect`` and external calls become ``interaction``,
    preserving source order. Non-effect/interaction statements are irrelevant to
    CEI ordering and are dropped.
    """
    trace = _solidity_ordered_op_trace(body, named_returns=named_returns)
    ops: list[str] = []
    for item in trace:
        if item.kind == "stateWrite":
            ops.append("effect")
        elif item.kind == "externalCall":
            ops.append("interaction")
    return ops


def _run_cei(ops: list[str]) -> str | None:
    """Simulate the Lean ``runCei`` machine to determine the concrete outcome.

    Mirrors ``MumeiLean.SmartContract.runCei``: once an interaction has
    occurred, a later effect is a CEI violation (``None``). Returns the final
    state name (``"Effects"``/``"Interacted"``) or ``None`` for a violation.
    """
    state = "Effects"
    for op in ops:
        if op == "effect":
            if state == "Interacted":
                return None
            state = "Effects"
        elif op == "interaction":
            state = "Interacted"
    return state


def extract_solidity_cei_atoms(
    source: str,
    *,
    source_file: str | Path | None = None,
) -> list[dict[str, object]]:
    """Extract Checks-Effects-Interactions ordering obligations from Solidity.

    Every function that performs both a storage write and an external call
    carries a CEI obligation: all effects must precede any interaction. The
    ordered op trace is lowered to a concrete ``runCei`` trace whose expected
    outcome is computed by simulating the same state machine, so a CEI-ordered
    function proves ``some CeiState.*`` and a reordered one proves ``none``.
    This mirrors :func:`extract_solidity_access_control_atoms`.
    """
    file_name = str(source_file or "<solidity-source>")
    atoms: list[dict[str, object]] = []
    for match in _SOLIDITY_FUNCTION_PATTERN.finditer(source):
        function_name = _safe_identifier(match.group("name"))
        attrs = match.group("attrs") or ""
        body = _balanced_brace_body(source, match.end() - 1)
        named_returns = _solidity_named_return_params(attrs)
        cei_ops = _solidity_cei_ordered_ops(body, named_returns)
        if "interaction" not in cei_ops or "effect" not in cei_ops:
            # CEI ordering is only meaningful when the function both mutates
            # state and performs an external interaction.
            continue
        outcome = _run_cei(cei_ops)
        expected_outcome = "none" if outcome is None else outcome.lower()
        line = _line_for_offset(source, match.start())
        atoms.append(
            _build_solidity_cei_atom(
                function_name=function_name,
                source_file=file_name,
                line=line,
                cei_ops=cei_ops,
                expected_outcome=expected_outcome,
                body=body,
            )
        )
    return atoms


def build_solidity_cei_proof_certificate(
    source: str,
    *,
    source_file: str | Path | None = None,
    package_name: str | None = None,
    package_version: str = "0",
    mumei_version: str = "test-fixture",
    z3_version: str | None = None,
    timestamp: str | None = None,
) -> dict[str, object]:
    file_name = str(source_file or "<solidity-source>")
    atoms = extract_solidity_cei_atoms(source, source_file=file_name)
    return {
        "version": "1.0",
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mumei_version": mumei_version,
        "z3_version": z3_version or f"Z3 version {z3.get_version_string()}",
        "file": file_name,
        "atoms": atoms,
        "package_name": package_name or Path(file_name).stem or "solidity",
        "package_version": package_version,
        "certificate_hash": _solidity_certificate_hash(atoms),
        "all_verified": False,
    }


def _build_solidity_cei_atom(
    *,
    function_name: str,
    source_file: str,
    line: int,
    cei_ops: list[str],
    expected_outcome: str,
    body: str,
) -> dict[str, object]:
    safe_name = _safe_identifier(f"{function_name}_cei")
    theorem_goal = _solidity_cei_theorem_goal(cei_ops, expected_outcome)
    content_hash = _hash_guard_trace_payload(
        function_name,
        cei_ops,
        expected_outcome,
        body,
    )
    ordered = expected_outcome != "none"
    body_summary = (
        "CEI ordering proof for "
        f"{'effects-before-interactions' if ordered else 'an interaction-before-effect violation'}"
    )
    return {
        "name": safe_name,
        "z3_check_result": "unknown",
        "content_hash": content_hash,
        "status": "unknown",
        "proof_hash": _hash_guard_trace_payload("proof", content_hash, theorem_goal),
        "requires": "true",
        "ensures": "true",
        "body_expr": "",
        "body_summary": body_summary,
        "z3_result_class": "unknown",
        "escalation_reason": "sc",
        "logic_fragment_tag": "smart_contract_cei",
        "logic_fragment_tags": ["smart_contract", "cei"],
        "translator_version": _SOLIDITY_GUARD_TRACE_TRANSLATOR_VERSION,
        "binder_mapping": {},
        "bridge_lemma_hash": _SOLIDITY_GUARD_TRACE_BRIDGE_LEMMA_HASH,
        "translator_ir": {
            "sort": "contract_obligation",
            "binders": [],
            "theorem_goal": theorem_goal,
            "provenance_span": {
                "file": source_file,
                "line": line,
                "col": 1,
                "len": 0,
            },
            "lowering_rules": ["smart_contract_cei_lowering"],
            "proof_trace_hints": [
                "use the concrete CEI ordering trace with SmartContract.runCei",
            ],
            "requires_bridge_lemmas": [
                "MumeiLean.SmartContract.effect_after_interaction_is_none",
            ],
            "obligation_class": "smart_contract_cei_obligation",
            "cei": {
                "ops": cei_ops,
                "expected_outcome": expected_outcome,
            },
            "cei_ops": cei_ops,
            "cei_expected_outcome": expected_outcome,
        },
        "unknown_obligation_domain": "smart_contract",
    }


def _solidity_cei_theorem_goal(cei_ops: list[str], expected_outcome: str) -> str:
    op_terms = ", ".join(f"CeiOp.{op}" for op in cei_ops)
    if expected_outcome == "none":
        expected = "none"
    else:
        expected = f"some CeiState.{expected_outcome.capitalize()}"
    return f"runCei CeiState.Effects [{op_terms}] = {expected}"

def _solidity_first_storage_write(
    body: str,
    minimum_offset: int = 0,
    parameter_names: set[str] | None = None,
) -> tuple[str, int] | None:
    parameter_names = parameter_names or set()
    candidates = sorted(
        [
            *list(_SOLIDITY_STORAGE_WRITE_PATTERN.finditer(body, minimum_offset)),
            *list(_SOLIDITY_STORAGE_INCREMENT_PATTERN.finditer(body, minimum_offset)),
        ],
        key=lambda match: match.start(),
    )
    for match in candidates:
        lhs = match.group("lhs")
        statement_start = max(body.rfind(";", 0, match.start()), body.rfind("{", 0, match.start()))
        statement_start = max(statement_start, body.rfind("\n", 0, match.start()))
        statement_prefix = body[statement_start + 1 : match.start()].strip()
        if _solidity_statement_is_local_declaration(statement_prefix):
            continue
        if statement_prefix.startswith("emit"):
            continue
        write_root = re.split(r"[.\[]", lhs, maxsplit=1)[0]
        if write_root in parameter_names:
            continue
        increment_root = write_root
        if match.re is _SOLIDITY_STORAGE_INCREMENT_PATTERN and re.search(
            rf"\b(?:u?int\d*|address(?:\s+payable)?|bool|bytes\d*|string)\s+(?:memory\s+|storage\s+|calldata\s+)?{re.escape(increment_root)}\b",
            body[: match.start()],
        ):
            continue
        return lhs, match.start()
    return None

def _solidity_statement_is_local_declaration(statement_prefix: str) -> bool:
    if not statement_prefix:
        return False
    return bool(_SOLIDITY_LOCAL_DECLARATION_PATTERN.match(statement_prefix))

def _rust_function_blocks(source: str) -> list[tuple[str, str]]:
    ts_blocks = tree_sitter_extract.function_blocks(source, "rust", _safe_identifier)
    if ts_blocks is not None:
        return ts_blocks
    # Regex fallback: strip literals/comments first so ``fn``/braces inside
    # strings or comments do not confuse the pattern (the tree-sitter path
    # handles this natively).
    stripped = _strip_go_rust_literals_and_comments(source)
    pattern = re.compile(
        r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+"
        r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*"
        r"\((?P<params>[^)]*)\)\s*(?:->\s*(?P<ret>[^{;\n]+))?\s*\{",
        re.DOTALL,
    )
    blocks: list[tuple[str, str]] = []
    for match in pattern.finditer(stripped):
        body = _balanced_brace_body(stripped, match.end() - 1)
        blocks.append((_safe_identifier(match.group("name")), body))
    return blocks


def _balanced_paren_end(source: str, opening_paren: int) -> int | None:
    depth = 0
    for index in range(opening_paren, len(source)):
        char = source[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _rust_function_scopes(source: str) -> list[tuple[str, str, str]]:
    """Return ``(name, body, params_text)`` per Rust declaration in source order."""
    functions = tree_sitter_extract.extract_functions(
        source, "rust", _safe_identifier
    )
    if functions is not None:
        return [(fn.name, fn.body, fn.params_text) for fn in functions]

    stripped = _strip_go_rust_literals_and_comments(source)
    signature = re.compile(
        r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+"
        r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*"
    )
    scopes: list[tuple[str, str, str]] = []
    for match in signature.finditer(stripped):
        opening_paren = stripped.find("(", match.end())
        if opening_paren < 0:
            continue
        closing_paren = _balanced_paren_end(stripped, opening_paren)
        if closing_paren is None:
            continue
        opening_brace = stripped.find("{", closing_paren + 1)
        if opening_brace < 0:
            continue
        body = _balanced_brace_body(stripped, opening_brace)
        scopes.append(
            (
                _safe_identifier(match.group("name")),
                body,
                stripped[opening_paren + 1 : closing_paren],
            )
        )
    return scopes


def _rust_const_array_lengths(source: str) -> dict[str, int]:
    """Map Rust ``const``/``static`` array names to their element count."""
    lengths: dict[str, int] = {}
    pattern = re.compile(
        r"\b(?:const|static(?:\s+mut)?)\s+"
        r"(?P<name>[A-Za-z_]\w*)\s*:\s*\[[^;\]]*;\s*(?P<len>\d+)\s*\]",
    )
    for match in pattern.finditer(source):
        try:
            lengths[match.group("name")] = int(match.group("len"))
        except ValueError:
            continue
    return lengths


_RUST_FIXED_ARRAY_PARAM_RE = re.compile(
    r"^&?\s*(?:mut\s+)?\[\s*.+;\s*(?P<len>[^\]]+)\s*\]$",
    re.DOTALL,
)


def _rust_param_info(
    params_text: str, constants: dict[str, int] | None
) -> tuple[dict[str, str], dict[str, int], dict[str, str]]:
    """Return parameter types and fixed-array lengths for one Rust declaration.

    ``v: &mut [u32; 16]`` contributes ``len(v) = 16`` so ``v[i]`` is checked
    against the real bound instead of a free ``len_v``. The third return value
    is the *raw* (un-normalized) type map — the mumei-normalized ``types`` map
    collapses ``u8``/``u32``/``usize`` to ``u64`` and loses the widths the
    narrowing-cast check needs.
    """
    raw_types: dict[str, str] = {}
    for index, raw in enumerate(_split_params(params_text)):
        raw = raw.strip()
        if raw in {"self", "&self", "&mut self", "mut self"}:
            continue
        name_text, _, type_text = raw.partition(":")
        pname = _safe_identifier(
            name_text.strip().removeprefix("mut ").strip() or f"arg{index}"
        )
        raw_types[pname] = type_text.strip()
    types = {pname: _rust_type(ptype) for pname, ptype in raw_types.items()}
    lengths: dict[str, int] = {}
    for pname, ptype in raw_types.items():
        array_match = _RUST_FIXED_ARRAY_PARAM_RE.match(ptype)
        if array_match is None:
            continue
        token = array_match.group("len").strip()
        value = tree_sitter_extract._parse_constant_value(token)
        if value is None and re.fullmatch(r"[A-Za-z_]\w*", token):
            value = (constants or {}).get(token)
        if value is not None:
            lengths[f"len({pname})"] = value
    return types, lengths, raw_types


def _rust_local_usize_cast_offsets(body: str) -> dict[str, tuple[str, int]]:
    """Map local variable names to ``(param - offset) as usize`` initializers."""
    casts: dict[str, tuple[str, int]] = {}
    pattern = re.compile(
        r"\blet\s+(?:mut\s+)?(?P<name>[A-Za-z_]\w*)\s*=\s*"
        r"\(\s*(?P<param>[A-Za-z_]\w*)\s*-\s*(?P<offset>\d+)\s*\)\s*as\s+usize\s*;"
    )
    for match in pattern.finditer(body):
        casts[match.group("name")] = (match.group("param"), int(match.group("offset")))
    return casts


def _is_rust_usize_cast_array_issue(
    issue: ForeignSafetyIssue,
    source: str,
    blocks: list[tuple[str, str]],
) -> bool:
    """Suppress index-bounds false positives for ``(param - N) as usize`` into const arrays.

    The cast from a signed parameter to ``usize`` is common for 1-indexed
    constant lookup tables (e.g. ``LAST_DAYS[(month - 1) as usize]``).
    Without range information the tool cannot prove safety, so treat it as a
    caller-contract false positive rather than a spurious refutation.
    """
    match = re.search(r"`([A-Za-z_]\w*)\[([A-Za-z_]\w*)\]`", issue.message)
    if not match:
        return False
    container, index = match.groups()
    const_lengths = _rust_const_array_lengths(source)
    if container not in const_lengths:
        return False
    bodies = {name: body for name, body in blocks}
    body = bodies.get(issue.function_name, "")
    return index in _rust_local_usize_cast_offsets(body)


def _go_function_blocks(source: str) -> list[tuple[str, str]]:
    ts_blocks = tree_sitter_extract.function_blocks(source, "go", _safe_identifier)
    if ts_blocks is not None:
        return ts_blocks
    pattern = re.compile(
        r"func\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*"
        r"\((?P<params>[^)]*)\)\s*(?P<ret>[\*\[\]A-Za-z0-9_]+)?\s*\{",
        re.DOTALL,
    )
    blocks: list[tuple[str, str]] = []
    for match in pattern.finditer(source):
        body = _balanced_brace_body(source, match.end() - 1)
        blocks.append((_safe_identifier(match.group("name")), body))
    return blocks

def _balanced_brace_body(source: str, opening_brace: int) -> str:
    depth = 0
    for index in range(opening_brace, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[opening_brace + 1 : index]
    return source[opening_brace + 1 :]


_UNCHECKED_BLOCK_RE = re.compile(r"\bunchecked\s*\{")


def _unchecked_block_bodies(body: str) -> str:
    """Concatenate the contents of every ``unchecked { … }`` region — the
    only places ≥0.8 Solidity arithmetic actually wraps."""
    return "\n".join(
        _balanced_brace_body(body, match.end() - 1)
        for match in _UNCHECKED_BLOCK_RE.finditer(body)
    )


def _unchecked_block_spans(body: str) -> list[tuple[int, int]]:
    """``(start, end)`` content spans of every ``unchecked { … }`` region —
    positions are in ``body`` coordinates so they filter matches against
    the full body text (guards outside the region stay visible)."""
    spans: list[tuple[int, int]] = []
    for match in _UNCHECKED_BLOCK_RE.finditer(body):
        open_brace = match.end() - 1
        start = open_brace + 1
        spans.append((start, start + len(_balanced_brace_body(body, open_brace))))
    return spans

def _typescript_function_blocks(source: str) -> list[tuple[str, str]]:
    ts_blocks = tree_sitter_extract.function_blocks(source, "typescript", _safe_identifier)
    if ts_blocks is not None:
        return ts_blocks
    blocks: list[tuple[str, str]] = []
    function_pattern = re.compile(
        r"(?:export\s+)?(?:async\s+)?function\s+"
        r"(?P<name>[A-Za-z_$][\w$]*)\s*(?:<[^>]+>)?\s*"
        r"\((?P<params>[^)]*)\)\s*(?::\s*(?P<ret>[^{=\n]+))?\s*"
        r"\{(?P<body>.*?)\}",
        re.DOTALL,
    )
    arrow_pattern = re.compile(
        r"(?:export\s+)?(?:const|let)\s+"
        r"(?P<name>[A-Za-z_$][\w$]*)\s*=\s*"
        r"(?:async\s*)?\((?P<params>[^)]*)\)\s*"
        r"(?::\s*(?P<ret>[^=]+?))?\s*=>\s*(?P<body>\{.*?\}|[^;\n]+)",
        re.DOTALL,
    )
    blocks.extend(
        (_safe_identifier(match.group("name")), match.group("body"))
        for match in function_pattern.finditer(source)
    )
    blocks.extend(
        (_safe_identifier(match.group("name")), match.group("body"))
        for match in arrow_pattern.finditer(source)
    )
    return blocks


def _ts_nullable_param_set(params_text: str) -> set[str]:
    """Return the set of parameter names that may be null/undefined."""
    nullable: set[str] = set()
    for raw in _split_params(params_text):
        if not raw.strip():
            continue
        parts = raw.split(":", 1)
        pname = parts[0].strip().split("=")[0].strip().rstrip("?")
        if not pname:
            continue
        if len(parts) < 2:
            # No type annotation: conservative.
            nullable.add(_safe_identifier(pname))
            continue
        type_text = parts[1].strip()
        is_optional = raw.strip().startswith(pname + "?") or type_text.endswith("?")
        if (
            is_optional
            or "null" in type_text.lower()
            or "undefined" in type_text.lower()
            or type_text.lower() == "any"
        ):
            nullable.add(_safe_identifier(pname))
    return nullable


def _typescript_nullable_param_names(source: str) -> dict[str, set[str]]:
    """Map each TypeScript function name to the set of possibly-null parameter names.

    A parameter is treated as nullable when it has no type annotation, is
    optional, or its type contains ``null``/``undefined``/``any``.  Non-null
    array/object parameters are excluded so that ``.length`` and indexing do not
    produce false positives for well-typed inputs.
    """
    extracted = tree_sitter_extract.extract_functions(source, "typescript", _safe_identifier)
    if extracted is not None:
        return {
            fn.name: _ts_nullable_param_set(fn.params_text or "")
            for fn in extracted
            if fn.has_body
        }
    # Fallback regex when tree-sitter is unavailable.
    result: dict[str, set[str]] = {}
    function_pattern = re.compile(
        r"(?:export\s+)?(?:async\s+)?function\s+"
        r"(?P<name>[A-Za-z_$][\w$]*)\s*(?:<[^>]+>)?\s*"
        r"\((?P<params>[^)]*)\)\s*(?::\s*(?P<ret>[^{=\n]+))?\s*\{",
        re.DOTALL,
    )
    arrow_pattern = re.compile(
        r"(?:export\s+)?(?:const|let)\s+"
        r"(?P<name>[A-Za-z_$][\w$]*)\s*(?::\s*(?P<vartype>[^=]+?))?\s*=\s*"
        r"(?:async\s*)?\((?P<params>[^)]*)\)\s*"
        r"(?::\s*(?P<ret>[^=]+?))?\s*=>\s*(?:\{.*?\}|[^;\n]+)",
        re.DOTALL,
    )
    for match in (*function_pattern.finditer(source), *arrow_pattern.finditer(source)):
        name = _safe_identifier(match.group("name"))
        params_text = match.group("params") or ""
        result[name] = _ts_nullable_param_set(params_text)
    return result


def _ts_typeof_guarded_values(expression: str) -> set[str]:
    """Return identifiers narrowed to non-null by type or truthiness guards.

    TypeScript's ``typeof`` type guard makes subsequent ``.length`` / member
    access safe in the same ``&&`` chain.  A guard of the form
    ``typeof x === 'string' && x.length`` means ``x`` is a string on the right.
    The same applies to a truthiness guard ``x && x.length`` and to
    ``Array.isArray(x) && x.length``.
    """
    guarded: set[str] = set()
    # Match ``typeof x === 'string'`` followed (possibly through a closing paren)
    # by ``&&``.  Also accept ``number`` for numeric member accesses.
    for match in re.finditer(
        r"typeof\s+([A-Za-z_$][\w$]*)\s*===\s*['\"](?:string|number)['\"]\s*\)?\s*&&",
        expression,
    ):
        guarded.add(match.group(1))
    # Truthiness guard ``message && message.length > 500``
    for match in re.finditer(
        r"\b([A-Za-z_$][\w$]*)\s*&&\s*\1\.(?:length|len|is_empty)\b",
        expression,
    ):
        guarded.add(match.group(1))
    # ``Array.isArray(x) && ...`` narrows ``x`` to an array object.
    for match in re.finditer(
        r"Array\.isArray\s*\(\s*([A-Za-z_$][\w$]*)\s*\)\s*\)?\s*&&",
        expression,
    ):
        guarded.add(match.group(1))
    return guarded


def _return_expressions(body: str, fallback: bool = True, language: str = "") -> list[str]:
    """Return the expressions of all ``return`` statements in ``body``.

    Balances parentheses, brackets, braces and ternary ``?:`` pairs so
    multi-line returns are captured in full.
    """
    body = _mask_nested_function_literals(body, language)
    stripped = _strip_go_rust_literals_and_comments(body)
    expressions: list[str] = []
    for match in re.finditer(r"\breturn\b", stripped):
        end = match.end()
        if end < len(stripped) and (stripped[end].isalnum() or stripped[end] == "_"):
            continue
        expr = _extract_return_expression(stripped, body, end)
        if expr:
            expressions.append(expr)
    # For expression-bodied arrow functions with no ``return`` keyword.
    if not expressions and fallback:
        body_stripped = body.strip()
        if body_stripped and "\n" not in body_stripped:
            expressions.append(body_stripped.rstrip(";"))
    return expressions

def _last_rust_expression(body: str) -> str:
    lines = [line.strip().rstrip(";") for line in body.strip().splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _python_nullable_params(node: ast.FunctionDef) -> set[str]:
    """Parameter names whose annotation or default explicitly admits ``None``.

    Unlike the TypeScript lane (which treats unannotated params as nullable
    because TS types are often absent), Python params are mostly unannotated,
    so only explicit evidence — an ``Optional[...]``/``X | None`` annotation
    or a ``= None`` default — marks a parameter as nullable.  That keeps the
    detector evidence-based instead of firing on every attribute access.
    """
    nullable: set[str] = set()
    positional = list(node.args.args) + list(node.args.kwonlyargs)
    defaults: list[ast.expr | None] = (
        [None] * (len(node.args.args) - len(node.args.defaults))
        + list(node.args.defaults)
        + list(node.args.kw_defaults)
    )
    for arg, default in zip(positional, defaults):
        admits_none = False
        if arg.annotation is not None:
            try:
                text = ast.unparse(arg.annotation)
            except Exception:  # pragma: no cover - defensive
                text = ""
            if text.startswith("Optional") or "None" in text:
                admits_none = True
        if isinstance(default, ast.Constant) and default.value is None:
            admits_none = True
        if admits_none:
            nullable.add(arg.arg)
    return nullable


def _python_none_positive_guard(test: ast.expr, param: str) -> bool:
    """True when a truthy-branch test narrows ``param`` away from ``None``."""
    if isinstance(test, ast.Name) and test.id == param:
        return True
    if (
        isinstance(test, ast.Call)
        and isinstance(test.func, ast.Name)
        and test.func.id == "isinstance"
        and test.args
        and isinstance(test.args[0], ast.Name)
        and test.args[0].id == param
    ):
        # None is never an instance of a type, so the isinstance-true branch
        # cannot hold None.
        return True
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left = test.left
        right = test.comparators[0]
        none_side = (
            isinstance(right, ast.Constant) and right.value is None
        ) or (isinstance(left, ast.Constant) and left.value is None)
        other = left if isinstance(right, ast.Constant) else right
        if none_side and isinstance(other, ast.Name) and other.id == param:
            if isinstance(test.ops[0], (ast.IsNot, ast.NotEq)):
                return True
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_python_none_positive_guard(value, param) for value in test.values)
    return False


def _python_none_negative_exit(test: ast.expr, param: str) -> bool:
    """True when the test selects the ``param is None``/falsy branch."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return isinstance(test.operand, ast.Name) and test.operand.id == param
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, right = test.left, test.comparators[0]
        none_side = (isinstance(right, ast.Constant) and right.value is None) or (
            isinstance(left, ast.Constant) and left.value is None
        )
        other = left if isinstance(right, ast.Constant) else right
        if none_side and isinstance(other, ast.Name) and other.id == param:
            if isinstance(test.ops[0], (ast.Is, ast.Eq)):
                return True
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        # ``if x is None or <other>: exit`` — after the early exit x is not
        # None regardless of which disjunct fired.
        return any(_python_none_negative_exit(value, param) for value in test.values)
    return False


def _python_nullable_dereference_issues(node: ast.FunctionDef) -> list[ForeignSafetyIssue]:
    """Detect unguarded attribute dereferences of None-admitting parameters.

    Suppression requires positive evidence of protection, matching the
    existing guard style of this module: a positive ``if`` guard whose body
    contains the access, an early ``if x is None``/``if not x`` exit before
    the access, an ``and``-chain guard to the left of the access, or a
    ternary guard.  ``x or default``/EAFP/getattr-default idioms are not
    treated as suppression evidence in this first cut.
    """
    nullable = _python_nullable_params(node)
    if not nullable:
        return []
    # Opt-in: syntax-only narrowing cannot prove the dominant real-world
    # idioms (instance-attribute defaults, factory coercion), so default-off
    # per the 5-repo FP measurement (~94%).  Reading the env default through
    # AgentConfig keeps the detection helpers free of scattered os.getenv.
    from agent.config import AgentConfig

    if not AgentConfig().enable_nullable_dereference_detection:
        return []
    parent = {child: n for n in ast.walk(node) for child in ast.iter_child_nodes(n)}

    def _enclosing_function(n: ast.AST) -> ast.AST | None:
        cur = parent.get(n)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return cur
            cur = parent.get(cur)
        return None

    def _guarded(access: ast.Attribute, param: str) -> bool:
        cur: ast.AST | None = access
        while cur is not None and cur is not node:
            anc = parent.get(cur)
            if isinstance(anc, ast.BoolOp) and isinstance(anc.op, ast.And):
                idx = anc.values.index(cur)
                if any(_python_none_positive_guard(v, param) for v in anc.values[:idx]):
                    return True
            if isinstance(anc, ast.BoolOp) and isinstance(anc.op, ast.Or):
                # ``x is None or x.attr`` — a later operand only evaluates when
                # the earlier None-check was falsy, i.e. x is not None.
                idx = anc.values.index(cur)
                if any(_python_none_negative_exit(v, param) for v in anc.values[:idx]):
                    return True
            if (
                isinstance(anc, ast.IfExp)
                and anc.body is cur
                and _python_none_positive_guard(anc.test, param)
            ):
                return True
            if isinstance(anc, ast.If) and cur is not anc.test:
                if _python_none_positive_guard(anc.test, param) and cur in [
                    s for stmt in anc.body for s in ast.walk(stmt)
                ]:
                    return True
                # ``if x is None: ... else: <access>`` — the else branch only
                # runs when x is not None.
                if _python_none_negative_exit(anc.test, param) and cur in [
                    s for stmt in anc.orelse for s in ast.walk(stmt)
                ]:
                    return True
            cur = anc
        # Early exit: ``if x is None``/``if not x`` whose body always exits,
        # appearing before the access line anywhere in the function.
        for stmt in ast.walk(node):
            if not isinstance(stmt, ast.If):
                continue
            if not _python_none_negative_exit(stmt.test, param):
                continue
            exits = stmt.body and isinstance(
                stmt.body[-1], (ast.Return, ast.Raise)
            )
            if exits and (stmt.end_lineno or 0) < access.lineno:
                inside = any(
                    access is s for st in stmt.body for s in ast.walk(st)
                )
                if not inside:
                    return True
        return False

    issues: list[ForeignSafetyIssue] = []
    seen: set[tuple[str, int]] = set()
    # Narrowing lines per param: a reassignment of the param at line L means
    # accesses after L are guarded when the assigned value cannot be None —
    # covering the dominant Python idioms ``x = x if x is not None else d``,
    # ``x = {} if x is None else x``, ``x = x or d``, ``if x is None: x = d``
    # and isinstance coercion ``if not isinstance(x, T): x = T(x)``.
    narrow_lines: dict[str, list[int]] = {}

    def _non_none_expr(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Constant):
            return expr.value is not None
        if isinstance(expr, (ast.Dict, ast.List, ast.Set, ast.Tuple)):
            return True
        if isinstance(expr, ast.Call):
            # Constructor-style coercion: ``T(x)`` / ``T.method(...)`` where T
            # is a capitalized type name or a builtin container constructor.
            # Arbitrary calls are not evidence — they may return None.
            func = expr.func
            name = ""
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                name = func.value.id
            return (
                name[:1].isupper()
                or name in {"dict", "list", "str", "int", "float", "set", "tuple", "bytes", "bool"}
            )
        if isinstance(expr, ast.IfExp):
            return _non_none_expr(expr.body) or _non_none_expr(expr.orelse)
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
            # ``x or default`` narrows only when default cannot be None.
            return _non_none_expr(expr.values[-1])
        return False

    def _none_or_type_check(test: ast.expr, param: str) -> bool:
        if _python_none_negative_exit(test, param) or _python_none_positive_guard(test, param):
            return True
        if isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id == "isinstance":
            return bool(test.args) and isinstance(test.args[0], ast.Name) and test.args[0].id == param
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return _none_or_type_check(test.operand, param)
        if isinstance(test, ast.BoolOp):
            return any(_none_or_type_check(v, param) for v in test.values)
        return False

    def _scan_narrowing(stmts: list[ast.stmt], guarded: bool) -> None:
        """Record reassignment lines that narrow a nullable param away from None.

        ``guarded`` is true inside a branch whose guard selects on the
        param's None/type status: there both outcomes yield a non-None value
        (the negative branch reassigns, the positive branch already proves
        non-None), so a constructor/default assignment is sound evidence.
        Unconditional top-level assignments (``x = x or default``) narrow
        regardless of guard context.
        """
        for stmt in stmts:
            if isinstance(stmt, ast.If):
                none_guarded = any(
                    _none_or_type_check(stmt.test, p) for p in nullable
                )
                # A branch is narrowing context only when its guard selects on
                # the param's None/type status; inside any other conditional
                # the assignment may not execute and is not evidence.
                _scan_narrowing(stmt.body, guarded and none_guarded)
                _scan_narrowing(stmt.orelse, guarded and none_guarded)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                target_node = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
                if isinstance(target_node, ast.Name) and target_node.id in nullable:
                    value = stmt.value
                    if value is not None and _non_none_expr(value) and guarded:
                        narrow_lines.setdefault(target_node.id, []).append(stmt.lineno)
            elif isinstance(stmt, (ast.For, ast.While, ast.With, ast.Try)):
                # Loop bodies may not execute; try/with bodies do. Treat all
                # as conditional unless already in unconditional position.
                _scan_narrowing(stmt.body, guarded and isinstance(stmt, (ast.With, ast.Try)))
                for extra in getattr(stmt, "orelse", []) or []:
                    _scan_narrowing([extra], False)
                for extra in getattr(stmt, "finalbody", []) or []:
                    _scan_narrowing([extra], guarded and isinstance(stmt, ast.Try))

    _scan_narrowing(node.body, True)


    def _narrowed(param: str, line: int) -> bool:
        return any(nl < line for nl in narrow_lines.get(param, ()))

    # Body-only scan: decorators (``@url.setter``) and default value
    # expressions (``box: Box | None = box.HEAVY_HEAD``) reference outer-scope
    # names, never the parameter — scanning them false-positive-reports the
    # parameter as dereferenced.
    body_nodes = [s for stmt in node.body for s in ast.walk(stmt)]
    for sub in body_nodes:
        if not isinstance(sub, ast.Attribute):
            continue
        if not isinstance(sub.value, ast.Name) or sub.value.id not in nullable:
            continue
        if _enclosing_function(sub) is not node:
            continue  # belongs to a nested function/lambda scope
        param = sub.value.id
        if (param, sub.lineno) in seen:
            continue
        seen.add((param, sub.lineno))
        if _narrowed(param, sub.lineno):
            continue
        if _guarded(sub, param):
            continue
        issues.append(
            ForeignSafetyIssue(
                function_name=node.name,
                message=(
                    f"Python function `{node.name}` can dereference `{param}` "
                    "without a non-None contract "
                    f"(Z3 counterexample: {param}_is_none=true)"
                ),
                required_contracts=(f"{param} is not None",),
                counterexample={f"{param}_is_none": True},
            )
        )
    return issues

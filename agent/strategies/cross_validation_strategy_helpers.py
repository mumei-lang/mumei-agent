"""Extraction helpers for cross-validation strategy.

Function and body extraction prefers tree-sitter for the supported foreign
languages and falls back to the legacy regular-expression path when tree-sitter
or a grammar is unavailable.
"""
from __future__ import annotations

import ast
import re
from collections import Counter
from typing import Any

from agent import tree_sitter_extract
from agent.python_symbols import is_python_overload_stub
from agent.strategies.foreign_code_strategy_helpers import _safe_identifier


def _canonical_symbol(name: str) -> str:
    """Canonicalize a symbol name for normalization-tolerant matching.

    Spec-atom names and source symbols come from different extractors that
    normalize casing/underscores differently (snake_case vs camelCase vs a
    leading ``_``). Comparing raw names yields false "no matching
    implementation" gaps, so both sides are reduced to a case- and
    underscore-insensitive key: ``_check_arg_length``, ``check_arg_length``
    and ``CheckArgLength`` all collapse to ``checkarglength``.
    """
    return name.strip().replace("_", "").lower()


# ---------------------------------------------------------------------------
# Implementation function extraction
# ---------------------------------------------------------------------------

_PYTHON_FUNC_RE = re.compile(
    r"^\s*(?:async\s+)?def\s+(\w+)\s*\(([^)]*)\)",
    re.MULTILINE,
)
_RUST_FUNC_RE = re.compile(
    r"(?:pub\s+)?(?:async\s+)?fn\s+(\w+)\s*(?:<[^>]*>)?\s*\(([^)]*)\)",
    re.MULTILINE,
)
_TS_FUNC_RE = re.compile(
    r"(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*(?:<[^>]*>)?\s*\(([^)]*)\)",
    re.MULTILINE,
)
_TS_ARROW_RE = re.compile(
    # Allow an optional type annotation between the name and `=`, e.g.
    # `export const timingSafeEqual: TimingSafeEqual = async (...) => ...`.
    r"(?:export\s+)?(?:const|let)\s+(\w+)\s*(?::\s*[^=;]+?)?\s*=\s*(?:async\s+)?\(",
    re.MULTILINE,
)
_GO_FUNC_RE = re.compile(
    r"func\s+(\w+)\s*\(([^)]*)\)",
    re.MULTILINE,
)


def _canonical_language(language: str) -> str:
    """Normalize caller-supplied language names to the canonical form."""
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


def _python_class_methods(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def collect(scope: ast.Module | ast.ClassDef, prefix: str) -> None:
        definitions = [
            node for node in scope.body
            if isinstance(node, ast.ClassDef)
            or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not is_python_overload_stub(node)
        ]
        counts = Counter(node.name for node in definitions)
        for node in definitions:
            if counts[node.name] != 1:
                continue
            qualified = prefix + node.name
            if isinstance(node, ast.ClassDef):
                collect(node, qualified + ".")
            elif prefix:
                methods[qualified] = node

    collect(tree, "")
    return methods


def _python_scoped_functions(
    source: str,
) -> tuple[dict[str, ast.FunctionDef | ast.AsyncFunctionDef], dict[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}, {}
    module_functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    return module_functions, _python_class_methods(tree)


def _extract_functions(source: str, language: str) -> list[str]:
    """Extract function names from implementation source."""
    lang = _canonical_language(language)
    if lang == "python":
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return []
        return [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
    if lang in tree_sitter_extract.SUPPORTED_LANGUAGES:
        names = tree_sitter_extract.function_names(source, lang, _safe_identifier)
        if names is not None:
            return list(names)
    if lang == "rust":
        return [m.group(1) for m in _RUST_FUNC_RE.finditer(source)]
    if lang in ("typescript", "javascript"):
        names = [m.group(1) for m in _TS_FUNC_RE.finditer(source)]
        names.extend(m.group(1) for m in _TS_ARROW_RE.finditer(source))
        return names
    if lang == "go":
        return [m.group(1) for m in _GO_FUNC_RE.finditer(source)]
    return []


# ---------------------------------------------------------------------------
# Spec atom extraction from .mm
# ---------------------------------------------------------------------------

_ATOM_DEF_RE = re.compile(
    r"atom\s+(\w+)\s*\(([^)]*)\)",
    re.MULTILINE,
)
_REQUIRES_RE = re.compile(r"requires\s*:\s*(.+?)(?:\n|ensures|effects|\{)", re.DOTALL)
_ENSURES_RE = re.compile(r"ensures\s*:\s*(.+?)(?:\n|effects|\{)", re.DOTALL)
_PYTHON_PROVENANCE_RE = re.compile(
    r"[^{]*\{[ \t]*\n[ \t]*// (?:python-source-name: (?P<name>\S+)|"
    r"python-method-name: (?P<method>\S+)|(?P<non_module>python-scope: non-module))"
    r"[ \t]*(?:\n|$)"
)


def _extract_spec_atoms(spec_source: str) -> list[dict[str, Any]]:
    """Extract atom name, params, requires, ensures from .mm source."""
    atoms: list[dict[str, Any]] = []
    # Split on atom definitions to handle multi-atom files
    parts = re.split(r"(?=atom\s+\w+\s*\()", spec_source)
    for part in parts:
        m = _ATOM_DEF_RE.search(part)
        if not m:
            continue
        name = m.group(1)
        params_raw = m.group(2).strip()
        params = [p.strip().split(":")[0].strip() for p in params_raw.split(",") if p.strip()]
        req_m = _REQUIRES_RE.search(part)
        ens_m = _ENSURES_RE.search(part)
        atom = {
            "name": name,
            "params": params,
            "requires": req_m.group(1).strip() if req_m else "",
            "ensures": ens_m.group(1).strip() if ens_m else "",
        }
        provenance = _PYTHON_PROVENANCE_RE.match(part, m.end())
        if provenance:
            source_name = provenance.group("name")
            method_name = provenance.group("method")
            if provenance.group("non_module"):
                atom["python_non_module"] = True
            elif source_name and source_name.isidentifier():
                atom["python_source_name"] = source_name
            elif method_name and "." in method_name and all(part.isidentifier() for part in method_name.split(".")):
                atom["python_method_name"] = method_name
        atoms.append(atom)
    return atoms


def _python_body_source(source: str, function: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    body_span = ast.copy_location(ast.Pass(), function.body[0])
    body_span.end_lineno = function.end_lineno
    body_span.end_col_offset = function.end_col_offset
    return ast.get_source_segment(source, body_span, padded=True) or ""


def _extract_function_body(source: str, language: str, function_name: str) -> str:
    """Return the body of ``function_name`` or the empty string if not found."""
    escaped = re.escape(function_name)
    lang = _canonical_language(language)
    if lang == "python":
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return ""
        function = min(
            (node for node in ast.walk(tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name),
            key=lambda node: node.lineno,
            default=None,
        )
        return _python_body_source(source, function) if function is not None else ""
    if lang in tree_sitter_extract.SUPPORTED_LANGUAGES:
        blocks = tree_sitter_extract.function_blocks(source, lang, _safe_identifier)
        if blocks is not None:
            for name, body in blocks:
                if name == function_name:
                    return body
    patterns: list[re.Pattern[str]] = []
    if lang == "rust":
        patterns.append(
            re.compile(
                rf"(?:pub\s+)?(?:async\s+)?fn\s+{escaped}\s*(?:<[^>]*>)?\s*\([^)]*\)[^\{{]*\{{(?P<body>[\s\S]*?)\}}",
                re.MULTILINE,
            )
        )
    elif lang in ("typescript", "javascript"):
        patterns.extend(
            [
                re.compile(
                    rf"(?:export\s+)?(?:async\s+)?function\s+{escaped}\s*(?:<[^>]*>)?\s*\([^)]*\)[^\{{]*\{{(?P<body>[\s\S]*?)\}}",
                    re.MULTILINE,
                ),
                re.compile(
                    # Allow an optional type annotation between the name and
                    # `=` (mirrors _TS_ARROW_RE) so bodies of declarations like
                    # `export const timingSafeEqual: TimingSafeEqual = async (...) => ...`
                    # are still analyzed for semantic gaps.
                    rf"(?:export\s+)?(?:const|let)\s+{escaped}\s*(?::\s*[^=;]+?)?\s*=\s*(?:async\s+)?\([^)]*\)\s*(?::[^=]+)?=>\s*(?P<body>\{{[\s\S]*?\}}|[^;\n]+)",
                    re.MULTILINE,
                ),
            ]
        )
    elif lang == "go":
        patterns.append(
            re.compile(
                rf"func\s+{escaped}\s*\([^)]*\)[^\{{]*\{{(?P<body>[\s\S]*?)\}}",
                re.MULTILINE,
            )
        )
    for pattern in patterns:
        match = pattern.search(source)
        if match:
            return match.group("body")
    return ""

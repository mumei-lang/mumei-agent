"""Post-hoc provenance derivation for extracted contract clauses.

The extraction pipeline emits ``requires``/``ensures`` clauses as plain
strings without recording where each clause came from. This module derives
that provenance after the fact by matching clause content against the audited
source: docstring text, annotations, and inferable body constructs. It never
guesses: when no evidence matches, the clause is reported as ``none`` rather
than completed by speculation, consistent with the conservative classification
design of ``spec_ambiguity``.

Source vocabulary:

``docstring``
    The clause's subject and modality both appear in the function's docstring,
    so the clause restates documented intent.

``annotation``
    The clause restates a fact carried by the parameter/return annotations
    (for example nullability of an ``Optional`` parameter).

``inference``
    No stated intent matches, but the clause corresponds to a construct the
    detectors key on in the body (for example a nonzero divisor clause where
    the parameter is used as a divisor).

``none``
    No provenance evidence found — including trivial clauses that state no
    intent at all.
"""
from __future__ import annotations

import ast
import re
from typing import Any

from agent.python_symbols import is_python_overload_stub, resolve_python_symbols, unique_python_method_names

_TRIVIAL_CLAUSES = frozenset({"", "true", "1", "none", "n/a"})

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER_RE = re.compile(r"(?<![\w.])(\d+)(?![\w.])")

# Modality words that signal a docstring sentence is stating a requirement
# rather than narrating behavior. Conservative: a docstring line must mention
# the clause subject *and* carry modality or the clause's numeric constant to
# count as provenance evidence.
_MODALITY_WORDS = frozenset(
    {
        "must", "never", "always", "required", "requires", "positive",
        "nonzero", "non-zero", "negative", "non-negative", "empty", "nonempty",
        "non-empty", "zero", "least", "most", "greater", "less", "equal",
        "exceed", "bounded", "bounded by", "invariant", "guarantee",
        "guaranteed", "raises", "raise", "error", "rejected", "reject",
    }
)

_CLAUSE_OPS = frozenset({"!=", "==", ">=", "<=", ">", "<"})


def _clause_tokens(clause: str) -> list[str]:
    return [w.lower() for w in _WORD_RE.findall(clause)]


def _clause_numbers(clause: str) -> set[str]:
    return set(_NUMBER_RE.findall(clause))


def _is_trivial(clause: object) -> bool:
    return not isinstance(clause, str) or clause.strip().lower() in _TRIVIAL_CLAUSES


def _match_docstring(
    clause: str,
    docstring_lines: list[tuple[int, str]],
    param_names: set[str],
) -> dict[str, Any] | None:
    """Return docstring provenance when a line states the clause's intent.

    Conservative rule: the line must mention a clause subject token that is a
    parameter name (or ``result``/``return`` for ensures-style subjects), and
    either carry a modality word or the clause's numeric constant.
    """
    tokens = set(_clause_tokens(clause))
    subjects = tokens & {p.lower() for p in param_names}
    if not subjects and not (tokens & {"result", "return", "returns"}):
        return None
    numbers = _clause_numbers(clause)
    for line_no, text in docstring_lines:
        low = text.lower()
        line_words = set(_clause_tokens(low))
        if subjects and not (subjects & line_words):
            continue
        if not subjects and not ({"result", "return", "returns"} & line_words):
            continue
        if numbers and numbers & set(_NUMBER_RE.findall(low)):
            return {"source": "docstring", "quote": text.strip(), "line": line_no}
        if _MODALITY_WORDS & line_words or any(mw in low for mw in ("non-zero", "non-empty", "non-negative")):
            return {"source": "docstring", "quote": text.strip(), "line": line_no}
    return None


def _match_annotation(
    clause: str,
    annotations: dict[str, str],
) -> dict[str, Any] | None:
    """Return annotation provenance for nullability/type-restatement clauses."""
    low = clause.lower()
    if "none" not in low and "optional" not in low:
        return None
    for param, annotation in annotations.items():
        if param.lower() in low and "optional" in annotation.lower():
            return {
                "source": "annotation",
                "quote": f"{param}: {annotation}".strip(),
                "line": None,
            }
    return None


def _divisor_params(body: str, param_names: set[str]) -> set[str]:
    """Parameters used as divisors in the body text (heuristic, Python-ish)."""
    divisors: set[str] = set()
    for param in param_names:
        if re.search(rf"[/%]\s*\(?\s*{re.escape(param)}\b", body) or re.search(
            rf"[/%]=\s*\(?\s*{re.escape(param)}\b", body
        ):
            divisors.add(param)
    return divisors


def _match_inference(
    clause: str,
    body: str,
    param_names: set[str],
) -> dict[str, Any] | None:
    """Return inference provenance when the clause keys on a body construct.

    Currently recognizes the canonical detector-derived shapes: nonzero
    divisor clauses (``x != 0`` / ``x > 0`` where ``x`` divides in the body).
    Anything else is left to ``none`` rather than guessed.
    """
    if not any(op in clause for op in _CLAUSE_OPS):
        return None
    tokens = set(_clause_tokens(clause))
    nil_match = re.fullmatch(r"\s*(\w+)\s*!=\s*nil\s*;?\s*", clause)
    if nil_match:
        ident = nil_match.group(1)
        deref = re.search(rf"[^\n]*\b{re.escape(ident)}\s*[.\[][^\n]*", body)
        if deref:
            return {"source": "inference", "quote": deref.group(0).strip(), "line": None}
    divisors = _divisor_params(body, param_names)
    for param in divisors:
        if param.lower() in tokens and re.search(r"(!=|>)\s*0\b", clause):
            snippet = ""
            match = re.search(rf"[^\n]*[/%]\s*\(?\s*{re.escape(param)}\b[^\n]*", body)
            if match:
                snippet = match.group(0).strip()
            return {"source": "inference", "quote": snippet or None, "line": None}
    return None


def derive_clause_provenance(
    clause: object,
    *,
    docstring_lines: list[tuple[int, str]],
    param_names: set[str],
    annotations: dict[str, str],
    body: str,
) -> dict[str, Any]:
    """Derive provenance for one clause. Never raises; never guesses."""
    if _is_trivial(clause):
        return {"source": "none", "quote": None, "line": None}
    assert isinstance(clause, str)
    for matcher in (
        lambda: _match_docstring(clause, docstring_lines, param_names),
        lambda: _match_annotation(clause, annotations),
        lambda: _match_inference(clause, body, param_names),
    ):
        provenance = matcher()
        if provenance is not None:
            return provenance
    return {"source": "none", "quote": None, "line": None}


def _python_function_data(
    source_code: str,
) -> dict[str, dict[str, Any]]:
    """Extract per-function docstrings, annotations, bodies and line numbers.

    Use the extracted atom names and unambiguous qualified method names.
    Parse failure yields an empty mapping.
    """
    try:
        tree = ast.parse(source_code)
    except (SyntaxError, ValueError):
        return {}
    lines = source_code.splitlines()
    symbols = resolve_python_symbols(tree)
    atom_names = {symbol.node: symbol.atom_name for symbol in symbols}
    method_names = unique_python_method_names(symbols)
    reserved_names = set(atom_names.values())
    out: dict[str, dict[str, Any]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name = atom_names.get(node)
        if name is None:
            if node.name in reserved_names or is_python_overload_stub(node):
                continue
            name = node.name
        docstring = ast.get_docstring(node) or ""
        doc_start = node.lineno
        # Locate the docstring's first line in source: it begins right after
        # the def line, so scan forward for the opening quote.
        docstring_lines: list[tuple[int, str]] = []
        if docstring:
            first_line = docstring.splitlines()[0].strip()
            for offset in range(node.lineno - 1, min(node.lineno + 6, len(lines))):
                if first_line and first_line in lines[offset]:
                    doc_start = offset + 1
                    break
            for index, text in enumerate(docstring.splitlines()):
                docstring_lines.append((doc_start + index, text))
        annotations: dict[str, str] = {}
        for arg in [*node.args.args, *node.args.kwonlyargs]:
            if arg.annotation is not None:
                annotations[arg.arg] = ast.unparse(arg.annotation)
        body_start = node.body[-1].end_lineno or node.lineno
        body = "\n".join(lines[node.lineno - 1 : body_start])
        out[name] = {
            "docstring_lines": docstring_lines,
            "annotations": annotations,
            "params": {a.arg for a in [*node.args.args, *node.args.kwonlyargs]},
            "body": body,
        }
        if method_name := method_names.get(name):
            out[method_name] = out[name]
    return out


def _split_clauses(clause: object) -> list[str]:
    """Split compound clauses on the mumei conjunction separator."""
    if not isinstance(clause, str):
        return []
    parts = [part.strip() for part in re.split(r"&&", clause) if part.strip()]
    return parts or [clause.strip()] if clause.strip() else []


def _go_param_names(params_text: str) -> set[str]:
    """Best-effort parameter names from a Go parameter list.

    Handles the grouped forms ``a, b int`` and ``x *T``. Unnamed parameters
    and single tokens that are types cannot always be distinguished; treating
    a lowercase leading token as a name is safe because provenance only ever
    degrades to ``none`` on a miss — it never invents evidence.
    """
    inner = params_text.strip().strip("()")
    names: set[str] = set()
    for part in inner.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        if len(tokens) >= 2:
            for name in tokens[:-1]:
                if re.fullmatch(r"[a-z_]\w*", name):
                    names.add(name)
        elif re.fullmatch(r"[a-z_]\w*", tokens[0]):
            names.add(tokens[0])
    return names


def _go_function_data(
    source_code: str,
) -> dict[str, dict[str, Any]]:
    """Extract per-function doc comments, parameters and bodies for Go.

    Uses the tree-sitter extraction pipeline shared with contract inference.
    Any failure yields an empty mapping, degrading every clause to ``none``.
    """
    try:
        from agent import tree_sitter_extract

        functions = tree_sitter_extract.extract_contract_functions(
            source_code, "go", lambda name: name
        )
    except Exception:
        return {}
    if not functions:
        return {}
    lines = source_code.splitlines()
    line_starts = [0]
    for line in lines:
        line_starts.append(line_starts[-1] + len(line) + 1)

    def _line_of(char: int) -> int:
        index = 0
        for start in line_starts:
            if start > char:
                break
            index += 1
        return index

    out: dict[str, dict[str, Any]] = {}
    for fn in functions:
        name = getattr(fn, "raw_name", "") or getattr(fn, "name", "")
        if not name:
            continue
        body = source_code[fn.body_start_char:fn.body_end_char]
        docstring_lines: list[tuple[int, str]] = []
        fn_line = _line_of(fn.start_char)
        line_index = fn_line - 2  # zero-based line above the declaration
        collected: list[tuple[int, str]] = []
        while line_index >= 0 and lines[line_index].lstrip().startswith("//"):
            collected.append((line_index + 1, lines[line_index].lstrip().lstrip("/").strip()))
            line_index -= 1
        docstring_lines = list(reversed(collected))
        out[name] = {
            "docstring_lines": docstring_lines,
            "annotations": {},
            "params": _go_param_names(getattr(fn, "params_text", "")),
            "body": body,
        }
    return out


def function_clause_provenance(
    source_code: str,
    language: str,
    function_name: str,
    clause_text: object,
) -> list[dict[str, Any]]:
    """Provenance rows for each clause of one function's requires/ensures.

    Shared entry point for consumers outside the atom-list pipeline (for
    example cross-validation's unenforced-precondition check). Degrades to
    ``none`` rows when the language or function is unsupported — never a
    guess.
    """
    if language == "python":
        functions = _python_function_data(source_code)
    elif language == "go":
        functions = _go_function_data(source_code)
    else:
        functions = {}
    data = functions.get(function_name, {})
    rows: list[dict[str, Any]] = []
    for clause in _split_clauses(clause_text):
        rows.append(
            derive_clause_provenance(
                clause,
                docstring_lines=data.get("docstring_lines", []),
                param_names=set(data.get("params", set())),
                annotations=data.get("annotations", {}),
                body=data.get("body", source_code),
            )
        )
    return rows


def all_inference_provenance(rows: list[dict[str, Any]]) -> bool:
    """True when every clause row is machine-inference derived (and nonempty)."""
    return bool(rows) and all(row.get("source") == "inference" for row in rows)


def derive_spec_provenance(
    atoms: list[dict[str, Any]],
    source_code: str,
    language: str,
) -> dict[str, dict[str, list[dict[str, Any]]]] | None:
    """Derive per-atom clause provenance for a forge-task-spec atom list.

    Returns ``{function_name: {"requires": [...], "ensures": [...]}}`` where
    each entry is ``{"clause": <text>, "source": ..., "quote": ..., "line":
    ...}``. Returns ``None`` when there is nothing to annotate (no atoms), and
    degrades to ``none`` provenance per clause for languages without a
    docstring extraction implementation — conservative absence, never a guess.
    """
    if not atoms:
        return None
    if language == "python":
        functions = _python_function_data(source_code)
    elif language == "go":
        functions = _go_function_data(source_code)
    else:
        functions = {}
    provenance: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for atom in atoms:
        if not isinstance(atom, dict):
            continue
        name = atom.get("name")
        if not isinstance(name, str) or not name:
            continue
        data = functions.get(name, {})
        docstring_lines = data.get("docstring_lines", [])
        annotations = data.get("annotations", {})
        params = set(data.get("params", set()))
        # Inputs in the atom are authoritative for parameter names even when
        # the language-specific extractor is unavailable.
        for input_spec in atom.get("inputs") or []:
            if isinstance(input_spec, dict) and isinstance(input_spec.get("name"), str):
                params.add(input_spec["name"])
        body = data.get("body", source_code)
        entry: dict[str, list[dict[str, Any]]] = {"requires": [], "ensures": []}
        for key in ("requires", "ensures"):
            for clause in _split_clauses(atom.get(key)):
                provenance_row = derive_clause_provenance(
                    clause,
                    docstring_lines=docstring_lines,
                    param_names=params,
                    annotations=annotations,
                    body=body,
                )
                entry[key].append({"clause": clause, **provenance_row})
        provenance[name] = entry
    return provenance or None

"""Suggest .mm migration skeletons for foreign-code functions."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from pathlib import Path
import re
from typing import Iterable

from agent.strategies.cross_validation_strategy_helpers import _python_scoped_functions
from agent.strategies.foreign_code_strategy import (
    ForeignCodeExtractor,
    ForeignCodeSpec,
    _clean_contracts,
    to_mumei_atom,
)


@dataclass
class MigrationHint:
    function_name: str
    priority: str
    reason: str
    skeleton: str
    next_step: str


def suggest_migration(
    function_name: str,
    source_code: str,
    language: str,
    issues: list[dict],
    *,
    clause_labels: bool = False,
) -> MigrationHint:
    """Generate a .mm migration skeleton for a function with issues."""
    specs = ForeignCodeExtractor().extract(source_code, language)
    methods = _qualified_methods(source_code, language, specs)
    return _build_hint(function_name, specs, methods, issues, clause_labels=clause_labels)


def _build_hint(
    function_name: str,
    specs: list[ForeignCodeSpec],
    methods: dict[str, ForeignCodeSpec],
    issues: list[dict],
    *,
    clause_labels: bool,
) -> MigrationHint:
    spec = methods.get(function_name) or _find_spec(function_name, specs)
    if getattr(spec, "inferred_preconditions", None):
        # Migration drafts seed from detector-inferred contracts (e.g. divisor
        # nonzero). Audit lanes never see these clauses; here they are merged
        # so the generated skeleton carries the strongest honest contract.
        spec = replace(
            spec,
            preconditions=[*spec.preconditions, *spec.inferred_preconditions],
        )
    relevant_issues = _issues_for_function(function_name, issues, methods)
    priority = _priority_for_issues(relevant_issues)
    if clause_labels:
        requires_labels = _requires_labels_for_spec(spec, relevant_issues)
        skeleton = _trusted_atom_to_atom(
            to_mumei_atom(spec, requires_labels=requires_labels)
        )
    else:
        skeleton = _trusted_atom_to_atom(to_mumei_atom(spec))
    reason = _reason_for_issues(relevant_issues)
    return MigrationHint(
        function_name=function_name if function_name in methods else spec.function_name,
        priority=priority,
        reason=reason,
        skeleton=skeleton,
        next_step=(
            "Save this skeleton as a .mm atom, then run "
            "uv run python -m agent generate --spec-file <extracted_spec.json>"
        ),
    )


def suggest_migration_for_file(
    code_file: str,
    language: str,
    validation_result: dict,
    *,
    clause_labels: bool = False,
) -> list[MigrationHint]:
    """Generate migration hints for all functions with issues in a file."""
    source_path = Path(code_file).expanduser().resolve()
    source_code = source_path.read_text(encoding="utf-8")
    specs = ForeignCodeExtractor().extract(source_code, language)
    methods = _qualified_methods(source_code, language, specs)
    issues = _issue_dicts(validation_result.get("issues", []))
    function_names = _function_names_with_issues(specs, issues, methods)
    hints = [
        _build_hint(
            name,
            specs,
            methods,
            issues,
            clause_labels=clause_labels,
        )
        for name in function_names
    ]
    covered = {_safe_name(hint.function_name) for hint in hints} | {
        _safe_name(name) for name in function_names
    }
    for name, verdict in suitability_verdicts(source_code, language).items():
        if not verdict["suitable"] or _safe_name(name) in covered:
            continue
        try:
            hint = _build_hint(
                name,
                specs,
                methods,
                issues,
                clause_labels=clause_labels,
            )
        except (ValueError, IndexError):
            continue
        hints.append(_retriage_hint(hint, verdict))
    return hints


def _retriage_hint(hint: MigrationHint, verdict: dict) -> MigrationHint:
    """Re-label a suitability-discovered hint so it can never read as defect
    or approval evidence: distinct ``triage`` priority plus an explicit
    recall-oriented reason carrying the classifier's evidence."""
    boundary = ""
    if verdict["boundary_notes"]:
        boundary = " Boundary: " + "; ".join(verdict["boundary_notes"]) + "."
    reason = (
        "suitability-based discovery (recall-oriented migration triage — not defect "
        "evidence, not approval evidence): function body is dominated by integer "
        f"arithmetic ({verdict['arithmetic_op_count']} arithmetic operations, no "
        f"string/regex/object-mutation features).{boundary}"
    )
    return replace(hint, priority="triage", reason=reason)


def hints_to_dicts(hints: Iterable[MigrationHint]) -> list[dict[str, str]]:
    return [asdict(hint) for hint in hints]


def _qualified_methods(
    source: str, language: str, specs: list[ForeignCodeSpec],
) -> dict[str, ForeignCodeSpec]:
    if language.strip().lower() != "python":
        return {}
    _, methods = _python_scoped_functions(source)
    specs_by_line = {spec.source_line: spec for spec in specs}
    return {
        name: specs_by_line[node.lineno]
        for name, node in methods.items()
        if node.lineno in specs_by_line
    }


def _find_spec(function_name: str, specs: list[ForeignCodeSpec]) -> ForeignCodeSpec:
    normalized = _safe_name(function_name)
    for spec in specs:
        if spec.function_name == normalized:
            return spec
    if specs:
        return specs[0]
    raise ValueError(f"function not found: {function_name}")


def _trusted_atom_to_atom(skeleton: str) -> str:
    return skeleton.replace("trusted atom ", "atom ", 1)


def _requires_labels_for_spec(
    spec: ForeignCodeSpec,
    issues: list[dict],
) -> dict[str, str]:
    preconditions = set(_clean_contracts(spec.preconditions))
    labels: dict[str, str] = {}
    for issue in issues:
        required_contracts = issue.get("required_contracts")
        if not isinstance(required_contracts, list) or any(
            not isinstance(contract, str) for contract in required_contracts
        ):
            continue
        label = issue.get("message")
        if not isinstance(label, str) or not label.strip():
            label = issue.get("kind")
        if not isinstance(label, str) or not label.strip():
            continue
        for contract in _clean_contracts(required_contracts):
            if contract in preconditions:
                labels.setdefault(contract, label)
    return labels


def _priority_for_issues(issues: list[dict]) -> str:
    kinds = {str(issue.get("kind", "")) for issue in issues}
    severities = {str(issue.get("severity", "")) for issue in issues}
    if kinds & {"postcondition_violated", "contradiction", "verification", "alignment"}:
        return "high"
    if "error" in severities or kinds & {"drift", "satisfiability", "overconstraint"}:
        return "medium"
    return "low"


def _reason_for_issues(issues: list[dict]) -> str:
    if not issues:
        return "No validation issue was provided; generated a low-priority migration skeleton."
    messages = [
        str(issue.get("message") or issue.get("kind") or "verification issue")
        for issue in issues
    ]
    return "; ".join(messages)


def _issue_dicts(raw_issues: object) -> list[dict]:
    if not isinstance(raw_issues, list):
        return []
    return [issue for issue in raw_issues if isinstance(issue, dict)]


def _function_names_with_issues(
    specs: list[ForeignCodeSpec],
    issues: list[dict],
    methods: dict[str, ForeignCodeSpec],
) -> list[str]:
    spec_names = [spec.function_name for spec in specs]
    targets = set(spec_names) | methods.keys()
    names: list[str] = []
    for issue in issues:
        candidate = _issue_target(issue, methods)
        if candidate in targets and candidate not in names:
            names.append(candidate)
    if names:
        return names
    return spec_names if issues else []


def _issues_for_function(
    function_name: str, issues: list[dict], methods: dict[str, ForeignCodeSpec],
) -> list[dict]:
    if not issues:
        return []
    relevant: list[dict] = []
    for issue in issues:
        candidate = _issue_target(issue, methods)
        message = str(issue.get("message") or "")
        if candidate == function_name or (
            candidate not in methods and function_name not in methods and function_name in message
        ):
            relevant.append(issue)
    return relevant or issues


def _issue_target(issue: dict, methods: dict[str, ForeignCodeSpec]) -> str:
    candidate = str(issue.get("function_name") or issue.get("location") or "").strip()
    if candidate:
        return candidate if candidate in methods else _safe_name(candidate)
    text = str(issue.get("message") or "")
    for match in re.finditer(r"`(\w+(?:\.\w+)+)`", text):
        if match[1] in methods:
            return match[1]
    match = re.search(r"`(?P<name>[A-Za-z_][A-Za-z0-9_]*)`", text)
    return _safe_name(match["name"]) if match else ""


def _safe_name(name: str) -> str:
    stripped = name.strip()
    if not stripped:
        return ""
    safe = re.sub(r"\W+", "_", stripped)
    if safe and safe[0].isdigit():
        return f"fn_{safe}"
    return safe


# --- suitability-based discovery (mumei-agent#1508) -------------------------
#
# Migration discovery was historically defect-triggered: only functions with
# verification violations or cross-validation gaps became candidates. Correct
# pure arithmetic code produces no defect signal, so strong real migration
# candidates (e.g. the dateutil easter method-3 arithmetic core) were never
# surfaced. The classifier below is the narrowest general improvement: it
# promotes functions whose bodies are dominated by integer arithmetic and
# simple control flow, and it never fabricates a defect — the emitted hint
# states explicitly that this is recall-oriented triage, not defect evidence
# and not approval evidence.

import ast

_ARITHMETIC_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)
_MIN_ARITHMETIC_OPS = 3

_STRING_METHODS = {
    "split", "strip", "lstrip", "rstrip", "replace", "format", "join", "encode",
    "decode", "startswith", "endswith", "upper", "lower", "title", "capitalize",
    "splitlines", "partition", "rpartition", "zfill", "center", "ljust", "rjust",
    "find", "index", "count", "casefold", "removeprefix", "removesuffix",
}
_REGEX_METHODS = {"match", "search", "findall", "finditer", "sub", "subn", "compile", "fullmatch"}
_IO_NAMES = {"open", "print", "input"}
_IO_MODULES = {"os", "sys", "io", "socket", "requests", "urllib", "httpx", "subprocess", "shutil", "pathlib"}
_CONTAINER_MUTATORS = {"append", "extend", "insert", "pop", "remove", "clear", "update", "add", "discard", "sort"}


def _dotted_root(node: ast.AST) -> str:
    """Root name of a (possibly dotted) attribute chain, else empty string."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


def _constructor_call(node: ast.Call) -> str | None:
    """Class-like constructor call name (capitalized) for boundary notes."""
    func = node.func
    if isinstance(func, ast.Name) and func.id[:1].isupper():
        return func.id
    if isinstance(func, ast.Attribute) and func.attr[:1].isupper():
        return f"{_dotted_root(func)}.{func.attr}"
    return None


def classify_function_suitability(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict:
    """Classify one python function for verification-suitability discovery.

    Returns a dict with ``suitable`` plus explainable evidence:
    ``arithmetic_op_count``, ``disqualifying_features`` (each a string naming
    the feature and why it blocks promotion) and ``boundary_notes`` (terminal
    object construction that a migration must treat as deliberate refinement,
    never host fidelity)."""
    if isinstance(node, ast.AsyncFunctionDef):
        return {
            "suitable": False,
            "arithmetic_op_count": 0,
            "disqualifying_features": ["async function: effectful control flow is outside the arithmetic slice"],
            "boundary_notes": [],
        }
    arithmetic_ops = 0
    disqualifying: list[str] = []
    boundary_notes: list[str] = []
    has_return_value = False
    for child in ast.walk(node):
        if isinstance(child, ast.BinOp) and isinstance(child.op, _ARITHMETIC_OPS):
            arithmetic_ops += 1
        elif isinstance(child, ast.AugAssign) and isinstance(child.op, _ARITHMETIC_OPS):
            arithmetic_ops += 1
        elif isinstance(child, ast.Return) and child.value is not None:
            has_return_value = True
        elif isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Attribute):
                    disqualifying.append(
                        "object attribute mutation: state lives outside local arithmetic variables"
                    )
                elif isinstance(target, ast.Subscript):
                    disqualifying.append(
                        "container mutation by subscript: data-structure manipulation is outside the arithmetic slice"
                    )
        elif isinstance(child, (ast.Yield, ast.YieldFrom)):
            disqualifying.append("generator: streaming control flow is outside the arithmetic slice")
        elif isinstance(child, ast.Await):
            disqualifying.append("await: effectful control flow is outside the arithmetic slice")
        elif isinstance(child, ast.Call):
            func = child.func
            constructor = _constructor_call(child)
            if constructor:
                note = (
                    f"terminal constructor call {constructor}(...): the host object type is not "
                    "representable in .mm — migration requires deliberate refinement, not host fidelity"
                )
                if note not in boundary_notes:
                    boundary_notes.append(note)
            if isinstance(func, ast.Name):
                if func.id in _IO_NAMES:
                    disqualifying.append(f"I/O call {func.id}(...): external effects are outside the arithmetic slice")
            elif isinstance(func, ast.Attribute):
                root = _dotted_root(func)
                if root in _IO_MODULES:
                    disqualifying.append(f"module {root}.* call: external effects are outside the arithmetic slice")
                elif root == "re" or func.attr in _REGEX_METHODS and root == "re":
                    disqualifying.append("regex use: string matching is outside the arithmetic slice")
                elif func.attr in _STRING_METHODS:
                    disqualifying.append(
                        f"string method .{func.attr}(...): string manipulation is outside the arithmetic slice"
                    )
                elif func.attr in _CONTAINER_MUTATORS and root not in {"math"}:
                    disqualifying.append(
                        f"container mutator .{func.attr}(...): data-structure manipulation is outside the arithmetic slice"
                    )
    # dedupe preserving order
    disqualifying = list(dict.fromkeys(disqualifying))
    suitable = (
        arithmetic_ops >= _MIN_ARITHMETIC_OPS
        and not disqualifying
        and has_return_value
    )
    return {
        "suitable": suitable,
        "arithmetic_op_count": arithmetic_ops,
        "disqualifying_features": disqualifying,
        "boundary_notes": boundary_notes,
    }


def suitability_verdicts(source_code: str, language: str) -> dict[str, dict]:
    """Classify every python function in *source_code* by simple name.

    Non-python languages return an empty mapping in this slice — the
    classifier is deliberately narrow rather than guessed across languages."""
    if language.strip().lower() != "python":
        return {}
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return {}
    verdicts: dict[str, dict] = {}
    for child in ast.walk(tree):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            verdicts.setdefault(child.name, classify_function_suitability(child))
    return verdicts

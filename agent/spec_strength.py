"""Semantic specification strength comparison and weakening guard (Slice A).

Compares a prior and revised Mumei contract ``(requires, ensures)`` pair using
Z3 to classify logical strength transitions without permitting silent
weakening or vacuous tightening:

- ``monotone_strengthening``: ``before_requires => after_requires`` and
  ``(after_requires && after_ensures) => before_ensures`` (non-vacuous,
  satisfiable, strictly stronger or broader contract).
- ``domain_narrowing_with_guard``: ``after_requires`` strictly narrows
  ``before_requires`` while remaining satisfiable, and ``after_ensures`` is not
  weakened on the narrowed domain.
- ``equivalent``: preconditions and postconditions are logically equivalent.
- ``weakening``: postcondition is relaxed/dropped/tautologized, or
  ``after_requires`` becomes unsatisfiable (vacuous tightening).
- ``incomparable``: neither strengthening nor weakening holds (e.g. business
  policy tradeoffs or contradictory postconditions).
- ``not_checkable``: fail-closed fallback when any clause falls outside the
  decidable fragment or Z3 returns ``unknown``/timeout.

Trust boundary: logical strength comparison checks formal implication between
two written contracts only. It never establishes business adequacy, intent
fidelity, or implementation correctness.

Schema: ``mumei-agent.spec-strength/v1``
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

import z3

from agent.cross_validation_z3 import _clause_to_z3
from agent.spec_validation import parse_mm_atoms

SCHEMA = "mumei-agent.spec-strength/v1"

STRENGTH_RELATIONS = (
    "monotone_strengthening",
    "domain_narrowing_with_guard",
    "equivalent",
    "weakening",
    "incomparable",
    "not_checkable",
)

AUTO_PROVISIONAL_ELIGIBLE_RELATIONS = frozenset({
    "monotone_strengthening",
    "domain_narrowing_with_guard",
})

INTERPRETATION_CEILING = (
    "logical contract-implication evidence only — compares written requires/ensures "
    "formulas in Z3 integer arithmetic. It never establishes business adequacy, "
    "intent fidelity, approval, or implementation correctness."
)

_FORBIDDEN_OPERATORS = ("==>", "<=>")


def _strip_outer_parens(expr: str) -> str:
    text = expr.strip()
    while len(text) >= 2 and text[0] == "(" and text[-1] == ")":
        depth = 0
        in_string: str | None = None
        escape = False
        closes_at_end = True
        for idx, ch in enumerate(text):
            if in_string is not None:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_string:
                    in_string = None
                continue
            if ch in ('"', "'"):
                in_string = ch
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(text) - 1:
                    closes_at_end = False
                    break
        if closes_at_end and depth == 0:
            text = text[1:-1].strip()
        else:
            break
    return text


def _split_top_level_implication(expr: str) -> tuple[str, str] | None:
    """Split ``expr`` at the first depth-0 ``=>`` (right-associative implication)."""
    depth = 0
    in_string: str | None = None
    escape = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_string is not None:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_string = ch
            i += 1
            continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif depth == 0 and expr[i : i + 2] == "=>":
            # Guard against `==>` and `<=>` (also rejected earlier).
            prev_ch = expr[i - 1] if i > 0 else ""
            if prev_ch not in ("=", "<"):
                return expr[:i].strip(), expr[i + 2 :].strip()
        i += 1
    return None


def _contains_forbidden_operator(expr: str) -> str | None:
    """Detect display/non-canonical operators outside string literals."""
    in_string: str | None = None
    escape = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_string is not None:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_string = ch
            i += 1
            continue
        for op in _FORBIDDEN_OPERATORS:
            if expr[i : i + len(op)] == op:
                return op
        i += 1
    return None


def _rewrite_unary_bang(expr: str) -> str:
    """Rewrite unary ``!`` (not ``!=``) outside strings into Python ``not ``."""
    out: list[str] = []
    in_string: str | None = None
    escape = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_string is not None:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_string = ch
            out.append(ch)
            i += 1
            continue
        if ch == "!" and (i + 1 >= n or expr[i + 1] != "="):
            out.append(" not ")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _rewrite_bool_literals(expr: str) -> str:
    """Rewrite standalone lowercase ``true``/``false`` outside strings to Python bools."""
    # Split around string literals to avoid mutating quoted text.
    tokens = re.split(r"('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")", expr)
    for idx in range(0, len(tokens), 2):
        tokens[idx] = re.sub(r"\btrue\b", "True", tokens[idx])
        tokens[idx] = re.sub(r"\bfalse\b", "False", tokens[idx])
    return "".join(tokens)


def _split_top_level_binary(expr: str, op: str) -> list[str]:
    """Split ``expr`` on depth-0 occurrences of ``op`` outside string literals."""
    parts: list[str] = []
    depth = 0
    in_string: str | None = None
    escape = False
    start = 0
    i = 0
    n = len(expr)
    op_len = len(op)
    while i < n:
        ch = expr[i]
        if in_string is not None:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_string = ch
            i += 1
            continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif depth == 0 and expr[i : i + op_len] == op:
            parts.append(expr[start:i].strip())
            i += op_len
            start = i
            continue
        i += 1
    parts.append(expr[start:].strip())
    return parts


def _parse_clause_to_z3(
    clause: str,
    symbols: dict[str, z3.IntNumRef | z3.ArithRef],
) -> tuple[z3.BoolRef | None, list[str]]:
    """Lower a Mumei boolean clause to a single Z3 BoolRef, fail-closed on errors."""
    text = _strip_outer_parens(clause.strip().rstrip(";"))
    if not text or text.lower() == "true":
        return z3.BoolVal(True), []
    if text.lower() == "false":
        return z3.BoolVal(False), []

    forbidden = _contains_forbidden_operator(text)
    if forbidden is not None:
        return None, [f"Non-canonical operator {forbidden!r} is rejected fail-closed"]

    # Precedence (lowest to highest): `=>`, `||`, `&&`, unary `!`, atomic.
    implication_parts = _split_top_level_implication(text)
    if implication_parts is not None:
        lhs_text, rhs_text = implication_parts
        if not lhs_text or not rhs_text:
            return None, [f"Incomplete implication clause: {text!r}"]
        lhs_ref, lhs_errs = _parse_clause_to_z3(lhs_text, symbols)
        rhs_ref, rhs_errs = _parse_clause_to_z3(rhs_text, symbols)
        if lhs_errs or rhs_errs or lhs_ref is None or rhs_ref is None:
            return None, lhs_errs + rhs_errs
        return z3.Implies(lhs_ref, rhs_ref), []

    or_parts = _split_top_level_binary(text, "||")
    if len(or_parts) > 1:
        if any(not p for p in or_parts):
            return None, [f"Incomplete disjunction clause: {text!r}"]
        refs: list[z3.BoolRef] = []
        errs: list[str] = []
        for part in or_parts:
            r, e = _parse_clause_to_z3(part, symbols)
            if e or r is None:
                errs.extend(e)
            else:
                refs.append(r)
        if errs:
            return None, errs
        return z3.Or(*refs), []

    and_parts = _split_top_level_binary(text, "&&")
    if len(and_parts) > 1:
        if any(not p for p in and_parts):
            return None, [f"Incomplete conjunction clause: {text!r}"]
        refs = []
        errs = []
        for part in and_parts:
            r, e = _parse_clause_to_z3(part, symbols)
            if e or r is None:
                errs.extend(e)
            else:
                refs.append(r)
        if errs:
            return None, errs
        return z3.And(*refs), []

    if text.startswith("!") and not text.startswith("!="):
        inner = text[1:].strip()
        if not inner:
            return None, [f"Incomplete negation clause: {text!r}"]
        inner_ref, inner_errs = _parse_clause_to_z3(inner, symbols)
        if inner_errs or inner_ref is None:
            return None, inner_errs
        return z3.Not(inner_ref), []

    rewritten = _rewrite_bool_literals(_rewrite_unary_bang(text))
    exprs, warnings = _clause_to_z3(rewritten, symbols)
    if warnings:
        return None, warnings
    if not exprs:
        return z3.BoolVal(True), []
    if len(exprs) == 1:
        return exprs[0], []
    return z3.And(*exprs), []


def _collect_uninterpreted_vars(
    formulas: list[z3.BoolRef],
) -> tuple[dict[str, z3.ExprRef], list[str]]:
    """Collect uninterpreted 0-arity Z3 constants and detect mixed-sort collisions."""
    by_name: dict[str, z3.ExprRef] = {}
    mixed: set[str] = set()
    visited: set[int] = set()
    stack: list[z3.ExprRef] = list(formulas)
    while stack:
        node = stack.pop()
        nid = node.get_id()
        if nid in visited:
            continue
        visited.add(nid)
        if z3.is_const(node) and node.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            name = node.decl().name()
            existing = by_name.get(name)
            if existing is None:
                by_name[name] = node
            elif existing.sort() != node.sort():
                mixed.add(name)
        else:
            stack.extend(node.children())
    errors = [
        f"symbol {name!r} used with conflicting Z3 sorts (e.g. Bool and Int) — fail closed"
        for name in sorted(mixed)
    ]
    return by_name, errors


def _strip_mm_comments(source: str) -> tuple[str, list[str]]:
    """Strip ``//`` line comments outside string literals; reject unsupported ``/* ... */``."""
    out: list[str] = []
    errors: list[str] = []
    in_string: str | None = None
    escape = False
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if in_string is not None:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_string = ch
            out.append(ch)
            i += 1
            continue
        if source[i : i + 2] == "//":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if source[i : i + 2] in ("/*", "*/"):
            errors.append(
                "unsupported block comment syntax ('/*' / '*/') in .mm source — fail closed"
            )
            return "", errors
        out.append(ch)
        i += 1
    return "".join(out), errors


def _z3_check_sat(formula: z3.BoolRef, timeout_ms: int) -> bool | None:
    """Return True if SAT, False if UNSAT, None if unknown/timeout."""
    solver = z3.Solver()
    solver.set("timeout", timeout_ms)
    solver.add(formula)
    res = solver.check()
    if res == z3.sat:
        return True
    if res == z3.unsat:
        return False
    return None


def _z3_implies(premise: z3.BoolRef, conclusion: z3.BoolRef, timeout_ms: int) -> bool | None:
    """Return True if ``premise => conclusion`` is valid, False if counterexample exists, None if unknown."""
    sat_neg = _z3_check_sat(z3.And(premise, z3.Not(conclusion)), timeout_ms)
    if sat_neg is None:
        return None
    return not sat_neg


def _spec_digest(requires: str, ensures: str) -> str:
    payload = f"requires:{requires.strip()}\nensures:{ensures.strip()}".encode()
    return hashlib.sha256(payload).hexdigest()


def compare_spec_strength(
    *,
    before_requires: str,
    before_ensures: str,
    after_requires: str,
    after_ensures: str,
    atom: str = "",
    timeout_ms: int = 2000,
) -> dict[str, Any]:
    """Compare logical strength of two ``(requires, ensures)`` contracts via Z3.

    Fail-closed: any parse warning, unsupported syntax, non-canonical operator,
    or solver timeout returns ``strength_relation == "not_checkable"`` and
    ``auto_provisional_eligible == False``.
    """
    symbols: dict[str, z3.IntNumRef | z3.ArithRef] = {}
    errors: list[str] = []

    b_req, e1 = _parse_clause_to_z3(before_requires, symbols)
    b_ens, e2 = _parse_clause_to_z3(before_ensures, symbols)
    a_req, e3 = _parse_clause_to_z3(after_requires, symbols)
    a_ens, e4 = _parse_clause_to_z3(after_ensures, symbols)
    errors.extend(e1 + e2 + e3 + e4)

    base_result: dict[str, Any] = {
        "schema": SCHEMA,
        "atom": atom,
        "before_spec_sha256": _spec_digest(before_requires, before_ensures),
        "after_spec_sha256": _spec_digest(after_requires, after_ensures),
        "strength_relation": "not_checkable",
        "is_weakening": False,
        "vacuity_checked": False,
        "vacuous": None,
        "contract_satisfiable": None,
        "auto_provisional_eligible": False,
        "reasons": [],
        "checks": {},
        "interpretation_ceiling": INTERPRETATION_CEILING,
    }

    if errors or b_req is None or b_ens is None or a_req is None or a_ens is None:
        base_result["reasons"] = errors or ["failed to lower contract clauses to Z3"]
        return base_result

    vars_by_name, sort_errors = _collect_uninterpreted_vars([b_req, b_ens, a_req, a_ens])
    if sort_errors:
        base_result["reasons"] = sort_errors
        return base_result

    after_req_sat = _z3_check_sat(a_req, timeout_ms)
    after_contract_sat = _z3_check_sat(z3.And(a_req, a_ens), timeout_ms)
    # Realizability check: every allowed input under `after_requires` must admit
    # at least one `result` satisfying `after_ensures` (not just one input/result pair).
    # When `result` does not appear in `after_ensures`, `exists result: a_ens` reduces
    # to `a_ens`, so any input satisfying `a_req && !a_ens` is unrealizable.
    result_var = vars_by_name.get("result")
    if after_req_sat is True:
        unrealizable_formula = (
            z3.And(a_req, z3.ForAll([result_var], z3.Not(a_ens)))
            if result_var is not None
            else z3.And(a_req, z3.Not(a_ens))
        )
        unrealizable_input = _z3_check_sat(unrealizable_formula, timeout_ms)
        after_contract_realizable: bool | None = (
            None if unrealizable_input is None else (not unrealizable_input)
        )
    else:
        after_contract_realizable = after_contract_sat

    before_ens_taut = _z3_implies(b_req, b_ens, timeout_ms)
    after_ens_taut = _z3_implies(a_req, a_ens, timeout_ms)

    if any(
        v is None
        for v in (
            after_req_sat,
            after_contract_sat,
            after_contract_realizable,
            before_ens_taut,
            after_ens_taut,
        )
    ):
        base_result["reasons"] = ["Z3 returned unknown/timeout during vacuity or satisfiability checks"]
        return base_result

    req_before_implies_after = _z3_implies(b_req, a_req, timeout_ms)
    req_after_implies_before = _z3_implies(a_req, b_req, timeout_ms)
    ens_after_implies_before = _z3_implies(z3.And(a_req, a_ens), b_ens, timeout_ms)
    ens_before_implies_after = _z3_implies(z3.And(a_req, b_ens), a_ens, timeout_ms)

    if any(
        v is None
        for v in (
            req_before_implies_after,
            req_after_implies_before,
            ens_after_implies_before,
            ens_before_implies_after,
        )
    ):
        base_result["reasons"] = ["Z3 returned unknown/timeout during strength implication checks"]
        return base_result

    checks = {
        "after_requires_satisfiable": bool(after_req_sat),
        "after_contract_satisfiable": bool(after_contract_sat),
        "after_contract_realizable": bool(after_contract_realizable),
        "before_ensures_tautological": bool(before_ens_taut),
        "after_ensures_tautological": bool(after_ens_taut),
        "req_before_implies_after": bool(req_before_implies_after),
        "req_after_implies_before": bool(req_after_implies_before),
        "ens_after_implies_before_on_after_req": bool(ens_after_implies_before),
        "ens_before_implies_after_on_after_req": bool(ens_before_implies_after),
    }

    reasons: list[str] = []
    vacuous = False
    relation: str

    if not after_req_sat:
        relation = "weakening"
        vacuous = True
        reasons.append("after_requires_unsatisfiable: vacuous precondition tightening")
    elif not after_contract_sat:
        relation = "incomparable"
        reasons.append("after_contract_unsatisfiable: requires && ensures has no satisfying model")
    elif not after_contract_realizable:
        relation = "incomparable"
        reasons.append(
            "after_contract_unrealizable: some allowed input under after_requires has no satisfying result"
        )
    elif after_ens_taut and not before_ens_taut:
        relation = "weakening"
        vacuous = True
        reasons.append("after_ensures_tautological: postcondition degraded to a tautology")
    elif (
        req_before_implies_after
        and req_after_implies_before
        and ens_after_implies_before
        and ens_before_implies_after
    ):
        relation = "equivalent"
        reasons.append("requires and ensures are logically equivalent")
    elif req_before_implies_after and ens_after_implies_before:
        relation = "monotone_strengthening"
        if not req_after_implies_before:
            reasons.append("precondition widened without weakening postcondition")
        if not ens_before_implies_after:
            reasons.append("postcondition strictly strengthened")
    elif req_after_implies_before and not req_before_implies_after and ens_after_implies_before:
        relation = "domain_narrowing_with_guard"
        reasons.append("precondition strictly narrowed with satisfiable guard while preserving/strengthening ensures")
    elif ens_before_implies_after and not ens_after_implies_before:
        relation = "weakening"
        reasons.append("postcondition strictly weakened on after_requires domain")
    else:
        relation = "incomparable"
        reasons.append("before and after contracts are logically incomparable (potential policy tradeoff)")

    is_weakening = relation == "weakening"
    contract_ok = bool(after_contract_sat) and bool(after_contract_realizable)
    eligible = (
        relation in AUTO_PROVISIONAL_ELIGIBLE_RELATIONS
        and not vacuous
        and contract_ok
    )

    base_result.update({
        "strength_relation": relation,
        "is_weakening": is_weakening,
        "vacuity_checked": True,
        "vacuous": vacuous,
        "contract_satisfiable": contract_ok,
        "auto_provisional_eligible": eligible,
        "reasons": reasons,
        "checks": checks,
    })
    return base_result


def compare_atom_specs(
    before_source: str,
    after_source: str,
    atom_name: str | None = None,
    *,
    timeout_ms: int = 2000,
) -> dict[str, Any]:
    """Extract an atom's ``requires``/``ensures`` from two ``.mm`` sources and compare strength."""
    cleaned_before, before_comment_errors = _strip_mm_comments(before_source)
    cleaned_after, after_comment_errors = _strip_mm_comments(after_source)
    if before_comment_errors or after_comment_errors:
        return {
            "schema": SCHEMA,
            "atom": atom_name or "",
            "before_spec_sha256": "",
            "after_spec_sha256": "",
            "strength_relation": "not_checkable",
            "is_weakening": False,
            "vacuity_checked": False,
            "vacuous": None,
            "contract_satisfiable": None,
            "auto_provisional_eligible": False,
            "reasons": before_comment_errors + after_comment_errors,
            "checks": {},
            "interpretation_ceiling": INTERPRETATION_CEILING,
        }
    before_atoms = {a["name"]: a for a in parse_mm_atoms(cleaned_before)}
    after_atoms = {a["name"]: a for a in parse_mm_atoms(cleaned_after)}

    if atom_name is None:
        common = sorted(set(before_atoms) & set(after_atoms))
        if len(common) != 1:
            return {
                "schema": SCHEMA,
                "atom": "",
                "before_spec_sha256": "",
                "after_spec_sha256": "",
                "strength_relation": "not_checkable",
                "is_weakening": False,
                "vacuity_checked": False,
                "vacuous": None,
                "contract_satisfiable": None,
                "auto_provisional_eligible": False,
                "reasons": [
                    f"expected exactly one common atom when atom_name is omitted, found {common!r}"
                ],
                "checks": {},
                "interpretation_ceiling": INTERPRETATION_CEILING,
            }
        atom_name = common[0]

    if atom_name not in before_atoms or atom_name not in after_atoms:
        return {
            "schema": SCHEMA,
            "atom": atom_name,
            "before_spec_sha256": "",
            "after_spec_sha256": "",
            "strength_relation": "not_checkable",
            "is_weakening": False,
            "vacuity_checked": False,
            "vacuous": None,
            "contract_satisfiable": None,
            "auto_provisional_eligible": False,
            "reasons": [f"atom {atom_name!r} missing from before or after source"],
            "checks": {},
            "interpretation_ceiling": INTERPRETATION_CEILING,
        }

    b_atom = before_atoms[atom_name]
    a_atom = after_atoms[atom_name]
    b_req = " && ".join(f"({c})" for c in b_atom["requires"]) if b_atom["requires"] else "true"
    b_ens = " && ".join(f"({c})" for c in b_atom["ensures"]) if b_atom["ensures"] else "true"
    a_req = " && ".join(f"({c})" for c in a_atom["requires"]) if a_atom["requires"] else "true"
    a_ens = " && ".join(f"({c})" for c in a_atom["ensures"]) if a_atom["ensures"] else "true"

    return compare_spec_strength(
        before_requires=b_req,
        before_ensures=b_ens,
        after_requires=a_req,
        after_ensures=a_ens,
        atom=atom_name,
        timeout_ms=timeout_ms,
    )

"""Audit reporting and shaping helpers."""
from __future__ import annotations

from dataclasses import asdict, is_dataclass

from agent import telemetry
import ast
import json
from pathlib import Path
import re
from typing import Collection, Literal, Mapping, Sequence

from agent.audit_findings import (
    build_directory_findings,
    capture_mutation_evidence,
    build_directory_triage,
    build_file_findings,
    build_file_triage,
    build_finding_summary,
)
from agent.audit_models import AuditDirectoryResult, AuditResult
from agent.cross_validation_models import ForeignCodeVerdict
from agent.prompts.report_formatter import (
    format_counterexample,
    format_violated_ensures_clause,
)
from agent.report_formatter import format_result_report
from agent.spec_ambiguity import SpecAmbiguity
from agent.strategies.cross_validation_strategy import CrossValidationReport
from agent.strategies.foreign_code_strategy_helpers import _safe_identifier as _foreign_identifier
from agent.strategies.spec_health_strategy import SpecHealthReport


def _forge_task_to_mumei_source(
    spec: dict[str, object], *, python_source_names: Collection[str] | None = None,
    python_non_module_names: Collection[str] = (),
    python_method_names: Mapping[str, str] | None = None,
) -> str:
    atoms = _dict_list(spec.get("atoms"))
    if not atoms and "name" in spec:
        atoms = [spec]
    blocks = [
        _forge_atom_to_mumei(
            atom, python_source_names=python_source_names, python_non_module_names=python_non_module_names,
            python_method_names=python_method_names,
        )
        for atom in atoms
    ]
    return "\n\n".join(blocks) + ("\n" if blocks else "")

def _forge_atom_to_mumei(
    atom: dict[str, object], *, python_source_names: Collection[str] | None = None,
    python_non_module_names: Collection[str] = (),
    python_method_names: Mapping[str, str] | None = None,
) -> str:
    raw_name = _string_value(atom.get("name"), "audited_atom")
    name = _foreign_identifier(raw_name, preserve_identifier=True) if python_source_names is not None else _safe_identifier(raw_name)
    provenance = (
        [f"    // python-source-name: {raw_name}"]
        if python_source_names is not None and raw_name.isidentifier() and raw_name in python_source_names
        else []
    )
    if raw_name in python_non_module_names:
        method_name = python_method_names.get(raw_name) if python_method_names is not None else None
        provenance = (
            [f"    // python-method-name: {method_name}"]
            if method_name is not None else ["    // python-scope: non-module"]
        )
    params = _format_params(atom.get("params") or atom.get("inputs"))
    return_type = _string_value(atom.get("return_type"), "i64")
    requires = _coerce_to_boolean_clause(
        _contract_text(atom.get("requires"), "true")
    )
    ensures = _coerce_to_boolean_clause(
        _contract_text(atom.get("ensures"), "true")
    )
    default_value = _default_literal(return_type)
    # mumei has no unit literal: `()` in a body is a syntax error, which is
    # parse-breaking and kills validation for every atom in the file. Unit
    # returns emit an empty body instead — the most honest placeholder for a
    # trusted atom that returns nothing.
    body_lines = ["    body: {", f"        {default_value}", "    }"] if default_value else ["    body: {", "    }"]
    return "\n".join(
        [
            f"trusted atom {name}({params}) -> {return_type} {{",
            *provenance,
            f"    requires: {requires};",
            f"    ensures: {ensures};",
            *body_lines,
            "}",
        ]
    )

def _format_params(value: object) -> str:
    if not isinstance(value, list):
        return ""
    params: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = _safe_identifier(_string_value(item.get("name"), "arg"))
        type_name = _string_value(item.get("type"), "i64")
        params.append(f"{name}: {type_name}")
    return ", ".join(params)

def _contract_text(value: object, default: str) -> str:
    if isinstance(value, str):
        text = value.strip()
        return text or default
    if isinstance(value, list):
        parts = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return " && ".join(parts) if parts else default
    return default


_NATURAL_LANGUAGE_RE = re.compile(
    r"\b(?:has|have|contains?|holds?|includes?|excludes?|does|did|is|are|was|were|"
    r"be|been|being|am|not|no|yes|any|all|each|every|some|none|least|most|exactly|only|"
    r"always|never|should|must|will|would|can|could|may|might|shall|often|sometimes|usually|"
    r"already|still|yet|just|also|too|very|such|so|like|than|then|into|onto|upon|within|"
    r"without|outside|inside|across|around|over|under|off|on|in|at|by|with|from|to|of|for|"
    r"and|or|but|above|below|between|among|through|during|before|after|while|when|where|"
    r"because|since|although|unless|until|if|else|whether|rather|instead)\b",
    re.IGNORECASE,
)


def _has_natural_language_word(clause: str) -> bool:
    """Return True when ``clause`` contains an English word used as prose."""
    for match in _NATURAL_LANGUAGE_RE.finditer(clause):
        after = clause[match.end():]
        # Method/function calls like ``contains(x)`` or ``s.contains(x)`` are not prose.
        if re.match(r"\s*\(", after):
            continue
        before = clause[:match.start()]
        if re.search(r"\.\s*$", before):
            continue
        return True
    return False


def _is_boolean_like_clause(clause: str) -> bool:
    """Heuristic: does ``clause`` look like a Mumei boolean expression?"""
    text = clause.strip()
    if not text:
        return True
    lowered = text.lower()
    if lowered in {"true", "false"}:
        return True
    # Contains a comparison/logical operator or a quantifier.
    if re.search(r"==|!=|<=|>=|<|>|\|\||&&|\bforall\b|\bexists\b", lowered):
        return True
    # Unary ``!`` applied to a field path is typically a non-boolean null check
    # in Mumei (e.g., ``! result.layout.allocator``), so treat it as prose.
    if re.fullmatch(r"!\s*[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+", text):
        return False
    if _has_natural_language_word(text):
        return False
    return True


def _coerce_to_boolean_clause(clause: str, default: str = "true") -> str:
    """Return ``clause`` if it looks boolean, otherwise ``default`` (typically ``true``)."""
    return clause if _is_boolean_like_clause(clause) else default


_MALFORMED_HEX_LITERAL_RE = re.compile(r"\b\d+\s+x[0-9a-fA-F]+")
_MALFORMED_OPERATOR_RE = re.compile(
    r"(?:<=|>=|==|!=)\s*[<>]=?|(?<![<>=!])[<>](?![<>=])\s*(?:<=|>=|==|!=|[<>])"
)


def _spec_atoms(spec: dict[str, object]) -> list[dict]:
    atoms = _dict_list(spec.get("atoms"))
    if not atoms and "name" in spec:
        atoms = [spec]
    return atoms


def _atom_has_malformed_clauses(atom: dict) -> bool:
    for clause_name in ("requires", "ensures"):
        clause = _contract_text(atom.get(clause_name), "true")
        if _MALFORMED_HEX_LITERAL_RE.search(clause) or _MALFORMED_OPERATOR_RE.search(clause):
            return True
    return False


_EXPLICIT_BOOLEAN_FRAGMENT_RE = re.compile(
    r"==|!=|<=|>=|\bforall\b|\bexists\b|\s<\s|\s>\s",
    re.IGNORECASE,
)


def _explicit_boolean_fragment(text: str) -> bool:
    fragment = text.strip().lower()
    if fragment in {"true", "false"}:
        return True
    if re.search(r"(?:==|!=|<=|>=|<|>)\s*$", fragment):
        return False
    return bool(_EXPLICIT_BOOLEAN_FRAGMENT_RE.search(fragment))


def _extract_garbled_operator_clauses(
    spec: dict[str, object],
) -> tuple[dict[str, object], list[dict[str, object]], list[dict[str, object]]]:
    """Recover evidence-backed implication surface text or omit corrupted clauses.

    ``==>`` is normalized to source-level ``=>`` only when every operand segment
    is explicitly boolean-shaped; that rewrite is recorded as an additive
    transformation row rather than hidden. Otherwise the replacement ``true``
    is not an inferred contract: it is the neutral absence of a constraint.
    The additive gap rows are the evidence that the original clause was not
    extracted, so a successful verification of the remaining atom is never
    full-postcondition coverage. Clauses that also contain split hexadecimal
    literals stay on the stricter whole-atom blocking path because their
    corruption is not isolated to the comparison operator.
    """
    atoms = _spec_atoms(spec)
    transformed_atoms: list[dict[str, object]] = []
    gaps: list[dict[str, object]] = []
    transformations: list[dict[str, object]] = []
    changed = False
    for atom in atoms:
        transformed = dict(atom)
        atom_name = _safe_identifier(_string_value(atom.get("name"), "audited_atom"))
        for clause_name in ("requires", "ensures"):
            clause = _contract_text(atom.get(clause_name), "true")
            operator_matches = [match.group(0) for match in _MALFORMED_OPERATOR_RE.finditer(clause)]
            if not operator_matches or _MALFORMED_HEX_LITERAL_RE.search(clause):
                continue

            implication_parts = clause.split("==>")
            canonical_implication_only = operator_matches == ["==>"] * (len(implication_parts) - 1)
            if (
                len(implication_parts) > 1
                and canonical_implication_only
                and '"' not in clause
                and "'" not in clause
                and all(_explicit_boolean_fragment(part) for part in implication_parts)
            ):
                transformed[clause_name] = " => ".join(part.strip() for part in implication_parts)
                changed = True
                transformations.append(
                    {
                        "schema": "mumei-agent.spec-extraction-transformation/v0",
                        "kind": "canonical_implication_surface",
                        "atom": atom_name,
                        "source_atom": _string_value(atom.get("name"), ""),
                        "clause": clause_name,
                        "operators": operator_matches,
                        "action": "clause_normalized",
                        "boundary": (
                            "`==>` is the verifier's display spelling for implication while the "
                            "accepted source operator is `=>`; normalization was applied only "
                            "because every operand segment is explicitly boolean-shaped and complete. "
                            "Bare, connective-only, quoted, incomplete, or otherwise ambiguous "
                            "operands remain fail-closed "
                            "extraction gaps."
                        ),
                    }
                )
                continue

            transformed[clause_name] = "true"
            changed = True
            gaps.append(
                {
                    "schema": "mumei-agent.spec-extraction-gap/v0",
                    "kind": "garbled_comparison_operators",
                    "atom": atom_name,
                    "source_atom": _string_value(atom.get("name"), ""),
                    "clause": clause_name,
                    "operators": operator_matches,
                    "action": "clause_not_extracted",
                    "boundary": (
                        "the original clause was omitted rather than normalized or interpreted; "
                        "remaining clauses may still be checked, but this atom is not fully verified"
                    ),
                }
            )
        transformed_atoms.append(transformed)
    if not changed:
        return spec, [], []

    if "atoms" in spec:
        transformed_spec = dict(spec)
        transformed_spec["atoms"] = transformed_atoms
        return transformed_spec, gaps, transformations
    if len(atoms) == 1 and atoms[0] is spec:
        return transformed_atoms[0], gaps, transformations
    transformed_spec = dict(spec)
    transformed_spec["atoms"] = transformed_atoms
    return transformed_spec, gaps, transformations


def _garbled_operator_gap_issue_strings(gaps: list[dict[str, object]]) -> list[str]:
    issues: list[str] = []
    for gap in gaps:
        operators = ", ".join(
            repr(operator) for operator in gap.get("operators", []) if isinstance(operator, str)
        )
        issues.append(
            "not-extracted: "
            f"{gap.get('atom', 'audited_atom')} {gap.get('clause', 'clause')}: "
            f"garbled comparison operators {operators}; clause omitted from verification input"
        )
    return issues


def _partition_spec_by_malformed_atoms(
    spec: dict[str, object],
) -> tuple[dict[str, object], list[str]]:
    """Split a forge task spec into a clean-atoms copy and blocked atom names.

    Malformed clauses (split hex literals, garbled comparison operators) only
    corrupt the atom that carries them. Excluding just those atoms lets the
    remaining functions in the file still be verified, instead of skipping
    every lane for the whole file. The blocked names surface as
    ``blocked-function`` findings.
    """
    atoms = _spec_atoms(spec)
    blocked = [
        _safe_identifier(_string_value(atom.get("name"), "audited_atom"))
        for atom in atoms
        if isinstance(atom, dict) and _atom_has_malformed_clauses(atom)
    ]
    if not blocked:
        return spec, []
    clean = [atom for atom in atoms if not (isinstance(atom, dict) and _atom_has_malformed_clauses(atom))]
    if "atoms" in spec:
        partitioned = dict(spec)
        partitioned["atoms"] = clean
        return partitioned, blocked
    # Single-atom spec: the spec itself is the atom.
    if clean:
        return spec, []
    empty = {k: v for k, v in spec.items() if k != "name"}
    empty["atoms"] = []
    return empty, blocked


def _malformed_extraction_issue_strings(spec: dict[str, object]) -> list[str]:
    """Return diagnostics for high-confidence malformed extracted clauses."""
    atoms = _spec_atoms(spec)

    issues: list[str] = []
    for atom in atoms:
        atom_name = _safe_identifier(_string_value(atom.get("name"), "audited_atom"))
        for clause_name in ("requires", "ensures"):
            clause = _contract_text(atom.get(clause_name), "true")
            for match in _MALFORMED_HEX_LITERAL_RE.finditer(clause):
                issues.append(
                    "malformed-extraction: "
                    f"{atom_name} {clause_name}: split hexadecimal literal "
                    f"'{match.group(0)}'"
                )
            for match in _MALFORMED_OPERATOR_RE.finditer(clause):
                issues.append(
                    "malformed-extraction: "
                    f"{atom_name} {clause_name}: garbled comparison operators "
                    f"'{match.group(0)}'"
                )
    return issues


def _spec_health_issue_strings(report: SpecHealthReport) -> list[str]:
    issues: list[str] = []
    for item in report.contradictions:
        detail = f": {item.details}" if item.details else ""
        prefix = (
            "encoding-gap"
            if _is_spec_lowering_or_unsupported_error(item.details)
            else "contradiction"
        )
        issues.append(f"{prefix}: {item.atom}{detail}")
    for item in report.over_constrained:
        unused = [
            *item.unused_requires,
            *item.unused_invariants,
            *item.unused_effect_constraints,
        ]
        suffix = f" ({'; '.join(unused)})" if unused else ""
        issues.append(f"over-constrained: {item.atom}{suffix}")
    for item in report.vacuous:
        detail = f": {item.message}" if item.message else ""
        issues.append(f"vacuous: {item.atom}{detail}")
    return issues


def _normalized_clause_text(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _spec_atom_clause_map(spec: dict[str, object]) -> list[tuple[str, list[str]]]:
    """(atom name, contract clause texts) pairs from an extracted forge spec."""
    atoms = _dict_list(spec.get("atoms"))
    if not atoms and "name" in spec:
        atoms = [spec]
    pairs: list[tuple[str, list[str]]] = []
    for atom in atoms:
        name = _string_value(atom.get("name"), "")
        if not name:
            continue
        clauses: list[str] = []
        for key in ("requires", "ensures"):
            value = atom.get(key)
            if isinstance(value, str) and value.strip() and value.strip() != "true":
                clauses.append(value)
            elif isinstance(value, list):
                clauses.extend(
                    item for item in value
                    if isinstance(item, str) and item.strip() and item.strip() != "true"
                )
        if clauses:
            pairs.append((name, clauses))
    return pairs


def _reattribute_encoding_gap_issues(
    issues: list[str], spec: dict[str, object] | None
) -> list[str]:
    """Re-attribute encoding-gap issues to the atom owning the failed clause.

    ``mumei verify`` can attribute a lowering failure to the wrong atom when a
    file holds several atoms (observed: ``post_payment``'s ensures failure
    reported as ``fee_cents``). The failure details always quote the failing
    clause text, so the owning atom can be recovered by matching that text
    against the extracted spec contracts. Issues whose clause matches no atom
    keep their original attribution.
    """
    if not isinstance(spec, dict):
        return issues
    pairs = _spec_atom_clause_map(spec)
    if not pairs:
        return issues
    rewritten: list[str] = []
    for issue in issues:
        if not issue.startswith("encoding-gap: "):
            rewritten.append(issue)
            continue
        prefix, _, details = issue.partition(": ")
        owner, _, remainder = details.partition(": ")
        normalized_details = _normalized_clause_text(details)
        matching_atoms: set[str] = set()
        for atom_name, clauses in pairs:
            for clause in clauses:
                key = _normalized_clause_text(clause)
                # Trivially short clauses are too ambiguous to re-attribute on.
                if len(key) >= 8 and key in normalized_details:
                    matching_atoms.add(atom_name)
                    break
        # Only a unique owner justifies rewriting: when the same clause text
        # appears in several atoms' contracts, re-attributing could overwrite a
        # correct attribution with a wrong one — worse than the status quo.
        match = matching_atoms.pop() if len(matching_atoms) == 1 else None
        if match and match != owner:
            rewritten.append(f"{prefix}: {match}: {remainder}")
        else:
            rewritten.append(issue)
    return rewritten


def _is_spec_lowering_or_unsupported_error(details: str) -> bool:
    """Identify verifier failures caused by unsupported spec encodings."""
    lowered = details.lower()
    return any(
        marker in lowered
        for marker in (
            "spec_lowering_failed",
            "skipped unsupported z3 clause",
            "unsupported clause",
            "unsupported expression",
            "forall() requires exactly",
            "unknown function:",
            "expected bool for",
            "spec_not_boolean",
            "must lower to boolean",
        )
    )


# mumei verify statuses that mean "not proven" without being an actual
# code-safety failure: a `trusted` atom is an accepted proof hole, and
# `satisfiable_with_skips` means clauses were skipped rather than refuted.
# Neither should be surfaced as a verification_violation on its own.
_INCONCLUSIVE_VERIFY_STATUSES = frozenset({"trusted", "satisfiable_with_skips"})


def _is_inconclusive_non_failure(report: dict[str, object], *, counterexample_present: bool) -> bool:
    """A verify result that is unproven but not an actual code-safety failure.

    ``trusted`` / ``satisfiable_with_skips`` with no failed atoms and no
    counterexample is inconclusive (mapped to ``unverifiable``), not a
    ``verification_violation``.
    """
    status = _string_value(report.get("status"), "")
    failed = report.get("failed")
    return (
        status in _INCONCLUSIVE_VERIFY_STATUSES
        and not failed
        and not counterexample_present
    )


def _verification_tool_failure_without_evidence(result: dict[str, object]) -> bool:
    """True when mumei exited unsuccessfully without its own failure report.

    Independent foreign-code counterexamples can still refute the code, but
    they do not prove that the verifier itself completed; an empty/unknown
    verification report therefore remains an operational error.
    """
    verification = _dict_value(result.get("verification"))
    if not verification or verification.get("success") is not False:
        return False
    report = _dict_value(verification.get("report"))
    status = _string_value(report.get("status"), "")
    if status in _INCONCLUSIVE_VERIFY_STATUSES:
        return False
    report_counterexample = format_counterexample(report)
    has_report_counterexample = bool(report.get("counterexample") or report_counterexample)
    has_failed_atoms = bool(report.get("failed") or report.get("failed_clause"))
    has_failure_status = status in {"failed", "refuted"}
    return not (has_report_counterexample or has_failed_atoms or has_failure_status)


def _top_level_counterexample_is_embedded(result: dict[str, object]) -> bool:
    """True only when the exact safety finding already carries this counterexample.

    The standalone ``Z3 Counter-example`` row is a fail-visible fallback for
    unstructured evidence.  Foreign safety findings already include the same
    assignments and function name, so re-emitting that exact payload as a
    second row creates finding/annotation/baseline cardinality noise.  Keep
    the fallback unless all identity parts match exactly.
    """
    counterexample = result.get("counterexample")
    if not isinstance(counterexample, dict) or not counterexample:
        return False
    function_name = _string_value(result.get("function_name"), "")
    if not function_name:
        return False
    formatted = format_counterexample({"counterexample": counterexample})
    prefix = "Z3 Counter-example: "
    if not formatted.startswith(prefix):
        return False
    assignments = formatted[len(prefix) :]
    if not assignments:
        return False
    function_marker = f"`{function_name}`"
    counterexample_marker = f"counterexample: {assignments}"
    return any(
        function_marker in error
        and (f"{counterexample_marker})" in error or error.endswith(counterexample_marker))
        for error in _string_list(result.get("errors"))
    )


def _verification_issue_strings(result: dict[str, object]) -> list[str]:
    issues: list[str] = []
    verification = _dict_value(result.get("verification"))
    report = _dict_value(verification.get("report"))
    report_counterexample = format_counterexample(report)
    # A counterexample can live either on the nested verify report or at the
    # top level of the result (foreign-code safety checks put it there via
    # `_first_counterexample_payload`). Both must count so a genuine failure
    # with only a top-level counterexample isn't misjudged inconclusive.
    counterexample_present = (
        bool(result.get("counterexample"))
        or bool(report.get("counterexample"))
        or bool(report_counterexample)
    )
    inconclusive = _is_inconclusive_non_failure(
        report, counterexample_present=counterexample_present
    ) or _verification_tool_failure_without_evidence(result)
    for item in _string_list(result.get("errors")):
        # A bare "mumei verify failed" for a trusted/inconclusive result is a
        # false positive; drop it (real failures carry status/failed detail).
        if inconclusive and item.strip() == "mumei verify failed":
            continue
        issues.append(item)
    top_level_counterexample = format_counterexample(result)
    if top_level_counterexample and not _top_level_counterexample_is_embedded(result):
        issues.append(top_level_counterexample)
    if report_counterexample:
        issues.append(report_counterexample)
    if verification and verification.get("success") is False and not inconclusive:
        status = _string_value(report.get("status"), "")
        failed = report.get("failed")
        if status or failed is not None:
            issues.append(f"mumei verify failed: status={status or 'unknown'}, failed={failed}")
        clause_issue = format_violated_ensures_clause(report)
        if clause_issue:
            issues.append(clause_issue)
        issues.extend(_diagnostic_strings(report))
        stderr = _string_value(verification.get("stderr"), "").strip()
        if stderr:
            issues.append(_shorten(stderr))
    return _dedupe_strings(issues)


def _verification_status_from_foreign_result(
    result: dict[str, object] | None,
    *,
    counterexample_values: list[dict[str, object]] | None = None,
    verification_violations: list[str] | None = None,
    spec_health_issues: list[str] | None = None,
) -> ForeignCodeVerdict | None:
    """Mirror the validate-code verdict split for audit output.

    A skipped or missing Z3 encoding is unverifiable rather than refuted.
    """
    if result is None:
        return "unverifiable"
    verification = _dict_value(result.get("verification"))
    if not verification:
        return "unverifiable"
    report = _dict_value(verification.get("report"))
    status = _string_value(report.get("status"), "")
    diagnostics = _string_list(report.get("diagnostics"))
    verification_failed = verification.get("success") is False
    has_counterexample = bool(
        result.get("counterexample")
        or report.get("counterexample")
        or counterexample_values
        or any(
            "z3 counterexample" in violation.lower() or "status=refuted counterexample" in violation.lower()
            for violation in (verification_violations or [])
        )
    )
    skipped_clause_warnings = any(
        warning.startswith("Skipped unsupported Z3 clause:") for warning in diagnostics
    ) or any(
        warning.startswith("Skipped unsupported Z3 clause:")
        for warning in _string_list(result.get("warnings"))
    )
    has_spec_lowering_failures = any(
        issue.startswith("encoding-gap") or issue.startswith("evidence-generation-error")
        for issue in (spec_health_issues or [])
    )
    inconclusive_without_counterexample = (
        status == "satisfiable_with_skips"
        or skipped_clause_warnings
        or has_spec_lowering_failures
        or (
            verification_failed
            and status in {"trusted", "satisfiable_with_skips"}
            and report.get("failed") is None
        )
    )
    if inconclusive_without_counterexample and not has_counterexample:
        return "unverifiable"
    if has_counterexample:
        return "refuted"
    if _verification_tool_failure_without_evidence(result):
        return "unverifiable"
    if verification.get("success") is False:
        return "refuted"
    return "verified"

def _issue_prefixed_names(issues: list[str], prefix: str) -> set[str]:
    names: set[str] = set()
    for issue in issues:
        if not issue.startswith(f"{prefix}: "):
            continue
        owner, _, _rest = issue[len(prefix) + 2 :].partition(": ")
        owner = owner.strip()
        if owner:
            names.add(owner)
    return names


def _function_verification_from_foreign_result(
    result: dict[str, object] | None,
    *,
    spec_health_issues: list[str] | None = None,
) -> dict[str, str] | None:
    """Derive per-function verification status from the foreign verify result.

    Additive projection only: the file-level ``verification_status`` rules are
    unchanged. ``mumei verify`` already attributes failures to atoms in its
    diagnostics and the audit already re-attributes encoding gaps per atom, so
    this mapping exposes granularity the evidence chain already carries:

    - ``blocked``: the atom was excluded from verification by partitioned
      emission (malformed extraction) — no verification ran for it at all.
    - ``refuted``: an error diagnostic attributed to the atom reports a
      postcondition violation (Z3 counter-evidence against the code).
    - ``unverifiable``: the atom's spec failed lowering (encoding gap, unknown
      type), the run itself errored before per-atom verification, or the atom
      has no positive verification evidence.
    - ``verified``: the atom was emitted and verified with no failure
      diagnostic attributed to it.

    Diagnostic atom names are matched verbatim against extracted function
    names; unattributable diagnostics never guess an owner.
    """
    if result is None:
        return None
    verification = _dict_value(result.get("verification"))
    if not verification:
        return None
    report = _dict_value(verification.get("report"))
    if not report:
        return None
    names: list[str] = []
    for spec in _dict_list(result.get("specs")):
        name = _string_value(spec.get("function_name"), "") or _string_value(
            spec.get("name"), ""
        )
        if name and name not in names:
            names.append(name)
    if not names:
        return None

    issues = list(spec_health_issues or [])
    # blocked/encoding-gap owner names pass through ``_safe_identifier`` in
    # the partitioning/emission path (mumei identifier space), while the
    # verifier's spec names are raw source function names — `_posixify` loses
    # its leading underscore in one space but not the other. Normalize both
    # sides for matching so the overlay does not silently miss underscore-
    # prefixed helpers; mapping keys stay in the raw source namespace.
    blocked = {
        _safe_identifier(name)
        for name in _issue_prefixed_names(issues, "blocked-function")
    }
    encoding_gapped = {
        _safe_identifier(name)
        for name in _issue_prefixed_names(issues, "encoding-gap")
    }

    refuted_atoms: set[str] = set()
    unverifiable_atoms: set[str] = set()
    for diagnostic in report.get("diagnostics") or []:
        if not isinstance(diagnostic, dict):
            continue
        if _string_value(diagnostic.get("severity"), "") != "error":
            continue
        atom = _string_value(diagnostic.get("atom"), "")
        if not atom or atom not in names:
            continue
        failure_type = _string_value(diagnostic.get("failure_type"), "")
        if failure_type == "postcondition_violated":
            refuted_atoms.add(atom)
        else:
            unverifiable_atoms.add(atom)

    run_broken = (
        _string_value(report.get("status"), "") == "input_error"
        or _verification_tool_failure_without_evidence(result)
    )

    # Failure evidence without atom attribution (a counterexample or a failed
    # count exceeding the attributed failures) means some atom failed but the
    # report cannot say which — no residual atom may claim verified then.
    failure_unattributed = bool(
        (result.get("counterexample") or report.get("counterexample"))
        and not refuted_atoms
    )
    failed_count = report.get("failed")
    if (
        isinstance(failed_count, int)
        and failed_count > len(refuted_atoms) + len(unverifiable_atoms)
    ):
        failure_unattributed = True

    mapping: dict[str, str] = {}
    for name in names:
        normalized = _safe_identifier(name)
        if normalized in blocked:
            mapping[name] = "blocked"
        elif run_broken:
            mapping[name] = "unverifiable"
        elif name in refuted_atoms:
            mapping[name] = "refuted"
        elif name in unverifiable_atoms or normalized in encoding_gapped:
            mapping[name] = "unverifiable"
        elif verification.get("success") is False and not report.get("verified"):
            mapping[name] = "unverifiable"
        elif failure_unattributed:
            mapping[name] = "unverifiable"
        elif _string_value(report.get("status"), "") in {
            "trusted",
            "satisfiable_with_skips",
        }:
            # A trusted atom is an accepted proof hole and skipped clauses are
            # unproven, so neither earns `verified` — same conservatism as the
            # file-level verdict split.
            mapping[name] = "unverifiable"
        else:
            mapping[name] = "verified"
    return mapping


def _overlay_refuted_function_evidence(
    mapping: dict[str, str] | None,
    *,
    counterexample_values: list[dict[str, object]] | None = None,
    native_replays: list[dict[str, object]] | None = None,
) -> dict[str, str] | None:
    """Overlay per-function refutation evidence onto the verification mapping.

    The Z3 lane mapping alone misses evidence produced by later lanes:
    body-port refutations with counterexamples, spec/code cross-check
    refutations and native-replay ``violates`` verdicts are all proof-backed
    defect evidence against the named function — stronger than any
    verified/unverifiable lane status, so the evidence wins. Reconcile-dropped
    port counterexamples never reach here: the overlay consumes the final
    ``counterexample_values`` list, after translation-error drops. Entries
    whose owner cannot be named (``unknown``) never guess a target.
    """
    refuted: set[str] = set()
    for entry in counterexample_values or []:
        if not isinstance(entry, dict):
            continue
        name = _string_value(entry.get("function_name"), "")
        if name and name != "unknown":
            refuted.add(name)
    for entry in native_replays or []:
        if not isinstance(entry, dict):
            continue
        if _string_value(entry.get("verdict"), "") != "violates":
            continue
        name = _string_value(entry.get("function"), "")
        if name:
            refuted.add(name)
    if not refuted:
        return mapping
    overlaid = dict(mapping or {})
    for name in sorted(refuted):
        overlaid[name] = "refuted"
    return overlaid or mapping


def _counterexample_value_dicts(result: dict[str, object]) -> list[dict]:
    values: list[dict] = []
    for report in _counterexample_reports(result):
        counterexample = report.get("counterexample")
        if not isinstance(counterexample, dict):
            continue
        values.append(
            {
                "function_name": _counterexample_function_name(result, report),
                "counterexample": dict(counterexample),
            }
        )
    return _dedupe_counterexample_values(values)

def _counterexample_reports(result: dict[str, object]) -> list[dict[str, object]]:
    reports: list[dict[str, object]] = []
    if isinstance(result.get("counterexample"), dict):
        reports.append(result)
    verification = _dict_value(result.get("verification"))
    report = _dict_value(verification.get("report"))
    if isinstance(report.get("counterexample"), dict):
        reports.append(report)
    return reports

def _counterexample_function_name(
    result: dict[str, object],
    report: dict[str, object],
) -> str:
    for source in (report, result):
        for key in ("function_name", "atom", "name"):
            value = _string_value(source.get(key), "")
            if value:
                return value
    specs = _dict_list(result.get("specs"))
    if len(specs) == 1:
        spec = specs[0]
        value = _string_value(spec.get("function_name"), "")
        if value:
            return value
        value = _string_value(spec.get("name"), "")
        if value:
            return value
    return "unknown"

def _dedupe_counterexample_values(values: list[dict]) -> list[dict]:
    deduped: list[dict] = []
    seen: set[str] = set()
    for value in values:
        marker = json.dumps(value, sort_keys=True, default=str)
        if marker in seen:
            continue
        seen.add(marker)
        deduped.append(value)
    return deduped

def _cross_validation_gap_strings(report: CrossValidationReport) -> list[str]:
    gaps: list[str] = []
    for atom in report.spec_stronger_than_impl:
        if report.has_precondition_detail(atom):
            continue
        gaps.append(f"spec stronger than implementation: {atom}")
    for atom in report.impl_stronger_than_spec:
        gaps.append(f"implementation stronger than spec: {atom}")
    for atom in report.uncovered_atoms:
        gaps.append(f"spec atom has no matching implementation: {atom}")
    if report.drift_detected:
        gaps.append("spec drift detected")
    gaps.extend(report.details)
    return _dedupe_strings(gaps)

def _migration_issue_dicts(
    verification_violations: list[str],
    cross_validation_gaps: list[str],
    *,
    verification_function_names: Mapping[str, str],
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for violation in verification_violations:
        issue = {
            "kind": "verification",
            "severity": "error",
            "message": violation,
        }
        if violation in verification_function_names:
            issue["function_name"] = verification_function_names[violation]
        issues.append(issue)
    issues.extend(
        {
            "kind": "alignment",
            "severity": "warning",
            "message": gap,
        }
        for gap in cross_validation_gaps
    )
    return issues

def _diagnostic_strings(report: dict[str, object]) -> list[str]:
    diagnostics = report.get("diagnostics")
    if not isinstance(diagnostics, list):
        return []
    return [_shorten(item) for item in diagnostics if isinstance(item, str)]

def _read_json_dict(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None

def _dict_list(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]

def _dict_value(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, dict) else {}

def _string_value(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default

def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]

def _safe_identifier(value: str) -> str:
    safe = re.sub(r"\W+", "_", value.strip()).strip("_")
    if not safe:
        return "audited_atom"
    if safe[0].isdigit():
        return f"atom_{safe}"
    return safe

def _default_literal(return_type: str) -> str:
    normalized = return_type.strip().lower()
    if normalized in {"bool", "boolean"}:
        return "true"
    if normalized in {"str", "string"}:
        return '""'
    if normalized in {"()", "void", "unit", "none", "nonetype"}:
        return ""
    if normalized in {"float", "f64"}:
        return "0.0"
    return "0"

def _shorten(text: str, limit: int = 500) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"

def _dedupe_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    return deduped

def _result_report(result: AuditResult | AuditDirectoryResult) -> str:
    if isinstance(result, AuditDirectoryResult):
        return result.summary
    return result.report



def _omit_absent_mutation_evidence(value: object) -> object:
    """Omit the additive mutation key wherever its value is absent.

    ``None`` means no parseable mutation diagnostic, not a measured empty
    mutation result. The key must therefore disappear recursively in nested
    directory file results as well as at a single-file audit root.
    """
    if isinstance(value, dict):
        return {
            key: _omit_absent_mutation_evidence(item)
            for key, item in value.items()
            if not (key == "mutation_evidence" and item is None)
        }
    if isinstance(value, list):
        return [_omit_absent_mutation_evidence(item) for item in value]
    return value


def _format_result(result: AuditResult | AuditDirectoryResult, output_format: str) -> str:
    if output_format == "json":
        payload = _omit_absent_mutation_evidence(asdict(result))
        # specification_quality is additive opt-in evidence (#1501): when the
        # audit ran without --spec-quality-evidence-dir the key must not appear
        # at all, keeping existing audit output byte-compatible.
        if payload.get("specification_quality") is None:
            payload.pop("specification_quality", None)
        if payload.get("extraction_status") is None:
            payload.pop("extraction_status", None)
        if payload.get("extraction_summary") is None:
            payload.pop("extraction_summary", None)
        return json.dumps(payload, ensure_ascii=False, indent=2)
    if output_format == "text":
        return _result_report(result)
    from agent.report_formatter import format_result_report

    return format_result_report(result, "markdown" if output_format == "markdown" else "human")

def _finding_counts(
    spec_health_issues: list[str],
    verification_violations: list[str],
    cross_validation_gaps: list[str],
    errors: list[str],
) -> dict[str, int]:
    model_limitations = sum(
        1 for issue in spec_health_issues if _is_encoding_gap(issue)
    )
    # A malformed extraction means the code was never checked, so it fails the
    # audit like an error rather than counting as a spec diagnostic.
    malformed = sum(
        1 for issue in spec_health_issues if _is_malformed_extraction(issue)
    )
    return {
        "code": len(verification_violations),
        "confirmed": sum(1 for v in verification_violations if _is_native_replay(v)),
        "spec": len(spec_health_issues)
        - model_limitations
        - malformed
        + len(cross_validation_gaps),
        "model_limitations": model_limitations,
        "errors": len(errors) + malformed,
    }


def _is_native_replay(violation: str) -> bool:
    return violation.startswith("native-replay:") or ": native-replay:" in violation


def _is_encoding_gap(issue: str) -> bool:
    # Directory results prefix each issue with its file label.
    return issue.startswith("encoding-gap") or ": encoding-gap:" in issue


def _is_malformed_extraction(issue: str) -> bool:
    return (
        issue.startswith("malformed-extraction:")
        or ": malformed-extraction:" in issue
    )


def _spec_diagnostic_count(counts: dict[str, int]) -> int:
    return counts.get("spec", 0) + counts.get("model_limitations", 0)


def _unverifiable_file_count(triage: dict) -> int:
    """Files whose evidence production was prevented or never applicable —
    extraction gaps, timeouts, rate limiting, empty inputs. Absence of
    evidence is not_established, never zero coverage."""
    unverifiable = triage.get("unverifiable") if isinstance(triage, dict) else None
    if not isinstance(unverifiable, dict):
        return 0
    return sum(len(files) for files in unverifiable.values() if isinstance(files, list))


def _finalize_audit_result(
    result: AuditResult,
    ambiguities: Sequence[SpecAmbiguity] = (),
    docstring_presence: dict[str, bool] | None = None,
) -> AuditResult:
    result.finding_counts = _finding_counts(
        result.spec_health_issues,
        result.verification_violations,
        result.cross_validation_gaps,
        result.errors,
    )
    result.mutation_evidence = capture_mutation_evidence(result.spec_health_issues)
    result.findings = build_file_findings(result)
    result.triage = build_file_triage(result)
    result.finding_summary = build_finding_summary(
        result.findings,
        not_established_files=_unverifiable_file_count(result.triage),
    )
    result.next_steps = _generate_next_steps(result)
    # Before the report is rendered, so every output format carries the same
    # clarification requests.
    _record_underspecified_intent(result, ambiguities, docstring_presence)
    result.llm_usage = telemetry.llm_usage_snapshot()
    result.report = _build_report(result)
    return result

def _generate_next_steps(result: AuditResult) -> list[dict]:
    steps: list[dict] = []
    if result.verification_violations:
        steps.append(
            {
                "priority": "high",
                "action": "migrate-suggest で .mm スケルトンを生成",
                "command": (
                    "mumei-agent migrate-suggest --code-file <file> "
                    "--language <lang> --output generated/mm"
                ),
            }
        )
    if result.cross_validation_gaps:
        steps.append(
            {
                "priority": "high",
                "action": "validate-spec-to-code で制約の対応を確認",
                "command": "mumei-agent validate-spec-to-code --spec <spec> --code <file> --format human",
            }
        )
    if any(
        gap.startswith("spec ambiguity (missing_requirement)")
        for gap in result.cross_validation_gaps
    ):
        steps.append(
            {
                "priority": "high",
                "action": "欠落要件を追記してから再監査（推測で補完しない）",
                "command": "mumei-agent validate-spec --input <spec> --format human",
            }
        )
    if result.spec_health_issues:
        steps.append(
            {
                "priority": "medium",
                "action": "validate-spec で仕様の矛盾を修正",
                "command": "mumei-agent validate-spec --input <spec> --format human",
            }
        )
    if result.migration_hints:
        steps.append(
            {
                "priority": "medium",
                "action": "heal で .mm スケルトンを自動修正",
                "command": "mumei-agent heal <mm_file>",
            }
        )
    if result.trusted_atoms:
        atoms = ", ".join(
            _string_value(entry.get("atom"), "?")
            for entry in result.trusted_atoms
        )
        steps.append(
            {
                "priority": "medium",
                "action": (
                    "trusted atom は Z3 検証をスキップするため個別にレビュー: "
                    + atoms
                ),
                "command": "",
            }
        )
    if not steps and result.success:
        steps.append(
            {
                "priority": "info",
                "action": "監査完了。追加の .mm 移行は不要",
                "command": "",
            }
        )
    return steps

_UNDERSPECIFIED_STEP_PREFIX = "underspecified な意図を明文化（推測で補完しない）: "
# Display cap for the human-review row: per-row triage of hundreds of
# subjects is impractical (urllib3 measured 641). The full list stays
# machine-readable on the step ``subjects`` key.
_UNDERSPECIFIED_DISPLAY_CAP = 10
_VALIDATE_SPEC_COMMAND = "mumei-agent validate-spec --input <spec> --format human"


def _underspecified_function_and_clause(subject: str) -> tuple[str, str]:
    if "." not in subject:
        return subject, ""
    function_name, clause = subject.rsplit(".", 1)
    return function_name, clause


def _underspecified_subject_groups(subjects: Sequence[str]) -> list[dict[str, object]]:
    """Group exact trivial-clause pairs without dropping row-level subjects.

    The group labels are a presentation projection only. ``subjects`` remains
    the complete ungrouped machine-readable list, so this is never suppression.
    """
    grouped: dict[str, list[str]] = {}
    order: list[str] = []
    for subject in subjects:
        function_name, clause = _underspecified_function_and_clause(subject)
        if function_name not in grouped:
            grouped[function_name] = []
            order.append(function_name)
        if clause not in grouped[function_name]:
            grouped[function_name].append(clause)
    rows: list[dict[str, object]] = []
    for function_name in order:
        clauses = grouped[function_name]
        clause_set = set(clauses)
        if clause_set == {"requires", "ensures"}:
            display = f"{function_name}.requires+ensures"
        elif clauses == ["requires"]:
            display = f"{function_name}.requires"
        elif clauses == ["ensures"]:
            display = f"{function_name}.ensures"
        else:
            display = function_name
        rows.append(
            {
                "function": function_name,
                "clauses": clauses,
                "subjects": [
                    f"{function_name}.{clause}" if clause else function_name
                    for clause in clauses
                ],
                "display": display,
            }
        )
    return rows


def _underspecified_protocol_contexts(subjects: Sequence[str]) -> dict[str, list[str]]:
    """Mechanically recognize explicit Python protocol-shaped subjects.

    Name recognition is additive triage context only. It never completes a
    clause, never adjudicates intent, and never removes a subject from review.
    """
    vocabulary = {
        "context_manager_protocol": {"__enter__", "__exit__"},
        "iterator_protocol": {"__iter__", "__next__"},
        "sequence_protocol": {"__getitem__", "__len__", "__contains__"},
    }
    contexts: dict[str, list[str]] = {name: [] for name in vocabulary}
    for subject in subjects:
        function_name, _clause = _underspecified_function_and_clause(subject)
        base_name = function_name.rsplit(".", 1)[-1]
        for context, names in vocabulary.items():
            if base_name in names and subject not in contexts[context]:
                contexts[context].append(subject)
    return {name: rows for name, rows in contexts.items() if rows}


def _python_docstring_presence(source_code: str) -> dict[str, bool]:
    """Mechanical docstring-presence map keyed by bare Python function name.

    Parse failure or non-Python source yields an empty map, which is reported
    as unknown density rather than guessed. Methods in different classes share
    the extraction layer's bare-name keying; any documented same-named function
    therefore marks the name as documented, matching the inventory proxy.
    """
    try:
        tree = ast.parse(source_code)
    except (SyntaxError, ValueError, MemoryError):
        return {}
    presence: dict[str, bool] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            presence[node.name] = presence.get(node.name, False) or bool(ast.get_docstring(node))
    return presence


def _underspecified_provenance_density(
    subjects: Sequence[str], docstring_presence: dict[str, bool] | None
) -> dict[str, object]:
    """Separate subjects by mechanical prose-density evidence.

    ``source_mention_only`` never means absence of intent. It means the
    extraction layer reported a mention, but the audited Python function has no
    docstring in the mechanical source-shape proxy. The full subject list is
    unchanged; this mapping is review routing only.
    """
    rows: dict[str, list[str]] = {
        "docstring_present": [],
        "source_mention_only": [],
        "unknown": [],
    }
    for subject in subjects:
        function_name, _clause = _underspecified_function_and_clause(subject)
        base_name = function_name.rsplit(".", 1)[-1]
        if not docstring_presence or base_name not in docstring_presence:
            bucket = "unknown"
        elif docstring_presence[base_name]:
            bucket = "docstring_present"
        else:
            bucket = "source_mention_only"
        rows[bucket].append(subject)
    return {
        **rows,
        "counts": {name: len(values) for name, values in rows.items()},
    }


def _underspecified_density_rank(subject: str, density: dict[str, object]) -> int:
    if subject in density.get("docstring_present", []):
        return 0
    if subject in density.get("unknown", []):
        return 1
    return 2


def _record_underspecified_intent(
    result: AuditResult,
    ambiguities: Sequence[SpecAmbiguity],
    docstring_presence: dict[str, bool] | None = None,
) -> None:
    """Raise underspecified intent for human review via ``next_steps``.

    Intent that is stated but not pinned down is not evidence against the
    audited code, so it must not become a gap or downgrade the verdict; it is a
    clarification request, reported on the existing human-review key rather than
    silently completed.
    """
    subjects = list(
        dict.fromkeys(
            ambiguity.subject
            for ambiguity in ambiguities
            if ambiguity.classification == "underspecified_intent"
        )
    )
    if not subjects:
        return
    # Public-API subjects first: a private helper's unstated intent is lower
    # triage priority than intent a consumer of the module relies on. Within
    # each visibility tier, docstring-backed subjects are shown before
    # source-mention-only subjects; declaration order remains stable inside
    # each density bucket.
    density = _underspecified_provenance_density(subjects, docstring_presence)
    ordered = sorted(
        subjects,
        key=lambda subject: (
            subject.startswith("_"),
            _underspecified_density_rank(subject, density),
        ),
    )
    groups = _underspecified_subject_groups(ordered)
    display = [str(group["display"]) for group in groups[:_UNDERSPECIFIED_DISPLAY_CAP]]
    overflow = len(groups) - len(display)
    action = _UNDERSPECIFIED_STEP_PREFIX + ", ".join(display)
    if overflow:
        action += f" 他{overflow}グループ（subjects/subject_groupsキーに全件）"
    result.next_steps.append(
        {
            "priority": "medium",
            "action": action,
            "command": _VALIDATE_SPEC_COMMAND,
            # Machine-readable keys are additive: the full ungrouped subject
            # list is never truncated or replaced by the grouped projection.
            "subjects": ordered,
            "subject_count": len(ordered),
            "subject_groups": groups,
            "subject_group_count": len(groups),
            "provenance_density": density,
        }
    )
    counts = density["counts"]
    if counts["docstring_present"] or counts["source_mention_only"]:
        result.next_steps.append(
            {
                "priority": "info",
                "action": (
                    "underspecified provenance-density separation（docstring-backed subjectsを優先表示・抑制なし）: "
                    f"docstring {counts['docstring_present']}件 / source-mention-only "
                    f"{counts['source_mention_only']}件 / unknown {counts['unknown']}件"
                ),
                "command": "",
                "provenance_density": density,
                "never": (
                    "provenance density never proves or disproves intent, never completes a clause, "
                    "and never suppresses an underspecified-intent subject"
                ),
            }
        )
    protocol_contexts = _underspecified_protocol_contexts(ordered)
    if protocol_contexts:
        context_text = "; ".join(
            f"{name}: " + ", ".join(rows[:5]) + (f" 他{len(rows) - 5}件" if len(rows) > 5 else "")
            for name, rows in protocol_contexts.items()
        )
        result.next_steps.append(
            {
                "priority": "info",
                "action": (
                    "protocol-shaped underspecified subjects（additive contextのみ・自動補完/抑制なし）: "
                    + context_text
                ),
                "command": "",
                "protocol_contexts": protocol_contexts,
                "never": (
                    "protocol name recognition never completes a contract, never adjudicates intent, "
                    "and never suppresses an underspecified-intent subject"
                ),
            }
        )


def _underspecified_subject_count(step: dict) -> int:
    """Count subjects in the existing human-review row for display aggregation."""
    structured = step.get("subject_count")
    if type(structured) is int and structured > 0:
        return structured
    action = _string_value(step.get("action"), "")
    if not action.startswith(_UNDERSPECIFIED_STEP_PREFIX):
        return 0
    subjects = action[len(_UNDERSPECIFIED_STEP_PREFIX):]
    return len([subject for subject in subjects.split(", ") if subject])


def _underspecified_subject_group_count(step: dict) -> int:
    """Count grouped presentation units, falling back to row count for older rows."""
    structured = step.get("subject_group_count")
    if type(structured) is int and structured > 0:
        return structured
    return _underspecified_subject_count(step)


def _generate_directory_next_steps(result: AuditDirectoryResult) -> list[dict]:
    aggregated: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    underspecified_insert_at: int | None = None
    underspecified_file_count = 0
    underspecified_subject_count = 0
    underspecified_group_count = 0
    for file_result in result.file_results:
        file_steps = file_result.next_steps or _generate_next_steps(file_result)
        file_has_underspecified = False
        for step in file_steps:
            subject_count = _underspecified_subject_count(step)
            if subject_count:
                if underspecified_insert_at is None:
                    underspecified_insert_at = len(aggregated)
                underspecified_subject_count += subject_count
                underspecified_group_count += _underspecified_subject_group_count(step)
                file_has_underspecified = True
                continue
            key = (
                _string_value(step.get("priority"), ""),
                _string_value(step.get("action"), ""),
                _string_value(step.get("command"), ""),
            )
            if key in seen:
                continue
            seen.add(key)
            aggregated.append(step)
        if file_has_underspecified:
            underspecified_file_count += 1
    if underspecified_file_count:
        aggregated.insert(
            len(aggregated) if underspecified_insert_at is None else underspecified_insert_at,
            {
                "priority": "medium",
                "action": (
                    _UNDERSPECIFIED_STEP_PREFIX
                    + f"{underspecified_subject_count}件（{underspecified_group_count}グループ） / {underspecified_file_count}ファイル。"
                    + "完全な対象一覧は file_results[].next_steps を参照"
                ),
                "command": _VALIDATE_SPEC_COMMAND,
            },
        )
    if result.trusted_atoms:
        atoms = ", ".join(
            _string_value(entry.get("atom"), "?")
            for entry in result.trusted_atoms
        )
        aggregated.append(
            {
                "priority": "medium",
                "action": (
                    "trusted atom は Z3 検証をスキップするため個別にレビュー: "
                    + atoms
                ),
                "command": "",
            }
        )
    actionable = [
        step for step in aggregated if _string_value(step.get("priority"), "") != "info"
    ]
    if actionable:
        return actionable
    if result.success:
        return [
            {
                "priority": "info",
                "action": "監査完了。追加の .mm 移行は不要",
                "command": "",
            }
        ]
    return aggregated

def _aggregate_directory_next_steps(result: AuditDirectoryResult) -> list[dict]:
    return _generate_directory_next_steps(result)

# Worst-of ordering for aggregating per-file verdicts: a single refuted file
# makes the directory refuted; unverifiable dominates no-runtime-input and
# verified states. ``no_runtime_atoms`` is not evidence of verification, so it
# must dominate ``verified`` while remaining distinct from extraction failure.
_VERDICT_SEVERITY = {
    "verified": 0,
    "no_runtime_atoms": 1,
    "unverifiable": 2,
    "refuted": 3,
}

def _aggregate_directory_verification_status(
    result: AuditDirectoryResult,
) -> str | None:
    worst: str | None = None
    worst_rank = -1
    for file_result in result.file_results:
        status = file_result.verification_status
        if not status:
            continue
        rank = _VERDICT_SEVERITY.get(status, 1)
        if rank > worst_rank:
            worst_rank = rank
            worst = status
    return worst

def _directory_extraction_summary(result: AuditDirectoryResult) -> dict[str, object]:
    """Machine-readable per-directory extraction completeness summary.

    This is reporting metadata only. It does not relax the audit contract: any
    per-file extraction failure remains an operational/extraction failure for
    exit classification, and ``partial`` never means that the failed files were
    audited successfully.
    """
    statuses = {
        file_result.source_file: file_result.extraction_status
        or ("failed" if not file_result.spec_extracted else "full")
        for file_result in result.file_results
    }
    total = len(statuses)
    full_files = sorted(path for path, status in statuses.items() if status == "full")
    partial_files = sorted(path for path, status in statuses.items() if status == "partial")
    failed_files = sorted(path for path, status in statuses.items() if status == "failed")
    if total == 0 or len(failed_files) == total:
        status = "failed"
    elif failed_files or partial_files:
        status = "partial"
    else:
        status = "full_success"
    return {
        "schema": "mumei-agent.extraction-summary/v0",
        "status": status,
        "total_files": total,
        "full_count": len(full_files),
        "partial_count": len(partial_files),
        "failed_count": len(failed_files),
        "full_files": full_files,
        "partial_files": partial_files,
        "failed_files": failed_files,
        "boundary": (
            "partial extraction reporting never relaxes the all-files audit contract and "
            "never converts extraction failure into code evidence"
        ),
    }


def _aggregate_directory_fixed_keys(result: AuditDirectoryResult) -> None:
    """Populate the fixed audit-contract keys on a directory result.

    Mirrors the single-file schema by flattening each per-file list with a
    file-label prefix (so attribution is preserved) and taking the worst-of
    verification verdict. ``file_results`` still carries the per-file detail.
    """
    function_verification: dict[str, dict[str, str]] = {}
    for file_result in result.file_results:
        if file_result.function_verification:
            label = _directory_file_label(result.source_dir, file_result.source_file)
            function_verification[label] = dict(file_result.function_verification)
    result.function_verification = function_verification or None
    spec_health: list[str] = []
    violations: list[str] = []
    gaps: list[str] = []
    hints: list[dict] = []
    healed: list[str] = []
    heal_errors: list[str] = []
    for file_result in result.file_results:
        label = _directory_file_label(result.source_dir, file_result.source_file)
        spec_health.extend(f"{label}: {item}" for item in file_result.spec_health_issues)
        violations.extend(f"{label}: {item}" for item in file_result.verification_violations)
        gaps.extend(f"{label}: {item}" for item in file_result.cross_validation_gaps)
        healed.extend(file_result.healed_files)
        heal_errors.extend(f"{label}: {item}" for item in file_result.heal_errors)
        hints.extend(file_result.migration_hints)
        # Trusted-atom entries already carry ``file``/``line`` labels — no
        # re-prefixing needed.
        result.trusted_atoms.extend(file_result.trusted_atoms)
    result.llm_usage = telemetry.llm_usage_snapshot()
    result.verification_status = _aggregate_directory_verification_status(result)
    result.spec_health_issues = spec_health
    result.verification_violations = violations
    result.cross_validation_gaps = gaps
    result.migration_hints = hints
    result.healed_files = healed
    result.heal_errors = heal_errors
    result.files_with_spec_diagnostics = sum(
        1
        for file_result in result.file_results
        if _spec_diagnostic_count(file_result.finding_counts)
    )
    result.finding_counts = _finding_counts(
        spec_health,
        violations,
        gaps,
        [*result.errors, *(e for fr in result.file_results for e in fr.errors)],
    )
    result.findings = build_directory_findings(result)
    result.triage = build_directory_triage(result)
    result.finding_summary = build_finding_summary(
        result.findings,
        not_established_files=_unverifiable_file_count(result.triage),
    )

def _build_directory_report(result: AuditDirectoryResult) -> str:
    lines = [f"Audit directory: {result.source_dir}"]
    for file_result in result.file_results:
        violations = len(file_result.verification_violations)
        gaps = len(file_result.cross_validation_gaps)
        source_label = _directory_file_label(result.source_dir, file_result.source_file)
        lines.append(
            "  "
            f"{source_label}: "
            f"{violations} {_pluralize('violation', violations)}, "
            f"{gaps} {_pluralize('gap', gaps)}"
        )
    lines.append(
        "Summary: "
        f"{result.total_files} {_pluralize('file', result.total_files)}, "
        f"{result.files_with_issues} {_pluralize('file', result.files_with_issues)} "
        "with issues, "
        f"{result.files_with_spec_diagnostics} "
        f"{_pluralize('file', result.files_with_spec_diagnostics)} with spec diagnostics"
    )
    lines.append(f"finding_counts: {_finding_counts_text(result.finding_counts)}")
    if result.finding_summary and result.finding_summary.get("by_tier"):
        tiers = result.finding_summary["by_tier"]
        lines.append(
            "evidence_tiers: "
            + " ".join(
                f"{tier}={count}" for tier, count in sorted(tiers.items()) if count
            )
        )
        lines.append(
            "evidence_lanes: "
            f"verified_defect_evidence={tiers.get('verified_defect_evidence', 0)} "
            f"llm_hypothesis={tiers.get('llm_hypothesis', 0)} "
            "boundary=presentational-only-not-a-false-alarm-zero-claim"
        )
    if result.triage:
        counts = result.triage.get("counts", {})
        lines.append(
            "triage: "
            f"refuted={counts.get('refuted', 0)}, "
            f"verified={counts.get('verified', 0)}, "
            f"unverifiable={counts.get('unverifiable', 0)}"
        )
    if result.trusted_atoms:
        lines.append("trusted_atoms:")
        lines.extend(
            f"  - {entry}" for entry in _trusted_atom_strings(result.trusted_atoms)
        )
    if result.summary_audits:
        lines.append("summary_audits:")
        for entry in result.summary_audits:
            status = entry.get("status", "unknown")
            if status == "emitted" and entry.get("mode") in (
                "attempt",
                "reuse-attempt",
            ):
                detail = (
                    f" mode={entry['mode']} selected={entry.get('selected')}"
                    f" accepted={entry.get('accepted')}"
                )
            elif status == "emitted":
                detail = (
                    f" context_key={entry['context_key']}"
                    f" functions={entry['function_count']}"
                )
            else:
                detail = f" {entry['error']}" if entry.get("error") else ""
            lines.append(
                f"  - {entry.get('route')} {entry.get('unit')}: {status}{detail}"
            )
    if result.summary_plans:
        lines.append("summary_plans:")
        for entry in result.summary_plans:
            status = entry.get("status", "unknown")
            if status == "planned":
                plan = entry.get("plan") or {}
                selected = (plan.get("plan") or {}).get("selected")
                detail = (
                    f" selected={selected['adapter_id']}"
                    if type(selected) is dict
                    else " selected=none"
                )
            else:
                detail = f" {entry['error']}" if entry.get("error") else ""
            lines.append(f"  - {entry.get('profile')}: {status}{detail}")
    if result.errors:
        lines.append(f"errors: {result.errors}")
    if result.next_steps:
        lines.append("next_steps:")
        for step in result.next_steps:
            _append_text_next_step(lines, step)
    return "\n".join(lines)

def _pluralize(word: str, count: int) -> str:
    return word if count == 1 else f"{word}s"

def _directory_file_label(source_dir: str, source_file: str) -> str:
    try:
        return Path(source_file).relative_to(Path(source_dir)).as_posix()
    except ValueError:
        return source_file

def _native_replay_text(replay: dict) -> str:
    native = replay.get("native") or {}
    returned = f" -> {json.dumps(native['value'])}" if "value" in native else ""
    text = f"  - {replay.get('function')} {json.dumps(replay.get('input'), sort_keys=True)}{returned}: {replay.get('verdict')}"
    return text + (f" ({replay['reason']})" if replay.get("reason") else "")


def _finding_counts_text(counts: dict[str, int]) -> str:
    return ", ".join(f"{key}={value}" for key, value in counts.items()) or "none"

def _audit_outcome(success: bool, counts: dict[str, int]) -> str:
    if not success:
        return "found issues"
    spec = _spec_diagnostic_count(counts)
    if spec:
        return f"passed with {spec} spec {_pluralize('diagnostic', spec)} to review"
    return "passed"

def _build_report(result: AuditResult) -> str:
    next_steps = result.next_steps or _generate_next_steps(result)
    lines = [
        f"Audit {_audit_outcome(result.success, result.finding_counts)}: {result.source_file}",
        f"language: {result.language or 'unknown'}",
        f"spec_extracted: {result.spec_extracted}",
        f"verification_status: {result.verification_status or 'unverifiable'}",
        f"spec_health_issues: {result.spec_health_issues}",
        f"verification_violations: {result.verification_violations}",
        f"counterexample_values: {result.counterexample_values}",
        f"cross_validation_gaps: {result.cross_validation_gaps}",
        f"finding_counts: {_finding_counts_text(result.finding_counts)}",
    ]
    if result.finding_summary and result.finding_summary.get("by_tier"):
        tiers = result.finding_summary["by_tier"]
        lines.append(
            "evidence_tiers: "
            + " ".join(
                f"{tier}={count}" for tier, count in sorted(tiers.items()) if count
            )
        )
        lines.append(
            "evidence_lanes: "
            f"verified_defect_evidence={tiers.get('verified_defect_evidence', 0)} "
            f"llm_hypothesis={tiers.get('llm_hypothesis', 0)} "
            "boundary=presentational-only-not-a-false-alarm-zero-claim"
        )
    if result.body_ports:
        lines.append("body_ports:")
        lines.extend(
            f"  - {port.get('function')}: {port.get('outcome')}"
            + (f" ({port['reason']})" if port.get("reason") else "")
            for port in result.body_ports
        )
    if result.native_replays:
        lines.append("native_replays:")
        lines.extend(_native_replay_text(r) for r in result.native_replays)
    if result.scheduled_verification is not None:
        schedule = result.scheduled_verification
        if schedule.get("status") == "error":
            lines.append(
                f"scheduled_verification: error: {schedule.get('error')}"
            )
        else:
            lines.append(
                f"scheduled_verification: outcome={schedule.get('outcome')} "
                f"attempts={len(schedule.get('attempts') or [])}"
            )
    if result.scheduled_verification_check is not None:
        check = result.scheduled_verification_check
        line = f"scheduled_verification_check: status={check.get('status')}"
        if check.get("status") == "valid":
            line += f" outcome={check.get('schedule_outcome')}"
        lines.append(line)
    if result.errors:
        lines.append(f"errors: {result.errors}")
    lines.append("migration_hints:")
    if result.migration_hints:
        for hint in result.migration_hints:
            function_name = _string_value(hint.get("function_name"), "unknown")
            priority = _string_value(hint.get("priority"), "unknown")
            skeleton = _string_value(hint.get("skeleton"), "")
            skeleton_preview = skeleton.splitlines()[:3]
            lines.append(f"  - function_name: {function_name}")
            lines.append(f"    priority: {priority}")
            lines.append("    skeleton:")
            for preview_line in skeleton_preview:
                lines.append(f"      {preview_line}")
    else:
        lines.append("  []")
    lines.append(f"healed_files: {result.healed_files}")
    lines.append(f"heal_errors: {result.heal_errors}")
    lines.append("trusted_atoms:")
    if result.trusted_atoms:
        lines.extend(
            f"  - {entry}" for entry in _trusted_atom_strings(result.trusted_atoms)
        )
    else:
        lines.append("  []")
    if next_steps:
        lines.append("next_steps:")
        for step in next_steps:
            _append_text_next_step(lines, step)
    return "\n".join(lines)

def _append_text_next_step(lines: list[str], step: dict) -> None:
    priority = _string_value(step.get("priority"), "unknown")
    action = _string_value(step.get("action"), "")
    command = _string_value(step.get("command"), "")
    lines.append(f"  - priority: {priority}")
    lines.append(f"    action: {action}")
    lines.append(f"    command: {command}")

def _result_to_markdown(result: AuditResult | AuditDirectoryResult) -> str:
    if isinstance(result, AuditDirectoryResult):
        return _directory_result_to_markdown(result)
    return _file_result_to_markdown(result)

def _build_markdown_report(result: AuditResult | AuditDirectoryResult) -> str:
    return _result_to_markdown(result)

def _file_result_to_markdown(result: AuditResult) -> str:
    next_steps = result.next_steps or _generate_next_steps(result)
    lines = [
        f"## Audit: {result.source_file}",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| language | {_markdown_cell(result.language or 'unknown')} |",
        f"| spec_extracted | {result.spec_extracted} |",
        f"| success | {result.success} |",
        f"| finding_counts | {_markdown_cell(_finding_counts_text(result.finding_counts))} |",
        "",
        "### Issues",
        "",
    ]
    lines.extend(
        _markdown_issue_lines(
            [
                ("⚠️", "spec_health_issues", result.spec_health_issues),
                ("❌", "verification_violations", result.verification_violations),
                ("⚠️", "cross_validation_gaps", result.cross_validation_gaps),
                ("❌", "errors", result.errors),
                (
                    "⚠️",
                    "trusted_atoms",
                    _trusted_atom_strings(result.trusted_atoms),
                ),
                (
                    "⚠️",
                    "body_ports",
                    [
                        f"{port.get('function')}: {port.get('outcome')}"
                        + (f" ({port['reason']})" if port.get("reason") else "")
                        for port in result.body_ports
                        if port.get("outcome") != "proven"
                    ],
                ),
                (
                    "⚠️",
                    "native_replays",
                    [
                        _native_replay_text(r).removeprefix("  - ")
                        for r in result.native_replays
                        if r.get("verdict") not in ("meets", "outside_requires")
                    ],
                ),
            ]
        )
    )
    if result.counterexample_values:
        lines.append(
            "- ❌ counterexample_values: "
            f"{_markdown_cell(_markdown_items_text(result.counterexample_values))}"
        )
    if result.migration_hints:
        lines.append(
            "- ⚠️ migration_hints: "
            f"{_markdown_cell(_markdown_items_text(result.migration_hints))}"
        )
    if result.healed_files:
        lines.append(
            "- ⚠️ healed_files: "
            f"{_markdown_cell(_markdown_items_text(result.healed_files))}"
        )
    if result.heal_errors:
        lines.append(
            "- ❌ heal_errors: "
            f"{_markdown_cell(_markdown_items_text(result.heal_errors))}"
        )
    lines.extend(["", "### Next Steps", ""])
    lines.extend(_markdown_next_step_lines(next_steps))
    return "\n".join(lines)

def _directory_result_to_markdown(result: AuditDirectoryResult) -> str:
    lines = [
        f"## Audit Directory: {result.source_dir}",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| language | {_markdown_cell(result.language or 'mixed')} |",
        f"| success | {result.success} |",
        f"| total_files | {result.total_files} |",
        f"| files_with_issues | {result.files_with_issues} |",
        f"| files_with_spec_diagnostics | {result.files_with_spec_diagnostics} |",
        "",
        "### Files",
        "",
        "| File | Status | Violations | Gaps |",
        "|---|---|---:|---:|",
    ]
    for file_result in result.file_results:
        source_label = _directory_file_label(result.source_dir, file_result.source_file)
        lines.append(
            "| "
            f"`{_markdown_cell(source_label)}` | "
            f"{'passed' if file_result.success else 'found issues'} | "
            f"{len(file_result.verification_violations)} | "
            f"{len(file_result.cross_validation_gaps)} |"
        )
    if result.trusted_atoms:
        lines.extend(
            [
                "",
                "### Trusted atoms (skip Z3 verification)",
                "",
                *_markdown_bullet_lines(_trusted_atom_strings(result.trusted_atoms)),
            ]
        )
    if result.errors:
        lines.extend(["", "### Issues", "", *_markdown_bullet_lines(result.errors)])
    lines.extend(["", "### Next Steps", ""])
    lines.extend(_markdown_next_step_lines(result.next_steps))
    return "\n".join(lines)

def _trusted_atom_strings(entries: list[dict]) -> list[str]:
    """Render trusted-atom advisory entries as ``file:line — message`` lines."""
    return [
        f"{_string_value(entry.get('file'), '?')}:{entry.get('line', 0)} — "
        f"{_string_value(entry.get('message'), '')}"
        for entry in entries
    ]


def _markdown_issue_lines(issue_groups: list[tuple[str, str, list]]) -> list[str]:
    lines: list[str] = []
    for marker, category, items in issue_groups:
        if not items:
            continue
        lines.append(
            f"- {marker} {category}: {_markdown_cell(_markdown_items_text(items))}"
        )
    if not lines:
        return ["- No issues found."]
    return lines

def _markdown_findings_row(category: str, items: list) -> str:
    return (
        f"| `{category}` | {len(items)} | "
        f"{_markdown_cell(_markdown_items_text(items))} |"
    )

def _markdown_items_text(items: list) -> str:
    if not items:
        return "—"
    return "<br>".join(str(item) for item in items)

def _markdown_next_step_lines(next_steps: list[dict]) -> list[str]:
    if not next_steps:
        return ["- [ ] No recommended next steps."]
    lines: list[str] = []
    for step in next_steps:
        priority = _string_value(step.get("priority"), "unknown")
        action = _string_value(step.get("action"), "")
        command = _string_value(step.get("command"), "")
        checkbox = "x" if priority == "info" and not command else " "
        if command:
            lines.append(f"- [{checkbox}] ({priority}) Run `{command}`")
        else:
            lines.append(f"- [{checkbox}] ({priority}) {action}")
    return lines

def _markdown_bullet_lines(items: list[str]) -> list[str]:
    return [f"- {_markdown_cell(item)}" for item in items]

def _markdown_cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", "<br>")

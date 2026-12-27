"""Semantic-aware triage for solver ``unknown`` outcomes.

The triage artifact is routing evidence only.  It never promotes a solver
unknown, timeout, resource-limit result, exit code, finite execution, or LLM
output into proof evidence.  It exists so a caller can choose a narrower
specification fragment, a manual invariant/measure, Lean escalation, or human
review without treating the agent as a proof approver.
"""
from __future__ import annotations

import json
import re
from typing import Any

TRIAGE_SCHEMA = "mumei-agent.unknown-triage/v1"
CANONICAL_CONTRACT_INPUT_SCHEMA = "mumei.canonical-contract-report/v1"

UNKNOWN_CATEGORIES = frozenset(
    {
        "quantifier_shape",
        "nonlinear_arithmetic",
        "string_sequence_reasoning",
        "boundedness_insufficient",
        "missing_invariant_or_measure",
        "unsupported_semantic_fragment",
        "solver_timeout_or_resource_limit",
        "genuinely_hard_mathematical_claim",
    }
)

RECOMMENDED_ACTIONS = frozenset(
    {
        "spec_rewrite",
        "fragment_narrowing",
        "manual_invariant",
        "lean_escalation",
        "human_review",
    }
)

CATEGORY_ACTIONS = {
    "quantifier_shape": "fragment_narrowing",
    "nonlinear_arithmetic": "lean_escalation",
    "string_sequence_reasoning": "fragment_narrowing",
    "boundedness_insufficient": "spec_rewrite",
    "missing_invariant_or_measure": "manual_invariant",
    "unsupported_semantic_fragment": "fragment_narrowing",
    "solver_timeout_or_resource_limit": "fragment_narrowing",
    "genuinely_hard_mathematical_claim": "lean_escalation",
}

CATEGORY_ALTERNATIVES = {
    "quantifier_shape": ["spec_rewrite", "human_review"],
    "nonlinear_arithmetic": ["fragment_narrowing", "human_review"],
    "string_sequence_reasoning": ["spec_rewrite", "human_review"],
    "boundedness_insufficient": ["fragment_narrowing", "human_review"],
    "missing_invariant_or_measure": ["spec_rewrite", "human_review"],
    "unsupported_semantic_fragment": ["spec_rewrite", "human_review"],
    "solver_timeout_or_resource_limit": ["spec_rewrite", "lean_escalation", "human_review"],
    "genuinely_hard_mathematical_claim": ["human_review"],
}

CATEGORY_RATIONALES = {
    "quantifier_shape": (
        "quantifier alternation, nesting, or trigger shape can keep the SMT solver "
        "outside the dependable fragment; bound the quantifier domain or expose a witness"
    ),
    "nonlinear_arithmetic": (
        "nonlinear arithmetic is a deliberate escalation boundary; route the residual "
        "obligation to Lean or rewrite it into a bounded linear fragment"
    ),
    "string_sequence_reasoning": (
        "string and sequence reasoning is solver-fragile; narrow the sequence property "
        "or make the required finite invariant explicit"
    ),
    "boundedness_insufficient": (
        "the specification does not expose enough finite bounds for the solver; rewrite "
        "the spec with explicit bounds instead of treating timeout as evidence"
    ),
    "missing_invariant_or_measure": (
        "loop or recursion evidence is missing; add/check an invariant or decreases measure "
        "manually rather than asking the agent to approve termination"
    ),
    "unsupported_semantic_fragment": (
        "the verifier could not encode or check this fragment; narrow the fragment instead "
        "of treating incapacity as a verdict"
    ),
    "solver_timeout_or_resource_limit": (
        "timeout and resource exhaustion are operational non-results; reduce the obligation "
        "or escalate it, never count the budget outcome as evidence"
    ),
    "genuinely_hard_mathematical_claim": (
        "no more specific semantic limitation was detected; escalation or expert review is "
        "the honest route for a hard mathematical claim"
    ),
}

TRIAGE_BOUNDARY = (
    "Unknown triage is routing evidence only. It is not a proof, approval, "
    "specification adequacy judgement, implementation correctness verdict, or "
    "termination/resource-safety guarantee. Solver timeout, solver resource "
    "exhaustion, process exit codes, finite execution or replay, secrets, and "
    "LLM-generated candidates are never promoted to deductive proof evidence."
)

_TIMEOUT_RE = re.compile(r"timeout|timed out|resource.?limit|rlimit|budget[ _-]?exceeded", re.I)
_UNSUPPORTED_RE = re.compile(
    r"unsupported|unverifiable|cannot encode|could not encode|not implemented|outside.*fragment",
    re.I,
)
_INVARIANT_RE = re.compile(
    r"invariant|decreases|termination|measure|loop|recursi", re.I
)
_BOUNDEDNESS_RE = re.compile(
    r"bound|unbounded|overflow|out.of.bounds|index|array|len\(|length", re.I
)
_QUANTIFIER_RE = re.compile(r"quantifier|forall|exists|trigger|alternat", re.I)
_NONLINEAR_RE = re.compile(r"nonlinear|nlsat|multiplic|division|divisor|modulo|exponent|pow", re.I)
_STRING_RE = re.compile(r"string|sequence|concat|substring|char", re.I)
_CONTRADICTION_RE = re.compile(
    r"requires_unsat|ensures_unsat|spec_contradiction|vacuous verification context|"
    r"mutually contradictory|constraints are contradictory",
    re.I,
)


def _walk_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for item in value.values():
            out.extend(_walk_strings(item))
        return out
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_walk_strings(item))
        return out
    return []


def _report_text(report: dict[str, Any]) -> str:
    # Diagnostic values are classifier input only; the emitted artifact
    # contains stable category labels and never echoes report text.
    return "\n".join(_walk_strings(report))


def contains_solver_unknown(report: dict[str, Any]) -> bool:
    if not isinstance(report, dict):
        return False
    status = str(report.get("status") or "").lower()
    z3_classes = {
        str(report.get(key) or "").lower()
        for key in ("z3_result_class", "z3_check_result", "z3_result")
    }
    failure_type = str(report.get("failure_type") or "").lower()
    if z3_classes & {"unknown", "timeout", "resource_limit"} or failure_type in {
        "cover_solver_unknown",
        "solver_unknown",
        "constraint_budget_exceeded",
        "temporal_merge_budget_exceeded",
    }:
        return True
    if status in {"unknown", "inconclusive"} and "unknown" in _report_text(report).lower():
        return True
    solver_outcome_values = {
        "cover_solver_unknown",
        "solver_unknown",
        "z3_unknown",
        "z3_timeout",
        "z3_resource_limit",
        "constraint_budget_exceeded",
        "temporal_merge_budget_exceeded",
    }
    if any(value.lower() in solver_outcome_values for _, value in _walk_keyed_strings(report)):
        return True
    outcome_key = ("z3", "solver", "result", "status", "verdict", "outcome", "failure_type")
    inconclusive_values = {"unknown", "timeout", "resource_limit"}
    return any(
        value.lower() in inconclusive_values
        for key, value in _walk_keyed_strings(report)
        if any(token in key for token in outcome_key)
    )


def _walk_keyed_strings(value: Any, key_hint: str = "") -> list[tuple[str, str]]:
    if isinstance(value, str):
        return [(key_hint, value)]
    if isinstance(value, dict):
        out: list[tuple[str, str]] = []
        for key, item in value.items():
            child_hint = str(key).lower() if isinstance(key, str) else key_hint
            out.extend(_walk_keyed_strings(item, child_hint))
        return out
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_walk_keyed_strings(item, key_hint))
        return out
    return []


def _regex_hit(pattern: re.Pattern[str], *texts: str) -> bool:
    return any(pattern.search(text or "") for text in texts)


def _variable_multiplication(source_text: str) -> bool:
    # Conservative syntactic signal: identifier-bearing multiplication is
    # potentially nonlinear. This is only a triage signal, not a parser.
    return bool(
        re.search(r"[A-Za-z_][A-Za-z0-9_\.]*\s*\*\s*[A-Za-z_][A-Za-z0-9_\.]*", source_text)
    )


def _semantic_control_text(spec_text: str) -> str:
    without_comments = re.sub(r"//[^\n]*", " ", spec_text)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', without_comments)


def _semantic_spec_text(spec_text: str) -> str:
    # Triage should not classify implementation-body arithmetic, comments, or
    # string literals as specification structure. Loop-control evidence is
    # retained separately because invariant/measure triage needs it. This is
    # still a lightweight syntactic signal, not a parser.
    without_literals = _semantic_control_text(spec_text)
    return re.sub(
        r"(?m:(?:^|;)\s*body\s*:).*?(?=\n\s*atom\s+|\Z)",
        " ",
        without_literals,
        flags=re.I | re.S,
    )


def detect_unknown_categories(report: dict[str, Any], spec_text: str = "") -> list[str]:
    text = _report_text(report)
    control_text = _semantic_control_text(spec_text)
    spec_text = _semantic_spec_text(spec_text)
    categories: set[str] = set()

    if _regex_hit(_UNSUPPORTED_RE, text):
        categories.add("unsupported_semantic_fragment")
    if _regex_hit(_INVARIANT_RE, text):
        categories.add("missing_invariant_or_measure")
    if _regex_hit(_BOUNDEDNESS_RE, text):
        categories.add("boundedness_insufficient")
    if _regex_hit(_NONLINEAR_RE, text):
        categories.add("nonlinear_arithmetic")
    if _regex_hit(_QUANTIFIER_RE, text):
        categories.add("quantifier_shape")
    if _regex_hit(_STRING_RE, text):
        categories.add("string_sequence_reasoning")
    failure_type = str(report.get("failure_type") or "")
    if _regex_hit(_TIMEOUT_RE, text) or failure_type.endswith("budget_exceeded"):
        categories.add("solver_timeout_or_resource_limit")

    if spec_text:
        if re.search(r"\b(forall|exists)\b|∀|∃", spec_text):
            categories.add("quantifier_shape")
        has_loop_or_recursion = bool(re.search(r"\b(while|recursive)\b", control_text))
        has_invariant = bool(re.search(r"\binvariant\b", control_text))
        has_decreases = bool(re.search(r"\bdecreases\b", control_text))
        if has_loop_or_recursion and not (has_invariant and has_decreases):
            categories.add("missing_invariant_or_measure")
        if _variable_multiplication(spec_text) or re.search(r"[/%]|\bpow\b", spec_text):
            categories.add("nonlinear_arithmetic")
        if re.search(r"\bStr\b|\bstring\b|len\s*\(", spec_text):
            categories.add("string_sequence_reasoning")
        if re.search(r"\[[^\]]+\]|\blen\s*\(", spec_text):
            categories.add("boundedness_insufficient")

    return sorted(categories)


def _primary_category(categories: list[str]) -> str:
    priority = (
        "unsupported_semantic_fragment",
        "missing_invariant_or_measure",
        "boundedness_insufficient",
        "nonlinear_arithmetic",
        "quantifier_shape",
        "string_sequence_reasoning",
        "solver_timeout_or_resource_limit",
    )
    for category in priority:
        if category in categories:
            return category
    return "genuinely_hard_mathematical_claim"


def classify_unknown(report: dict[str, Any], spec_text: str = "") -> dict[str, Any] | None:
    """Return the machine-readable unknown-triage artifact, or ``None``.

    ``None`` means the input did not contain solver-unknown evidence at all;
    callers must not infer anything from absence alone.
    """
    if not isinstance(report, dict) or not contains_solver_unknown(report):
        return None
    categories = detect_unknown_categories(report, spec_text)
    primary = _primary_category(categories)
    present = set(categories) | {primary}
    ordered_categories = sorted(present)
    action = CATEGORY_ACTIONS[primary]
    alternatives = list(CATEGORY_ALTERNATIVES[primary])
    return {
        "schema": TRIAGE_SCHEMA,
        "triage_status": "unknown_detected",
        "primary_category": primary,
        "categories": [
            {
                "category": category,
                "recommended_action": CATEGORY_ACTIONS[category],
            }
            for category in ordered_categories
        ],
        "recommended_action": action,
        "action_rationale": CATEGORY_RATIONALES[primary],
        "alternative_actions": alternatives,
        "semantic_vocabulary": sorted(UNKNOWN_CATEGORIES),
        "evidence_hygiene": {
            "solver_unknown_is_proof": False,
            "timeout_is_proof": False,
            "resource_limit_is_proof": False,
            "process_exit_code_is_proof": False,
            "finite_execution_is_proof": False,
            "llm_output_is_proof": False,
            "secret_presence_is_evidence": False,
        },
        "boundary": TRIAGE_BOUNDARY,
    }


def attach_unknown_triage(report: dict[str, Any], spec_text: str = "") -> dict[str, Any]:
    """Return a copy of *report* with ``unknown_triage`` attached when present."""
    if not isinstance(report, dict):
        return {"status": "unknown", "reason": "malformed verification report"}
    triage = classify_unknown(report, spec_text)
    if triage is None:
        return dict(report)
    out = dict(report)
    out["unknown_triage"] = triage
    return out


def _contradiction_text(report: dict[str, Any]) -> str:
    outcome_keys = ("failure_type", "error_type", "kind", "status")
    detail_keys = ("reason", "message", "diagnostic", "feedback_instruction", "raw_reason", "raw")
    texts: list[str] = []
    for key, value in _walk_keyed_strings(report):
        if any(token in key for token in outcome_keys) or any(token in key for token in detail_keys):
            texts.append(value)
    return "\n".join(texts)


def contradiction_evidence(report: dict[str, Any]) -> dict[str, Any] | None:
    """Extract stable contradiction evidence without echoing spec text."""
    if not isinstance(report, dict):
        return None
    text = _contradiction_text(report)
    if not _regex_hit(_CONTRADICTION_RE, text):
        return None
    signals: list[str] = []
    if re.search(r"requires_unsat", text, re.I):
        signals.append("requires_unsat")
    if re.search(r"ensures_unsat", text, re.I):
        signals.append("ensures_unsat")
    if re.search(r"spec_contradiction", text, re.I):
        signals.append("spec_contradiction")
    if re.search(r"vacuous verification context", text, re.I):
        signals.append("vacuous_verification_context")
    if re.search(r"mutually contradictory|constraints are contradictory", text, re.I):
        signals.append("contradictory_constraints")
    if not signals:
        return None
    return {
        "kind": "spec_contradiction",
        "signals": sorted(set(signals)),
        "recommended_action": "spec_rewrite",
        "boundary": (
            "A contradiction is a specification failure signal. It must be surfaced "
            "before any repair-success claim and never makes an arbitrary postcondition "
            "or repaired implementation deductively correct."
        ),
    }


def contradiction_override(report: dict[str, Any]) -> dict[str, Any] | None:
    """Return machine-readable spec-failure fields for a contradiction report."""
    evidence = contradiction_evidence(report)
    if evidence is None:
        return None
    return {
        "status": "spec_failure",
        "failure_type": "spec_contradiction",
        "reason": "specification contradiction detected before repair success",
        "spec_failure": evidence,
        "manual_review_required": {
            "reason": "spec_contradiction",
            "recommended_action": "spec_rewrite",
        },
    }


def apply_contradiction_override(result: dict[str, Any]) -> dict[str, Any]:
    """Fail a verifier result closed when contradiction evidence is present.

    This prevents a vacuous/contradictory specification from being reported as
    a successful repair even if an outer runner produced a zero exit code.
    """
    if not isinstance(result, dict):
        return result
    report = result.get("report")
    if not isinstance(report, dict):
        return result
    override = contradiction_override(report)
    if override is None:
        return result
    out = dict(result)
    merged = dict(report)
    merged.update(override)
    structured_feedback = merged.get("structured_feedback")
    if isinstance(structured_feedback, list) and any(
        isinstance(item, dict) and isinstance(item.get("failure_triage"), dict)
        for item in structured_feedback
    ):
        merged.setdefault("atom_feedback", structured_feedback)
    if isinstance(structured_feedback, dict):
        updated_feedback = dict(structured_feedback)
    else:
        updated_feedback = {}
    updated_feedback.update(
        {
            "status": "verification_failed",
            "error_type": "spec_contradiction",
            "feedback_instruction": (
                "Specification contradiction detected; rewrite the specification explicitly "
                "before attempting implementation repair."
            ),
        }
    )
    merged["structured_feedback"] = updated_feedback
    out["success"] = False
    out["report"] = merged
    return out


def enrich_verification_result(result: dict[str, Any], spec_text: str = "") -> dict[str, Any]:
    """Apply contradiction-first and unknown-triage enrichment to a result.

    The input shape is the agent's subprocess wrapper result
    (``success``/``stdout``/``stderr``/``report``). Unknown triage is attached
    only when solver-unknown evidence exists; contradiction evidence always
    forces ``success`` false before any repair-success branch can consume it.
    """
    out = apply_contradiction_override(result)
    if not isinstance(out, dict):
        return out
    report = out.get("report")
    if not isinstance(report, dict):
        return out
    enriched = dict(out)
    enriched["report"] = attach_unknown_triage(report, spec_text)
    return enriched


def canonical_contract_input_interface() -> dict[str, Any]:
    """Describe the future canonical-contract consumer input contract."""
    return {
        "schema": CANONICAL_CONTRACT_INPUT_SCHEMA,
        "producer": "mumei core canonical contract inspection",
        "consumer": "mumei-agent semantic review",
        "required_fields": [
            "schema",
            "version",
            "file",
            "boundary",
            "atoms",
            "summary",
        ],
        "atom_fields": [
            "name",
            "surface",
            "canonical",
            "canonical_contract_hash",
            "canonical_contract_hash_algorithm",
            "canonical_contract_hash_scope",
            "atom_content_hash",
            "warnings",
        ],
        "canonical_fields": [
            "signature",
            "clauses",
            "quantifiers",
            "hir_requires_text",
            "hir_ensures_text",
            "caller_requires_obligation",
            "verification_views",
            "decreases",
            "invariant",
            "effects",
            "effect_pre",
            "effect_post",
            "resources",
            "type_contracts",
            "consumed_params",
            "max_unroll",
            "str_bound",
            "trust_level",
            "trust_boundaries",
            "semantic_mode",
            "unsupported_semantics_value",
            "logic_fragment_tags",
            "decidable_fragment_status",
        ],
        "trust_boundary": (
            "The canonical contract report is inspection input for review routing only; "
            "mumei-agent must not turn it into proof approval, a semantic-equivalence "
            "certificate, or a producer-verdict override channel."
        ),
    }


def validate_triage_artifact(artifact: object) -> list[str]:
    """Fail-closed structural validation for the triage artifact."""
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact is not an object"]
    if artifact.get("schema") != TRIAGE_SCHEMA:
        problems.append("schema must be mumei-agent.unknown-triage/v1")
    if artifact.get("triage_status") != "unknown_detected":
        problems.append("triage_status must be unknown_detected")
    primary = artifact.get("primary_category")
    if primary not in UNKNOWN_CATEGORIES:
        problems.append("primary_category is outside the pinned vocabulary")
    action = artifact.get("recommended_action")
    if action not in RECOMMENDED_ACTIONS:
        problems.append("recommended_action is outside the pinned vocabulary")
    if primary in UNKNOWN_CATEGORIES:
        if action != CATEGORY_ACTIONS[primary]:
            problems.append("recommended_action does not match the pinned category routing table")
        if artifact.get("alternative_actions") != CATEGORY_ALTERNATIVES[primary]:
            problems.append("alternative_actions do not match the pinned fallback routing table")
    categories = artifact.get("categories")
    if not isinstance(categories, list) or not categories:
        problems.append("categories must be a nonempty list")
    else:
        for entry in categories:
            if not isinstance(entry, dict) or entry.get("category") not in UNKNOWN_CATEGORIES:
                problems.append("categories entries must use the pinned vocabulary")
                break
            if entry.get("recommended_action") != CATEGORY_ACTIONS.get(entry.get("category")):
                problems.append("category action does not match the pinned routing table")
                break
    hygiene = artifact.get("evidence_hygiene")
    if not isinstance(hygiene, dict):
        problems.append("evidence_hygiene must be an object")
    else:
        for key in (
            "solver_unknown_is_proof",
            "timeout_is_proof",
            "resource_limit_is_proof",
            "process_exit_code_is_proof",
            "finite_execution_is_proof",
            "llm_output_is_proof",
            "secret_presence_is_evidence",
        ):
            if hygiene.get(key) is not False:
                problems.append(f"evidence_hygiene.{key} must be false")
    forbidden = ("approved", "proof approved", "deductively correct", "correctness proven")
    blob = json.dumps(artifact, sort_keys=True).lower()
    for token in forbidden:
        if token in blob:
            problems.append(f"forbidden promotion vocabulary present: {token}")
    return problems

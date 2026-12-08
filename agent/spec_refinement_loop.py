"""Closed-loop specification refinement runner (Slice D).

Wires Slice A (``agent.spec_strength.compare_atom_specs``) and Slice B
(``agent.spec_refinement_decision.evaluate_refinement_decision`` /
``validate_refinement_decision`` / ``consumer_acceptance_status``) into a single
fail-closed step that emits a consumer-verifiable bundle
(``mumei.spec-refinement-loop/v0``).

Trust boundary:
- Default mode is ``human_required``.
- Explicit ``decision_mode="auto_provisional"`` only admits monotone strengthening
  or guarded domain narrowing with verified non-vacuity and realizable contracts.
- ``auto_provisional`` NEVER establishes business adequacy and NEVER sets
  ``promotable_to_production_acceptance=True``.
- Weakening, vacuity, unrealizable contracts, unsupported syntax, solver
  limitations, and implementation bugs fail closed to ``blocked_needs_human``.
"""

from __future__ import annotations

import re
from typing import Any

from agent.spec_refinement_decision import (
    consumer_acceptance_status,
    evaluate_refinement_decision,
    validate_refinement_decision,
)
from agent.spec_strength import _strip_mm_comments, compare_atom_specs

SCHEMA = "mumei.spec-refinement-loop/v0"

_ATOM_HEADER_RE = re.compile(
    r"\batom\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)(?:\s*->\s*([^\n{;]+?))?(?=\s*(?:(?:effects|where|requires|ensures|body)\s*:|\{|$))",
    re.DOTALL,
)


def _normalize_sig_token(text: str) -> str:
    collapsed = " ".join(text.strip().split())
    return re.sub(r"\s*:\s*", ":", collapsed)


def _extract_atom_signature(source: str, atom_name: str) -> tuple[tuple[str, ...], str] | None:
    """Return normalized ``(params, return_type)`` for ``atom_name`` or ``None`` if absent."""
    cleaned, comment_errors = _strip_mm_comments(source)
    if comment_errors:
        return None
    for match in _ATOM_HEADER_RE.finditer(cleaned):
        if match.group(1) != atom_name:
            continue
        raw_params = match.group(2).strip()
        params = tuple(
            _normalize_sig_token(part)
            for part in raw_params.split(",")
            if part.strip()
        )
        ret = _normalize_sig_token(match.group(3) or "")
        return params, ret
    return None


def run_spec_refinement_step(
    *,
    before_source: str,
    after_source: str,
    failure_classification: str,
    rationale: str,
    atom_name: str | None = None,
    decision_mode: str = "human_required",
    human_decision: str | None = None,
    human_reviewer: str | None = None,
    external_reference: str | None = None,
    timeout_ms: int = 2000,
    allow_auto_provisional_consumer: bool = False,
) -> dict[str, Any]:
    """Execute one closed-loop specification refinement step and emit a linked bundle."""
    normalized_atom = atom_name.strip() if isinstance(atom_name, str) and atom_name.strip() else None
    strength_report = compare_atom_specs(
        before_source,
        after_source,
        atom_name=normalized_atom,
        timeout_ms=timeout_ms,
    )

    resolved_atom = normalized_atom or strength_report.get("atom", "")
    if not isinstance(resolved_atom, str) or not resolved_atom.strip():
        return {
            "schema": SCHEMA,
            "atom": "",
            "strength_report": strength_report,
            "decision_record": None,
            "decision_validation_problems": [
                "unable to resolve a unique target atom from before/after .mm sources"
            ],
            "consumer_verdict": None,
            "next_action": "blocked_needs_human",
            "can_apply_provisional_iteration": False,
            "adequacy_status": "not_established",
            "promotable_to_production_acceptance": False,
            "block_reasons": list(strength_report.get("reasons", [])),
        }

    # Loop-level fail-closed guards beyond pure formula strength comparison:
    # 1. Atom signature (parameter names/order/types and return type) must match.
    # 2. Tautological `after_ensures` (e.g. `ensures: true` on both sides) must
    #    never be auto-provisionally adopted because it imposes zero postcondition.
    extra_block_reasons: list[str] = []
    before_sig = _extract_atom_signature(before_source, resolved_atom)
    after_sig = _extract_atom_signature(after_source, resolved_atom)
    if strength_report.get("strength_relation") != "not_checkable":
        if before_sig is None or after_sig is None:
            extra_block_reasons.append(
                f"unable to extract atom signature for {resolved_atom!r} — fail closed"
            )
        elif before_sig != after_sig:
            extra_block_reasons.append(
                f"atom signature changed for {resolved_atom!r} (before={before_sig!r}, after={after_sig!r}) — fail closed"
            )
    if (
        decision_mode == "auto_provisional"
        and strength_report.get("checks", {}).get("after_ensures_tautological") is True
    ):
        extra_block_reasons.append(
            "tautological after_ensures (places no constraint on result) cannot be provisionally adopted — fail closed"
        )

    effective_strength_report = (
        {
            **strength_report,
            "auto_provisional_eligible": False,
            "reasons": list(dict.fromkeys(list(strength_report.get("reasons", [])) + extra_block_reasons)),
        }
        if extra_block_reasons
        else strength_report
    )

    decision_record = evaluate_refinement_decision(
        atom=resolved_atom,
        strength_report=effective_strength_report,
        failure_classification=failure_classification,
        rationale=rationale,
        decision_mode=decision_mode,
        human_decision=human_decision,
        human_reviewer=human_reviewer,
        external_reference=external_reference,
    )
    if extra_block_reasons and decision_record["approval_mode"] != "rejected":
        decision_record = {
            **decision_record,
            "approval_mode": "blocked_needs_human",
            "adequacy_status": "not_established",
            "promotable_to_production_acceptance": False,
            "block_reasons": list(
                dict.fromkeys(list(decision_record.get("block_reasons", [])) + extra_block_reasons)
            ),
        }
    validation_problems = validate_refinement_decision(decision_record)
    consumer_verdict = consumer_acceptance_status(
        decision_record,
        allow_auto_provisional=allow_auto_provisional_consumer,
    )

    approval_mode = decision_record["approval_mode"]
    if validation_problems or consumer_verdict["status"] == "rejected_malformed":
        next_action = "blocked_needs_human"
    elif approval_mode == "human_approved" and consumer_verdict["promotable_to_production_acceptance"] is True:
        next_action = "apply_production"
    elif approval_mode == "auto_provisional":
        next_action = (
            "apply_provisional_iteration_only"
            if consumer_verdict["status"] == "accepted_provisional_only"
            else "await_human_review"
        )
    elif approval_mode == "pending_human":
        next_action = "await_human_review"
    elif approval_mode == "rejected":
        next_action = "rejected"
    else:
        next_action = "blocked_needs_human"

    can_apply_provisional = (
        not validation_problems
        and approval_mode == "auto_provisional"
        and consumer_verdict["status"] == "accepted_provisional_only"
        and consumer_verdict["promotable_to_production_acceptance"] is False
    )

    merged_block_reasons = list(
        dict.fromkeys(
            list(decision_record.get("block_reasons", []))
            + (list(strength_report.get("reasons", [])) if next_action == "blocked_needs_human" else [])
        )
    )

    return {
        "schema": SCHEMA,
        "atom": resolved_atom,
        "strength_report": strength_report,
        "decision_record": decision_record,
        "decision_validation_problems": validation_problems,
        "consumer_verdict": consumer_verdict,
        "next_action": next_action,
        "can_apply_provisional_iteration": can_apply_provisional,
        "adequacy_status": consumer_verdict["adequacy_status"],
        "promotable_to_production_acceptance": bool(
            consumer_verdict["promotable_to_production_acceptance"]
        ),
        "block_reasons": merged_block_reasons,
    }

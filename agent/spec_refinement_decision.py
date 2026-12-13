"""Specification refinement decision record and opt-in ``auto_provisional`` gate (Slice B).

Implements the decision boundary defined in
``mumei/docs/analysis/2026-12-08-spec-refinement-automation-human-boundary.md``:

1. Default mode is ``human_required`` — ``auto_provisional`` is OFF by default
   and requires explicit opt-in.
2. Weakening, vacuity, policy tradeoffs, incomparable transitions, solver
   limitations, and implementation bugs fail closed to ``blocked_needs_human``
   even when ``decision_mode="auto_provisional"`` is requested.
3. ``auto_provisional`` decisions are strictly separated from ``human_approved``
   in evidence (``adequacy_status="not_established"``,
   ``promotable_to_production_acceptance=False``) and default to
   ``needs_human_review`` on consumer re-verification.

Schema: ``mumei.spec-refinement-decision/v0``
"""

from __future__ import annotations

import re
from typing import Any

from agent.intent_traceability import _approval_shaped_keys_deep, _is_nonempty_str
from agent.spec_refinement import _valid_external_reference

SCHEMA = "mumei.spec-refinement-decision/v0"
STRENGTH_SCHEMA = "mumei-agent.spec-strength/v1"

DECISION_MODES = ("human_required", "auto_provisional")
APPROVAL_MODES = (
    "human_approved",
    "auto_provisional",
    "pending_human",
    "blocked_needs_human",
    "rejected",
)
ADEQUACY_STATUSES = ("not_established", "human_attested")

FAILURE_CLASSIFICATIONS = (
    "implementation_bug",
    "spec_error",
    "missing_assumption",
    "vacuous_or_weak_spec",
    "solver_limitation",
)

STRENGTH_RELATIONS = (
    "monotone_strengthening",
    "domain_narrowing_with_guard",
    "equivalent",
    "weakening",
    "incomparable",
    "policy_tradeoff",
    "not_checkable",
)

AUTO_PROVISIONAL_ALLOWED_RELATIONS = frozenset({
    "monotone_strengthening",
    "domain_narrowing_with_guard",
})

AUTO_PROVISIONAL_BLOCKED_CLASSIFICATIONS = frozenset({
    "implementation_bug",
    "solver_limitation",
})

DOCUMENT_KEYS = frozenset({
    "schema",
    "atom",
    "before_spec_sha256",
    "after_spec_sha256",
    "failure_classification",
    "strength_relation",
    "vacuity_checked",
    "vacuous",
    "contract_satisfiable",
    "decision_mode",
    "approval_mode",
    "human_reviewer",
    "external_reference",
    "rationale",
    "block_reasons",
    "adequacy_status",
    "promotable_to_production_acceptance",
})

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.match(value))


def evaluate_refinement_decision(
    *,
    atom: str,
    strength_report: dict[str, Any],
    failure_classification: str,
    rationale: str,
    decision_mode: str = "human_required",
    human_decision: str | None = None,
    human_reviewer: str | None = None,
    external_reference: str | None = None,
) -> dict[str, Any]:
    """Evaluate a specification refinement transition under the decision boundary.

    Default ``decision_mode`` is ``"human_required"``. Opt-in
    ``"auto_provisional"`` only provisionally accepts non-vacuous, satisfiable
    ``monotone_strengthening`` or ``domain_narrowing_with_guard`` transitions
    and NEVER sets ``promotable_to_production_acceptance=True``.
    """
    block_reasons: list[str] = []

    if decision_mode not in DECISION_MODES:
        block_reasons.append(f"unknown decision_mode {decision_mode!r} — fail closed")
    if failure_classification not in FAILURE_CLASSIFICATIONS:
        block_reasons.append(
            f"unknown failure_classification {failure_classification!r} — fail closed"
        )
    if not _is_nonempty_str(atom):
        block_reasons.append("atom name missing or empty")
    if not _is_nonempty_str(rationale):
        block_reasons.append("rationale missing or empty")

    if not isinstance(strength_report, dict) or strength_report.get("schema") != STRENGTH_SCHEMA:
        block_reasons.append(f"strength_report missing or schema != {STRENGTH_SCHEMA!r}")
        before_sha = ""
        after_sha = ""
        relation = "not_checkable"
        vacuity_checked = False
        vacuous: bool | None = None
        contract_sat: bool | None = None
        is_weakening = False
        eligible = False
    else:
        before_sha = str(strength_report.get("before_spec_sha256", ""))
        after_sha = str(strength_report.get("after_spec_sha256", ""))
        relation = str(strength_report.get("strength_relation", "not_checkable"))
        vacuity_checked = strength_report.get("vacuity_checked") is True
        vacuous = strength_report.get("vacuous") if isinstance(strength_report.get("vacuous"), bool) else None
        contract_sat = (
            strength_report.get("contract_satisfiable")
            if isinstance(strength_report.get("contract_satisfiable"), bool)
            else None
        )
        is_weakening = strength_report.get("is_weakening") is True
        eligible = strength_report.get("auto_provisional_eligible") is True

        if not _is_sha256(before_sha) or not _is_sha256(after_sha):
            block_reasons.append("before_spec_sha256 and after_spec_sha256 must be 64-hex sha256 digests")
        if relation not in STRENGTH_RELATIONS:
            block_reasons.append(f"unknown strength_relation {relation!r}")
        report_atom = strength_report.get("atom")
        if not isinstance(report_atom, str) or report_atom != atom:
            block_reasons.append(
                f"strength_report atom {report_atom!r} does not match target atom {atom!r}"
            )

    approval_mode = "blocked_needs_human"
    adequacy_status = "not_established"
    promotable = False
    recorded_reviewer: str | None = None
    recorded_ref: str | None = None

    # mumei#1713 §2: provisional automation cannot carry a human decision.
    if decision_mode == "auto_provisional" and any(
        value is not None for value in (human_decision, human_reviewer, external_reference)
    ):
        block_reasons.append("human decision fields require decision_mode='human_required'")
    elif human_decision is not None:
        if human_decision == "approved":
            if before_sha == after_sha:
                block_reasons.append("before and after spec digests are identical — no transition to approve")
            if not _is_nonempty_str(human_reviewer):
                block_reasons.append("human_approved requires a non-empty human_reviewer")
            if not _valid_external_reference(external_reference):
                block_reasons.append("human_approved requires a valid URI external_reference")
            if not vacuity_checked or vacuous is not False:
                block_reasons.append("cannot approve a spec whose vacuity check failed or was not performed")
            if contract_sat is not True:
                block_reasons.append("cannot approve an unsatisfiable contract")
            if not block_reasons:
                approval_mode = "human_approved"
                adequacy_status = "human_attested"
                promotable = True
                recorded_reviewer = human_reviewer.strip()  # type: ignore[union-attr]
                recorded_ref = external_reference.strip()  # type: ignore[union-attr]
        elif human_decision == "rejected":
            if not _is_nonempty_str(human_reviewer):
                block_reasons.append("rejected decision requires a non-empty human_reviewer")
            else:
                approval_mode = "rejected"
                recorded_reviewer = human_reviewer.strip()  # type: ignore[union-attr]
                if _valid_external_reference(external_reference):
                    recorded_ref = external_reference.strip()  # type: ignore[union-attr]
        else:
            block_reasons.append(f"unknown human_decision {human_decision!r} — fail closed")
    elif not block_reasons:
        if decision_mode == "human_required":
            if (
                relation not in AUTO_PROVISIONAL_ALLOWED_RELATIONS
                or is_weakening
                or not vacuity_checked
                or vacuous is not False
                or contract_sat is not True
            ):
                approval_mode = "blocked_needs_human"
                block_reasons.append(
                    f"transition requires explicit human decision (relation={relation}, vacuous={vacuous})"
                )
            else:
                approval_mode = "pending_human"
        elif decision_mode == "auto_provisional":
            if before_sha == after_sha:
                block_reasons.append("before and after spec digests are identical — no transition to apply")
            if failure_classification in AUTO_PROVISIONAL_BLOCKED_CLASSIFICATIONS:
                block_reasons.append(
                    f"failure_classification {failure_classification!r} is forbidden in auto_provisional mode"
                )
            if is_weakening or relation == "weakening":
                block_reasons.append("spec weakening is forbidden fail-closed in auto_provisional mode")
            if relation not in AUTO_PROVISIONAL_ALLOWED_RELATIONS:
                block_reasons.append(
                    f"strength_relation {relation!r} is not eligible for auto_provisional mode"
                )
            if not eligible:
                block_reasons.append("strength_report marked auto_provisional_eligible=False")
            if not vacuity_checked or vacuous is not False:
                block_reasons.append("auto_provisional requires vacuity_checked=True and vacuous=False")
            if contract_sat is not True:
                block_reasons.append("auto_provisional requires contract_satisfiable=True")

            if not block_reasons:
                approval_mode = "auto_provisional"
                adequacy_status = "not_established"
                promotable = False
            else:
                approval_mode = "blocked_needs_human"

    return {
        "schema": SCHEMA,
        "atom": atom,
        "before_spec_sha256": before_sha,
        "after_spec_sha256": after_sha,
        "failure_classification": failure_classification,
        "strength_relation": relation,
        "vacuity_checked": vacuity_checked,
        "vacuous": vacuous,
        "contract_satisfiable": contract_sat,
        "decision_mode": decision_mode,
        "approval_mode": approval_mode,
        "human_reviewer": recorded_reviewer,
        "external_reference": recorded_ref,
        "rationale": rationale,
        "block_reasons": block_reasons,
        "adequacy_status": adequacy_status,
        "promotable_to_production_acceptance": promotable,
    }


def validate_refinement_decision(record: object) -> list[str]:
    """Fail-closed structural and trust-boundary validator for a decision record."""
    problems: list[str] = []
    if not isinstance(record, dict):
        return ["decision record is not a JSON object"]

    extra_keys = sorted(set(record) - DOCUMENT_KEYS, key=str)
    for key in extra_keys:
        problems.append(f"unknown key {key!r} — exact-key schema, fail closed")
    missing_keys = sorted(DOCUMENT_KEYS - set(record), key=str)
    for key in missing_keys:
        problems.append(f"missing required key {key!r}")

    if record.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA!r}")
    if not _is_nonempty_str(record.get("atom")):
        problems.append("atom must be a non-empty string")
    if not _is_sha256(record.get("before_spec_sha256")):
        problems.append("before_spec_sha256 must be a 64-hex sha256 digest")
    if not _is_sha256(record.get("after_spec_sha256")):
        problems.append("after_spec_sha256 must be a 64-hex sha256 digest")
    if record.get("failure_classification") not in FAILURE_CLASSIFICATIONS:
        problems.append(f"invalid failure_classification {record.get('failure_classification')!r}")
    if record.get("strength_relation") not in STRENGTH_RELATIONS:
        problems.append(f"invalid strength_relation {record.get('strength_relation')!r}")
    if record.get("decision_mode") not in DECISION_MODES:
        problems.append(f"invalid decision_mode {record.get('decision_mode')!r}")

    approval_mode = record.get("approval_mode")
    if approval_mode not in APPROVAL_MODES:
        problems.append(f"invalid approval_mode {approval_mode!r}")

    adequacy_status = record.get("adequacy_status")
    if adequacy_status not in ADEQUACY_STATUSES:
        problems.append(f"invalid adequacy_status {adequacy_status!r}")

    promotable = record.get("promotable_to_production_acceptance")
    if not isinstance(promotable, bool):
        problems.append("promotable_to_production_acceptance must be a boolean")

    if not isinstance(record.get("vacuity_checked"), bool):
        problems.append("vacuity_checked must be a boolean")
    if record.get("vacuous") is not None and not isinstance(record.get("vacuous"), bool):
        problems.append("vacuous must be a boolean or null")
    if record.get("contract_satisfiable") is not None and not isinstance(
        record.get("contract_satisfiable"), bool
    ):
        problems.append("contract_satisfiable must be a boolean or null")
    if not _is_nonempty_str(record.get("rationale")):
        problems.append("rationale must be a non-empty string")
    if not isinstance(record.get("block_reasons"), list) or not all(
        isinstance(r, str) for r in record.get("block_reasons", [])
    ):
        problems.append("block_reasons must be a list of strings")

    # Deep anti-laundering check on any nested values.
    for field_name, field_val in record.items():
        if isinstance(field_val, (dict, list)):
            deep_keys, depth_capped = _approval_shaped_keys_deep(field_val)
            for dk in sorted(set(deep_keys)):
                problems.append(f"hidden approval-shaped key {dk!r} inside {field_name}")
            if depth_capped:
                problems.append(f"{field_name} exceeds scan depth bound")

    # mumei#1713 §2: reject mixed-mode evidence even when it bypasses the producer.
    if record.get("decision_mode") == "auto_provisional":
        if approval_mode in ("human_approved", "rejected"):
            problems.append("human approval or rejection requires decision_mode='human_required'")
        if record.get("human_reviewer") is not None:
            problems.append("auto_provisional MUST NOT claim a human_reviewer")
        if record.get("external_reference") is not None:
            problems.append("auto_provisional MUST NOT claim an external_reference")

    # Trust-boundary invariants by approval_mode.
    strength_relation = record.get("strength_relation")
    failure_classification = record.get("failure_classification")
    if approval_mode == "auto_provisional":
        if record.get("decision_mode") != "auto_provisional":
            problems.append("auto_provisional approval requires decision_mode='auto_provisional'")
        if record.get("before_spec_sha256") == record.get("after_spec_sha256"):
            problems.append("auto_provisional requires distinct before and after spec digests")
        if record.get("block_reasons") != []:
            problems.append("auto_provisional MUST NOT carry non-empty block_reasons")
        if promotable is not False:
            problems.append("auto_provisional MUST NOT set promotable_to_production_acceptance=True")
        if adequacy_status != "not_established":
            problems.append("auto_provisional MUST keep adequacy_status='not_established'")
        if (
            not isinstance(strength_relation, str)
            or strength_relation not in AUTO_PROVISIONAL_ALLOWED_RELATIONS
        ):
            problems.append(
                f"auto_provisional cannot carry strength_relation={strength_relation!r}"
            )
        if (
            not isinstance(failure_classification, str)
            or failure_classification in AUTO_PROVISIONAL_BLOCKED_CLASSIFICATIONS
        ):
            problems.append(
                f"auto_provisional cannot carry failure_classification={failure_classification!r}"
            )
        if record.get("vacuity_checked") is not True or record.get("vacuous") is not False:
            problems.append("auto_provisional requires vacuity_checked=True and vacuous=False")
        if record.get("contract_satisfiable") is not True:
            problems.append("auto_provisional requires contract_satisfiable=True")
    elif approval_mode == "human_approved":
        if record.get("before_spec_sha256") == record.get("after_spec_sha256"):
            problems.append("human_approved requires distinct before and after spec digests")
        if record.get("block_reasons") != []:
            problems.append("human_approved MUST NOT carry non-empty block_reasons")
        if not _is_nonempty_str(record.get("human_reviewer")):
            problems.append("human_approved requires a non-empty human_reviewer")
        if not _valid_external_reference(record.get("external_reference")):
            problems.append("human_approved requires a valid URI external_reference")
        if record.get("vacuity_checked") is not True or record.get("vacuous") is not False:
            problems.append("human_approved requires vacuity_checked=True and vacuous=False")
        if record.get("contract_satisfiable") is not True:
            problems.append("human_approved requires contract_satisfiable=True")
        if adequacy_status != "human_attested":
            problems.append("human_approved requires adequacy_status='human_attested'")
        if promotable is not True:
            problems.append("human_approved requires promotable_to_production_acceptance=True")
    elif approval_mode in ("pending_human", "blocked_needs_human", "rejected"):
        if promotable is True:
            problems.append(f"{approval_mode} MUST NOT set promotable_to_production_acceptance=True")
        if adequacy_status != "not_established":
            problems.append(f"{approval_mode} MUST keep adequacy_status='not_established'")

    return problems


def consumer_acceptance_status(
    record: object,
    *,
    allow_auto_provisional: bool = False,
) -> dict[str, Any]:
    """Independent consumer-side acceptance evaluation for a decision record.

    Only explicit ``allow_auto_provisional=True`` enables provisional iteration.
    Otherwise these records return ``status="needs_human_review"``. They are
    never promoted to production acceptance.
    """
    problems = validate_refinement_decision(record)
    if problems:
        return {
            "status": "rejected_malformed",
            "requires_human_review": True,
            "promotable_to_production_acceptance": False,
            "adequacy_status": "not_established",
            "problems": problems,
        }

    assert isinstance(record, dict)
    approval_mode = record["approval_mode"]

    if approval_mode == "human_approved":
        return {
            "status": "accepted_human_approved",
            "requires_human_review": False,
            "promotable_to_production_acceptance": True,
            "adequacy_status": record["adequacy_status"],
            "problems": [],
        }

    if approval_mode == "auto_provisional":
        return {
            "status": "accepted_provisional_only" if allow_auto_provisional is True else "needs_human_review",
            "requires_human_review": True,
            "promotable_to_production_acceptance": False,
            "adequacy_status": "not_established",
            "problems": [],
        }

    if approval_mode == "rejected":
        return {
            "status": "rejected",
            "requires_human_review": True,
            "promotable_to_production_acceptance": False,
            "adequacy_status": "not_established",
            "problems": [],
        }

    return {
        "status": "not_established",
        "requires_human_review": True,
        "promotable_to_production_acceptance": False,
        "adequacy_status": "not_established",
        "problems": [],
    }

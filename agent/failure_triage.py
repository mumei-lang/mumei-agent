"""Structured verifier triage and advisory repair-candidate dispositions."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields

_INCONCLUSIVE = {"timeout", "resource_limit", "unknown", "unsupported_fragment"}
_REVIEW_CATEGORIES = {"underspecified_intent", "contradictory_spec"}


def parse_failure_triage(value: object) -> dict | None:
    if not isinstance(value, dict) or not isinstance(value.get("category"), str):
        return None
    if not value["category"] or not isinstance(value.get("outcome_class"), str):
        return None
    guidance = value.get("guidance")
    candidates = value.get("repair_candidates")
    return {
        "category": value["category"],
        "outcome_class": value["outcome_class"],
        "requires_human_review": value.get("requires_human_review") is True,
        "weakening_warning": value.get("weakening_warning") is True,
        "guidance": [item for item in guidance if isinstance(item, str)]
        if isinstance(guidance, list) else [],
        "repair_candidates": [dict(item) for item in candidates if isinstance(item, dict)]
        if isinstance(candidates, list) else [],
    }


def _feedback_entries(report: dict) -> list[dict]:
    entries = [report]
    for key in ("structured_feedback", "atom_feedback", "diagnostics"):
        feedback = report.get(key)
        if key == "atom_feedback" and feedback == report.get("structured_feedback"):
            continue
        if isinstance(feedback, dict):
            entries.append(feedback)
        elif isinstance(feedback, list):
            entries.extend(item for item in feedback if isinstance(item, dict))
    return entries


def _weakens(candidate: dict) -> bool:
    return (
        candidate.get("weakens_contract") is True
        or candidate.get("kind") == "postcondition_weakening_review"
    )


@dataclass
class RepairCandidateMetrics:
    """Count verifier dispositions, not applied edits or preservation of intent."""

    accepted_candidates: int = 0
    rejected_candidates: int = 0
    overstrict_candidates: int = 0
    contract_weakening_candidates: int = 0
    human_review_routed: int = 0

    def observe(self, triage: dict) -> None:
        for candidate in triage["repair_candidates"]:
            weakens = _weakens(candidate)
            status = candidate.get("validation")
            overstrict = candidate.get("overstrict") is True or status == "overstrict"
            self.contract_weakening_candidates += int(weakens)
            self.overstrict_candidates += int(overstrict)
            self.rejected_candidates += int(status == "rejected" or overstrict)
            self.accepted_candidates += int(
                status == "validated"
                and not (weakens or overstrict or candidate.get("review_only") is True)
                and not _inconclusive(triage)
            )

    def add(self, other: RepairCandidateMetrics) -> None:
        for field in fields(self):
            setattr(self, field.name, getattr(self, field.name) + getattr(other, field.name))


def _inconclusive(triage: dict) -> bool:
    return (
        triage["outcome_class"] in _INCONCLUSIVE
        or triage["category"] in {"solver_inconclusive", "unsupported_fragment"}
    )


def triage_summary(report: dict, *, atom: str | None = None) -> dict:
    """Read triage from the CLI list, a single feedback object or a report."""
    entries = _feedback_entries(report)
    diagnostics = report.get("diagnostics")
    named = {
        entry["atom"] for entry in diagnostics
        if isinstance(entry, dict) and isinstance(entry.get("atom"), str) and entry["atom"]
    } if isinstance(diagnostics, list) else set()
    triages = []
    for entry in entries:
        if atom is not None and entry.get("atom") != atom and (
            entry.get("atom") or named != {atom}
        ):
            continue
        triage = parse_failure_triage(entry.get("failure_triage"))
        if triage is not None:
            triages.append(triage)
    if not triages:
        return {}

    metrics = RepairCandidateMetrics()
    review = False
    inconclusive = False
    guidance: list[str] = []
    for triage in triages:
        metrics.observe(triage)
        candidates = triage["repair_candidates"]
        review |= (
            triage["requires_human_review"] or triage["weakening_warning"]
            or triage["category"] in _REVIEW_CATEGORIES
            or any(_weakens(candidate) or candidate.get("review_only") is True for candidate in candidates)
        )
        inconclusive |= _inconclusive(triage)
        guidance.extend(item for item in triage["guidance"] if item not in guidance)
    metrics.human_review_routed = int(review)
    summary = {"failure_triage_summary": triages, "repair_candidate_metrics": asdict(metrics)}
    if review:
        previous_review = report.get("manual_review_required")
        summary["manual_review_required"] = {
            "status": "manual_review_required",
            "reason": "structured_failure_triage",
            **(previous_review if isinstance(previous_review, dict) else {}),
            "guidance": guidance,
            "failure_triage": triages,
        }
    elif inconclusive:
        summary["repair_guidance"] = guidance
    return summary


def triage_stop_reason(summary: dict) -> str | None:
    if "manual_review_required" in summary:
        return "manual_review_required"
    if "repair_guidance" in summary:
        return "verifier_inconclusive"
    return None

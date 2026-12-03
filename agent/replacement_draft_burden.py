"""Replacement-draft reviewer-burden accounting — #1570.

Measurement/evidence design slice: defines what structural properties of a
replacement draft constitute reviewer load, and provides the minimal
schema/validator implementing the accounting. This is NOT a UI or approval
workflow, and the numbers here never mean approval, correctness, adequacy,
defect detection, or semantic equivalence — they measure how much structure
a human reviewer must read and judge, nothing more.

The motivating observation (#1565): v0 candidates 26 → v1 candidates 0 was
burden *transfer*, not elimination — the replacement drafts themselves still
require human review against domain intent. The candidates-count metric
cannot represent that load; this model can.

Component vocabulary (machine-readable, closed):

- `clause_diff_review`: clauses added/removed/modified between the base
  spec and the replacement draft — every changed clause must be read and
  judged against intent
- `rationale_review`: a present rationale is a claim the reviewer must
  verify rather than trust
- `unresolved_domain_questions`: questions the draft itself flags as
  requiring domain judgment — each is non-delegable review load
- `validation_transitions_review`: validation outcome transitions with both
  before and after non-null (same semantics as #1564 aggregation)
- `terminal_state_review`: terminal states that cannot close without a
  human decision (no_progress, human_decision_required)

Draft-version references are digest-bound (`sha256` of the exact bytes) and
resolvable (the path must exist under the evidence root and match the
digest). Absence of evidence is `not_established` — never zero burden.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

SCHEMA = "mumei-agent.replacement-draft-burden/v1"
DRAFT_SCHEMA = "mumei-agent.replacement-draft/v1"

COMPONENT_VOCABULARY = {
    "clause_diff_review": "clauses added/removed/modified between base spec and replacement draft — each must be read and judged against domain intent",
    "rationale_review": "a present rationale is a claim to verify, never to trust — presence is load",
    "unresolved_domain_questions": "questions the draft itself flags as requiring domain judgment — non-delegable",
    "validation_transitions_review": "validation outcome transitions with both before and after non-null",
    "terminal_state_review": "terminal states that cannot close without a human decision",
}

CEILING = (
    "reviewer burden measures structural reading-and-judgment load only — it "
    "never means approval, correctness, adequacy, defect detection, or "
    "semantic equivalence, and a low burden never licenses skipping review"
)

# Terminal-state vocabulary is closed and mirrors the canonical loop
# terminal vocabulary of agent/draft_refinement_loop.py. Each state maps to
# an explicit load class — never implicit zero:
# - semantic_review: a human must read and judge draft content against intent
# - operational_followup: no spec-content judgment, but a human must act on
#   process evidence — separated so operational states never inflate or
#   impersonate semantic review load
TERMINAL_STATE_LOAD = {
    "draft_candidate_for_review": ("semantic_review", "the terminal state IS a draft awaiting human review — the core burden this model exists to measure"),
    "human_decision_required": ("semantic_review", "evidence requires a domain/specification decision the loop cannot make"),
    "no_progress": ("semantic_review", "why no progress was possible must be investigated against intent — not closable without a human"),
    "solver_limitation": ("operational_followup", "solver checks cannot be performed — operational/infra follow-up, not spec-content judgment"),
    "input_not_established": ("operational_followup", "input evidence insufficient — measurement-completion follow-up, not spec-content judgment"),
    "loop_bound_exhausted": ("operational_followup", "iteration budget exhausted — process follow-up, not spec-content judgment"),
}

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _valid_sha(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.match(value))


def resolve_draft_ref(ref: object, evidence_root: Path | None) -> tuple[dict | None, str | None]:
    """Resolve one digest-bound draft reference. Returns (draft, error) —
    exactly one is non-None. Unresolvable for ANY reason (missing fields,
    no evidence root, missing file, digest mismatch, unparseable) is an
    error, never a zero."""
    if not isinstance(ref, dict):
        return None, "reference is not an object"
    path = ref.get("path")
    sha = ref.get("sha256")
    if not isinstance(path, str) or not path or not _valid_sha(sha):
        return None, "reference incomplete — digest-bound resolution requires path and sha256"
    if evidence_root is None:
        return None, "no evidence root supplied — references cannot be resolved in this configuration"
    target = (evidence_root / path).resolve()
    try:
        target.relative_to(evidence_root.resolve())
    except ValueError:
        return None, "reference path escapes the evidence root"
    if not target.is_file():
        return None, "referenced artifact missing"
    try:
        raw = target.read_bytes()
    except OSError:
        return None, "referenced artifact unreadable"
    if hashlib.sha256(raw).hexdigest() != sha:
        return None, "digest mismatch — the reference does not bind to these bytes"
    try:
        draft = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, "referenced artifact is not parseable JSON"
    if not isinstance(draft, dict):
        return None, "referenced artifact is not a JSON object"
    declared_schema = draft.get("schema")
    if declared_schema != DRAFT_SCHEMA:
        return None, f"artifact schema {declared_schema!r} is not {DRAFT_SCHEMA} — arbitrary JSON objects are not replacement-draft evidence; fail closed"
    return draft, None


def _clause_set(spec_clauses: object) -> set[str]:
    if not isinstance(spec_clauses, list):
        return set()
    return {str(c) for c in spec_clauses}


def assess_draft_components(draft: dict) -> dict:
    """Extract per-component load from one resolved draft artifact. Missing
    or malformed sections are not_established for that component — partial
    coverage is visible, never silently zero."""
    components: dict[str, dict] = {}

    clause_fields = ("base_requires", "base_ensures", "requires", "ensures")
    missing = [f for f in clause_fields if not isinstance(draft.get(f), list)]
    if not missing:
        base_requires = _clause_set(draft["base_requires"])
        base_ensures = _clause_set(draft["base_ensures"])
        requires = _clause_set(draft["requires"])
        ensures = _clause_set(draft["ensures"])
        added = (requires - base_requires) | (ensures - base_ensures)
        removed = (base_requires - requires) | (base_ensures - ensures)
        # clauses present in both but semantically re-negotiated cannot be
        # detected textually — unchanged text is unchanged load; modified
        # clauses appear as added+removed pairs by construction
        components["clause_diff_review"] = {
            "status": "established",
            "clauses_added": len(added),
            "clauses_removed": len(removed),
            "load": len(added) + len(removed),
            "note": "recorded empty lists are genuine zero — all four clause fields present and list-shaped",
        }
    else:
        components["clause_diff_review"] = {
            "status": "not_established",
            "reason": f"clause fields missing or not list-shaped: {missing} — absent data is never zero diff",
        }

    if "rationale" not in draft:
        # a producer can drop the field to erase this load component —
        # absent record-keeping is evidence absence, never "nothing to verify"
        components["rationale_review"] = {"status": "not_established", "reason": "rationale field absent — cannot distinguish no-rationale-given from unrecorded rationale; absence is never zero load"}
    else:
        rationale = draft["rationale"]
        if isinstance(rationale, str) and rationale.strip():
            components["rationale_review"] = {"status": "established", "load": 1, "note": "rationale present — one claim-set requiring verification against domain intent"}
        elif rationale is None or (isinstance(rationale, str) and not rationale.strip()):
            # explicit null/empty is a recorded statement that no rationale
            # was given — genuine zero for this component, and visible as such
            components["rationale_review"] = {"status": "established", "load": 0, "note": "recorded as no rationale given — genuine zero; the reviewer sees that no justification was offered, which is itself informative"}
        else:
            components["rationale_review"] = {"status": "not_established", "reason": "rationale field malformed — not a string or null"}

    questions = draft.get("unresolved_domain_questions")
    if isinstance(questions, list):
        components["unresolved_domain_questions"] = {"status": "established", "load": len(questions)}
    elif questions is None:
        components["unresolved_domain_questions"] = {"status": "not_established", "reason": "no question data — cannot distinguish no-questions from unrecorded questions"}
    else:
        components["unresolved_domain_questions"] = {"status": "not_established", "reason": "unresolved_domain_questions malformed"}

    transitions = draft.get("validation_transitions")
    if isinstance(transitions, dict) and transitions.get("before") is not None and transitions.get("after") is not None:
        components["validation_transitions_review"] = {"status": "established", "load": 1}
    elif transitions is None:
        components["validation_transitions_review"] = {"status": "not_established", "reason": "no validation transition evidence in this draft"}
    else:
        components["validation_transitions_review"] = {"status": "not_established", "reason": "partial transition — before/after must both be non-null to be reviewable evidence"}

    terminal = draft.get("terminal_state")
    if terminal in TERMINAL_STATE_LOAD:
        kind, why = TERMINAL_STATE_LOAD[terminal]
        components["terminal_state_review"] = {
            "status": "established",
            "load": 1,
            "load_kind": kind,
            "note": f"{terminal}: {why}",
        }
    elif terminal is None or "terminal_state" not in draft:
        components["terminal_state_review"] = {"status": "not_established", "reason": "no terminal state recorded"}
    else:
        # unknown strings are never established-zero: a producer must not be
        # able to erase load by writing an unrecognized terminal state
        components["terminal_state_review"] = {
            "status": "not_established",
            "reason": f"terminal state {terminal!r} outside the closed canonical vocabulary — unknown states never read as zero load",
        }

    return components


def assess_burden(refs: list, *, evidence_root: Path | None = None) -> dict:
    """Batch reviewer-burden assessment over digest-bound draft references.

    Denominator semantics: `drafts_total` is every reference row supplied;
    `drafts_resolved` is those whose digest-bound reference resolved;
    per-component coverage counts only resolved drafts with established
    component evidence. Duplicate references (same digest) are deduplicated
    — the same draft bytes are one unit of load, not two — and the dedup
    is visible in the artifact. Empty input is not_established, never zero.
    """
    artifact: dict = {
        "schema": SCHEMA,
        "ceiling": CEILING,
        "component_vocabulary": dict(COMPONENT_VOCABULARY),
    }
    if not refs:
        artifact["status"] = "not_established"
        artifact["reason"] = "no draft references supplied — absence of evidence, never zero burden"
        artifact["denominator"] = {"drafts_total": 0, "drafts_resolved": 0, "duplicates_collapsed": 0}
        return artifact

    # group by digest first: the same draft bytes are one unit of load, and
    # resolution must not depend on reference order — if ANY reference for a
    # digest resolves, the digest counts as resolved
    by_digest: dict[str, list[int]] = {}
    orderless: list[int] = []
    for index, ref in enumerate(refs):
        sha = ref.get("sha256") if isinstance(ref, dict) else None
        if _valid_sha(sha):
            by_digest.setdefault(sha, []).append(index)
        else:
            orderless.append(index)
    resolved: list[tuple[dict, str]] = []
    resolution_failures: list[dict] = []
    duplicates = sum(len(indices) - 1 for indices in by_digest.values())
    for sha, indices in by_digest.items():
        draft = None
        last_error = None
        for index in indices:
            draft, last_error = resolve_draft_ref(refs[index], evidence_root)
            if draft is not None:
                resolved.append((draft, sha))
                break
        if draft is None:
            resolution_failures.append({"indices": indices, "reason": last_error})
    for index in orderless:
        draft, error = resolve_draft_ref(refs[index], evidence_root)
        if draft is None:
            resolution_failures.append({"index": index, "reason": error})
        else:
            resolved.append((draft, refs[index].get("sha256") if isinstance(refs[index], dict) else None))

    totals: dict[str, int] = {}
    per_component: dict[str, dict] = {}
    for name in COMPONENT_VOCABULARY:
        established = 0
        load = 0
        for draft, _sha in resolved:
            comp = assess_draft_components(draft)[name]
            if comp["status"] == "established":
                established += 1
                load += comp.get("load", 0)
        totals[name] = load
        per_component[name] = {
            "load": load,
            "drafts_established": established,
            "drafts_not_established": len(resolved) - established,
            "note": "counts only resolved drafts with established component evidence — partial coverage is visible, never silent",
        }

    drafts_total = len(refs)
    drafts_resolved = len(resolved)
    # resolution status and burden-evidence status are different things:
    # a fully resolved set of drafts whose component evidence is entirely
    # absent establishes NOTHING about burden. overall fails closed on
    # component coverage, not just reference resolution.
    components_all_absent = all(per_component[name]["drafts_established"] == 0 for name in COMPONENT_VOCABULARY)
    components_some_absent = any(per_component[name]["drafts_not_established"] > 0 for name in COMPONENT_VOCABULARY)
    if drafts_resolved == 0 or components_all_absent:
        status = "not_established"
    elif resolution_failures or components_some_absent:
        status = "partially_established"
    else:
        status = "established"

    artifact["status"] = status
    artifact["denominator"] = {
        "drafts_total": drafts_total,
        "drafts_resolved": drafts_resolved,
        "drafts_unresolved": len(resolution_failures),
        "duplicates_collapsed": duplicates,
    }
    artifact["components"] = per_component
    artifact["total_load"] = totals
    if resolution_failures:
        artifact["resolution_failures"] = resolution_failures
    artifact["interpretation_note"] = (
        "burden numbers measure structure a reviewer must read and judge; the same burden with different "
        "content is different difficulty — these numbers are never a proxy for review time, correctness, "
        "or approval readiness"
    )
    return artifact

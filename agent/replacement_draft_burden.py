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

DECISION_TERMINAL_STATES = ("no_progress", "human_decision_required")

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

    base_requires = _clause_set(draft.get("base_requires"))
    base_ensures = _clause_set(draft.get("base_ensures"))
    requires = _clause_set(draft.get("requires"))
    ensures = _clause_set(draft.get("ensures"))
    if requires or ensures or base_requires or base_ensures:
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
        }
    else:
        components["clause_diff_review"] = {"status": "not_established", "reason": "no clause data in draft artifact"}

    rationale = draft.get("rationale")
    if rationale is None:
        components["rationale_review"] = {"status": "established", "load": 0, "note": "no rationale present — zero because absence of a claim is genuinely nothing to verify, though its absence is itself visible here"}
    elif isinstance(rationale, str) and rationale.strip():
        components["rationale_review"] = {"status": "established", "load": 1, "note": "rationale present — one claim-set requiring verification against domain intent"}
    else:
        components["rationale_review"] = {"status": "not_established", "reason": "rationale field malformed"}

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
    if terminal in DECISION_TERMINAL_STATES:
        components["terminal_state_review"] = {"status": "established", "load": 1, "note": f"terminal state {terminal} cannot close without human decision"}
    elif isinstance(terminal, str):
        components["terminal_state_review"] = {"status": "established", "load": 0, "note": f"terminal state {terminal} is not decision-forcing"}
    else:
        components["terminal_state_review"] = {"status": "not_established", "reason": "no terminal state recorded"}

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

    seen_digests: dict[str, int] = {}
    resolved: list[tuple[dict, str]] = []
    resolution_failures: list[dict] = []
    duplicates = 0
    for index, ref in enumerate(refs):
        sha = ref.get("sha256") if isinstance(ref, dict) else None
        if _valid_sha(sha) and sha in seen_digests:
            duplicates += 1
            continue
        if _valid_sha(sha):
            seen_digests[sha] = index
        draft, error = resolve_draft_ref(ref, evidence_root)
        if draft is None:
            resolution_failures.append({"index": index, "reason": error})
        else:
            resolved.append((draft, sha))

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
    if drafts_resolved == 0:
        status = "not_established"
    elif resolution_failures:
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

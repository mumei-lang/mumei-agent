"""Additive export adapter: derive `mumei-agent.spec-refinement/v0` transition
candidates from existing discovery/refinement artifacts (#1614).

This is evidence plumbing only — never automatic adoption, never approval,
never a correctness or adequacy claim. Conservative derivation rules:

- prior/revised bindings exist only when explicit ids or digests are
  available (traceability content digests or caller-supplied bindings) —
  missing bindings produce an explicit ``not_established`` outcome, never
  fabricated ids or digests;
- trigger comes only from machine-readable failure-classification evidence:
  solver-backed contradiction evidence maps to ``contradiction``, uniform
  solver-limitation classifications map to ``solver_limitation`` — and a
  solver-limitation-only run is checkability evidence, never a refinement
  trigger, so it yields ``not_established`` rather than a transition record;
- disposition is ``mixed`` or ``unknown`` unless machine evidence exactly
  supports a narrower class — the only exact machine signal available today
  is the review artifact's per-requirement ``weakening`` flag;
- internal review states (``unreviewed``, reviewer-controlled approval
  metadata without an externally referenceable URL) are never upgraded to
  an approval object — approval is emitted only when the source artifact
  carries a concrete URI-shaped external reference;
- every emitted record is validated with ``validate_spec_refinement``
  before publication; a record that fails validation is never published —
  the outcome degrades to ``not_established`` with the validation problems
  as reasons.
"""
from __future__ import annotations

from typing import Any

import hashlib
import json

from agent.intent_traceability import _is_nonempty_str
from agent.requirement_traceability import artifact_digest
from agent.failure_classification import validate_classification_artifact
from agent.spec_refinement import REFINEMENT_SCHEMA, _valid_external_reference, validate_spec_refinement

EXPORT_SCHEMA = "mumei-agent.spec-refinement-export/v0"

# failure-classification categories that map exactly onto trigger classes
_SOLVER_LIMITATION = "solver_limitation"
_DEFECT_CANDIDATE = "specification_defect_candidate"
_WEAK_OR_VACUOUS = "weak_or_vacuous_specification"
_CONTRADICTION_REF_KIND = "validation_contradiction"
_VACUITY_REF_KIND = "vacuity_or_weakness_evidence"

_NO_RECORD = "not_established"
_EMITTED = "emitted"


def _outcome(status: str, reasons: list[str], record=None, validation=None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "schema": EXPORT_SCHEMA,
        "status": status,
        "reasons": reasons,
        "record": record,
        "validation": validation,
        "trust_boundary": (
            "export plumbing only — an emitted record is shape-honest bookkeeping of one "
            "refinement transition, never approval, correctness, adequacy, semantic "
            "equivalence, or evidence that the refinement says the right thing"
        ),
    }
    return out


def _binding_from(digest: object, artifact_id: object) -> dict[str, str] | None:
    binding: dict[str, str] = {}
    if _is_nonempty_str(artifact_id):
        binding["artifact_id"] = str(artifact_id)
    if _is_nonempty_str(digest):
        binding["digest"] = str(digest)
    return binding or None


def _traceability_digest(artifact: object) -> str | None:
    """Content digest of a traceability artifact, or None when unavailable.

    Never raises — malformed input simply has no digest."""
    if not isinstance(artifact, dict) or not isinstance(artifact.get("requirements"), list):
        return None
    try:
        return artifact_digest(artifact)
    except Exception:
        return None


def _linkage_entries(review: dict) -> dict[str, str]:
    """Exact digest pins from the real `failure_classification_evidence`
    linkage shape: `{before: {status, sha256, ...}, after: {...}}` as emitted
    by the discovery pipeline. Anything outside that shape (missing,
    malformed, legacy flat forms) yields no pins — absence is never binding."""
    out: dict[str, str] = {}
    fce = review.get("failure_classification_evidence")
    if not isinstance(fce, dict):
        return out
    for side in ("before", "after"):
        entry = fce.get(side)
        if (
            isinstance(entry, dict)
            and entry.get("status") == "linked"
            and _is_nonempty_str(entry.get("sha256"))
        ):
            out[side] = str(entry["sha256"])
    return out


def _bind_classification_blobs(
    linkages: dict[str, str], blobs: list | None
) -> tuple[list[tuple[str, str, dict]], list[str]]:
    """Byte-exact binding of caller-supplied classification artifact bytes to
    digest-pinned linkage entries. Returns (bound, notes) where each bound
    entry is (side, digest, parsed artifact). A blob is usable only when:
    its exact bytes sha256-match a pinned linkage digest, it parses as JSON,
    and it passes `validate_classification_artifact` — malformed, mismatched,
    or unlinked input never narrows anything and is recorded, never silent."""
    bound: list[tuple[str, str, dict]] = []
    notes: list[str] = []
    claimed: set[str] = set()
    for index, blob in enumerate(blobs or []):
        if not isinstance(blob, (bytes, bytearray)):
            notes.append(f"classification blob[{index}] is not bytes — exact-digest binding impossible, excluded")
            continue
        digest = hashlib.sha256(bytes(blob)).hexdigest()
        side = next((name for name, pinned in linkages.items() if pinned == digest and name not in claimed), None)
        if side is None:
            side = next((name for name, pinned in linkages.items() if pinned == digest), None)
        if side is None:
            notes.append(
                f"classification blob[{index}] digest {digest[:16]}… matches no pinned linkage entry — "
                "digest-mismatched or unlinked evidence never narrows trigger classification, excluded"
            )
            continue
        try:
            parsed = json.loads(bytes(blob))
        except ValueError:
            notes.append(f"classification blob[{index}] pinned as {side} is malformed JSON — excluded, never degraded silently")
            continue
        problems = validate_classification_artifact(parsed)
        if problems:
            notes.append(
                f"classification blob[{index}] pinned as {side} fails artifact validation "
                f"({len(problems)} problems) — malformed evidence never narrows, excluded"
            )
            continue
        bound.append((side, digest, parsed))
        claimed.add(side)
    return bound, notes


def _classification_categories(payload: object) -> list[tuple[str, list[str]]]:
    """(category, evidence ref kinds) pairs from one exactly-bound parsed
    failure-classification artifact. Returns [] for wrong/missing schema."""
    if not isinstance(payload, dict) or payload.get("schema") != "mumei-agent.failure-classification/v1":
        return []
    entries = payload.get("classifications")
    if not isinstance(entries, list):
        return []
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        category = entry.get("category")
        kinds = [
            ref.get("kind")
            for ref in entry.get("evidence_refs", [])
            if isinstance(ref, dict) and _is_nonempty_str(ref.get("kind"))
        ]
        if _is_nonempty_str(category):
            out.append((str(category), kinds))
    return out


def _derive_trigger(review: dict, bound_classifications: list | None = None) -> tuple[str, str, str]:
    """Conservative trigger derivation. Returns (classification, reference, detail).

    Only machine-readable classification evidence may narrow the trigger;
    anything else is ``not_established`` or ``other`` with explicit rationale."""
    reference = "spec-refinement-review/v1"
    categories: list[tuple[str, list[str]]] = []
    for _side, _digest, artifact in bound_classifications or []:
        categories.extend(_classification_categories(artifact))

    if not categories:
        return (
            "not_established",
            reference,
            "no machine-readable failure-classification evidence is linked — "
            "the trigger class is never guessed from free text",
        )
    contradiction_hits = [
        category for category, kinds in categories
        if category == _DEFECT_CANDIDATE and _CONTRADICTION_REF_KIND in kinds
    ]
    if contradiction_hits:
        return (
            "contradiction",
            reference,
            "solver-backed validation contradiction evidence exists in the linked "
            "failure-classification artifact — machine-readable classification evidence only",
        )
    vacuity_hits = [
        category for category, kinds in categories
        if category == _WEAK_OR_VACUOUS and _VACUITY_REF_KIND in kinds
    ]
    if vacuity_hits:
        return (
            "vacuity",
            reference,
            "machine-checkable vacuity/weakness evidence (including spec-only escape detection "
            "where linked) exists in the linked failure-classification artifact — evidence-kind "
            "bound, never a strength or approval claim",
        )
    real_signals = [category for category, _kinds in categories if category != "not_established"]
    if not real_signals:
        # classification entries exist but every one is not_established —
        # that is absence of signal, never evidence for a narrower class
        return (
            "not_established",
            reference,
            "linked classification evidence carries only not_established categories — "
            "no machine-readable trigger signal exists",
        )
    if all(category == _SOLVER_LIMITATION for category in real_signals):
        return (
            "solver_limitation",
            reference,
            "all machine-readable classification signals are solver capability limitations — "
            "checkability evidence only, never a specification defect",
        )
    return (
        "other",
        reference,
        "machine-readable classification evidence exists but does not exactly match a pinned "
        "trigger class — classified as other with this explicit rationale, never guessed narrower",
    )


def _derive_disposition(refinements: list[dict]) -> tuple[str, list[dict[str, Any]]]:
    """Machine-exact disposition + impact entries from review refinements.

    Impact entries are emitted only where the machine evidence exactly
    supports an effect: dropped → removed, added → added, weakening-flagged
    modified → weakened. Modified entries without the machine weakening flag
    are not impact-mapped — the effect direction is honestly undetermined."""
    impacts: list[dict[str, Any]] = []
    weakening_count = 0
    undetermined_modified = 0
    additions = 0
    removals = 0
    for entry in refinements:
        if not isinstance(entry, dict):
            continue
        rid = entry.get("requirement_id")
        if not _is_nonempty_str(rid):
            continue
        change_type = entry.get("change_type")
        weakening = entry.get("weakening") is True
        if change_type == "dropped":
            removals += 1
            impacts.append({"target_id": str(rid), "target_kind": "requirement", "effect": "removed"})
        elif change_type == "added":
            additions += 1
            impacts.append({"target_id": str(rid), "target_kind": "requirement", "effect": "added"})
        elif change_type == "modified" and weakening:
            weakening_count += 1
            impacts.append({"target_id": str(rid), "target_kind": "requirement", "effect": "weakened"})
        elif change_type == "modified":
            undetermined_modified += 1

    if weakening_count and not (undetermined_modified or additions or removals):
        # every machine-visible change is a weakening — exact machine evidence
        return "weakening", impacts
    if weakening_count:
        # weakening mixed with other directions — never masked
        return "mixed", impacts
    if undetermined_modified or (additions and removals):
        return "mixed" if (additions and removals) else "unknown", impacts
    if additions or removals:
        # machine sees additions/removals only, never whether that broadens or
        # strengthens the specification overall
        return "unknown", impacts
    return "unknown", impacts


def derive_transition_candidate(
    review_artifact: object,
    *,
    before_traceability: object = None,
    after_traceability: object = None,
    prior_binding: dict | None = None,
    revised_binding: dict | None = None,
    refinement_id: object = None,
    approval: dict | None = None,
    classification_blobs: list | None = None,
) -> dict[str, Any]:
    """Derive one spec-refinement/v0 transition candidate from a review artifact.

    Never raises. Never fabricates ids, digests, impact targets, approval, or
    external references. Returns an export outcome envelope; ``status`` is
    ``emitted`` only when a fully validated record was produced.

    ``classification_blobs`` are the exact bytes of failure-classification
    artifacts. A blob narrows trigger classification only when its exact
    sha256 matches a digest pinned in the review artifact's real
    ``failure_classification_evidence.before/after`` linkage shape AND the
    parsed artifact passes validation — malformed, digest-mismatched, or
    unlinked input never narrows anything, and a pinned-but-unbindable
    linkage degrades the trigger to not_established rather than emitting
    an unverifiable narrowing."""
    reasons: list[str] = []
    if not isinstance(review_artifact, dict) or review_artifact.get("schema") != "mumei-agent.spec-refinement-review/v1":
        return _outcome(
            _NO_RECORD,
            ["input is not a spec-refinement-review/v1 artifact — no transition can be derived, never guessed"],
        )
    refinements = review_artifact.get("refinements")
    if not isinstance(refinements, list):
        return _outcome(_NO_RECORD, ["review artifact carries no refinements list — nothing machine-readable to derive from"])

    # --- bindings: explicit ids/digests only, never fabricated ---
    prior = dict(prior_binding) if isinstance(prior_binding, dict) else {}
    revised = dict(revised_binding) if isinstance(revised_binding, dict) else {}
    if "digest" not in prior:
        digest = _traceability_digest(before_traceability)
        if digest:
            prior["digest"] = f"sha256:{digest}"
    if "digest" not in revised:
        digest = _traceability_digest(after_traceability)
        if digest:
            revised["digest"] = f"sha256:{digest}"
    prior_b = _binding_from(prior.get("digest"), prior.get("artifact_id"))
    revised_b = _binding_from(revised.get("digest"), revised.get("artifact_id"))
    if prior_b is None or revised_b is None:
        missing = []
        if prior_b is None:
            missing.append("prior")
        if revised_b is None:
            missing.append("revised")
        return _outcome(
            _NO_RECORD,
            [
                f"{' and '.join(missing)} specification binding has neither artifact id nor digest — "
                "a transition is never emitted over unbound specifications"
            ],
        )

    # --- trigger / disposition / impact derivation ---
    linkages = _linkage_entries(review_artifact)
    bound, binding_notes = _bind_classification_blobs(linkages, classification_blobs)
    trigger_class, trigger_ref, trigger_detail = _derive_trigger(review_artifact, bound or None)
    if (linkages or classification_blobs) and not bound:
        trigger_class, trigger_ref = "not_established", "spec-refinement-review/v1"
        trigger_detail = (
            "failure-classification linkage is pinned or classification bytes were supplied, but no exact "
            "byte-digest binding to a validated artifact could be established — the narrowing is unverifiable "
            "and is never emitted as if bound; "
            + ("; ".join(binding_notes) if binding_notes else "no classification bytes were supplied for the pinned linkage")
        )
    elif binding_notes:
        trigger_detail = trigger_detail + " | binding exclusions: " + "; ".join(binding_notes)
    if trigger_class == "solver_limitation":
        return _outcome(
            _NO_RECORD,
            [
                "all machine-readable classification signals are solver capability limitations — "
                "checkability evidence never justifies a specification edit; no transition emitted"
            ],
        )
    disposition, impacts = _derive_disposition([e for e in refinements if isinstance(e, dict)])

    # --- refinement id: explicit or deterministically derived from content digests ---
    rid = refinement_id if _is_nonempty_str(refinement_id) else None
    if rid is None:
        prior_digest = prior_b.get("digest", "")
        revised_digest = revised_b.get("digest", "")
        if prior_digest and revised_digest:
            rid = f"refinement-{prior_digest.split(':', 1)[-1][:12]}-{revised_digest.split(':', 1)[-1][:12]}"
        else:
            return _outcome(
                _NO_RECORD,
                ["no explicit refinement_id and content digests are unavailable for deterministic derivation — "
                 "an id is never invented"],
            )

    # --- approval: never upgraded from internal review state ---
    approval_block = None
    if isinstance(approval, dict):
        state = approval.get("state")
        external_reference = approval.get("external_reference")
        if state in ("approved", "rejected") and _valid_external_reference(external_reference):
            approval_block = {"state": state, "external_reference": str(external_reference)}
        else:
            reasons.append(
                "caller-supplied approval lacked a concrete externally referenceable URI — "
                "internal review state is never upgraded to approval; approval object omitted"
            )

    # --- evidence: references to machine-readable inputs, only when bound ---
    evidence: list[dict[str, Any]] = []
    before_digest = _traceability_digest(before_traceability)
    after_digest = _traceability_digest(after_traceability)
    if before_digest:
        evidence.append({"evidence_id": "prior-traceability", "reference": f"sha256:{before_digest}"})
    if after_digest:
        evidence.append({"evidence_id": "revised-traceability", "reference": f"sha256:{after_digest}"})
    emitted_fc_ids: set[str] = set()
    for side, digest, _parsed in bound:
        evidence_id = f"failure-classification:{side}"
        if evidence_id in emitted_fc_ids:
            continue  # duplicate bindings never duplicate evidence entries
        emitted_fc_ids.add(evidence_id)
        evidence.append({"evidence_id": evidence_id, "reference": f"sha256:{digest}"})

    record = {
        "schema": REFINEMENT_SCHEMA,
        "refinement_id": str(rid),
        "prior_spec": prior_b,
        "revised_spec": revised_b,
        "trigger": {"classification": trigger_class, "reference": trigger_ref, "detail": trigger_detail},
        "disposition": disposition,
        "rationale": (
            "machine-derived transition candidate exported from a spec-refinement-review/v1 artifact; "
            "human rationale is not established by this export"
        ),
        "evidence": evidence,
        "impact": impacts,
        "boundary": (
            "shape-honest bookkeeping of one refinement transition only — never approval, correctness, "
            "adequacy, business sign-off, implementation approval, or semantic equivalence; impact coverage "
            "is partial where machine evidence does not exactly determine an effect direction"
        ),
    }
    if approval_block is not None:
        record["approval"] = approval_block

    validation = validate_spec_refinement(record)
    # structural-validity consumption keyed on the problems list — the v0
    # validation report's validity flag is exactly "no problems", and reading
    # the problems directly keeps the fail-closed coupling explicit
    validation_problems = validation.get("problems")
    if not isinstance(validation_problems, list) or validation_problems:
        return _outcome(
            _NO_RECORD,
            ["derived record failed spec-refinement/v0 validation — publication fails closed, never published"]
            + [f"validation: {problem}" for problem in validation_problems or ["validation output malformed"]],
            validation=validation,
        )
    return _outcome(_EMITTED, reasons, record=record, validation=validation)

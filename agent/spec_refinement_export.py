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

import json
from typing import Any

from agent.intent_traceability import _is_nonempty_str
from agent.requirement_traceability import artifact_digest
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


def _classification_categories(payload: object) -> list[tuple[str, list[str]]]:
    """(category, evidence ref kinds) pairs from one caller-supplied parsed
    failure-classification artifact. Returns [] for wrong/missing schema —
    the linkage block itself only binds digests and never embeds content,
    so derivation consumes the parsed artifact, not the linkage."""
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


def _fce_linked_digests(review: object) -> dict[str, str]:
    """Digest -> side ("before"/"after") for linked failure-classification
    evidence entries in the real review linkage shape. The linkage is the
    only independently inspectable exact binding a consumer can verify —
    caller-supplied parsed artifacts without a matching linked digest are
    unbound inputs, never evidence."""
    out: dict[str, str] = {}
    if not isinstance(review, dict):
        return out
    fce = review.get("failure_classification_evidence")
    if not isinstance(fce, dict):
        return out
    for side in ("before", "after"):
        entry = fce.get(side)
        if (
            isinstance(entry, dict)
            and entry.get("status") == "linked"
            and isinstance(entry.get("sha256"), str)
            and len(entry["sha256"]) == 64
            and entry["sha256"] == entry["sha256"].lower()
            and all(c in "0123456789abcdef" for c in entry["sha256"])
        ):
            out[str(entry["sha256"])] = side
    return out


def _bind_classification_inputs(review: object, inputs: list | None) -> tuple[list[dict], list[str]]:
    """Parse, validate and digest-bind caller-supplied classification inputs.

    Inputs must be the exact artifact bytes — the export digests them
    internally, so the binding can never diverge from what is consumed.
    A parsed artifact may narrow trigger derivation only when all hold:
    exact bytes parse as a failure-classification/v1 artifact; the artifact
    validates clean under validate_classification_artifact; and its exact
    sha256 matches a linked entry in the review's before/after linkage.
    Anything else is excluded with an explicit degradation reason — never
    silently trusted, never silently dropped."""
    import hashlib as _hashlib

    from agent.failure_classification import validate_classification_artifact

    linked = _fce_linked_digests(review)
    bound: list[dict] = []
    degraded: list[str] = []
    for index, item in enumerate(inputs or []):
        if isinstance(item, (bytes, bytearray)):
            raw = bytes(item)
        else:
            degraded.append(
                f"classification input {index} is not exact artifact bytes — parsed-but-unverifiable "
                "objects never narrow trigger derivation"
            )
            continue
        digest = _hashlib.sha256(raw).hexdigest()
        try:
            parsed = json.loads(raw)
        except ValueError:
            degraded.append(f"classification input {index} is malformed JSON — never narrows trigger derivation")
            continue
        if not isinstance(parsed, dict) or parsed.get("schema") != "mumei-agent.failure-classification/v1":
            degraded.append(f"classification input {index} has wrong or missing schema — never narrows trigger derivation")
            continue
        problems = validate_classification_artifact(parsed)
        if problems:
            degraded.append(
                f"classification input {index} failed artifact validation ({problems[0]}) — never narrows trigger derivation"
            )
            continue
        side = linked.get(digest)
        if side is None:
            degraded.append(
                f"classification input {index} digest does not match any linked before/after evidence entry — "
                "unbound artifacts never narrow trigger derivation"
            )
            continue
        bound.append({"payload": parsed, "sha256": digest, "side": side})
    return bound, degraded


def _derive_trigger(review: dict, classification_artifacts: list | None = None) -> tuple[str, str, str]:
    """Conservative trigger derivation. Returns (classification, reference, detail).

    Only machine-readable classification evidence may narrow the trigger;
    anything else is ``not_established`` or ``other`` with explicit rationale."""
    reference = "spec-refinement-review/v1"
    bound, degraded = _bind_classification_inputs(review, classification_artifacts)
    categories: list[tuple[str, list[str]]] = []
    for entry in bound:
        categories.extend(_classification_categories(entry["payload"]))

    if not categories:
        detail = "no machine-readable failure-classification evidence is linked — the trigger class is never guessed from free text"
        if degraded:
            detail = (
                "caller-supplied classification evidence could not be exactly bound or validated ("
                + degraded[0]
                + ") — trigger derivation degrades fail-closed rather than trusting unverifiable input"
            )
        return (
            "not_established",
            reference,
            detail,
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
    failure_classifications: list | None = None,
) -> dict[str, Any]:
    """Derive one spec-refinement/v0 transition candidate from a review artifact.

    Never raises. Never fabricates ids, digests, impact targets, approval, or
    external references. Returns an export outcome envelope; ``status`` is
    ``emitted`` only when a fully validated record was produced."""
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
    trigger_class, trigger_ref, trigger_detail = _derive_trigger(review_artifact, failure_classifications)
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
    fce = review_artifact.get("failure_classification_evidence")

    def _wellformed_digest(value: object) -> bool:
        return isinstance(value, str) and len(value) == 64 and value == value.lower() and all(c in "0123456789abcdef" for c in value)

    if isinstance(fce, dict):
        for side in ("before", "after"):
            entry = fce.get(side)
            if isinstance(entry, dict) and entry.get("status") == "linked" and _wellformed_digest(entry.get("sha256")):
                evidence.append({"evidence_id": f"failure-classification-{side}", "reference": f"sha256:{entry['sha256']}"})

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

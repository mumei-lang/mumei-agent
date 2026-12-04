"""Specification refinement evidence schema `mumei-agent.spec-refinement/v0` — validator.

Machine-readable artifact shape for ONE specification refinement transition,
so specification evolution is inspectable and never silently weakened to make
proofs pass. Boundary discipline (pinned, fail-closed):

- exactly one prior and one revised specification binding, by explicit
  machine-readable id or digest — identical bindings are not a refinement;
- trigger classification is machine-readable and pinned — free-text triggers
  never imply a class;
- disposition is machine-readable and pinned — weakening is a legal value but
  never silent: an unapproved weakening is surfaced explicitly in the
  validation summary, and absence of approval is never approval;
- human/domain approval is externally referenceable when claimed;
- hidden approval-shaped keys fail closed at any depth in free-form payloads;
- empty impact or evidence coverage is explicit ``not_established``, never
  zero coverage read as completeness.

Validation of this artifact is never evidence that the refinement is correct
or adequate — it establishes shape honesty only.
"""
from __future__ import annotations

from agent.intent_traceability import _approval_shaped_keys_deep, _is_nonempty_str

REFINEMENT_SCHEMA = "mumei-agent.spec-refinement/v0"

TRIGGER_CLASSES = (
    "counterexample",
    "contradiction",
    "vacuity",  # trigger class enum label — classification vocabulary, never a verdict
    "missing_assumption",
    "reachability",
    "solver_limitation",
    "external_evidence",
    "not_established",
    "other",
)
DISPOSITIONS = (
    "strengthening",
    "weakening",
    "narrowing",
    "broadening",
    "clarification",
    "correction",
    "mixed",
    "unknown",
)
IMPACT_EFFECTS = ("strengthened", "weakened", "removed", "added", "clarified", "corrected", "unchanged")
APPROVAL_STATES = ("approved", "rejected")

DOCUMENT_KEYS = {
    "schema",
    "refinement_id",
    "prior_spec",
    "revised_spec",
    "trigger",
    "disposition",
    "rationale",
    "evidence",
    "impact",
    "approval",
    "boundary",
}
SPEC_BINDING_KEYS = {"artifact_id", "digest"}
TRIGGER_KEYS = {"classification", "reference", "detail"}
EVIDENCE_KEYS = {"evidence_id", "reference", "payload"}
IMPACT_KEYS = {"target_id", "target_kind", "effect", "detail"}
APPROVAL_KEYS = {"state", "external_reference"}
TARGET_KINDS = ("requirement", "clause")



_URI_SCHEME_RE = None  # lazily compiled


def _valid_external_reference(value: object) -> bool:
    """URI-shaped check for approval external_reference.

    Shape only: an offline validator can never prove external existence —
    re-fetching the reference is the consumer's responsibility. Rules:
    http/https need a non-empty netloc; other schemes need scheme: plus a
    non-empty path; scheme characters and whitespace fail closed.
    """
    import re as _re

    global _URI_SCHEME_RE
    if _URI_SCHEME_RE is None:
        _URI_SCHEME_RE = _re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*$")
    if not isinstance(value, str) or not value.strip():
        return False
    if any(c.isspace() for c in value):
        return False
    if ":" not in value:
        return False
    scheme, rest = value.split(":", 1)
    if not _URI_SCHEME_RE.match(scheme):
        return False
    if scheme.lower() in ("http", "https"):
        # netloc required: https://host/... — "//" then non-empty host
        if not rest.startswith("//"):
            return False
        netloc = rest[2:].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        return bool(netloc)
    # custom scheme: non-empty path after the colon, e.g. review:gh/99
    return bool(rest.strip("/"))



def _scan_freeform(label: str, field: str, value, problems: list[str]) -> None:
    """Free-form detail/payload fields are approval-laundering channels at any
    depth — scan recursively, fail closed on hits and on unscanned depth."""
    if value is None or isinstance(value, str):
        return
    deep_keys, depth_capped = _approval_shaped_keys_deep(value)
    for key in sorted(set(deep_keys)):
        problems.append(
            f"{label}: hidden approval-shaped key {key!r} inside {field} — "
            "approval lives only in the declared approval object, nested channels fail closed at any depth"
        )
    if depth_capped:
        problems.append(f"{label}: {field} exceeds the scan depth bound — unscanned depth is never silent, fail closed")

def validate_spec_refinement(document) -> dict:
    """Validate one spec-refinement/v0 document. Fail-closed: ``problems``
    empty only for a fully well-formed document. Never raises."""
    problems: list[str] = []
    if not isinstance(document, dict):
        return _report(["document is not a JSON object — fail closed"], document)
    for key in sorted(set(document) - DOCUMENT_KEYS, key=str):
        problems.append(f"unknown document key {key!r} — exact-key shape, fail closed")
    for key in sorted((k for k in set(document) - DOCUMENT_KEYS if "approv" in str(k).lower() or "signoff" in str(k).lower() or "lgtm" in str(k).lower()), key=str):
        problems.append(f"hidden approval-shaped document key {key!r} — approval lives only in the declared approval object")
    if document.get("schema") != REFINEMENT_SCHEMA:
        problems.append(f"schema must be exactly {REFINEMENT_SCHEMA!r} — version drift fails closed")
    if not _is_nonempty_str(document.get("refinement_id")):
        problems.append("refinement_id missing or empty — every transition needs an explicit id")

    for binding_name in ("prior_spec", "revised_spec"):
        binding = document.get(binding_name)
        if not isinstance(binding, dict):
            problems.append(f"{binding_name} missing or not an object — exactly one {binding_name} binding is required")
            continue
        for key in sorted(set(binding) - SPEC_BINDING_KEYS, key=str):
            problems.append(f"{binding_name} unknown key {key!r} — exact-key shape")
        if not _is_nonempty_str(binding.get("artifact_id")) and not _is_nonempty_str(binding.get("digest")):
            problems.append(f"{binding_name} carries neither artifact_id nor digest — bindings are machine-readable or absent")
    prior = document.get("prior_spec") if isinstance(document.get("prior_spec"), dict) else {}
    revised = document.get("revised_spec") if isinstance(document.get("revised_spec"), dict) else {}
    if prior and revised:
        # machine-readable identity overlap, not just exact dict equality:
        # same digest means same bytes — never a transition; same artifact_id
        # is either a no-op or a contradictory binding (id same, digest
        # different) — neither is a valid refinement transition
        prior_id = prior.get("artifact_id")
        revised_id = revised.get("artifact_id")
        prior_digest = prior.get("digest")
        revised_digest = revised.get("digest")
        if _is_nonempty_str(prior_digest) and _is_nonempty_str(revised_digest) and prior_digest == revised_digest:
            problems.append(
                "prior_spec and revised_spec share one digest — identical bytes are a no-op, never a refinement transition"
            )
        if _is_nonempty_str(prior_id) and _is_nonempty_str(revised_id) and prior_id == revised_id:
            problems.append(
                "prior_spec and revised_spec share one artifact_id — a transition never binds one artifact to itself; "
                "same id with differing digests is a contradictory binding"
            )

    trigger = document.get("trigger")
    if not isinstance(trigger, dict):
        problems.append("trigger missing or not an object — the trigger classification is mandatory and machine-readable")
    else:
        for key in sorted(set(trigger) - TRIGGER_KEYS, key=str):
            problems.append(f"trigger unknown key {key!r} — exact-key shape")
        if trigger.get("classification") not in TRIGGER_CLASSES:
            problems.append(f"trigger classification {trigger.get('classification')!r} outside {sorted(TRIGGER_CLASSES)} — unknown enum fails closed")
        if not _is_nonempty_str(trigger.get("reference")):
            problems.append("trigger.reference missing or empty — a trigger without an inspectable reference is never evidence")
        _scan_freeform("trigger", "detail", trigger.get("detail"), problems)

    disposition = document.get("disposition")
    if disposition not in DISPOSITIONS:
        problems.append(f"disposition {disposition!r} outside {sorted(DISPOSITIONS)} — the change disposition is mandatory and machine-readable")

    if not _is_nonempty_str(document.get("rationale")):
        problems.append("rationale missing or empty — a refinement without rationale is never inspectable")

    boundary = document.get("boundary")
    if not isinstance(boundary, str) or not boundary.strip():
        problems.append(
            "boundary missing, empty or not a string — it is boundary documentation text, "
            "never a free-form object; object-shaped boundaries could smuggle unscanned payload channels"
        )

    approval = document.get("approval")
    approval_state = None
    if approval is not None:
        if not isinstance(approval, dict) or set(approval) != APPROVAL_KEYS:
            problems.append(f"approval must be exactly {sorted(APPROVAL_KEYS)} — partial approval shapes fail closed")
        else:
            approval_state = approval.get("state")
            if approval_state not in APPROVAL_STATES:
                problems.append(f"approval state {approval_state!r} outside {sorted(APPROVAL_STATES)}")
            if not _valid_external_reference(approval.get("external_reference")):
                problems.append(
                    "approval external reference is absent or not URI-shaped — approval must be externally "
                    "referenceable when claimed; shape validation only, external existence is the consumer's "
                    "re-fetch responsibility"
                )

    evidence = document.get("evidence")
    evidence_count = 0
    if evidence is None or not isinstance(evidence, list):
        problems.append("evidence missing or not a list — evidence coverage is not_established, never zero")
    else:
        seen_eids: set[str] = set()
        for index, item in enumerate(evidence):
            if not isinstance(item, dict):
                problems.append(f"evidence[{index}] is not an object — fail closed")
                continue
            label = item.get("evidence_id") if _is_nonempty_str(item.get("evidence_id")) else f"evidence[{index}]"
            for key in sorted(set(item) - EVIDENCE_KEYS, key=str):
                problems.append(f"{label}: unknown key {key!r} — exact-key shape")
            eid = item.get("evidence_id")
            if not _is_nonempty_str(eid):
                problems.append(f"evidence[{index}] evidence_id missing or empty — ids must be explicit")
            elif eid in seen_eids:
                problems.append(f"duplicate evidence id {eid!r} — id space must be unambiguous")
            else:
                seen_eids.add(eid)
                evidence_count += 1
            if not _is_nonempty_str(item.get("reference")):
                problems.append(f"{label}: reference missing or empty — a dangling evidence reference is never evidence")
            _scan_freeform(label, "evidence payload", item.get("payload"), problems)

    impact = document.get("impact")
    impact_count = 0
    weakened_targets: list[str] = []
    if impact is None or not isinstance(impact, list):
        problems.append("impact missing or not a list — impact coverage is not_established, never zero")
    else:
        seen_targets: set[str] = set()
        for index, entry in enumerate(impact):
            if not isinstance(entry, dict):
                problems.append(f"impact[{index}] is not an object — fail closed")
                continue
            label = entry.get("target_id") if _is_nonempty_str(entry.get("target_id")) else f"impact[{index}]"
            for key in sorted(set(entry) - IMPACT_KEYS, key=str):
                problems.append(f"{label}: unknown key {key!r} — exact-key shape")
            if not _is_nonempty_str(entry.get("target_id")):
                problems.append(f"impact[{index}] target_id missing or empty — impact targets must be explicit")
            else:
                impact_count += 1
                target_key = f"{entry.get('target_kind')}:{entry['target_id']}"
                if target_key in seen_targets:
                    problems.append(
                        f"{label}: duplicate impact entries for one target — contradictory or repeated effects are never unambiguous"
                    )
                else:
                    seen_targets.add(target_key)
            _scan_freeform(label, "impact detail", entry.get("detail"), problems)
            if entry.get("target_kind") not in TARGET_KINDS:
                problems.append(f"{label}: target_kind {entry.get('target_kind')!r} outside {sorted(TARGET_KINDS)}")
            effect = entry.get("effect")
            if effect not in IMPACT_EFFECTS:
                problems.append(f"{label}: effect {effect!r} outside {sorted(IMPACT_EFFECTS)}")
            elif effect == "weakened" and _is_nonempty_str(entry.get("target_id")):
                weakened_targets.append(str(entry["target_id"]))

    # weakening is never maskable: the flags derive from BOTH the declared
    # disposition AND any impact effect — a 'clarification' disposition over
    # weakened targets is still weakening, visibly
    weakening_present = (disposition == "weakening") or bool(weakened_targets)
    return _report(
        problems,
        document,
        evidence_count=evidence_count,
        impact_count=impact_count,
        weakening=weakening_present,
        weakened_targets=sorted(set(weakened_targets)),
        approval_state=approval_state,
    )


def _report(problems: list[str], document, *, evidence_count: int = 0, impact_count: int = 0,
            weakening: bool = False, weakened_targets: list | None = None, approval_state=None) -> dict:
    unapproved_weakening = bool(weakening and approval_state != "approved")
    weakening_target_hits = sorted(weakened_targets or [])
    return {
        "schema": "mumei-agent.spec-refinement-validation/v0",
        "valid": not problems,
        "problems": problems,
        "summary": {
            # weakening is never silent: visible machine-readable flags, and
            # absence of approval is never approval
            "weakening_declared": weakening,
            "unapproved_weakening": unapproved_weakening,
            "weakened_impact_targets": weakening_target_hits,
            "evidence_coverage": "not_established" if evidence_count == 0 else "partially_observable",
            "impact_coverage": "not_established" if impact_count == 0 else "partially_observable",
            "coverage_meaning": (
                "shape honesty of one refinement transition only — never that the refinement is "
                "correct, adequate, approved, or that any specification is strengthened overall"
            ),
        },
    }

"""Requirement traceability artifact (``mumei-agent.requirement-traceability/v1``).

Verified Specification Engineering treats specification as a continuous
Discovery -> Validation -> Refinement loop, not a complete upfront input.
That loop needs evidence of where every atomic requirement stands: which
contract clause it landed in, or that it is still unformalized, or that a
human or policy rejected it. This module defines the versioned artifact
carrying that evidence and the deterministic emitter producing it.

Design rules that shape the schema:

- fail-closed coverage: every input requirement appears in the artifact
  exactly once. A requirement with no linked clause is ``unformalized`` —
  never silently dropped, never silently upgraded.
- no unsupported claims: a ``formalized`` entry must reference clauses that
  actually exist in the linked spec artifact. Inconsistent input is
  rejected as an error, not repaired.
- status is consumer-visible evidence, not a dashboard aggregate: the
  artifact distinguishes ``formalized`` / ``unformalized`` / ``rejected`` /
  ``assumed`` / ``needs_review`` per requirement.
- interpretation is never self-promoted: LLM- or agent-derived links start
  at ``needs_review`` unless a human approval state says otherwise; the
  artifact records approval as data, it does not grant it.

The first slice is deliberately narrow: the emitter consumes atomic
requirements and a forge task spec as *given* inputs and validates/links
them deterministically. Requirement mining, LLM-assisted linking and the
human-in-the-loop approval workflow are follow-ups.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = "mumei-agent.requirement-traceability/v1"

REQUIREMENT_STATUSES = ("formalized", "unformalized", "rejected", "assumed", "needs_review")
CLAUSE_TYPES = ("requires", "ensures", "effect", "invariant")
APPROVAL_STATES = ("unreviewed", "approved", "rejected")

# Artifact-level curation provenance vocabulary (#1548). The provenance block
# is optional for backward compatibility, but when present its kind is pinned.
# Human-implying kinds are reserved for artifacts carrying a concrete recorded
# review reference — absence of that reference is never human review.
# Everything in the block is producer-declared metadata only: never independent
# approval, adequacy, or correctness evidence, and approval actors remain
# self-reported unless externally bound evidence exists.
PROVENANCE_KINDS = ("agent_authored_fixture", "human_reviewed", "reviewer-curated")
HUMAN_IMPLYING_KINDS = ("human_reviewed", "reviewer-curated")

# Machine-checkable minimum shape for externally inspectable review references
# (#1550). The schema can never prove a review happened — but it must not call
# arbitrary self-describing text ("ref", "pr-review-evt-123") a concrete review
# reference. The minimum honest shape is a locatable reference: an absolute
# http(s) URL with a host and a non-trivial path, or an object carrying such a
# URL plus optional metadata. Even when well-formed, the reference remains
# producer-declared metadata: well-formedness says nothing about whether the
# event exists, what it says, or whether it approves this content. Consumers
# can infer exactly one thing from a well-formed reference — that the producer
# claims a review event is inspectable at that location — and nothing else.
#
# Query strings are accepted as locators (many review systems encode the event
# id in the query). Whether a query carries secret-like material is impossible
# to detect mechanically — a secret can be any string — so the schema makes no
# claim there: keeping credentials out of the reference is a producer
# responsibility, and consumers must not treat the absence of detection as
# evidence of absence. What the schema does reject outright is userinfo, which
# has exactly one purpose in a URL: carrying credentials.
#
# Migration semantics: this tightening lands before any adopted artifact
# carries a ``review_reference`` at all (#1548 introduced the field in the same
# pre-adoption window; existing real-lane artifacts carry no provenance block
# or are being relabeled as agent-authored fixtures under mumei-demo#525). The
# only loose-shape usages were synthetic test fixtures, so there is no deployed
# artifact to migrate: rejecting opaque strings breaks no adopted evidence.
# Had adopted artifacts existed, the honest migration would have been a
# documented revalidation event — never silent re-interpretation of opaque
# strings as inspectable references.


def _is_inspectable_url(value: str) -> bool:
    """Absolute http(s) URL that can in principle locate a specific event."""
    if not isinstance(value, str) or not value.strip():
        return False
    stripped = value.strip()
    # interior whitespace or control characters make the locator ambiguous —
    # and never belong in committed evidence text
    if stripped != value or any(ord(c) < 0x21 or ord(c) == 0x7F for c in stripped):
        return False
    try:
        parsed = urllib.parse.urlparse(stripped)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.netloc:
        return False
    # userinfo can carry credentials — a reference must never embed them
    if "@" in parsed.netloc:
        return False
    # a bare scheme+host cannot locate a review event; the path (or a query)
    # must carry the event locator
    if len(parsed.path) <= 1 and not parsed.query:
        return False
    return True


def is_inspectable_review_reference(value: Any) -> bool:
    """Minimum machine-checkable shape for an externally inspectable reference.

    Accepted shapes:

    - a string that is an absolute http(s) URL with host and non-trivial path
    - an object with a ``url`` field of the same shape; additional keys are
      optional metadata and never required

    Everything else — opaque ids, relative paths, non-http schemes, bare
    domains, non-string scalars — is not an inspectable reference.
    """
    if isinstance(value, str):
        return _is_inspectable_url(value)
    if isinstance(value, dict):
        return _is_inspectable_url(value.get("url"))
    return False

REQUIREMENT_ID_PATTERN = re.compile(r"^REQ-[A-Za-z0-9][A-Za-z0-9._-]*$")


class TraceabilityError(ValueError):
    """Input or artifact violates the traceability contract (fail-closed)."""


@dataclass
class ClauseLink:
    atom: str
    clause_type: str
    clause_text: str

    def to_dict(self) -> dict[str, Any]:
        return {"atom": self.atom, "clause_type": self.clause_type, "clause_text": self.clause_text}


@dataclass
class RequirementInput:
    """One atomic requirement as given to the emitter."""

    requirement_id: str
    source: str
    extracted_text: str
    status: str | None = None  # None means: derive from links (formalized iff linked, else unformalized)
    linked_clauses: list[ClauseLink] = field(default_factory=list)
    evidence_paths: list[str] = field(default_factory=list)
    approval_state: str = "unreviewed"
    approval_actor: str | None = None
    rationale: str | None = None


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TraceabilityError(message)


def _validate_clause_link(link: ClauseLink, where: str) -> None:
    _require(isinstance(link.atom, str) and bool(link.atom), f"{where}: clause link atom must be a non-empty string")
    _require(link.clause_type in CLAUSE_TYPES, f"{where}: clause_type must be one of {CLAUSE_TYPES}, got {link.clause_type!r}")
    _require(isinstance(link.clause_text, str) and bool(link.clause_text), f"{where}: clause_text must be a non-empty string")


def spec_clause_index(spec: dict[str, Any]) -> dict[tuple[str, str], set[str]]:
    """Index a forge task spec's clauses as ``(atom, clause_type) -> {clause texts}``.

    Only requires/ensures map to direct spec fields in this slice; effect
    clauses index the effect_pre/effect_post/state declarations and
    invariant clauses the invariant fields when present. Unknown atoms or
    clause text mismatches make a claimed link invalid — the emitter never
    passes them silently.
    """
    index: dict[tuple[str, str], set[str]] = {}
    for atom in spec.get("atoms", []):
        name = atom.get("name")
        if not name:
            continue
        for clause_type, key in (("requires", "requires"), ("ensures", "ensures"), ("invariant", "invariant")):
            text = atom.get(key)
            if isinstance(text, str) and text:
                index.setdefault((name, clause_type), set()).add(text)
        for key in ("effect_pre", "effect_post"):
            mapping = atom.get(key)
            if isinstance(mapping, dict):
                for effect, state in mapping.items():
                    index.setdefault((name, "effect"), set()).add(f"{key}:{effect}={state}")
        for effect in atom.get("effects", []) or []:
            if isinstance(effect, str):
                index.setdefault((name, "effect"), set()).add(f"effects:{effect}")
    return index


def validate_requirement_input(req: RequirementInput) -> None:
    where = req.requirement_id or "<missing id>"
    _require(bool(REQUIREMENT_ID_PATTERN.match(req.requirement_id or "")), f"{where}: requirement_id must match {REQUIREMENT_ID_PATTERN.pattern}")
    _require(isinstance(req.source, str) and bool(req.source), f"{where}: source reference is required")
    _require(isinstance(req.extracted_text, str) and bool(req.extracted_text.strip()), f"{where}: extracted_text must be non-empty")
    if req.status is not None:
        _require(req.status in REQUIREMENT_STATUSES, f"{where}: status must be one of {REQUIREMENT_STATUSES}, got {req.status!r}")
    _require(req.approval_state in APPROVAL_STATES, f"{where}: approval_state must be one of {APPROVAL_STATES}")
    if req.approval_state in ("approved", "rejected"):
        _require(bool(req.approval_actor), f"{where}: approval_actor is required when approval_state is {req.approval_state}")
    for index, link in enumerate(req.linked_clauses):
        _validate_clause_link(link, f"{where} link {index}")
    if req.status == "rejected":
        _require(bool(req.rationale), f"{where}: rejected requirements must carry a rationale")


def emit_traceability_artifact(
    requirements: list[RequirementInput],
    *,
    spec: dict[str, Any] | None = None,
    spec_evidence_path: str | None = None,
    revision: int = 1,
    parent_revision: int | None = None,
    change_reason: str | None = None,
    created_at: str,
    generator: str = "mumei-agent requirement-traceability emitter",
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit the versioned traceability artifact for the given requirements.

    Fail-closed rules enforced here:

    - every input requirement appears exactly once; duplicate ids are an error
    - a requirement with no links is ``unformalized`` unless its explicit
      status says otherwise — never omitted
    - ``formalized`` (explicit or derived) requires every linked clause to
      exist in the supplied spec; a dangling link is an input error, because
      the artifact must never encode a claim the evidence does not support
    - ``rejected`` requires a rationale; approvals require an actor
    - revision numbers are positive integers and parent_revision < revision
    """
    _require(isinstance(revision, int) and revision >= 1, "revision must be a positive integer")
    if parent_revision is not None:
        _require(isinstance(parent_revision, int) and 0 < parent_revision < revision, "parent_revision must be a positive integer below revision")
    _require(bool(created_at), "created_at is required (ISO 8601)")
    if revision > 1:
        _require(bool(change_reason), "revisions beyond the first must carry a change_reason")

    clause_index = spec_clause_index(spec) if spec is not None else {}
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    counts = {status: 0 for status in REQUIREMENT_STATUSES}
    for req in requirements:
        validate_requirement_input(req)
        if spec is None:
            _require(
                not req.linked_clauses,
                f"{req.requirement_id}: clause links cannot be validated without a spec — "
                "refusing to encode an unverifiable formalized claim",
            )
        _require(req.requirement_id not in seen, f"duplicate requirement id: {req.requirement_id}")
        seen.add(req.requirement_id)

        for link in req.linked_clauses:
            if spec is not None:
                texts = clause_index.get((link.atom, link.clause_type), set())
                _require(
                    link.clause_text in texts,
                    f"{req.requirement_id}: linked {link.clause_type} clause on atom {link.atom!r} "
                    "does not exist in the supplied spec — refusing to encode an unsupported claim",
                )

        if req.status is not None:
            status = req.status
        else:
            status = "formalized" if req.linked_clauses else "unformalized"
        if status == "formalized":
            _require(bool(req.linked_clauses), f"{req.requirement_id}: formalized requires at least one linked clause")
        if status == "unformalized":
            _require(not req.linked_clauses, f"{req.requirement_id}: unformalized requirements must not carry linked clauses")

        counts[status] += 1
        entry: dict[str, Any] = {
            "requirement_id": req.requirement_id,
            "source": req.source,
            "extracted_text": req.extracted_text,
            "status": status,
            "linked_clauses": [link.to_dict() for link in req.linked_clauses],
            "evidence_paths": list(req.evidence_paths),
            "approval": {"state": req.approval_state},
        }
        if req.approval_actor:
            entry["approval"]["actor"] = req.approval_actor
        if req.rationale:
            entry["rationale"] = req.rationale
        entries.append(entry)

    artifact: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "revision": {
            "number": revision,
            "created_at": created_at,
            "generator": generator,
        },
        "requirements": entries,
        "coverage": {
            "total": len(entries),
            "by_status": counts,
            "formalized_ratio": (counts["formalized"] / len(entries)) if entries else 0.0,
        },
    }
    if parent_revision is not None:
        artifact["revision"]["parent_revision"] = parent_revision
    if change_reason:
        artifact["revision"]["change_reason"] = change_reason
    if spec_evidence_path:
        artifact["spec_evidence_path"] = spec_evidence_path
    if provenance is not None:
        artifact["provenance"] = dict(provenance)
        problems = validate_provenance_block(artifact)
        _require(not problems, "; ".join(problems))
    return artifact


def artifact_digest(artifact: dict[str, Any]) -> str:
    """Content digest over the canonical JSON — identity for diffing revisions."""
    canonical = json.dumps(artifact, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def validate_provenance_block(artifact: dict[str, Any]) -> list[str]:
    """Validate the optional artifact-level provenance block (#1548).

    Absent block: no problems (backward compatibility). Present block:
    fail-closed on malformed shape or unknown kind — an unknown kind is never
    upgraded or ignored. Human-implying kinds require a concrete recorded
    review reference; without one the human claim is fabricated provenance
    and a structural failure. Since #1550 the reference must also be
    externally inspectable in shape (absolute http(s) URL or reference
    object) — an opaque self-describing string is not a review event and is
    rejected the same way. Even a well-formed reference remains
    producer-declared: consumers can infer only that the producer claims
    the event is inspectable at that location, never that it exists or
    approves anything.
    """
    provenance = artifact.get("provenance")
    if provenance is None:
        return []
    if not isinstance(provenance, dict):
        return ["provenance must be an object when present"]
    problems: list[str] = []
    kind = provenance.get("kind")
    if kind not in PROVENANCE_KINDS:
        problems.append(
            f"provenance kind {kind!r} outside pinned vocabulary {PROVENANCE_KINDS} — "
            "unknown provenance is never upgraded or ignored"
        )
    elif kind in HUMAN_IMPLYING_KINDS:
        reference = provenance.get("review_reference")
        if reference is None or (isinstance(reference, str) and not reference.strip()):
            problems.append(
                f"provenance kind {kind!r} implies human review but carries no review_reference — "
                "human/reviewer provenance is reserved for artifacts with a concrete recorded review event"
            )
        elif not is_inspectable_review_reference(reference):
            problems.append(
                f"provenance kind {kind!r} review_reference is not externally inspectable — "
                "an opaque self-describing string never evidences a review event; "
                "use an absolute http(s) URL or reference object locating the event"
            )
    return problems


def validate_artifact(artifact: dict[str, Any]) -> list[str]:
    """Validate an emitted artifact against the v1 contract. Returns problems.

    Consumers use this to fail closed on foreign or corrupted artifacts
    rather than trusting producer self-report.
    """
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact must be a JSON object"]
    if artifact.get("schema") != SCHEMA_VERSION:
        problems.append(f"schema must be {SCHEMA_VERSION}")
    problems.extend(validate_provenance_block(artifact))
    revision = artifact.get("revision")
    if not isinstance(revision, dict) or not isinstance(revision.get("number"), int) or revision["number"] < 1:
        problems.append("revision.number must be a positive integer")
    elif not revision.get("created_at"):
        problems.append("revision.created_at is required")
    requirements = artifact.get("requirements")
    if not isinstance(requirements, list):
        problems.append("requirements must be a list")
        return problems
    seen: set[str] = set()
    counts = {status: 0 for status in REQUIREMENT_STATUSES}
    for index, entry in enumerate(requirements):
        where = f"requirement {index}"
        if not isinstance(entry, dict):
            problems.append(f"{where} must be an object")
            continue
        rid = entry.get("requirement_id", where)
        if not isinstance(rid, str) or not REQUIREMENT_ID_PATTERN.match(rid):
            problems.append(f"{where}: requirement_id missing or malformed")
        elif rid in seen:
            problems.append(f"{where}: duplicate requirement id {rid}")
        else:
            seen.add(rid)
        status = entry.get("status")
        if status not in REQUIREMENT_STATUSES:
            problems.append(f"{where}: status must be one of {REQUIREMENT_STATUSES}")
        else:
            counts[status] += 1
        links = entry.get("linked_clauses")
        if not isinstance(links, list):
            problems.append(f"{where}: linked_clauses must be a list")
        else:
            if status == "formalized" and not links:
                problems.append(f"{where}: formalized without linked clauses")
            if status == "unformalized" and links:
                problems.append(f"{where}: unformalized carrying linked clauses")
            for link in links:
                if not isinstance(link, dict) or link.get("clause_type") not in CLAUSE_TYPES or not link.get("atom") or not link.get("clause_text"):
                    problems.append(f"{where}: malformed clause link")
        if status == "rejected" and not entry.get("rationale"):
            problems.append(f"{where}: rejected without rationale")
        approval = entry.get("approval")
        if not isinstance(approval, dict) or approval.get("state") not in APPROVAL_STATES:
            problems.append(f"{where}: approval.state missing or invalid")
        elif approval["state"] in ("approved", "rejected") and not approval.get("actor"):
            problems.append(f"{where}: {approval['state']} approval without actor")
        for key in ("source", "extracted_text"):
            if not entry.get(key):
                problems.append(f"{where}: {key} is required")
        if not isinstance(entry.get("evidence_paths", []), list):
            problems.append(f"{where}: evidence_paths must be a list")
    coverage = artifact.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("total") != len(requirements):
        problems.append("coverage.total missing or does not match requirements length")
    elif coverage.get("by_status") != counts:
        problems.append("coverage.by_status does not match the requirement entries")
    return problems


def load_requirements_file(path: str) -> list[RequirementInput]:
    """Load atomic requirement inputs from a JSON file (list of objects).

    Fail-closed: malformed entries raise TraceabilityError rather than
    being skipped, so requirements are never silently dropped.
    """
    import json as _json
    try:
        with open(path, encoding="utf-8") as handle:
            data = _json.load(handle)
    except (OSError, _json.JSONDecodeError) as exc:
        raise TraceabilityError(f"cannot read requirements file: {exc}") from exc
    _require(isinstance(data, list), "requirements file must be a JSON list")
    requirements: list[RequirementInput] = []
    for index, entry in enumerate(data):
        where = f"requirements[{index}]"
        _require(isinstance(entry, dict), f"{where} must be an object")
        links = []
        for link in entry.get("linked_clauses", []) or []:
            _require(isinstance(link, dict), f"{where}: linked_clauses entries must be objects")
            links.append(
                ClauseLink(
                    atom=link.get("atom", ""),
                    clause_type=link.get("clause_type", ""),
                    clause_text=link.get("clause_text", ""),
                )
            )
        requirements.append(
            RequirementInput(
                requirement_id=entry.get("requirement_id", ""),
                source=entry.get("source", ""),
                extracted_text=entry.get("extracted_text", ""),
                status=entry.get("status"),
                linked_clauses=links,
                evidence_paths=list(entry.get("evidence_paths", []) or []),
                approval_state=entry.get("approval_state", "unreviewed"),
                approval_actor=entry.get("approval_actor"),
                rationale=entry.get("rationale"),
            )
        )
    return requirements

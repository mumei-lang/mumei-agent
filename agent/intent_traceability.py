"""Intent traceability schema `mumei-agent.intent-traceability/v0` — validator.

Machine-readable artifact shape connecting:

    atomic requirement -> specification clause -> validation evidence
    -> implementation/verification evidence -> unformalized remainder

Boundary discipline (pinned, fail-closed):

- human approval is explicit and externally referenceable — absence is never
  approval, and no key outside the declared provenance object may carry
  approval-shaped meaning (hidden approval keys are validation problems);
- requirement-to-clause links resolve only through explicit declared clause
  ids — dangling links are validation problems, never implied coverage;
- adequacy is never mathematically established by the artifact itself: an
  adequacy evidence entry may only reference external evidence or human or
  domain approval, never claim artifact-internal establishment;
- empty requirement coverage is explicit ``not_established``, never zero
  coverage read as success;
- unknown enum values, duplicate ids and extra keys fail closed.
"""
from __future__ import annotations

import re as _re

TRACEABILITY_SCHEMA = "mumei-agent.intent-traceability/v0"

DISPOSITIONS = ("formalized", "unformalized", "rejected")
EXTRACTION_CLASSES = (
    "human_authored",
    "machine_extracted",
    "llm_assisted_unverified",
    "imported_external",
)
APPROVAL_STATES = ("approved", "rejected")
EVIDENCE_CLASSES = ("consistency", "non_vacuity", "reachability", "traceability", "adequacy")
EVIDENCE_STATUSES = ("established", "violated", "not_established")
# adequacy may only ever rest on something outside the artifact
ADEQUACY_BASES = ("external_evidence_reference", "human_or_domain_approval")
EVIDENCE_BASES = ("artifact_internal_check", "external_evidence_reference", "human_or_domain_approval")

DOCUMENT_KEYS = {"schema", "requirements", "clauses", "validation_evidence", "boundary"}
REQUIREMENT_KEYS = {
    "requirement_id",
    "disposition",
    "provenance",
    "clause_links",
    "implementation_evidence",
    "unformalized_remainder",
}
PROVENANCE_KEYS = {"source_reference", "extraction_class", "human_approval"}
APPROVAL_KEYS = {"state", "external_reference"}
CLAUSE_KEYS = {"clause_id", "source_reference"}
EVIDENCE_ENTRY_KEYS = {"status", "basis", "reference"}
# any document key outside the declared shapes that looks approval-shaped is
# a hidden approval channel — fail closed, never parse intent into it
APPROVAL_SHAPED_FRAGMENTS = ("approv", "signoff", "sign_off", "accept", "lgtm", "confirm")


def _is_nonempty_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


_URI_SCHEME = _re.compile(r"^[a-z][a-z0-9+.-]*$")


def _is_reference_shaped_uri(value) -> bool:
    """URI-shaped external reference check (mumei-agent#1615). Reference-shape
    validation only — never proof that the referenced event exists or that
    any human produced it. Conservative:

    - no whitespace anywhere; a scheme plus colon plus non-empty remainder;
    - scheme characters are conservative lowercase uri-scheme characters;
    - http/https require a non-empty network location;
    - custom schemes require a non-empty path after the colon.
    """
    if not isinstance(value, str) or not value.strip():
        return False
    if any(ch.isspace() for ch in value):
        return False
    if ":" not in value:
        return False
    scheme, _, rest = value.partition(":")
    if not _URI_SCHEME.match(scheme):
        return False
    if not rest:
        return False
    if scheme in ("http", "https"):
        # require //netloc with a non-empty network location
        if not rest.startswith("//"):
            return False
        netloc = rest[2:].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        return bool(netloc)
    return bool(rest)


def _approval_shaped(key: str) -> bool:
    lowered = key.lower()
    return any(fragment in lowered for fragment in APPROVAL_SHAPED_FRAGMENTS)



def _approval_shaped_keys_deep(value, _depth: int = 0) -> tuple[list[str], bool]:
    """Recursively collect approval-shaped keys at ANY depth of a nested
    object/list — a shallow scan is a laundering channel one level down.
    Never raises: non-string keys are str-coerced for the fragment check.
    Returns (keys, depth_cap_reached) — hitting the depth cap is never
    silent: the caller must treat it as a validation problem, because
    anything below the cap is unscanned."""
    if _depth > 64:
        return [], True
    found: list[str] = []
    capped = False
    if isinstance(value, dict):
        for key, item in value.items():
            if _approval_shaped(str(key)):
                found.append(str(key))
            sub_keys, sub_capped = _approval_shaped_keys_deep(item, _depth + 1)
            found.extend(sub_keys)
            capped = capped or sub_capped
    elif isinstance(value, (list, tuple)):
        for item in value:
            sub_keys, sub_capped = _approval_shaped_keys_deep(item, _depth + 1)
            found.extend(sub_keys)
            capped = capped or sub_capped
    return found, capped

def validate_intent_traceability(document) -> dict:
    """Validate one intent-traceability/v0 document. Fail-closed: returns a
    report whose ``problems`` list is empty only for a fully well-formed
    document. Never raises on malformed input."""
    problems: list[str] = []
    if not isinstance(document, dict):
        return _report(["document is not a JSON object — fail closed"], [], {})
    extra = set(document) - DOCUMENT_KEYS
    for key in sorted(extra, key=str):
        problems.append(f"unknown document key {key!r} — exact-key shape, fail closed")
    for key in sorted(k for k in extra if _approval_shaped(str(k))):
        problems.append(f"hidden approval-shaped document key {key!r} — approval lives only in provenance.human_approval")
    if document.get("schema") != TRACEABILITY_SCHEMA:
        problems.append(f"schema must be exactly {TRACEABILITY_SCHEMA!r} — version drift fails closed")

    clauses = document.get("clauses")
    clause_ids: set[str] = set()
    if clauses is None:
        problems.append("clauses missing — links have no declared target space")
        clauses = []
    if not isinstance(clauses, list):
        problems.append("clauses must be a list — fail closed")
        clauses = []
    for index, clause in enumerate(clauses):
        if not isinstance(clause, dict):
            problems.append(f"clause[{index}] is not an object — fail closed")
            continue
        cextra = set(clause) - CLAUSE_KEYS
        for key in sorted(cextra, key=str):
            problems.append(f"clause[{index}] unknown key {key!r} — exact-key shape")
        cid = clause.get("clause_id")
        if not _is_nonempty_str(cid):
            problems.append(f"clause[{index}] clause_id missing or empty — ids must be explicit")
            continue
        if cid in clause_ids:
            problems.append(f"duplicate clause id {cid!r} — id space must be unambiguous")
        clause_ids.add(cid)
        if not _is_nonempty_str(clause.get("source_reference")):
            problems.append(f"clause {cid!r} missing source_reference — provenance is mandatory")

    requirements = document.get("requirements")
    rows: list[dict] = []
    if requirements is None or not isinstance(requirements, list):
        problems.append("requirements missing or not a list — coverage is not_established, never zero coverage")
        requirements = []
    seen_ids: set[str] = set()
    for index, row in enumerate(requirements):
        if not isinstance(row, dict):
            problems.append(f"requirement[{index}] is not an object — fail closed")
            continue
        label = row.get("requirement_id") if _is_nonempty_str(row.get("requirement_id")) else f"requirement[{index}]"
        rextra = set(row) - REQUIREMENT_KEYS
        for key in sorted(rextra, key=str):
            problems.append(f"{label}: unknown key {key!r} — exact-key shape")
        for key in sorted(k for k in rextra if _approval_shaped(str(k))):
            problems.append(f"{label}: hidden approval-shaped key {key!r} — absence is never approval, but hidden approval channels fail closed")
        rid = row.get("requirement_id")
        if not _is_nonempty_str(rid):
            problems.append(f"requirement[{index}] requirement_id missing or empty — ids must be explicit")
        elif rid in seen_ids:
            problems.append(f"duplicate requirement id {rid!r} — id space must be unambiguous")
        else:
            seen_ids.add(rid)
        disposition = row.get("disposition")
        if disposition not in DISPOSITIONS:
            problems.append(f"{label}: disposition {disposition!r} outside {sorted(DISPOSITIONS)} — exactly one terminal disposition required")
        provenance = row.get("provenance")
        if not isinstance(provenance, dict):
            problems.append(f"{label}: provenance missing or not an object — provenance is mandatory")
        else:
            pextra = set(provenance) - PROVENANCE_KEYS
            for key in sorted(pextra, key=str):
                problems.append(f"{label}: unknown provenance key {key!r} — exact-key shape")
            for key in sorted(k for k in pextra if _approval_shaped(str(k))):
                problems.append(f"{label}: hidden approval-shaped provenance key {key!r} — fail closed")
            if not _is_nonempty_str(provenance.get("source_reference")):
                problems.append(f"{label}: provenance.source_reference missing or empty")
            if provenance.get("extraction_class") not in EXTRACTION_CLASSES:
                problems.append(f"{label}: extraction_class {provenance.get('extraction_class')!r} outside {sorted(EXTRACTION_CLASSES)} — unknown enum fails closed")
            approval = provenance.get("human_approval")
            if approval is not None:
                if not isinstance(approval, dict) or set(approval) != APPROVAL_KEYS:
                    problems.append(f"{label}: human_approval must be exactly {sorted(APPROVAL_KEYS)} — partial approval shapes fail closed")
                else:
                    if approval.get("state") not in APPROVAL_STATES:
                        problems.append(f"{label}: approval state {approval.get('state')!r} outside {sorted(APPROVAL_STATES)}")
                    if not _is_nonempty_str(approval.get("external_reference")):
                        problems.append(f"{label}: approval without external reference — approval must be externally referenceable, absence is never approval")
                    elif not _is_reference_shaped_uri(approval.get("external_reference")):
                        problems.append(
                            f"{label}: approval external_reference is not URI-shaped — a claimed approval needs an inspectable "
                            "reference shape (shape validation only, never proof the referenced event exists)"
                        )
        links = row.get("clause_links")
        if links is None or not isinstance(links, list):
            problems.append(f"{label}: clause_links missing or not a list — missing links are never implied coverage")
            links = []
        if len(links) != len(set(links)):
            problems.append(f"{label}: duplicate clause links — linkage must be unambiguous, repetition is not coverage")
        dangling = [link for link in links if not _is_nonempty_str(link) or link not in clause_ids]
        for link in sorted(set(str(l) for l in dangling)):
            problems.append(f"{label}: dangling clause link {link!r} — links resolve only through explicit declared clause ids")
        if disposition == "formalized" and not links:
            problems.append(f"{label}: formalized without any clause link — formalization requires at least one explicit link")
        if disposition == "formalized" and dangling:
            problems.append(f"{label}: formalized with dangling links — formalization may never rest on unresolved references")
        if disposition == "unformalized" and not _is_nonempty_str(row.get("unformalized_remainder")):
            problems.append(f"{label}: unformalized without visible remainder — the unformalized remainder must stay explicit, never silent")
        evidence = row.get("implementation_evidence")
        if evidence is not None and not isinstance(evidence, dict):
            problems.append(f"{label}: implementation_evidence must be an object when present — fail closed")
        if isinstance(evidence, dict):
            deep_keys, depth_capped = _approval_shaped_keys_deep(evidence)
            for key in sorted(set(deep_keys)):
                problems.append(
                    f"{label}: hidden approval-shaped key {key!r} inside implementation_evidence — "
                    "approval lives only in provenance.human_approval, nested channels fail closed at any depth"
                )
            if depth_capped:
                problems.append(
                    f"{label}: implementation_evidence exceeds the scan depth bound — unscanned depth is never silent, fail closed"
                )
        rows.append({"requirement_id": rid, "disposition": disposition} if _is_nonempty_str(rid) else {"disposition": disposition})

    vev = document.get("validation_evidence")
    if vev is None or not isinstance(vev, dict):
        problems.append("validation_evidence missing or not an object — evidence classes must be recorded separately")
        vev = {}
    for key in sorted(set(vev) - set(EVIDENCE_CLASSES), key=str):
        problems.append(f"validation_evidence unknown class key {key!r} — the five classes are pinned")
    for cls in EVIDENCE_CLASSES:
        entry = vev.get(cls)
        if entry is None:
            problems.append(f"validation_evidence.{cls} missing — every evidence class is recorded explicitly, absence is not_established never silent")
            continue
        if not isinstance(entry, dict):
            problems.append(f"validation_evidence.{cls} is not an object — fail closed")
            continue
        eextra = set(entry) - EVIDENCE_ENTRY_KEYS
        for key in sorted(eextra, key=str):
            problems.append(f"validation_evidence.{cls} unknown key {key!r} — exact-key shape")
        status = entry.get("status")
        if status not in EVIDENCE_STATUSES:
            problems.append(f"validation_evidence.{cls} status {status!r} outside {sorted(EVIDENCE_STATUSES)}")
        basis = entry.get("basis")
        if basis not in EVIDENCE_BASES:
            problems.append(f"validation_evidence.{cls} basis {basis!r} outside {sorted(EVIDENCE_BASES)}")
        if status == "established" and not _is_nonempty_str(entry.get("reference")):
            problems.append(f"validation_evidence.{cls} established without reference — establishment must be inspectable")
        if cls == "adequacy":
            # adequacy is never mathematically established by the artifact
            # itself — it may only reference external evidence or approval
            if status == "established" and basis == "artifact_internal_check":
                problems.append(
                    "validation_evidence.adequacy claims artifact-internal establishment — "
                    "adequacy is never mathematically established by the artifact itself"
                )
    return _report(problems, rows, document)


def _report(problems: list[str], rows: list[dict], document) -> dict:
    unformalized = sorted(r["requirement_id"] for r in rows if r.get("disposition") == "unformalized" and r.get("requirement_id"))
    total = len(rows)
    return {
        "schema": "mumei-agent.intent-traceability-validation/v0",
        "valid": not problems,
        "problems": problems,
        "summary": {
            "requirements_total": total,
            # empty coverage is explicit not_established — never zero read as success
            "coverage": "not_established" if total == 0 else "partially_observable",
            "coverage_meaning": (
                "traceability coverage is linkage bookkeeping only — never correctness, "
                "adequacy, approval, or semantic equivalence"
            ),
            "unformalized_remainder_ids": unformalized,
            "unformalized_remainder_count": len(unformalized),
        },
    }

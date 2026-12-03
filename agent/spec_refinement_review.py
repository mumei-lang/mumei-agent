"""Specification refinement review artifact (``mumei-agent.spec-refinement-review/v1``).

Specification Refinement needs explicit review evidence: why a requirement's
linkage changed, what the before/after state was, and who — if anyone —
approved it. This module diffs two ``mumei-agent.requirement-traceability/v1``
revisions into a review artifact and validates it.

Trust boundary: this is review/refinement evidence, not business-domain
adequacy proof. Artifact creation is never approval — entries default to
``unreviewed`` and only a human decision recorded with an actor moves an
entry to ``human_reviewed``.

Fail-closed rules:

- the refinement entries must cover exactly the union of before/after
  requirement ids — a requirement present in ``before`` but absent in
  ``after`` is a ``dropped`` entry with mandatory rationale, so silent
  requirement dropping cannot be represented as a valid refinement
- weakening (fewer clause links, loss of ``formalized`` status, or changed
  clause text) requires an explicit rationale
- entry linkage must match the actual before/after artifacts exactly —
  a typo'd or fabricated link is inconsistent input, not a valid refinement
- ``human_reviewed``/``rejected`` approval requires an actor
"""

from __future__ import annotations

from typing import Any

from agent.spec_validation import STATUSES as SPEC_VALIDATION_STATUSES
from agent.spec_validation import validate_spec_validation_artifact

SCHEMA_VERSION = "mumei-agent.spec-refinement-review/v1"

CHANGE_TYPES = ("added", "dropped", "modified", "unchanged")
APPROVAL_STATES = ("unreviewed", "human_reviewed", "rejected")


class RefinementError(ValueError):
    """Refinement input or artifact violates the contract (fail-closed)."""


def _linkage(entry: dict[str, Any]) -> list[dict[str, str]]:
    return sorted(
        (dict(link) for link in entry.get("linked_clauses", [])),
        key=lambda link: (link.get("atom", ""), link.get("clause_type", ""), link.get("clause_text", "")),
    )


def _snapshot(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    return {"status": entry.get("status"), "linked_clauses": _linkage(entry)}


def _is_weakening(before: dict[str, Any], after: dict[str, Any]) -> bool:
    before_links = _linkage(before)
    after_links = _linkage(after)
    if len(after_links) < len(before_links):
        return True
    if before.get("status") == "formalized" and after.get("status") != "formalized":
        return True
    before_texts = {(l["atom"], l["clause_type"]): l["clause_text"] for l in before_links}
    after_texts = {(l["atom"], l["clause_type"]): l["clause_text"] for l in after_links}
    for key, text in before_texts.items():
        if key in after_texts and after_texts[key] != text:
            return True
    return False



VALIDATION_COMPARISON_STATUSES = ("established", "not_established")
VALIDATION_STATUSES = set(SPEC_VALIDATION_STATUSES)
VALIDATION_CLASSIFICATIONS = {
    "contradiction_fixed",
    "contradiction_introduced",
    "contradiction_no_longer_observed",
    "warning_introduced",
    "warning_resolved",
    "checkability_gained",
    "checkability_lost",
    "no_positive_evidence_unchanged",
    "unchanged",
    "status_changed",
    "atom_added",
    "atom_removed",
    "malformed_check_status",
}
_NO_POSITIVE_EVIDENCE = {"unknown", "not_checkable"}
_POSITIVE_EVIDENCE = {"valid", "warning", "invalid"}


def _validation_atom_index(artifact: object) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    if artifact is None:
        return None, "validation artifact not supplied"
    if not isinstance(artifact, dict):
        return None, "validation artifact is not a JSON object"
    structural_problems = validate_spec_validation_artifact(artifact)
    if structural_problems:
        return None, "validation artifact malformed: " + "; ".join(structural_problems[:3])
    atoms = artifact["atoms"]
    indexed: dict[str, dict[str, Any]] = {}
    for atom in atoms:
        if not isinstance(atom, dict) or not isinstance(atom.get("atom"), str) or atom.get("status") not in VALIDATION_STATUSES:
            return None, "validation artifact contains a malformed atom entry"
        name = atom["atom"]
        if name in indexed:
            return None, f"validation artifact contains duplicate atom {name!r}"
        indexed[name] = atom
    return indexed, None


def _status_transition_classifications(before_status: str, after_status: str) -> list[str]:
    classifications: list[str] = []
    if before_status != "invalid" and after_status == "invalid":
        classifications.append("contradiction_introduced")
    if before_status == "invalid" and after_status == "valid":
        classifications.append("contradiction_fixed")
    elif before_status == "invalid" and after_status != "invalid":
        classifications.append("contradiction_no_longer_observed")
    if before_status != "warning" and after_status == "warning":
        classifications.append("warning_introduced")
    if before_status == "warning" and after_status == "valid":
        classifications.append("warning_resolved")
    if before_status in _NO_POSITIVE_EVIDENCE and after_status in _POSITIVE_EVIDENCE:
        classifications.append("checkability_gained")
    if before_status in _POSITIVE_EVIDENCE and after_status in _NO_POSITIVE_EVIDENCE:
        classifications.append("checkability_lost")
    if not classifications:
        if before_status == after_status and before_status in _NO_POSITIVE_EVIDENCE:
            classifications.append("no_positive_evidence_unchanged")
        elif before_status == after_status:
            classifications.append("unchanged")
        else:
            classifications.append("status_changed")
    return classifications


def compare_validation_revisions(
    before: object,
    after: object,
    *,
    before_error: str | None = None,
    after_error: str | None = None,
) -> dict[str, Any]:
    """Compare two spec-validation artifacts as additive refinement evidence.

    Missing or malformed input never invalidates traceability refinement: it
    degrades this comparison to explicit not_established. Status movement is
    internal specification-quality evidence only, never approval or adequacy.
    """
    before_atoms, before_problem = _validation_atom_index(before)
    after_atoms, after_problem = _validation_atom_index(after)
    problems = [problem for problem in (before_error, after_error, before_problem, after_problem) if problem]
    if before_atoms is None or after_atoms is None:
        return {
            "status": "not_established",
            "reason": "; ".join(dict.fromkeys(problems)) or "validation artifacts unavailable",
            "atom_transitions": [],
            "trust_boundary": "validation comparison unavailable; traceability refinement evidence is unaffected",
        }

    transitions: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for atom_name in sorted(set(before_atoms) | set(after_atoms)):
        before_atom = before_atoms.get(atom_name)
        after_atom = after_atoms.get(atom_name)
        if before_atom is None:
            classifications = ["atom_added"]
            before_status = None
            after_status = after_atom["status"]
        elif after_atom is None:
            classifications = ["atom_removed"]
            before_status = before_atom["status"]
            after_status = None
        else:
            before_status = before_atom["status"]
            after_status = after_atom["status"]
            classifications = _status_transition_classifications(before_status, after_status)
        for classification in classifications:
            counts[classification] = counts.get(classification, 0) + 1
        entry: dict[str, Any] = {
            "atom": atom_name,
            "before_status": before_status,
            "after_status": after_status,
            "classifications": classifications,
        }
        if before_atom is not None and after_atom is not None:
            check_transitions = []
            before_checks = before_atom.get("checks") if isinstance(before_atom.get("checks"), dict) else {}
            after_checks = after_atom.get("checks") if isinstance(after_atom.get("checks"), dict) else {}
            for check_name in sorted(set(before_checks) | set(after_checks)):
                before_check = before_checks.get(check_name) if isinstance(before_checks.get(check_name), dict) else {}
                after_check = after_checks.get(check_name) if isinstance(after_checks.get(check_name), dict) else {}
                bstatus = before_check.get("status", "not_established")
                astatus = after_check.get("status", "not_established")
                if bstatus == astatus:
                    continue
                if bstatus == "not_established" and astatus in _POSITIVE_EVIDENCE | {"unknown"}:
                    check_classifications = ["checkability_gained"]
                elif bstatus in _POSITIVE_EVIDENCE | {"unknown"} and astatus == "not_established":
                    check_classifications = ["checkability_lost"]
                elif bstatus == "not_established" and astatus == "not_checkable":
                    check_classifications = ["status_changed"]
                elif bstatus == "not_checkable" and astatus == "not_established":
                    check_classifications = ["status_changed"]
                elif bstatus not in VALIDATION_STATUSES or astatus not in VALIDATION_STATUSES:
                    check_classifications = ["malformed_check_status"]
                else:
                    check_classifications = _status_transition_classifications(bstatus, astatus)
                check_transitions.append({
                    "check": check_name,
                    "before_status": bstatus,
                    "after_status": astatus,
                    "classifications": check_classifications,
                })
            if check_transitions:
                entry["check_transitions"] = check_transitions
        transitions.append(entry)

    before_source = before.get("spec_source") if isinstance(before, dict) else {}
    after_source = after.get("spec_source") if isinstance(after, dict) else {}
    return {
        "status": "established",
        "before_extraction_provenance": before_source.get("extraction_provenance") if isinstance(before_source, dict) else None,
        "after_extraction_provenance": after_source.get("extraction_provenance") if isinstance(after_source, dict) else None,
        "atom_transitions": transitions,
        "summary": {"classification_counts": counts, "total_atoms": len(transitions)},
        "trust_boundary": (
            "internal specification-quality transition evidence only; improved validation status "
            "is not approval, business adequacy, host semantic equivalence, or evidence that the "
            "specification says the right thing"
        ),
    }


_LINKAGE_TRUST_BOUNDARY = (
    "failure-classification linkage is digest/path evidence binding only — classification "
    "presence or content never implies approval, business adequacy, implementation "
    "correctness, or host semantic equivalence, and never weakens validation transition "
    "semantics"
)

_LINKAGE_STATUSES = frozenset({"linked", "not_established"})


def build_failure_classification_linkage(path: object, *, label: str) -> dict:
    """Build one additive linkage entry for a failure-classification artifact.

    Exact-bytes sha256 binding: the artifact is machine-generated and
    byte-stable, so a bytes digest is the exact binding; canonical-content
    digesting would add a parse trust step without strengthening the binding.
    Missing or malformed artifact bytes degrade only this linkage to
    not_established — never invalidating unrelated refinement evidence."""
    import hashlib as _hashlib

    if path is None:
        return {
            "status": "not_established",
            "reason": f"no failure-classification artifact available for the {label} revision",
        }
    from pathlib import Path as _Path

    candidate = _Path(str(path))
    try:
        raw = candidate.read_bytes()
    except OSError:
        return {
            "status": "not_established",
            "reason": f"failure-classification artifact for the {label} revision is unreadable or absent",
        }
    import json as _json

    try:
        parsed = _json.loads(raw)
    except ValueError:
        return {
            "status": "not_established",
            "reason": f"failure-classification artifact for the {label} revision is malformed JSON — linkage degraded, never trusted",
        }
    if not isinstance(parsed, dict) or parsed.get("schema") != "mumei-agent.failure-classification/v1":
        return {
            "status": "not_established",
            "reason": f"failure-classification artifact for the {label} revision has wrong or missing schema — linkage degraded, never trusted",
        }
    return {
        "status": "linked",
        "path": str(candidate),
        "sha256": _hashlib.sha256(raw).hexdigest(),
    }


def validate_failure_classification_linkage(block: object) -> list[str]:
    """Structural validation of the additive linkage block. Absence is valid
    (backward compatible); a present block must be well-formed — but
    not_established entries are always structurally acceptable regardless of
    why the linkage could not be established."""
    problems: list[str] = []
    if block is None:
        return problems
    if not isinstance(block, dict):
        return ["failure_classification_evidence must be an object when present"]
    import re as _re

    for side in ("before", "after"):
        entry = block.get(side)
        if entry is None:
            continue
        if not isinstance(entry, dict):
            problems.append(f"failure_classification_evidence.{side} must be an object")
            continue
        status = entry.get("status")
        if status not in _LINKAGE_STATUSES:
            problems.append(f"failure_classification_evidence.{side}.status must be one of {sorted(_LINKAGE_STATUSES)}")
            continue
        if status == "linked":
            sha = entry.get("sha256")
            if not isinstance(sha, str) or not _re.fullmatch(r"[0-9a-f]{64}", sha):
                problems.append(f"failure_classification_evidence.{side} linked entry requires a 64-hex sha256")
            if not isinstance(entry.get("path"), str) or not entry.get("path"):
                problems.append(f"failure_classification_evidence.{side} linked entry requires a path")
        else:
            if not isinstance(entry.get("reason"), str) or not entry.get("reason"):
                problems.append(f"failure_classification_evidence.{side} not_established entry requires a reason")
    boundary = block.get("trust_boundary")
    if not isinstance(boundary, str) or "never implies approval" not in boundary:
        problems.append("failure_classification_evidence missing honest trust boundary")
    return problems


def diff_traceability_revisions(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    approvals: dict[str, dict[str, str]] | None = None,
    rationales: dict[str, str] | None = None,
    evidence_refs: dict[str, list[str]] | None = None,
    before_validation: object = None,
    after_validation: object = None,
    before_validation_error: str | None = None,
    after_validation_error: str | None = None,
    failure_classification_linkage: dict | None = None,
    created_at: str,
    generator: str = "mumei-agent spec-refinement-review emitter",
) -> dict[str, Any]:
    """Diff two traceability artifacts into a refinement review artifact.

    ``approvals``/``rationales``/``evidence_refs`` are reviewer-controlled
    inputs keyed by requirement id. Ids not present in either revision are
    an error — a reviewer typo must never silently attach to nothing.
    """
    for artifact, label in ((before, "before"), (after, "after")):
        if not isinstance(artifact, dict) or not isinstance(artifact.get("requirements"), list):
            raise RefinementError(f"{label} artifact must be a traceability artifact with requirements")
    before_entries = {e["requirement_id"]: e for e in before["requirements"] if isinstance(e, dict) and e.get("requirement_id")}
    after_entries = {e["requirement_id"]: e for e in after["requirements"] if isinstance(e, dict) and e.get("requirement_id")}
    known_ids = set(before_entries) | set(after_entries)
    for mapping, label in ((approvals, "approvals"), (rationales, "rationales"), (evidence_refs, "evidence_refs")):
        if mapping:
            unknown = set(mapping) - known_ids
            if unknown:
                raise RefinementError(f"{label} reference unknown requirement ids: {sorted(unknown)}")

    refinements: list[dict[str, Any]] = []
    for rid in sorted(known_ids):
        b, a = before_entries.get(rid), after_entries.get(rid)
        if b is not None and a is None:
            change_type = "dropped"
        elif b is None and a is not None:
            change_type = "added"
        elif _snapshot(b) == _snapshot(a):
            change_type = "unchanged"
        else:
            change_type = "modified"
        weakening = bool(b is not None and a is not None and change_type == "modified" and _is_weakening(b, a))
        impacted = []
        if b is not None and a is not None:
            before_keys = {(l["atom"], l["clause_type"], l["clause_text"]) for l in _linkage(b)}
            after_keys = {(l["atom"], l["clause_type"], l["clause_text"]) for l in _linkage(a)}
            impacted = [
                {"atom": atom, "clause_type": ctype, "clause_text": ctext, "direction": direction}
                for (atom, ctype, ctext), direction in sorted(
                    [(key, "removed") for key in before_keys - after_keys]
                    + [(key, "added") for key in after_keys - before_keys]
                )
            ]
        elif b is not None:
            impacted = [
                {"atom": l["atom"], "clause_type": l["clause_type"], "clause_text": l["clause_text"], "direction": "removed"}
                for l in _linkage(b)
            ]
        else:
            impacted = [
                {"atom": l["atom"], "clause_type": l["clause_type"], "clause_text": l["clause_text"], "direction": "added"}
                for l in _linkage(a or {})
            ]
        approval = {"state": "unreviewed"}
        if approvals and rid in approvals:
            approval.update(approvals[rid])
        entry: dict[str, Any] = {
            "requirement_id": rid,
            "change_type": change_type,
            "before": _snapshot(b),
            "after": _snapshot(a),
            "impacted_clauses": impacted,
            "approval": approval,
        }
        if weakening:
            entry["weakening"] = True
        if rationales and rid in rationales:
            entry["rationale"] = rationales[rid]
        if evidence_refs and rid in evidence_refs:
            entry["evidence_refs"] = list(evidence_refs[rid])
        refinements.append(entry)

    artifact = {
        "schema": SCHEMA_VERSION,
        "base_revision": before.get("revision", {}).get("number"),
        "target_revision": after.get("revision", {}).get("number"),
        "created_at": created_at,
        "generator": generator,
        "refinements": refinements,
    }
    if failure_classification_linkage is not None:
        artifact["failure_classification_evidence"] = failure_classification_linkage
    artifact["validation_transitions"] = compare_validation_revisions(
        before_validation,
        after_validation,
        before_error=before_validation_error,
        after_error=after_validation_error,
    )
    return artifact


def validate_refinement_artifact(
    artifact: dict[str, Any],
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> list[str]:
    """Validate a refinement artifact structurally and, when the before/after
    traceability artifacts are supplied, for consistency with them. Consumers
    fail closed on foreign artifacts rather than trusting producer self-report.
    """
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact must be a JSON object"]
    if artifact.get("schema") != SCHEMA_VERSION:
        problems.append(f"schema must be {SCHEMA_VERSION}")
    linkage_problems = validate_failure_classification_linkage(artifact.get("failure_classification_evidence"))
    problems.extend(linkage_problems)
    refinements = artifact.get("refinements")
    if not isinstance(refinements, list):
        problems.append("refinements must be a list")
        return problems
    seen: set[str] = set()
    for index, entry in enumerate(refinements):
        where = f"refinement {index}"
        if not isinstance(entry, dict):
            problems.append(f"{where} must be an object")
            continue
        rid = entry.get("requirement_id")
        if not rid:
            problems.append(f"{where}: requirement_id is required")
            continue
        if rid in seen:
            problems.append(f"{where}: duplicate requirement id {rid}")
        seen.add(rid)
        change_type = entry.get("change_type")
        if change_type not in CHANGE_TYPES:
            problems.append(f"{where}: change_type must be one of {CHANGE_TYPES}")
        rationale = entry.get("rationale")
        if change_type == "dropped" and not rationale:
            problems.append(f"{where}: dropped requirement without rationale — silent dropping is not representable")
        if entry.get("weakening") and not rationale:
            problems.append(f"{where}: weakening refinement without rationale — silent clause weakening is not representable")
        if change_type in ("added", "dropped") and entry.get("weakening"):
            problems.append(f"{where}: weakening flag only applies to modified entries")
        approval = entry.get("approval")
        if not isinstance(approval, dict) or approval.get("state") not in APPROVAL_STATES:
            problems.append(f"{where}: approval.state must be one of {APPROVAL_STATES}")
        elif approval["state"] in ("human_reviewed", "rejected") and not approval.get("actor"):
            problems.append(f"{where}: {approval['state']} approval requires an actor")

    validation = artifact.get("validation_transitions")
    if validation is not None:
        if not isinstance(validation, dict):
            problems.append("validation_transitions must be an object when present")
        else:
            vstatus = validation.get("status")
            if vstatus not in VALIDATION_COMPARISON_STATUSES:
                problems.append("validation_transitions.status outside pinned vocabulary")
            transitions = validation.get("atom_transitions")
            if not isinstance(transitions, list):
                problems.append("validation_transitions.atom_transitions must be a list")
                transitions = []
            if vstatus == "not_established" and not validation.get("reason"):
                problems.append("not_established validation comparison requires an explicit reason")
            if vstatus == "not_established" and transitions:
                problems.append("not_established validation comparison must not carry atom transitions")
            if vstatus == "established":
                summary = validation.get("summary")
                if not isinstance(summary, dict):
                    problems.append("established validation comparison requires a summary object")
                else:
                    if summary.get("total_atoms") != len(transitions):
                        problems.append("validation transition summary total_atoms inconsistent")
                    counts = summary.get("classification_counts")
                    if not isinstance(counts, dict) or any(
                        not isinstance(name, str) or not isinstance(count, int) or count < 0
                        for name, count in counts.items()
                    ):
                        problems.append("validation transition classification_counts must map strings to non-negative integers")
            for vindex, transition in enumerate(transitions):
                where = f"validation transition {vindex}"
                if not isinstance(transition, dict):
                    problems.append(f"{where} must be an object")
                    continue
                if "approval" in transition:
                    problems.append(f"{where}: validation improvement must never carry approval")
                if not isinstance(transition.get("atom"), str) or not transition.get("atom"):
                    problems.append(f"{where}: atom is required")
                for key in ("before_status", "after_status"):
                    value = transition.get(key)
                    if value is not None and value not in VALIDATION_STATUSES:
                        problems.append(f"{where}: {key} outside validation status vocabulary")
                classifications = transition.get("classifications")
                if not isinstance(classifications, list) or not classifications or any(not isinstance(c, str) for c in classifications):
                    problems.append(f"{where}: classifications must be a non-empty list of strings")
                elif any(c not in VALIDATION_CLASSIFICATIONS for c in classifications):
                    problems.append(f"{where}: classification outside pinned vocabulary")
                check_transitions = transition.get("check_transitions", [])
                if not isinstance(check_transitions, list):
                    problems.append(f"{where}: check_transitions must be a list when present")
                    continue
                for cindex, check in enumerate(check_transitions):
                    cwhere = f"{where} check {cindex}"
                    if not isinstance(check, dict):
                        problems.append(f"{cwhere} must be an object")
                        continue
                    if "approval" in check:
                        problems.append(f"{cwhere}: validation improvement must never carry approval")
                    if not isinstance(check.get("check"), str) or not check.get("check"):
                        problems.append(f"{cwhere}: check name is required")
                    for key in ("before_status", "after_status"):
                        value = check.get(key)
                        if value not in VALIDATION_STATUSES and value != "not_established":
                            problems.append(f"{cwhere}: {key} outside validation status vocabulary")
                    cclasses = check.get("classifications")
                    if not isinstance(cclasses, list) or not cclasses or any(not isinstance(c, str) for c in cclasses):
                        problems.append(f"{cwhere}: classifications must be a non-empty list of strings")
                    elif any(c not in VALIDATION_CLASSIFICATIONS for c in cclasses):
                        problems.append(f"{cwhere}: classification outside pinned vocabulary")

    if before is not None and after is not None:
        before_ids = {e.get("requirement_id") for e in before.get("requirements", []) if isinstance(e, dict)}
        after_ids = {e.get("requirement_id") for e in after.get("requirements", []) if isinstance(e, dict)}
        expected = before_ids | after_ids
        if seen != expected:
            missing = expected - seen
            extra = seen - expected
            if missing:
                problems.append(f"refinements do not cover requirement ids: {sorted(missing)} — silent dropping is not representable")
            if extra:
                problems.append(f"refinements reference unknown requirement ids: {sorted(extra)}")
        before_entries = {e["requirement_id"]: e for e in before.get("requirements", []) if isinstance(e, dict)}
        after_entries = {e["requirement_id"]: e for e in after.get("requirements", []) if isinstance(e, dict)}
        for entry in refinements:
            if not isinstance(entry, dict) or not entry.get("requirement_id"):
                continue
            rid = entry["requirement_id"]
            for label, entries, key in (("before", before_entries, "before"), ("after", after_entries, "after")):
                snap = entry.get(key)
                actual = entries.get(rid)
                if actual is None:
                    if snap is not None:
                        problems.append(f"{rid}: {key} snapshot present but requirement absent in {label} artifact")
                elif snap != _snapshot(actual):
                    problems.append(
                        f"{rid}: {key} snapshot inconsistent with the {label} artifact — "
                        "linkage typos or fabrication are not valid refinements"
                    )
    return problems


def build_parser(parser):
    parser.add_argument("--before", required=True, help="Base traceability artifact (JSON)")
    parser.add_argument("--after", required=True, help="Target traceability artifact (JSON)")
    parser.add_argument("--output", required=True, help="Output path for the refinement review artifact (report-only)")
    parser.add_argument("--rationales", default=None, help="Optional JSON object mapping requirement ids to rationale strings")
    parser.add_argument("--approvals", default=None, help="Optional JSON object mapping requirement ids to approval objects")
    parser.add_argument("--before-validation", default=None, help="Optional base spec-validation artifact (JSON)")
    parser.add_argument("--after-validation", default=None, help="Optional target spec-validation artifact (JSON)")
    return parser


def main(args) -> None:
    import json
    import sys
    from datetime import datetime, timezone
    from pathlib import Path

    def _load(path: str, what: str):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Error: cannot read {what}: {exc}", file=sys.stderr)
            sys.exit(1)

    before = _load(args.before, "before artifact")
    after = _load(args.after, "after artifact")
    rationales = _load(args.rationales, "rationales") if args.rationales else None
    approvals = _load(args.approvals, "approvals") if args.approvals else None

    def _load_optional_validation(path: str | None) -> tuple[object, str | None]:
        if not path:
            return None, "validation artifact not supplied"
        try:
            return json.loads(Path(path).read_text(encoding="utf-8")), None
        except (OSError, json.JSONDecodeError) as exc:
            return None, f"validation artifact unreadable: {type(exc).__name__}"

    before_validation, before_validation_error = _load_optional_validation(args.before_validation)
    after_validation, after_validation_error = _load_optional_validation(args.after_validation)
    try:
        artifact = diff_traceability_revisions(
            before, after,
            approvals=approvals, rationales=rationales,
            before_validation=before_validation,
            after_validation=after_validation,
            before_validation_error=before_validation_error,
            after_validation_error=after_validation_error,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
    except RefinementError as exc:
        print(f"Error: refinement diff failed: {exc}", file=sys.stderr)
        sys.exit(1)
    problems = validate_refinement_artifact(artifact, before, after)
    if problems:
        for problem in problems:
            print(f"Error: refinement artifact invalid: {problem}", file=sys.stderr)
        sys.exit(1)
    output_path = Path(args.output).expanduser()
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(artifact, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"Error: cannot write refinement artifact: {exc}", file=sys.stderr)
        sys.exit(1)
    counts: dict[str, int] = {}
    for entry in artifact["refinements"]:
        counts[entry["change_type"]] = counts.get(entry["change_type"], 0) + 1
    summary = ", ".join(f"{count} {kind}" for kind, count in sorted(counts.items())) or "no requirements"
    print(f"Refinement review artifact written to {args.output} ({summary}) — review evidence, not approval")

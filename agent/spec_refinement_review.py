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


def diff_traceability_revisions(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    approvals: dict[str, dict[str, str]] | None = None,
    rationales: dict[str, str] | None = None,
    evidence_refs: dict[str, list[str]] | None = None,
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

    return {
        "schema": SCHEMA_VERSION,
        "base_revision": before.get("revision", {}).get("number"),
        "target_revision": after.get("revision", {}).get("number"),
        "created_at": created_at,
        "generator": generator,
        "refinements": refinements,
    }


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
    try:
        artifact = diff_traceability_revisions(
            before, after,
            approvals=approvals, rationales=rationales,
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

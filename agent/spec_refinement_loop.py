"""Closed-loop specification refinement runner (Slice D).

Wires Slice A (``agent.spec_strength.compare_atom_specs``) and Slice B
(``agent.spec_refinement_decision.evaluate_refinement_decision`` /
``validate_refinement_decision`` / ``consumer_acceptance_status``) into a single
fail-closed step that emits a consumer-verifiable bundle
(``mumei.spec-refinement-loop/v0``).

Trust boundary:
- Default mode is ``human_required``.
- Explicit ``decision_mode="auto_provisional"`` only admits monotone strengthening
  or guarded domain narrowing with verified non-vacuity and realizable contracts.
- ``auto_provisional`` NEVER establishes business adequacy and NEVER sets
  ``promotable_to_production_acceptance=True``.
- Weakening, vacuity, unrealizable contracts, unsupported syntax, solver
  limitations, and implementation bugs fail closed to ``blocked_needs_human``.
- Configured Core erosion is authoritative for the file comparison. Z3Py
  cross-checks the target atom; disagreement or a failed Core check requires
  review. With no binary configured, the legacy Z3Py gate is unchanged and
  the evidence explicitly records that Core was not checked.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any

from agent.mumei_client import MumeiClient
from agent.secret_redaction import redact_value
from agent.spec_refinement_decision import (
    FAILURE_CLASSIFICATIONS,
    consumer_acceptance_status,
    evaluate_refinement_decision,
    validate_refinement_decision,
)
from agent.spec_strength import (
    AUTO_PROVISIONAL_ELIGIBLE_RELATIONS,
    _strip_mm_comments,
    compare_atom_specs,
)

SCHEMA = "mumei.spec-refinement-loop/v0"

_ATOM_HEADER_RE = re.compile(
    r"\batom\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)(?:\s*->\s*([^\n{;]+?))?(?=\s*(?:(?:effects|where|requires|ensures|body)\s*:|\{|$))",
    re.DOTALL,
)


def _normalize_sig_token(text: str) -> str:
    collapsed = " ".join(text.strip().split())
    return re.sub(r"\s*:\s*", ":", collapsed)


def _extract_atom_signature(source: str, atom_name: str) -> tuple[tuple[str, ...], str] | None:
    """Return normalized ``(params, return_type)`` for ``atom_name`` or ``None`` if absent."""
    cleaned, comment_errors = _strip_mm_comments(source)
    if comment_errors:
        return None
    for match in _ATOM_HEADER_RE.finditer(cleaned):
        if match.group(1) != atom_name:
            continue
        raw_params = match.group(2).strip()
        params = tuple(
            _normalize_sig_token(part)
            for part in raw_params.split(",")
            if part.strip()
        )
        ret = _normalize_sig_token(match.group(3) or "")
        return params, ret
    return None


def _core_erosion_crosscheck(
    before_source: str,
    after_source: str,
    strength_report: dict[str, Any],
    mumei_bin: str | None,
    candidate_path: Path | None,
) -> dict[str, Any]:
    relation = strength_report["strength_relation"]
    if relation == "not_checkable":
        z3py_verdict = "inconclusive"
    elif relation == "equivalent" or relation in AUTO_PROVISIONAL_ELIGIBLE_RELATIONS:
        z3py_verdict = "pass"
    else:
        z3py_verdict = "fail"
    evidence = {
        "status": "core_unavailable",
        "core_status": None,
        "core_findings": [],
        "z3py_verdict": z3py_verdict,
        "z3py_strength_relation": relation,
        "needs_human_review": bool(mumei_bin),
        "reason": "no Core binary configured",
    }
    if not mumei_bin:
        return evidence

    try:
        with tempfile.TemporaryDirectory(prefix="mumei-refine-spec-") as directory:
            baseline = Path(directory) / "baseline.mm"
            baseline.write_text(before_source, encoding="utf-8")
            if candidate_path is None:
                candidate = Path(directory) / "candidate.mm"
                candidate.write_text(after_source, encoding="utf-8")
            else:
                candidate = candidate_path.resolve()
                if candidate.read_text(encoding="utf-8") != after_source:
                    return {**evidence, "reason": "candidate changed before Core comparison"}
            result = MumeiClient(mumei_bin).erosion_check(str(candidate), str(baseline))
            if candidate_path is not None and candidate.read_text(encoding="utf-8") != after_source:
                return {**evidence, "reason": "candidate changed during Core comparison"}
    except (OSError, ValueError):
        return {**evidence, "reason": "could not execute Core erosion comparison"}

    report = result["report"]
    core_status = {0: "pass", 1: "fail"}.get(result["returncode"])
    if (
        core_status is None
        or not isinstance(report, dict)
        or report.get("schema") != "mumei.erosion-report/v1"
        or report.get("status") != core_status
    ):
        return {**evidence, "reason": "Core erosion did not return a valid comparison report"}
    atoms = report.get("atoms")
    if not isinstance(atoms, list) or not atoms or any(
        not isinstance(atom, dict)
        or not isinstance(atom.get("name"), str)
        or not isinstance(atom.get("status"), str)
        for atom in atoms
    ):
        return {**evidence, "reason": "Core erosion did not return comparable atom findings"}
    core_passed = all(atom["status"] in ("preserved", "strengthened", "refined") for atom in atoms)
    if core_passed != (core_status == "pass"):
        return {**evidence, "reason": "Core erosion status does not match its atom findings"}

    agreement = core_status == z3py_verdict
    reason = None
    if not agreement:
        reason = "Core erosion and Z3Py verdicts differ"
    elif not core_passed:
        reason = "Core erosion rejected the candidate"
    return {
        **evidence,
        "status": "agreement" if agreement else "mismatch",
        "core_status": core_status,
        "core_findings": redact_value(atoms),
        "needs_human_review": not agreement or not core_passed,
        "reason": reason,
    }


def run_spec_refinement_step(
    *,
    before_source: str,
    after_source: str,
    failure_classification: str,
    rationale: str,
    atom_name: str | None = None,
    decision_mode: str = "human_required",
    human_decision: str | None = None,
    human_reviewer: str | None = None,
    external_reference: str | None = None,
    timeout_ms: int = 2000,
    allow_auto_provisional_consumer: bool = False,
    mumei_bin: str | None = None,
    candidate_path: Path | None = None,
) -> dict[str, Any]:
    """Execute one closed-loop specification refinement step and emit a linked bundle."""
    normalized_atom = atom_name.strip() if isinstance(atom_name, str) and atom_name.strip() else None
    strength_report = compare_atom_specs(
        before_source,
        after_source,
        atom_name=normalized_atom,
        timeout_ms=timeout_ms,
    )
    crosscheck = _core_erosion_crosscheck(
        before_source, after_source, strength_report, mumei_bin, candidate_path,
    )

    resolved_atom = normalized_atom or strength_report.get("atom", "")
    if not isinstance(resolved_atom, str) or not resolved_atom.strip():
        return {
            "schema": SCHEMA,
            "atom": "",
            "strength_report": strength_report,
            "core_erosion_crosscheck": crosscheck,
            "decision_record": None,
            "decision_validation_problems": [
                "unable to resolve a unique target atom from before/after .mm sources"
            ],
            "consumer_verdict": None,
            "next_action": "blocked_needs_human",
            "can_apply_provisional_iteration": False,
            "adequacy_status": "not_established",
            "promotable_to_production_acceptance": False,
            "block_reasons": list(strength_report.get("reasons", [])),
        }

    # Loop-level fail-closed guards beyond pure formula strength comparison:
    # 1. Atom signature (parameter names/order/types and return type) must match.
    # 2. Tautological `after_ensures` (e.g. `ensures: true` on both sides) must
    #    never be auto-provisionally adopted because it imposes zero postcondition.
    extra_block_reasons: list[str] = []
    if crosscheck["needs_human_review"]:
        extra_block_reasons.append(crosscheck["reason"])
    before_sig = _extract_atom_signature(before_source, resolved_atom)
    after_sig = _extract_atom_signature(after_source, resolved_atom)
    if strength_report.get("strength_relation") != "not_checkable":
        if before_sig is None or after_sig is None:
            extra_block_reasons.append(
                f"unable to extract atom signature for {resolved_atom!r} — fail closed"
            )
        elif before_sig != after_sig:
            extra_block_reasons.append(
                f"atom signature changed for {resolved_atom!r} (before={before_sig!r}, after={after_sig!r}) — fail closed"
            )
    if (
        decision_mode == "auto_provisional"
        and strength_report.get("checks", {}).get("after_ensures_tautological") is True
    ):
        extra_block_reasons.append(
            "tautological after_ensures (places no constraint on result) cannot be provisionally adopted — fail closed"
        )

    effective_strength_report = (
        {
            **strength_report,
            "auto_provisional_eligible": False,
            "reasons": list(dict.fromkeys(list(strength_report.get("reasons", [])) + extra_block_reasons)),
        }
        if extra_block_reasons
        else strength_report
    )

    decision_record = evaluate_refinement_decision(
        atom=resolved_atom,
        strength_report=effective_strength_report,
        failure_classification=failure_classification,
        rationale=rationale,
        decision_mode=decision_mode,
        human_decision=human_decision,
        human_reviewer=human_reviewer,
        external_reference=external_reference,
    )
    if extra_block_reasons and decision_record["approval_mode"] != "rejected":
        decision_record = {
            **decision_record,
            "approval_mode": "blocked_needs_human",
            "adequacy_status": "not_established",
            "promotable_to_production_acceptance": False,
            "block_reasons": list(
                dict.fromkeys(list(decision_record.get("block_reasons", [])) + extra_block_reasons)
            ),
        }
    validation_problems = validate_refinement_decision(decision_record)
    consumer_verdict = consumer_acceptance_status(
        decision_record,
        allow_auto_provisional=allow_auto_provisional_consumer,
    )

    approval_mode = decision_record["approval_mode"]
    if validation_problems or consumer_verdict["status"] == "rejected_malformed":
        next_action = "blocked_needs_human"
    elif approval_mode == "human_approved" and consumer_verdict["promotable_to_production_acceptance"] is True:
        next_action = "apply_production"
    elif approval_mode == "auto_provisional":
        next_action = (
            "apply_provisional_iteration_only"
            if consumer_verdict["status"] == "accepted_provisional_only"
            else "await_human_review"
        )
    elif approval_mode == "pending_human":
        next_action = "await_human_review"
    elif approval_mode == "rejected":
        next_action = "rejected"
    else:
        next_action = "blocked_needs_human"

    can_apply_provisional = (
        not validation_problems
        and approval_mode == "auto_provisional"
        and consumer_verdict["status"] == "accepted_provisional_only"
        and consumer_verdict["promotable_to_production_acceptance"] is False
    )

    merged_block_reasons = list(
        dict.fromkeys(
            list(decision_record.get("block_reasons", []))
            + (list(strength_report.get("reasons", [])) if next_action == "blocked_needs_human" else [])
        )
    )

    return {
        "schema": SCHEMA,
        "atom": resolved_atom,
        "strength_report": strength_report,
        "core_erosion_crosscheck": crosscheck,
        "decision_record": decision_record,
        "decision_validation_problems": validation_problems,
        "consumer_verdict": consumer_verdict,
        "next_action": next_action,
        "can_apply_provisional_iteration": can_apply_provisional,
        "adequacy_status": consumer_verdict["adequacy_status"],
        "promotable_to_production_acceptance": bool(
            consumer_verdict["promotable_to_production_acceptance"]
        ),
        "block_reasons": merged_block_reasons,
    }


def build_parser(parser):
    parser.add_argument("--before", required=True, help="Path to the before .mm specification file")
    parser.add_argument("--after", required=True, help="Path to the after .mm specification file")
    parser.add_argument(
        "--failure-classification",
        required=True,
        choices=sorted(FAILURE_CLASSIFICATIONS),
        help="Failure classification triggering this specification refinement",
    )
    parser.add_argument("--rationale", required=True, help="Rationale for the specification refinement")
    parser.add_argument(
        "--atom",
        default=None,
        help="Target atom name (optional for single-atom files, required for multi-atom files)",
    )
    parser.add_argument(
        "--decision-mode",
        choices=("human_required", "auto_provisional"),
        default="human_required",
        help="Decision gate mode (default: human_required; auto_provisional is opt-in and never production-promotable)",
    )
    parser.add_argument(
        "--consumer-mode",
        choices=("strict", "provisional_iteration"),
        default="strict",
        help="Consumer recheck mode (default: strict -> needs_human_review for auto_provisional)",
    )
    parser.add_argument(
        "--human-decision",
        choices=("approved", "rejected"),
        default=None,
        help="Explicit human decision in human_required mode (requires --human-reviewer; approved also requires --external-reference)",
    )
    parser.add_argument(
        "--human-reviewer",
        default=None,
        help="Human reviewer identity when recording a human decision in human_required mode",
    )
    parser.add_argument(
        "--external-reference",
        default=None,
        help="Optional external PR, issue, or review URL (human_required mode only)",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=2000,
        help="Z3 timeout in milliseconds per implication check (default: 2000)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output path for the full mumei.spec-refinement-loop/v0 JSON artifact (defaults to stdout)",
    )
    parser.add_argument(
        "--decision-record-output",
        default=None,
        help="Optional output path for the standalone mumei.spec-refinement-decision/v0 JSON record",
    )
    return parser


def _sanitize_external_reference(ref: str | None) -> str | None:
    if ref is None:
        return None
    stripped = ref.strip()
    if not stripped:
        return None
    # Reject internal whitespace or control characters before urlsplit can silently strip them.
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        return None
    from urllib.parse import urlsplit, urlunsplit

    try:
        parsed = urlsplit(stripped)
        _ = parsed.port
    except ValueError:
        return None
    if not parsed.scheme:
        return None
    if parsed.netloc:
        # Preserve original authority casing (e.g. case-sensitive IPFS CIDv0) while stripping userinfo.
        hostport = parsed.netloc.rsplit("@", 1)[-1]
        if not parsed.hostname or not hostport:
            return None
        return urlunsplit((parsed.scheme, hostport, parsed.path, "", ""))
    # HTTP(S) without authority, path-authority confusion (//...), or '@' in non-host path: fail closed.
    if parsed.scheme.lower() in ("http", "https") or parsed.path.startswith("//") or "@" in parsed.path:
        return None
    return urlunsplit((parsed.scheme, "", parsed.path, "", ""))


def main(args) -> None:
    import json
    import sys

    if args.decision_mode == "auto_provisional" and any(
        value is not None for value in (args.human_decision, args.human_reviewer, args.external_reference)
    ):
        print(
            "Error: --human-decision, --human-reviewer, and --external-reference require --decision-mode human_required",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.timeout_ms <= 0:
        print("Error: --timeout-ms must be positive", file=sys.stderr)
        sys.exit(1)

    before_path = Path(args.before).expanduser()
    after_path = Path(args.after).expanduser()
    out_path = Path(args.output).expanduser() if args.output else None
    rec_path = Path(args.decision_record_output).expanduser() if args.decision_record_output else None

    input_resolved = {before_path.resolve(), after_path.resolve()}
    if out_path is not None and out_path.resolve() in input_resolved:
        print("Error: --output must not overwrite an input specification file", file=sys.stderr)
        sys.exit(1)
    if rec_path is not None and rec_path.resolve() in input_resolved:
        print("Error: --decision-record-output must not overwrite an input specification file", file=sys.stderr)
        sys.exit(1)
    if out_path is not None and rec_path is not None and out_path.resolve() == rec_path.resolve():
        print("Error: --output and --decision-record-output must point to distinct files", file=sys.stderr)
        sys.exit(1)

    try:
        before_source = before_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"Error: cannot read before specification: {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        after_source = after_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"Error: cannot read after specification: {exc}", file=sys.stderr)
        sys.exit(1)

    result = run_spec_refinement_step(
        before_source=before_source,
        after_source=after_source,
        failure_classification=args.failure_classification,
        rationale=args.rationale,
        atom_name=args.atom,
        decision_mode=args.decision_mode,
        human_decision=args.human_decision,
        human_reviewer=args.human_reviewer,
        external_reference=_sanitize_external_reference(args.external_reference),
        timeout_ms=args.timeout_ms,
        allow_auto_provisional_consumer=(args.consumer_mode == "provisional_iteration"),
        mumei_bin=os.environ.get("MUMEI_BIN", "").strip() or None,
        candidate_path=after_path,
    )

    if rec_path is not None:
        if result["decision_validation_problems"]:
            for problem in result["decision_validation_problems"]:
                print(f"Error: invalid decision record: {problem}", file=sys.stderr)
            sys.exit(1)
        try:
            rec_path.parent.mkdir(parents=True, exist_ok=True)
            rec_path.write_text(
                json.dumps(result["decision_record"], indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"Error: cannot write decision record: {exc}", file=sys.stderr)
            sys.exit(1)

    rendered = json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if out_path is not None:
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered, encoding="utf-8")
        except OSError as exc:
            print(f"Error: cannot write refinement loop artifact: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        print(rendered, end="")

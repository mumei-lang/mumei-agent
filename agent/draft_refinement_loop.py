"""Bounded pre-adoption draft-spec refinement loop — first slice (#1541).

Draft-version store + terminal loop report + admission refusal + digest
binding + atomic publication. No LLM calls, no semantic repair, no
automatic clause synthesis. The loop composes existing evidence artifacts
into a better-reviewable draft package; nothing is adopted automatically.

Schema: mumei-agent.draft-refinement-loop/v1
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

SCHEMA = "mumei-agent.draft-refinement-loop/v1"

TERMINAL_STATES = frozenset({
    "draft_candidate_for_review",
    "human_decision_required",
    "solver_limitation",
    "no_progress",
    "input_not_established",
    "loop_bound_exhausted",
})

REPLACEMENT_GENERATION_OUTCOMES = frozenset({
    "not_justified",
    "pending",
    "bytes_obtained",
    "backend_not_configured",
    "backend_failure",
    "malformed_or_schema_invalid_output",
    "admission_refused_no_call",
})

BOUNDARY = (
    "the draft refinement loop produces reviewable draft packages only — never adoption, "
    "never approval, never evidence of implementation correctness, business adequacy, or "
    "semantic equivalence. No terminal state is acceptance"
)

ADMISSION_REFUSAL = (
    "loop admission refused: input does not carry explicit unreviewed draft state in the "
    "traceability vocabulary — absent, unknown, reviewed, or adopted states refuse to run"
)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def load_json(path: Path) -> tuple[dict | None, bytes | None]:
    try:
        raw = path.read_bytes()
    except OSError:
        return None, None
    try:
        data = json.loads(raw)
    except ValueError:
        return None, None
    return (data, raw) if isinstance(data, dict) else (None, None)


def check_admission(traceability: dict | None) -> tuple[bool, str]:
    """Machine-readable fail-closed admission: every requirement entry must
    carry an explicit ``unreviewed`` approval state in the existing
    traceability vocabulary. Absent fields, unknown states, or any
    reviewed/approved/adopted state refuses to run — never inferred."""
    if traceability is None:
        return False, "traceability artifact missing or malformed — admission refuses to run"
    if traceability.get("schema") != "mumei-agent.requirement-traceability/v1":
        return False, (
            "traceability artifact is not schema mumei-agent.requirement-traceability/v1 — "
            "admission only trusts the existing traceability vocabulary, refusing"
        )
    entries = traceability.get("requirements")
    if not isinstance(entries, list) or not entries:
        return False, "traceability artifact has no requirement entries — draft state unknown, refusing"
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return False, f"requirement {index} malformed — refusing"
        approval = entry.get("approval")
        state = approval.get("state") if isinstance(approval, dict) else None
        if state != "unreviewed":
            return False, (
                f"requirement {entry.get('requirement_id', entry.get('id', index))} carries approval state {state!r}, not an explicit "
                "unreviewed draft state — absent/unknown/reviewed/adopted states refuse to run"
            )
    return True, "all requirement entries carry explicit unreviewed draft state"


def store_draft_version(draft_bytes: bytes, drafts_dir: Path) -> dict:
    """Content-addressed draft storage: digest-pinned, never overwritten in
    place. Returns the version record with output-relative path."""
    digest = _sha256_bytes(draft_bytes)
    name = f"draft-{digest[:16]}.json"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    target = drafts_dir / name
    if not target.exists():
        target.write_bytes(draft_bytes)
    elif target.read_bytes() != draft_bytes:
        raise ValueError("content-addressed store collision or corruption — refusing to overwrite")
    return {"path": f"drafts/{name}", "sha256": digest}


def determine_terminal_state(
    *,
    validation: dict,
    classification: dict | None,
    candidates: dict | None,
) -> tuple[str, str]:
    """Terminal state from machine evidence only. Defect signals that would
    trigger iteration terminate as explicit no_progress when no replacement
    input is available — never churning or guessing."""
    atoms = validation.get("atoms") if isinstance(validation, dict) else None
    if not isinstance(atoms, list) or not atoms:
        return "input_not_established", "validation artifact covers no atoms — honest iteration impossible"

    candidate_kinds = []
    if candidates:
        candidate_kinds = [c.get("kind") for c in candidates.get("candidates") or [] if isinstance(c, dict)]

    if any(k == "solver_limitation_no_candidate" for k in candidate_kinds) and len(candidate_kinds) == len(atoms):
        return "solver_limitation", "solver checks cannot be performed — no spec edit justified, no iteration honest"
    if any(k == "human_decision_required" for k in candidate_kinds):
        return "human_decision_required", "evidence requires a domain/specification decision the loop cannot make"
    if any(k in ("resolve_contradiction", "resolve_vacuity") for k in candidate_kinds):
        return "no_progress", (
            "contradiction/vacuity evidence present but no replacement input is available — "
            "iteration cannot honestly progress; explicit stop rather than churn, human review required"
        )

    statuses = [a.get("status") for a in atoms if isinstance(a, dict)]
    if statuses and all(s == "valid" for s in statuses):
        return "draft_candidate_for_review", (
            "internal validation clean — draft is a candidate for human review only; "
            "internal consistency is not intent fidelity, correctness, or adequacy"
        )
    if any(s == "unknown" for s in statuses):
        return "input_not_established", "validation evidence incomplete — unknown present without defensible iteration signal"
    return "no_progress", "no defensible replacement signal — explicit stop"


def build_loop_report(
    *,
    traceability_path: Path,
    validation_path: Path,
    draft_path: Path,
    classification_path: Path | None = None,
    candidates_path: Path | None = None,
    staging: Path,
    created_at: str,
    replacement_draft_bytes: bytes | None = None,
    replacement_validation_path: Path | None = None,
    validation_transitions: dict | None = None,
    replacement_candidates: list[dict] | None = None,
    replacement_candidates_path: Path | None = None,
    replacement_input_path: Path | None = None,
    replacement_source: str = "operator-supplied replacement draft",
    replacement_generation: dict | None = None,
) -> tuple[dict, str | None]:
    """Build the terminal loop report. Returns (report, refusal_reason).
    When admission is refused the report is still emitted with
    admission_refused=True and terminal input_not_established — the refusal
    is itself machine-readable evidence, never silent."""
    traceability, _ = load_json(traceability_path)
    validation, validation_raw = load_json(validation_path)
    classification, _ = load_json(classification_path) if classification_path else (None, None)
    candidates, _ = load_json(candidates_path) if candidates_path else (None, None)
    draft_raw = None
    try:
        draft_raw = draft_path.read_bytes()
    except OSError:
        pass

    admitted, admission_reason = check_admission(traceability)

    inputs: dict[str, Any] = {}
    versions: list[dict] = []

    def bind(path: Path, data: dict | None, stable_name: str) -> dict | None:
        if data is None:
            return None
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        return {"path": stable_name, "sha256": _sha256_bytes(raw)}

    inputs["traceability"] = bind(traceability_path, traceability, "traceability.json")
    inputs["validation"] = bind(validation_path, validation, "spec-validation.json")
    if classification_path is not None:
        inputs["failure_classification"] = bind(classification_path, classification, "failure-classification.json")
    if candidates_path is not None:
        inputs["refinement_candidates"] = bind(candidates_path, candidates, "spec-refinement-candidates.json")

    if draft_raw is not None:
        drafts_dir = staging / "drafts"
        # collision/corruption is a hard failure (propagates) — never silent
        # version dropping in a publishable report (#1545)
        versions.append(store_draft_version(draft_raw, drafts_dir) | {"version": 0, "source": str(draft_path)})
    iterations = 0
    replacement_validation = None
    if replacement_draft_bytes is not None:
        # same hard-failure collision semantics for the replacement version
        versions.append(store_draft_version(replacement_draft_bytes, staging / "drafts") | {"version": 1, "source": replacement_source})
        iterations = 1
    if replacement_validation_path is not None:
        replacement_validation, _rv_raw = load_json(replacement_validation_path)
        bound = bind(replacement_validation_path, replacement_validation, "spec-validation-v1.json") if replacement_validation is not None else None
        if bound:
            inputs["replacement_validation"] = bound
    if replacement_candidates_path is not None:
        replacement_candidates_doc, _rc_raw = load_json(replacement_candidates_path)
        bound = bind(replacement_candidates_path, replacement_candidates_doc, "spec-refinement-candidates-v1.json") if replacement_candidates_doc is not None else None
        if bound:
            inputs["replacement_candidates"] = bound
    if replacement_input_path is not None:
        replacement_input_doc, _ri_raw = load_json(replacement_input_path)
        bound = bind(replacement_input_path, replacement_input_doc, "replacement-input.json") if replacement_input_doc is not None else None
        if bound:
            inputs["replacement_input"] = bound

    missing_inputs = draft_raw is None or validation is None or traceability is None
    generation_failed = (
        replacement_generation is not None
        and replacement_generation.get("opted_in") is True
        and replacement_generation.get("iteration_justified") is True
        and replacement_generation.get("outcome") != "bytes_obtained"
    )
    if not admitted:
        # admission refusal dominates everything — including generation
        # outcome — because a refused input must never be iterated on at all
        terminal, terminal_reason = "input_not_established", ADMISSION_REFUSAL + f" ({admission_reason})"
    elif generation_failed:
        outcome = replacement_generation.get("outcome")
        terminal, terminal_reason = "input_not_established", (
            f"explicit LLM replacement opt-in produced no usable replacement bytes (outcome: {outcome}) — "
            "the requested iteration input was never established; this is not a validation result, "
            "not approval, and not evidence about any draft"
        )
    elif missing_inputs:
        terminal, terminal_reason = "input_not_established", "draft, validation, or traceability input missing or malformed — iteration impossible"
    elif replacement_draft_bytes is not None and replacement_validation is None:
        if replacement_source == "operator-supplied replacement draft":
            terminal, terminal_reason = "input_not_established", "operator-supplied replacement draft validation missing or malformed — the step cannot be evidenced honestly"
        else:
            terminal, terminal_reason = "input_not_established", f"replacement draft validation missing or malformed (source: {replacement_source}) — the step cannot be evidenced honestly"
    else:
        if replacement_validation is not None:
            # v0 candidates/classification are version-scoped evidence about the
            # original draft only — they never drive terminal control flow for the
            # replacement step. Terminal judgment uses v1 validation with candidates
            # honestly regenerated from v1 evidence (or none).
            terminal_candidates_input = (
                {"candidates": replacement_candidates or []} if replacement_candidates is not None else None
            )
            terminal, terminal_reason = determine_terminal_state(
                validation=replacement_validation,
                classification=None,
                candidates=terminal_candidates_input,
            )
            if terminal == "no_progress":
                if replacement_source == "operator-supplied replacement draft":
                    terminal_reason = (
                        "v1 evidence still carries contradiction/vacuity signals and the single "
                        "operator-supplied replacement step is already consumed — no further "
                        "replacement input exists, so iteration cannot honestly progress; "
                        "human review or another operator-supplied draft is required"
                    )
                else:
                    terminal_reason = (
                        "v1 evidence still carries contradiction/vacuity signals and the single "
                        f"replacement step is already consumed (source: {replacement_source}) — no further "
                        "replacement input exists, so iteration cannot honestly progress; "
                        "human review is required"
                    )
        else:
            terminal, terminal_reason = determine_terminal_state(
                validation=validation,
                classification=classification,
                candidates=candidates,
            )
        if replacement_validation is not None and terminal == "draft_candidate_for_review":
            if replacement_source == "operator-supplied replacement draft":
                terminal_reason = (
                    "operator-supplied replacement draft validated internally clean — candidate for human "
                    "review only; the replacement is an unapproved draft of exactly the same class as the "
                    "original, never adoption, correctness, or intent fidelity"
                )
            else:
                terminal_reason = (
                    f"replacement draft validated internally clean (source: {replacement_source}) — candidate for human "
                    "review only; the replacement is an unapproved draft of exactly the same class as the "
                    "original, never adoption, correctness, or intent fidelity"
                )

    report = {
        "schema": SCHEMA,
        "created_at": created_at,
        "admission": {"admitted": admitted, "reason": admission_reason},
        "inputs": inputs,
        "draft_versions": versions,
        "iterations": iterations,
        "iteration_bound": 3,
        "terminal_state": terminal,
        "terminal_reason": terminal_reason,
        **({"replacement_generation": replacement_generation} if replacement_generation is not None else {}),
        "approval": {"state": "unreviewed"},
        "boundary": BOUNDARY,
    }
    if validation_transitions is not None:
        report["validation_transitions"] = validation_transitions
    if replacement_draft_bytes is not None:
        report["version_scope"] = (
            "validation/failure-classification/refinement-candidates inputs are version-scoped evidence "
            "about draft v0 only; replacement step terminal judgment uses spec-validation-v1 evidence "
            "with candidates regenerated from v1 — v0 and v1 evidence are never mixed in control flow"
        )
    return report, (None if admitted else admission_reason)



def _is_approval_or_adoption_vocabulary(key: object) -> bool:
    """Any key containing approval-granting or adoption vocabulary, tolerant
    of snake_case/camelCase/separator variants: approvalStatus, approval_actor,
    approved-by, adoptedAt, adoptionState, ... Enumerating shapes is hopeless,
    so the vocabulary itself is rejected — the single canonical exception is
    the top-level ``approval`` object, handled by the caller."""
    compact = str(key).lower().replace("_", "").replace("-", "").replace(" ", "")
    return "approv" in compact or "adopt" in compact


def _scan_laundering(obj: object, where: str, *, canonical: bool = False) -> list[str]:
    problems: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if canonical and str(key) == "approval":
                pass  # exact-shape validated separately by the caller
            elif _is_approval_or_adoption_vocabulary(key):
                problems.append(f"{where}: approval/adoption vocabulary field {key!r} is forbidden — the loop never adopts or approves")
            problems.extend(_scan_laundering(value, f"{where}.{key}"))
    elif isinstance(obj, list):
        for index, item in enumerate(obj):
            problems.extend(_scan_laundering(item, f"{where}[{index}]"))
    return problems

def validate_loop_report(report: object) -> list[str]:
    """Structural fail-closed validation. Approval laundering, out-of-vocabulary
    terminal states, and overclaim vocabulary are structural failures."""
    problems: list[str] = []
    if not isinstance(report, dict):
        return ["report is not an object"]
    if report.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")
    terminal = report.get("terminal_state")
    if terminal not in TERMINAL_STATES:
        problems.append(f"terminal_state {terminal!r} outside pinned vocabulary")
    approval = report.get("approval")
    if approval != {"state": "unreviewed"}:
        problems.append('approval must be exactly {"state": "unreviewed"} — extra keys launder actor/state claims the loop never grants')
    problems.extend(_scan_laundering(report, "report", canonical=True))
    boundary = report.get("boundary")
    if boundary != BOUNDARY:
        problems.append("boundary must be the exact pinned trust boundary text — missing or weakened boundary is structural failure")
    inputs = report.get("inputs")
    if not isinstance(inputs, dict):
        problems.append("inputs must be an object")
    else:
        import re as _re
        for kind, ref in inputs.items():
            if ref is None:
                continue
            if not isinstance(ref, dict):
                problems.append(f"inputs.{kind} must be an object with path+sha256")
                continue
            path = ref.get("path")
            sha = ref.get("sha256")
            if not isinstance(path, str) or not path:
                problems.append(f"inputs.{kind} path must be a non-empty string")
            elif path.startswith("/") or "discover-spec-" in path or ".." in path.split("/"):
                problems.append(f"inputs.{kind} path must be a stable relative path — absolute/staging/traversal paths are forbidden")
            if not isinstance(sha, str) or not _re.fullmatch(r"[0-9a-f]{64}", sha):
                problems.append(f"inputs.{kind} sha256 must be lowercase 64-hex")
    admission = report.get("admission")
    if not isinstance(admission, dict) or not isinstance(admission.get("admitted"), bool):
        problems.append("admission block missing or malformed")
    versions = report.get("draft_versions")
    if not isinstance(versions, list):
        problems.append("draft_versions must be a list")
    else:
        import re
        for index, version in enumerate(versions):
            if not isinstance(version, dict):
                problems.append(f"draft_versions[{index}] not an object")
                continue
            sha = version.get("sha256")
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
                problems.append(f"draft_versions[{index}] requires a 64-hex sha256 pin")
            vpath = version.get("path")
            if not isinstance(vpath, str) or not vpath:
                problems.append(f"draft_versions[{index}] requires a path string")
            elif vpath.startswith("/") or "discover-spec-" in vpath or ".." in vpath.split("/"):
                problems.append(f"draft_versions[{index}] path must be a stable relative path — absolute/staging/traversal paths are forbidden")
    generation = report.get("replacement_generation")
    if generation is not None:
        if not isinstance(generation, dict):
            problems.append("replacement_generation must be an object")
        else:
            if not isinstance(generation.get("opted_in"), bool):
                problems.append("replacement_generation.opted_in must be a boolean")
            justified = generation.get("iteration_justified")
            if justified is not None and not isinstance(justified, bool):
                problems.append("replacement_generation.iteration_justified must be a boolean or null")
            outcome = generation.get("outcome")
            if outcome not in REPLACEMENT_GENERATION_OUTCOMES:
                problems.append(f"replacement_generation.outcome {outcome!r} outside pinned vocabulary — outcomes are machine-readable evidence, never freeform")
            allowed_keys = {"opted_in", "iteration_justified", "outcome", "detail"}
            extra = set(generation) - allowed_keys
            if extra:
                problems.append(f"replacement_generation carries unexpected keys {sorted(extra)} — freeform fields can launder secrets or unverifiable claims")
            detail = generation.get("detail")
            if detail is not None:
                if not isinstance(detail, str) or len(detail) > 64 or not detail.replace("_", "").replace("-", "").replace(":", "").isalnum():
                    problems.append("replacement_generation.detail must be a short machine-ish token (e.g. exception type name), never freeform text")
    return problems

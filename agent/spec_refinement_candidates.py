"""Report-only specification refinement candidate artifact (#1534).

Turns failure-classification and spec-validation evidence into explicit,
reviewable refinement candidates — never automatic rewrites. Deterministic
proposals are emitted only when the evidence shape directly supports them;
everything else is explicit absence or human_decision_required. Solver
limitations never produce spec edits. Approval state is always
``unreviewed`` — fabricating review is a structural validation failure.

Schema: mumei-agent.spec-refinement-candidates/v1
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

SCHEMA = "mumei-agent.spec-refinement-candidates/v1"

CANDIDATE_KINDS = frozenset({
    "strengthen_postcondition",
    "add_missing_precondition",
    "resolve_vacuity",
    "resolve_contradiction",
    "human_decision_required",
    "solver_limitation_no_candidate",
})

BOUNDARY = (
    "refinement candidates are reviewable proposals only — never automatic rewrites, "
    "never approval, never evidence of implementation correctness or business adequacy. "
    "A counterexample does not by itself distinguish an implementation defect from a "
    "specification defect, so counterexamples never produce spec edits here"
)

_FORBIDDEN = ("approval", "approved", "business_adequacy", "semantic_equivalence", "implementation_correctness")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_bound_input(path: Path) -> tuple[dict | None, dict | None]:
    """Load an input artifact, returning (data, ref). ref binds exact bytes."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None, None
    try:
        data = json.loads(raw)
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    return data, {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}


def _validation_atoms(validation: dict) -> list[dict]:
    atoms = validation.get("atoms")
    return [a for a in atoms if isinstance(a, dict)] if isinstance(atoms, list) else []


def _solver_checks(atom_entry: dict) -> dict:
    return {
        name: check.get("status")
        for name, check in (atom_entry.get("checks") or {}).items()
        if isinstance(check, dict) and check.get("basis") == "solver"
    }


def generate_candidates(
    *,
    validation: dict,
    validation_ref: dict,
    classification: dict | None = None,
    classification_ref: dict | None = None,
) -> list[dict]:
    """Generate reviewable candidates. Conservative rules:

    - contradiction (solver-invalid precondition satisfiability) ->
      resolve_contradiction candidate locating atom/clause; the fix itself
      is human, never guessed
    - vacuity warning -> resolve_vacuity candidate likewise
    - solver not_checkable / classification solver_limitation ->
      solver_limitation_no_candidate — never a spec edit
    - classification implementation_defect_candidate ->
      human_decision_required — the counterexample does not distinguish
      implementation from specification
    - missing_assumption_candidate -> add_missing_precondition only when the
      evidence carries concrete clause text (no producers exist yet);
      otherwise human_decision_required
    - no signals -> no entry at all (explicit absence)
    """
    candidates: list[dict] = []
    classifications = {}
    if classification:
        for entry in classification.get("classifications") or []:
            if isinstance(entry, dict) and isinstance(entry.get("atom"), str):
                classifications[entry["atom"]] = entry.get("category")

    def ref(kind: str, source: dict | None) -> dict:
        out = {"kind": kind}
        if source:
            out.update(source)
        return out

    for atom_entry in _validation_atoms(validation):
        atom = atom_entry.get("atom")
        if not isinstance(atom, str):
            continue
        checks = _solver_checks(atom_entry)
        category = classifications.get(atom)
        vref = ref("spec_validation_evidence", validation_ref)

        if checks.get("precondition_satisfiability") == "invalid":
            candidates.append({
                "atom": atom,
                "kind": "resolve_contradiction",
                "clause": "requires",
                "rationale": (
                    "solver-backed validation shows the requires clauses are jointly "
                    "unsatisfiable — an internal contradiction independent of any "
                    "implementation. Which clause is wrong is a human decision; no "
                    "automatic rewrite is proposed"
                ),
                "proposed_clause_text": None,
                "expected_impact": "removes an internal inconsistency; resolution may strengthen or relax requires — never a silent weakening",
                "approval": {"state": "unreviewed"},
                "evidence_refs": [vref],
            })
            continue

        if checks.get("postcondition_vacuity") == "warning":
            candidates.append({
                "atom": atom,
                "kind": "resolve_vacuity",
                "clause": "ensures",
                "rationale": (
                    "solver-backed validation found postcondition vacuity evidence — "
                    "in the measured dimensions the ensures clauses as written "
                    "under-constrain the output (near-vacuous mutants survive), so they "
                    "may not pin intended behavior. This is weak discrimination in "
                    "measured dimensions, not logical trivial satisfiability and not "
                    "proof of wrong intent. The correct strengthening is a human "
                    "decision; no text is guessed"
                ),
                "proposed_clause_text": None,
                "expected_impact": "strengthens ensures toward intended behavior — never weakening",
                "approval": {"state": "unreviewed"},
                "evidence_refs": [vref],
            })
            continue

        if category == "solver_limitation" or any(s == "not_checkable" for s in checks.values()):
            candidates.append({
                "atom": atom,
                "kind": "solver_limitation_no_candidate",
                "clause": None,
                "rationale": (
                    "solver checks are not_checkable / capability-limited for this atom — "
                    "checkability absence is never a specification defect, so no spec "
                    "edit is proposed"
                ),
                "proposed_clause_text": None,
                "expected_impact": "none — solver limitations never produce spec edits",
                "approval": {"state": "unreviewed"},
                "evidence_refs": [vref] + ([ref("failure_classification_evidence", classification_ref)] if classification_ref else []),
            })
            continue

        if category == "implementation_defect_candidate":
            candidates.append({
                "atom": atom,
                "kind": "human_decision_required",
                "clause": None,
                "rationale": (
                    "verification produced a counterexample while the specification is "
                    "internally valid, but the counterexample does not by itself distinguish "
                    "an implementation defect from a specification defect — no deterministic "
                    "spec edit is derivable"
                ),
                "proposed_clause_text": None,
                "expected_impact": "human decides whether the specification or the implementation is wrong",
                "approval": {"state": "unreviewed"},
                "evidence_refs": [vref] + ([ref("failure_classification_evidence", classification_ref)] if classification_ref else []),
            })
            continue

        if category == "missing_assumption_candidate":
            candidates.append({
                "atom": atom,
                "kind": "human_decision_required",
                "clause": "requires",
                "rationale": (
                    "missing-assumption evidence exists but carries no concrete clause text "
                    "a deterministic proposal could honestly bind — human decision required"
                ),
                "proposed_clause_text": None,
                "expected_impact": "may add a missing precondition once clause text is established",
                "approval": {"state": "unreviewed"},
                "evidence_refs": [vref] + ([ref("failure_classification_evidence", classification_ref)] if classification_ref else []),
            })
            continue
        # no signals -> explicit absence: no entry at all
    return candidates


def build_candidates_artifact(
    *,
    validation_path: Path,
    classification_path: Path | None = None,
    created_at: str,
) -> dict:
    validation, validation_ref = load_bound_input(validation_path)
    classification, classification_ref = (load_bound_input(classification_path) if classification_path else (None, None))
    inputs: dict[str, Any] = {}
    if validation_ref:
        inputs["validation"] = validation_ref
    if classification_ref:
        inputs["failure_classification"] = classification_ref

    if validation is None or validation_ref is None:
        return {
            "schema": SCHEMA,
            "created_at": created_at,
            "inputs": inputs,
            "candidates": [],
            "generation_status": "not_established",
            "generation_note": "validation artifact missing or malformed — candidate generation fails closed, nothing fabricated",
            "boundary": BOUNDARY,
        }
    candidates = generate_candidates(
        validation=validation,
        validation_ref=validation_ref,
        classification=classification,
        classification_ref=classification_ref,
    )
    note = "candidates derived deterministically from evidence — review before any use"
    if classification_path is not None and classification is None:
        note = "failure-classification artifact malformed or unreadable — classification evidence excluded, validation-only candidates; nothing fabricated"
    return {
        "schema": SCHEMA,
        "created_at": created_at,
        "inputs": inputs,
        "candidates": candidates,
        "generation_status": "complete",
        "generation_note": note,
        "boundary": BOUNDARY,
    }


def _approval_adjacent_keys(node: dict) -> list[str]:
    """Approval-adjacent keys anywhere inside a candidate entry, excluding the
    canonical top-level `approval` object.

    The matching rule is deliberately simple and conservative: a key is
    approval-adjacent when its lowercase form contains `approv`. That covers
    `approval_actor`, `approvalState`, `approved_by`, and nested spellings of
    the same regardless of case or separators. False positives require a
    legitimate machine key containing `approv` without approval semantics; no
    such key exists in this artifact's vocabulary, and any future one should
    rename rather than sit next to the approval boundary. The canonical entry
    key exactly `approval` is the one exception — but inside it only `state`
    is permitted: `approval.actor` or deeper nesting is smuggling.
    """
    problems: list[str] = []

    def walk(value: object, prefix: str) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                location = f"{prefix}.{key}"
                if "approv" in str(key).lower():
                    problems.append(location)
                walk(inner, location)
        elif isinstance(value, list):
            for position, inner in enumerate(value):
                walk(inner, f"{prefix}[{position}]")

    for key, value in node.items():
        if key == "approval":
            if isinstance(value, dict):
                for inner_key in value:
                    if inner_key != "state":
                        problems.append(f"approval.{inner_key}")
            continue
        if "approv" in str(key).lower():
            problems.append(str(key))
        walk(value, str(key))
    return problems


def validate_candidates_artifact(artifact: object) -> list[str]:
    """Structural fail-closed validation. Approval fabrication, overclaim
    vocabulary, and out-of-vocabulary kinds are structural failures."""
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact is not an object"]
    if artifact.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")
    for key in artifact:
        if any(w in str(key).lower() for w in ("approval", "approved")) and key != "candidates":
            problems.append(f"approval-state field {key!r} is not part of this artifact — candidates are never approval")
    candidates = artifact.get("candidates")
    if not isinstance(candidates, list):
        problems.append("candidates missing or not a list")
        return problems
    for index, entry in enumerate(candidates):
        if not isinstance(entry, dict):
            problems.append(f"candidates[{index}] is not an object")
            continue
        kind = entry.get("kind")
        if kind not in CANDIDATE_KINDS:
            problems.append(f"candidates[{index}] kind {kind!r} outside pinned vocabulary")
        approval = entry.get("approval")
        if not isinstance(approval, dict) or approval.get("state") != "unreviewed":
            problems.append(f"candidates[{index}] approval must be exactly unreviewed — fabricating review is forbidden")
        for smuggled in _approval_adjacent_keys(entry):
            problems.append(f"candidates[{index}] approval-state field {smuggled!r} is forbidden")
        rationale = entry.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            problems.append(f"candidates[{index}] missing rationale")
        refs = entry.get("evidence_refs")
        if not isinstance(refs, list) or not refs:
            problems.append(f"candidates[{index}] requires evidence references — never free-text claims alone")
        if kind not in ("human_decision_required", "solver_limitation_no_candidate"):
            if entry.get("clause") is None and kind in ("resolve_contradiction", "resolve_vacuity", "add_missing_precondition", "strengthen_postcondition"):
                problems.append(f"candidates[{index}] kind {kind!r} must name the affected clause")
    return problems

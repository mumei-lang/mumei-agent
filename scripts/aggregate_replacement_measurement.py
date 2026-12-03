"""Measurement aggregation semantics — follow-up slice of #1561.

Aggregates deterministic-harness output rows into the reporting vocabulary
of the pre-registered measurement. This slice is aggregation semantics plus
deterministic tests only: no live LLM measurement, no fixture measurement
publication — those are separate slices per the issue.

Vocabulary boundary (#1558, verbatim): routing to review is not detection,
rejection, defect proof, correctness, adoption, or semantic equivalence.
The strict discriminatory definition is reused unchanged: a case qualifies
only when at least one false-acceptance row is routed to review, at least
one correct-behavior row exists for the case, AND no correct-behavior row
is routed. Cases without correct-behavior rows are excluded entirely.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

AGGREGATION_SCHEMA = "mumei-agent.replacement-iteration-measurement-aggregation/v1"

HONESTY_BOUNDARY = (
    "routing to review is not detection, rejection, defect proof, correctness, "
    "adoption, or semantic equivalence"
)

# Required base measurement fields — inputs missing any of these are not
# interpretable rows and must fail closed, never be imputed.
REQUIRED_ROW_FIELDS = (
    "id",
    "run",
    "is_false_acceptance",
    "is_correct_behavior",
    "routed_to_review",
)

REQUIRED_MEASUREMENT_FIELDS = (
    "iterations",
    "replacement_outcome",
)


VALID_REPLACEMENT_OUTCOMES = frozenset({
    "not_attempted", "validated", "malformed_replacement_output", "backend_no_output", "input_not_established",
})


def _row_shape_valid(row: dict) -> bool:
    """Semantic shape validation: digest pins stop input tampering, but a
    pinned input with wrong types is still not an interpretable measurement
    row. Strict types, never coercion — a string "false" is not a boolean."""
    if not isinstance(row.get("id"), str) or not row["id"]:
        return False
    if not isinstance(row.get("run"), int) or isinstance(row.get("run"), bool):
        return False
    for flag in ("is_false_acceptance", "is_correct_behavior", "routed_to_review"):
        if not isinstance(row.get(flag), bool):
            return False
    if "proof_attempt_reached" in row and row["proof_attempt_reached"] is not None and not isinstance(row["proof_attempt_reached"], bool):
        return False
    if "iterations" in row and (not isinstance(row["iterations"], int) or isinstance(row["iterations"], bool) or row["iterations"] < 0):
        return False
    outcome = row.get("replacement_outcome")
    if outcome is not None and (not isinstance(outcome, str) or outcome not in VALID_REPLACEMENT_OUTCOMES):
        return False
    terminal = row.get("terminal_state")
    if terminal is not None and not isinstance(terminal, str):
        return False
    trans = row.get("validation_transitions")
    if trans is not None:
        if not isinstance(trans, dict):
            return False
        if any(v is not None and not isinstance(v, str) for v in (trans.get("before"), trans.get("after"))):
            return False
    return True


BURDEN_COMPONENTS = (
    "candidates_v0",
    "candidates_v1",
    "terminal_draft_versions",
    "validation_transitions_review",
    "loop_report_components",
)

BURDEN_DEFINITION = (
    "reviewer burden is the structural load of proposals and terminal states a human reviewer "
    "must inspect to make decisions — it is never human approval, correctness, defect rejection, "
    "or adoption. Components are enumerated per artifact kind; components that cannot be resolved "
    "are not_established, never zero, never absent"
)


def _safe_ref_path(path: object) -> str | None:
    """Consumption-side path defense, same rules as the reviewer-consumption
    layer: stable relative paths only — absolute, traversal, and staging
    prefixes are refused before any byte is read."""
    if not isinstance(path, str) or not path:
        return None
    if path.startswith("/") or path.startswith("~"):
        return None
    parts = path.split("/")
    if any(p in ("..", "") for p in parts):
        return None
    if parts[0] in ("staging", ".staging") or "discover-spec-" in path:
        return None
    return path


def _valid_sha(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def resolve_candidates_ref(ref: object, evidence_root: Path) -> dict:
    """Resolve one candidates artifact reference. Returns a component dict:
    status established only when path shape + exact-bytes digest + canonical
    artifact validation all pass; otherwise unresolvable with the reason —
    never imputed, never counted."""
    component: dict = {"status": "unresolvable", "reason": None}
    if not isinstance(ref, dict):
        component["reason"] = "reference is not an object"
        return component
    path = _safe_ref_path(ref.get("path"))
    if path is None:
        component["reason"] = "reference path unsafe — absolute, traversal, or staging paths are refused"
        return component
    sha = ref.get("sha256")
    if not _valid_sha(sha):
        component["reason"] = "reference sha256 missing or malformed"
        return component
    try:
        data = (evidence_root / path).read_bytes()
    except OSError:
        component["reason"] = "referenced bytes missing — artifact cannot be re-verified"
        return component
    import hashlib as _h

    if _h.sha256(data).hexdigest() != sha:
        component["reason"] = "digest mismatch — binding provably stale or tampered"
        return component
    try:
        doc = json.loads(data)
    except ValueError:
        component["reason"] = "referenced bytes are not valid JSON — malformed artifact"
        return component
    from agent.spec_refinement_candidates import validate_candidates_artifact

    problems = validate_candidates_artifact(doc)
    if problems:
        component["reason"] = f"canonical candidates artifact validation failed: {problems[0]}"
        return component
    candidates = doc.get("candidates") or []
    kinds = [c.get("kind") for c in candidates if isinstance(c, dict)]
    component["status"] = "established"
    component["reason"] = None
    component["candidate_count"] = len(candidates)
    component["human_decision_items"] = sum(1 for k in kinds if k == "human_decision_required")
    component["unresolved_items"] = sum(
        1 for c in candidates
        if isinstance(c, dict) and c.get("kind") in ("resolve_contradiction", "resolve_vacuity", "add_missing_precondition", "strengthen_postcondition")
    )
    return component


def resolve_reviewer_burden(rows: list, evidence_root: Path | None) -> dict:
    """Reviewer-burden resolution over measurement rows. Every component is
    enumerated; unresolvable components are not_established — never zero,
    never absent. Backend failure/malformed/not_attempted rows never
    contribute candidate burden: semantic outcomes stay separated."""
    components: dict = {}

    # candidates components: resolvable only through digest-bound references
    validated_rows_total = sum(1 for row in rows if row.get("replacement_outcome") == "validated")
    for key in ("v0_candidates", "v1_candidates"):
        name = "candidates_v0" if key == "v0_candidates" else "candidates_v1"
        refs = []
        for row in rows:
            if row.get("replacement_outcome") in ("malformed_replacement_output", "backend_no_output", "not_attempted", "input_not_established"):
                continue  # backend/malformed rows never contribute candidate burden — separated
            refs_list = row.get("evidence_refs")
            if isinstance(refs_list, dict) and isinstance(refs_list.get(key), dict):
                # measurement row identity is (id, run) — case id alone would
                # collapse distinct runs into one denominator entry
                refs.append(((row.get("id"), row.get("run")), refs_list[key]))
        # coverage denominator: consumers must see how many validated rows
        # carry references — partial coverage is machine-readable, and
        # absence of refs is never treated as zero burden
        rows_with_refs = len({row_id for row_id, _ in refs})
        coverage = {
            "validated_rows": validated_rows_total,
            "refs_present_rows": rows_with_refs,
            "rows_without_refs": max(0, validated_rows_total - rows_with_refs),
        }
        if evidence_root is None:
            components[name] = {"status": "not_established", "reason": "no evidence root supplied — references cannot be resolved in this slice configuration", "coverage": coverage}
        elif not refs:
            components[name] = {"status": "not_established", "reason": "no digest-bound references present in measurement rows — absence is never zero burden", "coverage": coverage}
        else:
            # dedup by exact artifact identity (path + sha256): the same
            # artifact referenced by many rows is one unit of reviewer load,
            # never counted repeatedly
            unique: dict = {}
            for _row_id, ref in refs:
                identity = (ref.get("path"), ref.get("sha256"))
                unique.setdefault(identity, ref)
            resolutions = [resolve_candidates_ref(ref, evidence_root) for ref in unique.values()]
            if all(r["status"] == "established" for r in resolutions):
                components[name] = {
                    "status": "established",
                    "raw_ref_count": len(refs),
                    "unique_artifacts": len(resolutions),
                    "resolved_refs": len(resolutions),
                    "candidate_count": sum(r["candidate_count"] for r in resolutions),
                    "human_decision_items": sum(r["human_decision_items"] for r in resolutions),
                    "unresolved_items": sum(r["unresolved_items"] for r in resolutions),
                    "coverage": coverage,
                }
            else:
                components[name] = {
                    "status": "unresolvable",
                    "reason": resolutions[0].get("reason") if resolutions else "no references",
                    "failed_refs": sum(1 for r in resolutions if r["status"] != "established"),
                    "total_refs": len(resolutions),
                    "coverage": coverage,
                }

    # terminal draft versions: loop-report territory — explicitly out of
    # this slice's resolution scope, never zero, never absent
    components["terminal_draft_versions"] = {
        "status": "not_established",
        "reason": "loop-report draft-version burden is outside this slice — candidates artifact references only; loop-report resolution belongs to the reviewer-consumption layer",
    }
    components["loop_report_components"] = {
        "status": "not_established",
        "reason": "loop-report artifact resolution is outside this slice — enumerated so consumers know the component exists and is not established",
    }

    # validation transitions review: only rows whose outcome evidences an
    # actual semantic validation run contribute — backend failure/malformed/
    # not_attempted rows never manufacture transition burden
    validated_rows = sum(1 for row in rows if row.get("replacement_outcome") == "validated")
    meaningful = [
        row for row in rows
        if row.get("replacement_outcome") == "validated"
        and isinstance(row.get("validation_transitions"), dict)
        and row["validation_transitions"].get("before") is not None
        and row["validation_transitions"].get("after") is not None
    ]
    rows_without = validated_rows - len(meaningful)
    if validated_rows == 0:
        # zero validated rows is absence of evidence, never zero burden —
        # reporting established-with-zero here would let consumers misread
        # missing measurement as a clean reviewer load
        components["validation_transitions_review"] = {
            "status": "not_established",
            "reason": "no validated rows in this measurement — transition review burden cannot be established; zero rows is absence of evidence, never zero burden",
            "validated_rows": 0,
        }
    else:
        components["validation_transitions_review"] = {
            "status": "established",
            "transitions_to_review": len(meaningful),
            "validated_rows": validated_rows,
            "rows_with_transitions": len(meaningful),
            "rows_without_transitions": rows_without,
            "scope_note": (
                "only validated rows contribute — backend failure/malformed/not_attempted rows are excluded, "
                "consistent with the separation boundary; only transitions with both before and after non-null "
                "are counted as meaningful; rows_without_transitions makes partial evidence visible instead of "
                "silently rounding down"
            ),
        }

    established = [n for n, c in components.items() if c["status"] == "established"]
    unestablished = [n for n, c in components.items() if c["status"] != "established"]
    return {
        "definition": BURDEN_DEFINITION,
        # resolvable means fully resolvable: every enumerated component is
        # established. Partial establishment is never reported as resolvable —
        # consumers must read component-level state.
        "resolvable": not unestablished,
        "any_components_established": bool(established),
        "partially_established": bool(established) and bool(unestablished),
        "components": components,
        "note": (
            "component-level establish state is authoritative — consumers must inspect "
            "components individually; a partially established burden is never reported as fully resolvable"
        ),
    }


def aggregate_rows(rows: list, *, evidence_root: Path | None = None) -> dict:
    """Aggregate validated measurement rows into the registered vocabulary.

    Fail-closed contract: any row missing required base measurement fields
    degrades the aggregation — the row is counted as input_not_established
    and excluded from every semantic aggregate. Nothing is imputed."""
    malformed_inputs = 0
    case_index: dict[str, list[dict]] = {}
    fa_routed_rows = 0
    fa_total_rows = 0
    correct_routed_rows = 0
    correct_total_rows = 0
    terminal_dist: dict[str, int] = {}
    outcome_dist: dict[str, int] = {}
    reachability = {"reached": 0, "not_reached": 0, "not_applicable": 0}
    iterations_total = 0
    transitions_count = 0
    transitions_detail: list[dict] = []
    reviewer_burden = None  # computed after rows are collected

    if not isinstance(rows, list):
        return {
            "schema": AGGREGATION_SCHEMA,
            "overall": "not_established",
            "reason": "measurement rows malformed — not a list",
            "honesty_boundary": HONESTY_BOUNDARY,
        }

    valid_rows = []
    for row in rows:
        if not isinstance(row, dict) or any(f not in row for f in REQUIRED_ROW_FIELDS) or not _row_shape_valid(row):
            malformed_inputs += 1
            continue
        valid_rows.append(row)
        case_index.setdefault(row["id"], []).append(row)

        if row["is_false_acceptance"]:
            fa_total_rows += 1
            if row["routed_to_review"]:
                fa_routed_rows += 1
        if row["is_correct_behavior"]:
            correct_total_rows += 1
            if row["routed_to_review"]:
                correct_routed_rows += 1

        # Measurement-generated fields: a row missing them is a malformed
        # measurement row for iteration semantics, but the routing fields
        # are still honest evidence — count terminals/outcomes as unknown.
        if any(f not in row for f in REQUIRED_MEASUREMENT_FIELDS):
            # a partially-specified measurement row contributes nothing to
            # iteration/outcome aggregates — half-adopting evidence from a
            # malformed row is fail-open
            outcome = "input_not_established"
        else:
            outcome = row["replacement_outcome"]
            iterations_total += row["iterations"]
        outcome_dist[outcome] = outcome_dist.get(outcome, 0) + 1

        terminal = row.get("terminal_state")
        if terminal is None:
            terminal = "not_measured_in_this_slice"
        terminal_dist[terminal] = terminal_dist.get(terminal, 0) + 1

        reached = row.get("proof_attempt_reached")
        if reached is True:
            reachability["reached"] += 1
        elif reached is False:
            reachability["not_reached"] += 1
        else:
            reachability["not_applicable"] += 1

        trans = row.get("validation_transitions")
        measurement_complete = all(f in row for f in REQUIRED_MEASUREMENT_FIELDS)
        if trans is not None and measurement_complete:
            transitions_count += 1
            # copy only the transition semantics — row identity is
            # authoritative and must never be overwritten by input keys
            entry = {"before": trans.get("before"), "after": trans.get("after")}
            entry["id"] = row["id"]
            entry["run"] = row["run"]
            transitions_detail.append(entry)

    # strict discriminatory routing cases — verbatim #1558 definition.
    # Fail-closed boundary: the strict definition depends on correct-behavior
    # rows existing and not being routed. Dropping malformed rows can hide
    # exactly those rows, manufacturing discrimination out of malformed input.
    # When any input row is malformed the count itself is not established.
    discriminatory_cases: int | None = 0
    discriminatory_ids: list[str] = []
    if malformed_inputs > 0:
        discriminatory_cases = None
        discriminatory_ids = []
    else:
        for case_id, case_rows in sorted(case_index.items()):
            fa_rows_routed = any(r["is_false_acceptance"] and r["routed_to_review"] for r in case_rows)
            correct_rows_exist = any(r["is_correct_behavior"] for r in case_rows)
            correct_rows_routed = any(r["is_correct_behavior"] and r["routed_to_review"] for r in case_rows)
            if fa_rows_routed and correct_rows_exist and not correct_rows_routed:
                discriminatory_cases += 1
                discriminatory_ids.append(case_id)

    overall = "established" if malformed_inputs == 0 else "partially_not_established"
    reviewer_burden = resolve_reviewer_burden(valid_rows, evidence_root)

    # sibling draft-content burden (#1585): same evidence root resolution,
    # component vocabulary per #1570 — NEVER summed with process burden.
    draft_refs = []
    rows_with_draft_refs = 0
    rows_without_draft_refs = 0
    seen_ref_rows = set()
    for row in valid_rows:
        key = (row["id"], row["run"])
        if key in seen_ref_rows:
            continue
        seen_ref_rows.add(key)
        ref = row.get("replacement_draft_ref")
        if isinstance(ref, dict):
            draft_refs.append(ref)
            rows_with_draft_refs += 1
        else:
            rows_without_draft_refs += 1
    try:
        from agent.replacement_draft_burden import assess_burden
        draft_content_burden = assess_burden(draft_refs, evidence_root=evidence_root)
    except Exception as exc:  # noqa: BLE001 — burden layer failure is honest not_established, never silent zero
        draft_content_burden = {
            "schema": "mumei-agent.replacement-draft-burden/v1",
            "status": "not_established",
            "reason": f"burden assessment raised {type(exc).__name__} — fail closed, never zero",
        }
    draft_content_burden["coverage"] = {
        "validated_rows": len(valid_rows),
        "rows_with_draft_refs": rows_with_draft_refs,
        "rows_without_draft_refs": rows_without_draft_refs,
    }
    draft_content_burden["never_summed_note"] = (
        "draft-content burden is a sibling to process-evidence reviewer burden — "
        "the two measure different load and are never summed into one number"
    )
    return {
        "schema": AGGREGATION_SCHEMA,
        "overall": overall,
        "overall_note": (
            "established means aggregation over well-formed inputs only — it says nothing "
            "about whether routing to review is desirable or whether defects exist"
        ),
        "malformed_input_rows": malformed_inputs,
        "discriminatory_routing_cases": discriminatory_cases,
        "discriminatory_routing_cases_note": (
            None if discriminatory_cases is not None
            else "not_established: malformed input rows present — dropped rows could hide or reveal correct-behavior rows, so the strict discriminatory count cannot be honestly computed"
        ),
        "discriminatory_routing_case_ids": discriminatory_ids,
        "discriminatory_definition": (
            "strict: at least one false-acceptance row routed to review AND at least one "
            "correct-behavior row exists for the case AND no correct-behavior row routed; "
            "cases without correct-behavior rows are excluded"
        ),
        "false_acceptance_rows": {"routed_to_review": fa_routed_rows, "total": fa_total_rows},
        "correct_behavior_rows": {"routed_to_review": correct_routed_rows, "total": correct_total_rows},
        "proof_attempt_reachability": reachability,
        "terminal_state_distribution": terminal_dist,
        "replacement_outcome_distribution": outcome_dist,
        "backend_failures_and_malformed_separated": {
            "malformed_replacement_output": outcome_dist.get("malformed_replacement_output", 0),
            "backend_no_output": outcome_dist.get("backend_no_output", 0),
            "note": "backend failures and malformed output are classified separately from semantic validation outcomes — never conflated",
        },
        "iterations_total": iterations_total,
        "validation_transitions_count": transitions_count,
        "validation_transitions": transitions_detail,
        "reviewer_burden": reviewer_burden,
        "draft_content_burden": draft_content_burden,
        "honesty_boundary": HONESTY_BOUNDARY,
    }

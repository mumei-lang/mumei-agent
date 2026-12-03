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


def aggregate_rows(rows: list) -> dict:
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
    reviewer_burden = {
        "resolvable": False,
        "note": "reviewer burden is aggregated only when the underlying artifact evidence is resolvable — never invented; this slice does not resolve artifacts",
    }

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
        "honesty_boundary": HONESTY_BOUNDARY,
    }

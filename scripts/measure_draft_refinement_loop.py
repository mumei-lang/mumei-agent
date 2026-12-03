"""Pre-registered offline measurement for mumei-agent#1552: the bounded
draft-refinement loop measured against the digest-pinned LLM-contract
benchmark. This is a measurement slice, not a tuning slice.

What is recorded: exact benchmark/input digests, loop configuration
(schema versions, iteration bound), backend identity at the level safe to
disclose (no network, no LLM backend in this measurement — recorded as
such), artifact versions, and per-case raw machine artifacts sufficient
for independent rechecking.

What is reported: false acceptance detection, false positives, both-right,
proof-attempt reachability, warning distribution, terminal states,
iteration counts, draft rejection rate, reviewer burden (versions, changed
clauses, human-decision items, unresolved requirements).

Hard rules: no prompt/threshold/mutation/iteration tuning against known
false acceptances; outcome labels are verbatim committed benchmark labels,
never recomputed; negative results are evidence and are never hidden;
harness defects (render/lowering/probe failures) are separated from
loop-evidence findings. No network access; the LLM backend is never
called — replacement iteration requires an operator input the measurement
does not fabricate.
"""
from __future__ import annotations

import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.measure_spec_validation_false_acceptance import (  # noqa: E402
    FIXTURE,
    MUMEI_BIN,
    apply_solver_evidence_correction,
    load_fixture,
    measurement_signals,
    validate_case,
)

SCHEMA = "mumei-agent.draft-refinement-loop-measurement/v1"

# Loop configuration under measurement — pinned constants of the shipped
# implementation, never measurement-time tunables.
LOOP_CONFIG = {
    "iteration_bound": 3,
    "loop_schema": "mumei-agent.draft-refinement-loop/v1",
    "candidates_schema": "mumei-agent.spec-refinement-candidates/v1",
    "validation_schema": "mumei-agent.spec-validation/v1",
    "measurement_mode": "deterministic single-pass — no LLM backend, no operator replacement input; replacement iteration is never fabricated",
}


def loop_signals(validation_artifact: dict, validation_status_corrected: str) -> dict:
    """Run the loop's deterministic evidence chain for one draft: candidate
    generation + terminal determination exactly as the shipped loop does.
    The candidates input uses the corrected validation artifact — solver
    readings on non-reaching renders are harness defects, not loop evidence."""
    from agent.spec_refinement_candidates import generate_candidates
    from agent.draft_refinement_loop import determine_terminal_state

    candidate_entries = generate_candidates(
        validation=validation_artifact,
        validation_ref={"path": "measurement-inline"},
    )
    kinds = [c.get("kind") for c in candidate_entries if isinstance(c, dict)]
    terminal, reason = determine_terminal_state(
        validation=validation_artifact,
        classification=None,
        candidates={"candidates": candidate_entries},
    )
    return {
        "terminal_state": terminal,
        "terminal_reason": reason[:200],
        "candidate_kinds": kinds,
        "candidate_count": len(candidate_entries),
        "human_decision_items": sum(1 for k in kinds if k == "human_decision_required"),
        "contradiction_or_vacuity_candidates": sum(1 for k in kinds if k in ("resolve_contradiction", "resolve_vacuity")),
        "solver_limitation_candidates": sum(1 for k in kinds if k == "solver_limitation_no_candidate"),
        # reviewer burden dimensions for a single-pass loop measurement:
        # versions = 1 (no replacement ever fabricated), changed clauses = 0,
        # unresolved requirements proxied by human-decision items + open candidates
        "draft_versions": 1,
        "changed_clauses": 0,
        "iterations": 0,
    }


def measure(*, solver: bool = True, mumei_bin: str | None = MUMEI_BIN, limit: int | None = None, workers: int = 8) -> dict:
    fixture = load_fixture()
    if "_fixture_error" in fixture:
        return {"schema": SCHEMA, "overall": "not_established", "reason": fixture["_fixture_error"]}

    fixture_bytes = FIXTURE.read_bytes()
    fixture_digest_before = hashlib.sha256(fixture_bytes).hexdigest()

    cases = fixture["cases"][:limit] if limit else fixture["cases"]

    def run_case(case: dict) -> dict:
        try:
            result = validate_case(case, solver=solver, mumei_bin=mumei_bin)
            signals = measurement_signals(result["entry"])
            artifact = result["artifact"]
            probe = result.get("probe") or {}
        except Exception as exc:  # measurement must not crash on one contract
            return {
                "id": case["id"], "run": case["run"], "language": case["language"],
                "buggy_outcome": case["buggy_outcome"], "fixed_outcome": case["fixed_outcome"],
                "harness_defect": f"measurement_error: {type(exc).__name__}",
                "corrected_validation_status": "not_checkable",
                "terminal_state": "input_not_established",
                "candidate_kinds": [], "candidate_count": 0,
                "iterations": 0, "draft_versions": 1, "changed_clauses": 0,
                "human_decision_items": 0, "contradiction_or_vacuity_candidates": 0,
                "solver_limitation_candidates": 0,
                "solver_evidence_independent": False,
                "finding_count": 0,
                "weak_clause_checks": [],
            }
        row = {
            "id": case["id"], "run": case["run"], "language": case["language"],
            "buggy_outcome": case["buggy_outcome"], "fixed_outcome": case["fixed_outcome"],
            "lowering": probe.get("lowering"),
            **signals,
        }
        return {"row": row, "artifact": artifact}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run_case, cases))

    rows = []
    artifacts = {}
    for result in results:
        if "row" not in result:
            rows.append(result)
            continue
        row = result["row"]
        rows.append(row)
        artifacts[(row["id"], row["run"])] = result["artifact"]

    apply_solver_evidence_correction(rows)

    # loop layer over corrected evidence
    final_rows = []
    for row in rows:
        if row.get("harness_defect"):
            final_rows.append(row)
            continue
        artifact = artifacts.get((row["id"], row["run"]))
        if artifact is None:
            row["harness_defect"] = "artifact missing"
            final_rows.append(row)
            continue
        # apply the same correction to the artifact the loop consumes:
        # solver-basis check readings on non-reaching renders are overwritten
        # to not_checkable so candidate generation never treats harness
        # defects as loop evidence
        import copy
        corrected_artifact = copy.deepcopy(artifact)
        if row.get("lowering") != "reached":
            for atom_entry in corrected_artifact.get("atoms") or []:
                for check in (atom_entry.get("checks") or {}).values():
                    if isinstance(check, dict) and check.get("basis") == "solver":
                        check["status"] = "not_checkable"
                        check["findings"] = []
        loop = loop_signals(corrected_artifact, row.get("corrected_validation_status"))
        row.update(loop)
        final_rows.append(row)

    fixture_digest_after = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    mutation_check = "fixture unmodified" if fixture_digest_after == fixture_digest_before else "FIXTURE MUTATED — measurement invalid"

    return {
        "schema": SCHEMA,
        "fixture_sha256": fixture_digest_before,
        "fixture_mutation_check": mutation_check,
        "solver": solver,
        "mumei_bin_present": bool(mumei_bin and Path(mumei_bin).exists()),
        "mumei_bin_sha256": hashlib.sha256(Path(mumei_bin).read_bytes()).hexdigest() if mumei_bin and Path(mumei_bin).exists() else None,
        "loop_config": LOOP_CONFIG,
        "backend_identity": {
            "llm_backend_used": False,
            "network_access": "none — deterministic offline measurement",
            "note": "no model name, endpoint, or credential exists in this measurement; nothing to disclose",
        },
        "rows": final_rows,
    }


def tabulate(report: dict) -> dict:
    """Cross-tabulate loop terminal states and signals against verbatim
    outcome labels. False acceptance = buggy body proven under the
    LLM-written contract (benchmark label). Loop flag = terminal state or
    candidate evidence that marks the draft as not internally clean.
    No statistical power is claimed beyond what the sample supports."""
    rows = [r for r in report.get("rows") or [] if not r.get("harness_defect") or r.get("terminal_state")]
    harness_defects = [r for r in report.get("rows") or [] if r.get("harness_defect")]

    def is_false_acceptance(row):
        return row.get("buggy_outcome") == "proven"

    def is_correct_behavior(row):
        return row.get("buggy_outcome") == "refuted" and row.get("fixed_outcome") == "proven"

    def routed_to_review(row):
        """Honest semantics: contradiction/vacuity candidates are reviewable
        proposals and no_progress/human_decision_required terminals mean the
        loop cannot progress without a human — neither is a defect verdict.
        What they measure is routing-to-review: the draft cannot be internally
        certified clean by machine evidence, so a reviewer must look at it."""
        return bool(row.get("contradiction_or_vacuity_candidates")) or row.get("terminal_state") in ("no_progress", "human_decision_required")

    fa_rows = [r for r in rows if is_false_acceptance(r)]
    correct_rows = [r for r in rows if is_correct_behavior(r)]

    fa_routed = [r for r in fa_rows if routed_to_review(r)]
    correct_routed = [r for r in correct_rows if routed_to_review(r)]
    # Discriminatory routing — honestly defined, NOT benchmark both-right:
    # a case where (a) at least one false-acceptance row is routed to review,
    # (b) at least one correct-behavior row EXISTS for the case (cases without
    # any correct-behavior rows cannot demonstrate discrimination at all), and
    # (c) no correct-behavior row is routed. Cases failing (b) are excluded —
    # routing nothing there proves nothing.
    cases_with_correct_rows = {r["id"] for r in correct_rows}
    discriminatory_routing_cases = {
        r["id"] for r in fa_routed
        if r["id"] in cases_with_correct_rows
    } - {r["id"] for r in correct_routed}

    terminal_dist: dict[str, int] = {}
    warning_dist: dict[str, int] = {}
    reachability: dict[str, int] = {}
    for row in report.get("rows") or []:
        terminal_dist[row.get("terminal_state") or "unmeasured"] = terminal_dist.get(row.get("terminal_state") or "unmeasured", 0) + 1
        lowering = row.get("lowering") or ("harness_defect" if row.get("harness_defect") else "unmeasured")
        reachability[lowering] = reachability.get(lowering, 0) + 1
        for check in row.get("weak_clause_checks") or []:
            warning_dist[check] = warning_dist.get(check, 0) + 1

    total = len(report.get("rows") or [])
    return {
        "sample_size": total,
        "harness_defect_count": len(harness_defects),
        "harness_defects": [{"id": r.get("id"), "run": r.get("run"), "defect": r.get("harness_defect")} for r in harness_defects],
        "false_acceptances_in_benchmark": len(fa_rows),
        "false_acceptances_routed_to_review": len(fa_routed),
        "correct_behavior_routed_to_review_count": len(correct_routed),
        "correct_behavior_routed_to_review_cases": sorted({r["id"] for r in correct_routed}),
        "routing_is_not_detection": (
            "routing-to-review is NOT defect detection or rejection: candidates are reviewable "
            "proposals and terminals are iteration-honesty states — a routed draft is review work, "
            "never a positive defect classification. Rejection-rate or detection-rate readings of "
            "these numbers are category errors"
        ),
        "discriminatory_routing_cases": sorted(discriminatory_routing_cases),
        "discriminatory_routing_case_count": len(discriminatory_routing_cases),
        "discriminatory_routing_definition": (
            "cases where at least one false-acceptance row is routed to review AND at least one "
            "correct-behavior row exists for the case AND no correct-behavior row is routed — "
            "NOT the benchmark's both-right outcome label (buggy refuted + fixed proven); cases "
            "without any correct-behavior rows are excluded because routing nothing there proves "
            "nothing. This is a strict case-level criterion: row-level partial discrimination "
            "within a case is not counted"
        ),
        "proof_attempt_reachability": reachability,
        "terminal_state_distribution": terminal_dist,
        "warning_distribution": warning_dist,
        "iteration_counts": {"mean": 0.0, "max": 0, "note": "single-pass measurement — replacement iteration never fabricated"},
        "routed_to_review_rate": (len([r for r in rows if routed_to_review(r)]) / len(rows)) if rows else None,
        "reviewer_burden": {
            "draft_versions_per_case": 1,
            "changed_clauses": 0,
            "total_candidates": sum(r.get("candidate_count") or 0 for r in rows),
            "human_decision_items": sum(r.get("human_decision_items") or 0 for r in rows),
            "unresolved_proxy": sum((r.get("human_decision_items") or 0) + (r.get("contradiction_or_vacuity_candidates") or 0) for r in rows),
        },
        "honesty_notes": [
            "no statistical power claimed beyond what the sample supports",
            "negative results are evidence — reported regardless of direction",
            "loop flagging here is single-pass terminal evidence; the LLM replacement path was never invoked",
        ],
    }


def compare_baseline(current: dict, baseline: dict) -> dict:
    """Metric-delta comparison against a prior committed measurement of the
    same schema. Never rewrites baseline expectations; deltas are evidence,
    not pass/fail gates."""
    keys = [
        "false_acceptances_routed_to_review",
        "correct_behavior_routed_to_review_count",
        "discriminatory_routing_case_count",
        "sample_size",
    ]
    deltas = {}
    for key in keys:
        before = baseline.get(key)
        after = current.get(key)
        if isinstance(before, (int, float)) and isinstance(after, (int, float)):
            deltas[key] = {"baseline": before, "current": after, "delta": after - before}
    return {"baseline_schema": baseline.get("schema"), "deltas": deltas}


def main() -> None:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("draft-loop-measurement.json")
    baseline_path = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else None
    report = measure(limit=limit)
    tables = tabulate(report)
    report["tables"] = tables
    if baseline_path is not None and baseline_path.exists():
        try:
            baseline = json.loads(baseline_path.read_text())
            base_tables = baseline.get("tables") or baseline
            report["baseline_comparison"] = compare_baseline(tables, base_tables)
        except ValueError:
            report["baseline_comparison"] = {"error": "baseline unreadable — comparison not established, measurement still valid"}
    out_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(f"measurement written to {out_path} — report-only, never tuning input")


if __name__ == "__main__":
    main()

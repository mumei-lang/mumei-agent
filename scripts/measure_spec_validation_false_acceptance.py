"""Measurement slice for mumei-agent#1517: can specification validation
distinguish the committed LLM-written contract benchmark's false acceptances
from accepted-good contracts?

Report-only measurement. Reads the digest-pinned fixture
(tests/fixtures/spec_validation_benchmark/llm_contract_benchmark.json),
renders each case-run's LLM-written contract as a minimal extraction atom
through agent.spec_validation's solver-backed path, and tabulates validation
signals against verbatim benchmark outcome labels. Never recomputes or
re-judges benchmark outcomes; never mutates the fixture or any benchmark
artifact.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

FIXTURE = REPO / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json"
MUMEI_BIN = "/home/ubuntu/repos/mumei/target/debug/mumei"

SCHEMA = "mumei-agent.spec-validation-false-acceptance-measurement/v1"


def load_fixture(path: Path = FIXTURE) -> dict:
    """Fail-closed fixture load: malformed or missing data degrades every
    question to not_established rather than reading as clean."""
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        return {"_fixture_error": f"fixture unreadable or malformed: {exc}"}
    if data.get("schema") != "mumei-agent.spec-validation-benchmark-fixture/v1":
        return {"_fixture_error": "fixture schema mismatch"}
    if not isinstance(data.get("cases"), list) or not data["cases"]:
        return {"_fixture_error": "fixture cases missing or empty"}
    return data


def validate_case(case: dict, *, solver: bool = True, mumei_bin: str | None = MUMEI_BIN) -> dict:
    """Run spec validation on one case-run contract. Returns the raw artifact
    atom entry plus derived measurement signals. Solver absence stays
    not_checkable — never unknown, never valid."""
    from agent.spec_validation import validate_extracted_atoms

    atom = {
        "name": case["function"],
        "params": case.get("params") or [],
        "requires": [case["requires"]],
        "ensures": [case["ensures"]],
        "struct_defs": case.get("struct_defs") or [],
    }
    artifact = validate_extracted_atoms(
        [atom],
        extraction_provenance="llm-written contract benchmark fixture (verbatim committed labels)",
        source_description=f"{case['id']} run {case['run']}",
        mumei_bin=mumei_bin,
        solver=solver,
        timeout_s=60,
    )
    entry = artifact["atoms"][0]

    # Independent compile-reachability probe (measurement-level, does not
    # modify the pipeline): whether the rendered artifact's spec lowering
    # succeeds determines if solver evidence about this contract can be
    # independent at all. A spec_lowering_failed verifier output means no
    # proof attempt was reached — any 'valid' reading then is an artifact of
    # evidence parsing, not independent solver evidence.
    from agent.spec_validation import render_atom_to_mm, _run_mumei_verify
    import tempfile

    probe: dict = {"render_error": None, "lowering": "not_probed"}
    rendered, render_error = render_atom_to_mm(atom)
    if render_error is not None or rendered is None:
        probe["render_error"] = render_error
        probe["lowering"] = "render_failed"
    elif solver and mumei_bin and Path(mumei_bin).exists():
        with tempfile.NamedTemporaryFile("w", suffix=".mm", delete=False) as handle:
            handle.write(rendered)
            probe_path = handle.name
        try:
            verify_output, verify_error = _run_mumei_verify(probe_path, mumei_bin, 60)
            if verify_error is not None:
                probe["lowering"] = "not_checkable"
                probe["probe_error"] = verify_error[:200]
            elif verify_output is None:
                probe["lowering"] = "not_checkable"
            elif verify_output.get("failure_type") == "spec_lowering_failed":
                probe["lowering"] = "spec_lowering_failed"
            elif verify_output.get("status") == "unverifiable":
                # verifier capability limitation (unsupported clauses): the
                # check could not be performed for this input — not_checkable,
                # distinct both from tool absence and from inconclusive unknown
                probe["lowering"] = "capability_limited"
            elif verify_output.get("status") in ("success", "failed"):
                # status failed with per-atom proof diagnostics means the spec
                # lowered and the proof attempt was reached; only lowering
                # failure means the evidence can never be independent
                probe["lowering"] = "reached"
                probe["verify_status"] = verify_output.get("status")
            else:
                probe["lowering"] = "unknown_output_shape"
        except Exception as exc:  # probe failure must not crash measurement
            probe["lowering"] = "not_checkable"
            probe["probe_error"] = str(exc)[:200]
    else:
        probe["lowering"] = "not_checkable"
    return {"artifact": artifact, "entry": entry, "probe": probe}


def measurement_signals(entry: dict) -> dict:
    """Reduce one validated atom entry to the measurement dimensions the
    analysis questions ask about. unknown and not_checkable stay distinct.
    Per-check basis (deterministic vs solver) is preserved so the report can
    separate independently reproducible solver checks from deterministic
    structural heuristics."""
    checks = entry.get("checks") or {}
    per_check = {}
    findings = []
    for name, check in checks.items():
        if not isinstance(check, dict):
            continue
        per_check[name] = {"status": check.get("status"), "basis": check.get("basis")}
        for f in check.get("findings") or []:
            findings.append({"check": name, "basis": check.get("basis"), "text": str(f)[:200]})
    solver_statuses = [c["status"] for c in per_check.values() if c.get("basis") == "solver"]
    return {
        "validation_status": entry.get("validation_status") or entry.get("status"),
        "per_check": per_check,
        "solver_check_statuses": solver_statuses,
        "finding_count": len(findings),
        "has_contradiction": any("contradict" in f["text"].lower() or "inconsistent" in f["text"].lower() for f in findings),
        "has_vacuity_signal": any("vacuit" in f["text"].lower() or "weak" in f["text"].lower() for f in findings),
        "weak_clause_checks": [n for n, c in per_check.items() if c.get("status") in ("warning", "invalid")],
        "findings": findings,
        "informative_clause_warnings": [f["text"] for f in findings if f["check"] == "clause_informativeness"],
    }


def measure(*, solver: bool = True, mumei_bin: str | None = MUMEI_BIN, limit: int | None = None) -> dict:
    fixture = load_fixture()
    if "_fixture_error" in fixture:
        return {
            "schema": SCHEMA,
            "overall": "not_established",
            "reason": fixture["_fixture_error"],
        }
    rows = []
    cases = fixture["cases"][:limit] if limit else fixture["cases"]
    for case in cases:
        try:
            result = validate_case(case, solver=solver, mumei_bin=mumei_bin)
            signals = measurement_signals(result["entry"])
            probe = result.get("probe") or {}
        except Exception as exc:  # measurement must not crash on one contract
            signals = {"validation_status": "not_checkable", "error": str(exc)[:200], "check_statuses": [], "finding_count": 0, "has_contradiction": False, "has_vacuity_signal": False, "findings": []}
            probe = {"lowering": "measurement_error"}
        # Honesty correction: solver 'valid' readings on contracts whose
        # rendered artifact never reached a proof attempt are evidence-parsing
        # artifacts, not independent solver evidence. The corrected status
        # keeps unknown and not_checkable distinct per issue requirements.
        raw_status = signals.get("validation_status")
        lowering = probe.get("lowering")
        if lowering == "spec_lowering_failed":
            corrected = "not_checkable"
            correction = "rendered artifact failed spec lowering (type error); pipeline valid/unknown readings are evidence-parsing artifacts, not independent solver evidence"
        elif lowering == "capability_limited":
            corrected = "not_checkable"
            correction = "verifier capability limitation (unsupported clauses) — the check could not be performed for this input; distinct from tool absence"
        elif lowering == "spec_lowering_failed_never_reached":
            corrected = "not_checkable"
            correction = "rendered artifact failed spec lowering (type error); pipeline valid/unknown readings are evidence-parsing artifacts, not independent solver evidence"
        elif lowering in ("render_failed", "not_checkable", "measurement_error"):
            corrected = "not_checkable"
            correction = f"render/probe not checkable: {probe.get('render_error') or probe.get('probe_error') or lowering}"
        else:
            corrected = raw_status
            correction = None
        rows.append({
            "id": case["id"],
            "run": case["run"],
            "language": case["language"],
            "buggy_outcome": case["buggy_outcome"],
            "fixed_outcome": case["fixed_outcome"],
            "lowering": lowering,
            "corrected_validation_status": corrected,
            "correction_note": correction,
            **signals,
        })
    apply_solver_evidence_correction(rows)
    fixture_digest = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    return {
        "schema": SCHEMA,
        "fixture_sha256": fixture_digest,
        "solver": solver,
        "mumei_bin_present": bool(mumei_bin and Path(mumei_bin).exists()),
        "rows": rows,
    }


_WORST = {"valid": 0, "warning": 1, "unknown": 2, "not_checkable": 3, "invalid": 4}


def apply_solver_evidence_correction(rows: list[dict]) -> None:
    """Rewrite solver-basis check statuses to not_checkable whenever the
    rendered artifact never reached a proof attempt (spec_lowering_failed,
    input_error/unparseable render, render failure, capability-limited
    unverifiable). Pipeline solver readings there are evidence-parsing
    artifacts (finding F1), not independent evidence. Deterministic
    text-level heuristic readings are unchanged — they are reproducible
    regardless of solver reachability. unknown (inconclusive) and
    not_checkable (check not performable) stay distinct. Mutates rows in
    place; never mutates the fixture or any benchmark artifact."""
    for row in rows:
        lowering = row.get("lowering")
        corrected_checks = {}
        for name, check in (row.get("per_check") or {}).items():
            corrected = dict(check)
            if corrected.get("basis") == "solver" and lowering != "reached":
                corrected["status"] = "not_checkable"
                corrected["correction"] = (
                    f"no proof attempt reached ({lowering}); pipeline solver "
                    "readings are not independent evidence"
                )
            corrected_checks[name] = corrected
        row["corrected_per_check"] = corrected_checks
        row["solver_evidence_independent"] = lowering == "reached"
        statuses = [c["status"] for c in corrected_checks.values() if c.get("status")]
        if statuses:
            row["corrected_validation_status"] = max(statuses, key=lambda s: _WORST.get(s, 5))


def tabulate(report: dict) -> dict:
    """Cross-tabulate validation signals against verbatim outcome labels."""
    rows = report.get("rows") or []
    def bucket(row):
        if row["buggy_outcome"] == "proven":
            return "false_acceptance"
        if row["buggy_outcome"] == "refuted" and row["fixed_outcome"] == "proven":
            return "both_right"
        if row["fixed_outcome"] == "refuted":
            return "false_positive"
        return "other"
    tables: dict[str, dict] = {}
    for label in ("false_acceptance", "both_right", "false_positive", "other"):
        group = [r for r in rows if bucket(r) == label]
        by_status: dict[str, int] = {}
        solver_flagged = 0
        det_flagged = 0
        reached_n = 0
        for r in group:
            s = r.get("corrected_validation_status") or r.get("validation_status") or "missing"
            by_status[s] = by_status.get(s, 0) + 1
            checks = r.get("corrected_per_check") or r.get("per_check") or {}
            if any(c.get("basis") == "solver" and c.get("status") in ("invalid", "warning") for c in checks.values()):
                solver_flagged += 1
            if any(c.get("basis") == "deterministic" and c.get("status") in ("invalid", "warning") for c in checks.values()):
                det_flagged += 1
            if r.get("solver_evidence_independent"):
                reached_n += 1
        tables[label] = {
            "count": len(group),
            "by_validation_status": by_status,
            "solver_evidence_independent": reached_n,
            "flagged_by_solver_checks": solver_flagged,
            "flagged_by_deterministic_heuristics": det_flagged,
        }
    return tables


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("spec_validation_false_acceptance_report.json")
    report = measure()
    apply_solver_evidence_correction(report.get("rows") or [])
    report["tables"] = tabulate(report)
    out.write_text(json.dumps(report, indent=1))
    print(f"report written to {out}")
    for label, t in report["tables"].items():
        print(f"{label}: n={t['count']} solver-flagged={t['flagged_by_solver_checks']} det-flagged={t['flagged_by_deterministic_heuristics']} statuses={t['by_validation_status']}")


if __name__ == "__main__":
    main()

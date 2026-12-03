"""#1594 deterministic multi-round fixture measurement — negative-test-heavy suite."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.run_multi_round_fixture_measurement import (
    FixtureRoundProvider,
    run_measurement,
    validate_fixture,
)

RESOLVING = {"candidates": [{"kind": "resolve_vacuity"}]}


def _row(row_id="r1", initial_burden=5, attempts=None, initial_terminal="no_progress", initial_candidates=None):
    return {
        "id": row_id,
        "initial_draft": f"draft-v0-{row_id}",
        "initial_validation": {
            "candidates": initial_candidates if initial_candidates is not None else {"candidates": list(RESOLVING["candidates"])},
            "terminal_state": initial_terminal,
            "burden": initial_burden,
        },
        "attempts": attempts if attempts is not None else [],
    }


def _attempt(draft_text, terminal="no_progress", candidates=None, burden=None, generation_outcome="bytes_obtained", validation_outcome="validation_completed"):
    gen = {"generation_outcome": generation_outcome}
    if generation_outcome == "bytes_obtained":
        gen["draft_text"] = draft_text
    val = {"validation_outcome": validation_outcome}
    if validation_outcome == "validation_completed":
        val["terminal_state"] = terminal
        val["candidates"] = candidates if candidates is not None else {"candidates": list(RESOLVING["candidates"])}
        if burden is not None:
            val["burden"] = burden
    return {"generation": gen, "validation": val}


def _fixture(rows):
    return json.dumps({"schema": "mumei-agent.multi-round-fixture/v1", "rows": rows}).encode()


def _run(tmp_path: Path, fixture_bytes: bytes):
    return run_measurement(fixture_bytes=fixture_bytes, output_dir=tmp_path, created_at="2026-01-01T00:00:00Z")


class TestFixtureValidation:
    def test_valid_fixture_passes(self):
        assert validate_fixture(json.loads(_fixture([_row()]))) == []

    def test_schema_mismatch_rejected(self):
        bad = {"schema": "wrong", "rows": [_row()]}
        assert validate_fixture(bad)

    def test_duplicate_row_ids_rejected(self):
        problems = validate_fixture(json.loads(_fixture([_row("x"), _row("x")])))
        assert any("duplicate" in p for p in problems)

    def test_unknown_terminal_state_rejected(self):
        problems = validate_fixture(json.loads(_fixture([_row(initial_terminal="bogus")])))
        assert any("canonical vocabulary" in p for p in problems)

    def test_unknown_generation_outcome_rejected(self):
        row = _row(attempts=[{"generation": {"generation_outcome": "invented"}, "validation": {"validation_outcome": "backend_failure"}}])
        assert validate_fixture(json.loads(_fixture([row])))

    def test_bytes_obtained_without_text_rejected(self):
        row = _row(attempts=[{"generation": {"generation_outcome": "bytes_obtained"}, "validation": {"validation_outcome": "backend_failure"}}])
        assert validate_fixture(json.loads(_fixture([row])))

    def test_negative_burden_rejected(self):
        problems = validate_fixture(json.loads(_fixture([_row(initial_burden=-1)])))
        assert any("burden" in p for p in problems)

    def test_bool_burden_rejected(self):
        problems = validate_fixture(json.loads(_fixture([_row(initial_burden=True)])))
        assert any("burden" in p for p in problems)

    def test_missing_initial_validation_rejected(self):
        row = _row()
        del row["initial_validation"]
        assert validate_fixture(json.loads(_fixture([row])))

    def test_malformed_initial_candidates_rejected(self):
        """parent repro: candidates='bad' crashed inside iteration_justified —
        malformed candidates shapes are machine input to admission and must be
        rejected pre-measurement, never crash or read as absence."""
        row = _row(initial_candidates="bad")
        problems = validate_fixture(json.loads(_fixture([row])))
        assert any("candidates" in prob for prob in problems)

    def test_candidates_inner_list_enforced(self):
        row = _row(initial_candidates={"candidates": "not-a-list"})
        assert validate_fixture(json.loads(_fixture([row])))
        row2 = _row(initial_candidates={"candidates": [{"kind": 42}]})
        assert validate_fixture(json.loads(_fixture([row2])))
        row3 = _row(initial_candidates={"candidates": ["just-a-string"]})
        assert validate_fixture(json.loads(_fixture([row3])))
        # valid shapes still pass
        assert validate_fixture(json.loads(_fixture([_row(initial_candidates=None)]))) == []
        assert validate_fixture(json.loads(_fixture([_row()]))) == []

    def test_attempt_candidates_shape_rejected(self):
        att = _attempt("draft-v1-r1", terminal="no_progress", burden=3)
        att["validation"]["candidates"] = "bad"
        problems = validate_fixture(json.loads(_fixture([_row(attempts=[att])])))
        assert any("candidates" in prob for prob in problems)

    def test_validation_completed_without_terminal_state_rejected(self):
        """parent repro: terminal_state missing read as terminal_state_final —
        malformed input must never present as a semantic stop."""
        att = {"generation": {"generation_outcome": "bytes_obtained", "draft_text": "x"},
               "validation": {"validation_outcome": "validation_completed", "candidates": {"candidates": []}}}
        problems = validate_fixture(json.loads(_fixture([_row(attempts=[att])])))
        assert any("terminal_state" in prob for prob in problems)

    def test_parent_repro_end_to_end_not_established(self, tmp_path):
        """the exact parent repro now fails closed pre-measurement instead of crashing."""
        row = _row(initial_candidates="bad")
        report = _run(tmp_path, _fixture([row]))
        assert report["overall"] == "not_established"
        assert report.get("fixture_problems")


class TestMeasurementExecution:
    def test_clean_terminal_series_measured(self, tmp_path):
        attempts = [_attempt("draft-v1-r1", terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=12)]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        assert report["overall"] == "measured"
        series = report["rows"][0]["series"]
        assert series["stop_reason"] == "terminal_state_final"
        assert series["series_validation_problems"] == []
        assert series["versions"] == 2

    def test_stale_evidence_admission_stops(self, tmp_path):
        """admission requires fresh contradiction/vacuity evidence — a clean
        draft (no candidates) must end the series, never iterate further."""
        attempts = [
            _attempt("draft-v1-r1", terminal="no_progress", candidates={"candidates": []}, burden=8),
            _attempt("draft-v2-r1", terminal="no_progress", candidates={"candidates": []}, burden=9),
        ]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["stop_reason"] == "admission_not_justified"
        assert series["versions"] == 2  # v2 attempt never consumed — iteration stopped

    def test_stationary_no_progress_stops(self, tmp_path):
        """fixpoint: output digest == input digest under no_progress is stationary."""
        v0 = "draft-v0-r1"
        attempts = [_attempt(v0, terminal="no_progress", burden=6)]  # identical bytes to v0
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["stop_reason"] == "no_progress_stationary"

    def test_no_progress_cap(self, tmp_path):
        attempts = [
            _attempt("draft-v1-r1", terminal="no_progress", burden=6),
            _attempt("draft-v2-r1", terminal="no_progress", burden=7),
        ]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["stop_reason"] == "no_progress_cap"

    def test_loop_bound_exhausted_is_negative_result(self, tmp_path):
        attempts = [_attempt(f"draft-v{i}-r1", terminal="no_progress", burden=5 + i) for i in range(1, 4)]
        # max_no_progress_rounds default 2 — use differing candidates to stay admitted;
        # instead assert cap semantics reached before exhaustion here
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["stop_reason"] in {"no_progress_cap", "loop_bound_exhausted"}
        kinds = [n["kind"] for n in report["negative_results"]]
        assert "bound_or_cap_stop" in kinds

    def test_infrastructure_failure_partitioned(self, tmp_path):
        """backend failures are infrastructure, never semantic measurement."""
        attempts = [
            {"generation": {"generation_outcome": "backend_failure"}, "validation": {"validation_outcome": "backend_failure"}},
            {"generation": {"generation_outcome": "backend_failure"}, "validation": {"validation_outcome": "backend_failure"}},
        ]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["stop_reason"] == "backend_failure_cap"
        assert series["accounting"]["infrastructure"].get("backend_failure") == 2
        assert not series["accounting"]["semantic"]

    def test_malformed_output_infrastructure_not_semantic(self, tmp_path):
        attempts = [
            {"generation": {"generation_outcome": "malformed_or_schema_invalid_output"}, "validation": {"validation_outcome": "backend_failure"}},
        ]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["accounting"]["infrastructure"].get("malformed_or_schema_invalid_output") == 1
        assert not series["accounting"]["semantic"]

    def test_fixture_exhaustion_visible(self, tmp_path):
        """fixture exhaustion ends generation_not_available — never silent padding."""
        attempts = [_attempt("draft-v1-r1", terminal="no_progress", burden=6)]
        # no_progress count 1 < cap 2, so the loop wants another round but fixture is empty
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["stop_reason"] == "generation_not_available"
        assert any(n["kind"] == "fixture_exhausted" for n in report["negative_results"])


class TestDraftPersistenceAndBurden:
    def test_committed_drafts_persisted_digest_bound(self, tmp_path):
        attempts = [_attempt("draft-v1-r1", terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=12)]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        refs = series["committed_draft_refs"]
        assert len(refs) == 2  # v0 + v1
        for entry in refs:
            data = (tmp_path / entry["ref"]["path"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == entry["ref"]["sha256"]

    def test_no_artifact_overwrite_distinct_digests(self, tmp_path):
        """two rows with distinct draft digests never collide on disk."""
        rows = [
            _row("r1", attempts=[_attempt("draft-v1-r1", terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=3)]),
            _row("r2", attempts=[_attempt("draft-v1-r2", terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=4)]),
        ]
        report = _run(tmp_path, _fixture(rows))
        paths = []
        for row_entry in report["rows"]:
            for ref_entry in row_entry["series"]["committed_draft_refs"]:
                paths.append(ref_entry["ref"]["path"])
        assert len(paths) == len(set(paths))

    def test_burden_absence_not_zero(self, tmp_path):
        """drafts whose text is not replacement-draft/v1 JSON resolve honestly —
        resolution failure is not_established, never zero burden."""
        attempts = [_attempt("draft-v1-r1", terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=12)]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        burden = report["reviewer_burden"]
        # plain-text drafts are not schema-conforming replacement-draft artifacts —
        # resolution must fail closed, and zero resolution must never read as established
        denom = burden.get("denominator", {})
        assert denom.get("drafts_resolved", 0) == 0
        assert burden["status"] == "not_established"
        # per-component load sums count only resolved+established drafts — with zero
        # resolution every component total is genuinely zero and the not_established
        # status is what prevents reading that as measured absence of burden
        assert all(v == 0 for v in (burden.get("total_load") or {}).values())

    def test_sparse_burden_coverage_machine_readable(self, tmp_path):
        """sparse burden (missing numeric for some versions) must surface as
        partial coverage — never as a complete monotone series."""
        attempts = [
            _attempt("draft-v1-r1", terminal="no_progress", burden=None),
            _attempt("draft-v2-r1", terminal="no_progress", burden=30),
        ]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        series = report["rows"][0]["series"]
        assert series["burden_established"] is False
        coverage = series["burden_coverage"]
        assert coverage["missing_versions"]
        assert coverage["partial"] or coverage["covered_versions"] < coverage["total_versions"]

    def test_burden_series_schema_draft_threading(self, tmp_path):
        """a schema-conforming draft text threads into burden components."""
        draft_v1 = json.dumps({
            "schema": "mumei-agent.replacement-draft/v1",
            "requires": ["x > 0"], "ensures": ["result >= 0"],
            "rationale": "because domain",
            "terminal_state": "draft_candidate_for_review",
        })
        attempts = [_attempt(draft_v1, terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=5)]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        burden = report["reviewer_burden"]
        denom = burden.get("denominator", {})
        assert denom.get("drafts_resolved", 0) >= 1
        comp = burden["components"]["rationale_review"]
        assert comp["drafts_established"] >= 1
        assert comp["load"] >= 1


class TestReportHonesty:
    def test_input_digest_pinning(self, tmp_path):
        fixture_bytes = _fixture([_row()])
        report = _run(tmp_path, fixture_bytes)
        assert report["input_digests"]["fixture_sha256"] == hashlib.sha256(fixture_bytes).hexdigest()

    def test_malformed_fixture_bytes_not_established(self, tmp_path):
        report = _run(tmp_path, b"not json{{{")
        assert report["overall"] == "not_established"

    def test_invalid_fixture_not_established(self, tmp_path):
        report = _run(tmp_path, json.dumps({"schema": "wrong"}).encode())
        assert report["overall"] == "not_established"
        assert report.get("fixture_problems")

    def test_forbidden_claims_absent(self, tmp_path):
        attempts = [_attempt("draft-v1-r1", terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=3)]
        report = _run(tmp_path, _fixture([_row(attempts=attempts)]))
        blob = json.dumps(report).lower()
        assert '"approved": true' not in blob
        assert '"correct": true' not in blob
        assert "defect-free" not in blob
        assert '"adopted": true' not in blob
        assert report["interpretation_ceiling"]

    def test_additive_evidence_absence_honest(self, tmp_path):
        report = _run(tmp_path, _fixture([_row()]))
        applicability = report["additive_evidence_applicability"]
        assert "not_applicable" in applicability["escape_evidence"]
        assert "not_applicable" in applicability["witness_evidence"]

    def test_provider_is_deterministic_replay(self):
        attempts = [_attempt("x", burden=1), _attempt("y", burden=2)]
        p1 = FixtureRoundProvider(attempts)
        p2 = FixtureRoundProvider(attempts)
        for i in range(2):
            assert p1.generate(version_index=i, parent_draft="p") == p2.generate(version_index=i, parent_draft="p")


class TestCli:
    def test_cli_end_to_end(self, tmp_path):
        attempts = [_attempt("draft-v1-r1", terminal="draft_candidate_for_review", candidates={"candidates": []}, burden=3)]
        fixture_path = tmp_path / "fixture.json"
        fixture_path.write_bytes(_fixture([_row(attempts=attempts)]))
        out_dir = tmp_path / "out"
        result = subprocess.run(
            [sys.executable, "scripts/run_multi_round_fixture_measurement.py",
             "--fixture", str(fixture_path), "--output-dir", str(out_dir)],
            capture_output=True, text=True, cwd=REPO,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads((out_dir / "report.json").read_bytes())
        assert report["overall"] == "measured"

    def test_cli_invalid_fixture_exit_nonzero(self, tmp_path):
        fixture_path = tmp_path / "fixture.json"
        fixture_path.write_bytes(b"garbage")
        result = subprocess.run(
            [sys.executable, "scripts/run_multi_round_fixture_measurement.py",
             "--fixture", str(fixture_path), "--output-dir", str(tmp_path / "out")],
            capture_output=True, text=True, cwd=REPO,
        )
        assert result.returncode == 1

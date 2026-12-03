"""#1552 pre-registered offline measurement — harness tests. These tests
never run the solver or the network; measurement logic is exercised on
synthetic validation artifacts."""

import hashlib
import json
from pathlib import Path

from scripts.measure_draft_refinement_loop import (
    LOOP_CONFIG,
    SCHEMA,
    compare_baseline,
    loop_signals,
    tabulate,
)


def _validation(contradiction: bool = False, clean: bool = False) -> dict:
    status = "invalid" if contradiction else ("valid" if clean else "unknown")
    return {
        "schema": "mumei-agent.spec-validation/v1",
        "atoms": [{
            "atom": "f",
            "status": status,
            "checks": {
                "precondition_satisfiability": {"status": "invalid" if contradiction else "not_checkable", "basis": "solver", "findings": ["unsat"] if contradiction else []},
            },
        }],
    }


class TestLoopSignals:
    def test_contradiction_yields_candidate_and_terminal(self) -> None:
        signals = loop_signals(_validation(contradiction=True), "invalid")
        assert "resolve_contradiction" in signals["candidate_kinds"]
        assert signals["contradiction_or_vacuity_candidates"] == 1
        assert signals["iterations"] == 0  # replacement never fabricated
        assert signals["draft_versions"] == 1

    def test_no_solver_is_solver_limitation_not_invention(self) -> None:
        validation = {
            "schema": "mumei-agent.spec-validation/v1",
            "atoms": [{"atom": "f", "status": "unknown", "checks": {"precondition_satisfiability": {"status": "not_checkable", "basis": "solver", "findings": []}}}],
        }
        signals = loop_signals(validation, "unknown")
        assert signals["solver_limitation_candidates"] == 1
        assert signals["contradiction_or_vacuity_candidates"] == 0


class TestTabulateHonesty:
    def _row(self, id="c1", run=1, buggy="refuted", fixed="proven", terminal="draft_candidate_for_review", cvc=0, defect=None):
        row = {
            "id": id, "run": run, "buggy_outcome": buggy, "fixed_outcome": fixed,
            "terminal_state": terminal, "contradiction_or_vacuity_candidates": cvc,
            "candidate_count": cvc, "human_decision_items": 0, "lowering": "reached",
            "weak_clause_checks": [], "iterations": 0, "draft_versions": 1, "changed_clauses": 0,
        }
        if defect:
            row["harness_defect"] = defect
        return row

    def test_false_acceptance_detection(self) -> None:
        rows = [
            self._row(id="fa-case", run=1, buggy="proven", terminal="no_progress", cvc=1),
            # a correct-behavior row must exist for the same case — otherwise
            # discrimination is unprovable and the case is honestly excluded
            self._row(id="fa-case", run=2, buggy="refuted", fixed="proven"),
            self._row(id="good-case", buggy="refuted", fixed="proven"),
        ]
        tables = tabulate({"rows": rows})
        assert tables["false_acceptances_in_benchmark"] == 1
        assert tables["false_acceptances_routed_to_review"] == 1
        assert tables["correct_behavior_routed_to_review_count"] == 0
        assert "category errors" in tables["routing_is_not_detection"]
        assert tables["discriminatory_routing_case_count"] == 1
        assert "NOT the benchmark" in tables["discriminatory_routing_definition"]

    def test_correct_behavior_routing_counted_not_hidden(self) -> None:
        rows = [self._row(id="fp", buggy="refuted", fixed="proven", terminal="no_progress", cvc=1)]
        tables = tabulate({"rows": rows})
        assert tables["correct_behavior_routed_to_review_count"] == 1
        assert "fp" in tables["correct_behavior_routed_to_review_cases"]
        # negative results stay visible — honesty notes are pinned
        assert any("negative results" in n for n in tables["honesty_notes"])

    def test_harness_defects_separated(self) -> None:
        rows = [self._row(defect="measurement_error: Boom"), self._row()]
        tables = tabulate({"rows": rows})
        assert tables["harness_defect_count"] == 1
        assert tables["harness_defects"][0]["defect"].startswith("measurement_error")

    def test_reviewer_burden_and_iterations_honest(self) -> None:
        tables = tabulate({"rows": [self._row()]})
        assert tables["iteration_counts"]["max"] == 0
        assert tables["reviewer_burden"]["changed_clauses"] == 0
        assert tables["reviewer_burden"]["draft_versions_per_case"] == 1


class TestBaselineComparison:
    def test_deltas_evidence_not_gates(self) -> None:
        current = {"false_acceptances_routed_to_review": 3, "correct_behavior_routed_to_review_count": 2, "sample_size": 10}
        baseline = {"schema": "x", "false_acceptances_routed_to_review": 1, "correct_behavior_routed_to_review_count": 2, "sample_size": 10}
        comparison = compare_baseline(current, baseline)
        assert comparison["deltas"]["false_acceptances_routed_to_review"]["delta"] == 2
        assert comparison["deltas"]["correct_behavior_routed_to_review_count"]["delta"] == 0


class TestPinningAndBoundaries:
    def test_fixture_digest_stable_and_unmutated(self) -> None:
        from scripts.measure_spec_validation_false_acceptance import FIXTURE
        before = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
        # reading/reporting must never mutate the fixture
        from scripts.measure_spec_validation_false_acceptance import load_fixture
        load_fixture()
        after = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
        assert before == after

    def test_loop_config_has_no_tunables(self) -> None:
        # measurement-time tunables would be acceptance-rate chasing surface
        assert "prompt" not in json.dumps(LOOP_CONFIG).lower()
        assert LOOP_CONFIG["iteration_bound"] == 3
        assert "never fabricated" in LOOP_CONFIG["measurement_mode"]

    def test_no_secret_or_network_surface(self) -> None:
        source = Path("scripts/measure_draft_refinement_loop.py").read_text()
        assert "LLM_API_KEY" not in source
        assert "urlopen" not in source and "requests." not in source
        assert "OPENAI_API_KEY" not in source

    def test_schema_pinned(self) -> None:
        assert SCHEMA == "mumei-agent.draft-refinement-loop-measurement/v1"

    def test_small_measurement_run_shape(self, tmp_path: Path) -> None:
        """Offline smoke: solver-off measurement runs end-to-end without
        network, records honest not_checkable/solver-limitation evidence,
        and binds the fixture digest."""
        from scripts.measure_draft_refinement_loop import measure
        report = measure(solver=False, mumei_bin=None, limit=3, workers=1)
        assert report["schema"] == SCHEMA
        assert len(report["rows"]) == 3
        assert report["fixture_sha256"]
        assert report["fixture_mutation_check"] == "fixture unmodified"
        assert report["backend_identity"]["llm_backend_used"] is False
        # no-solver honesty: contradiction detection needs solver evidence;
        # candidates must be solver-limitation, not invention
        for row in report["rows"]:
            assert row.get("iterations") == 0
        tables = tabulate(report)
        assert tables["sample_size"] == 3
        assert "terminal_state_distribution" in tables


class TestDiscriminatoryRoutingDefinition:
    def _row(self, id, run, buggy, fixed, terminal, cvc):
        return {
            "id": id, "run": run, "buggy_outcome": buggy, "fixed_outcome": fixed,
            "terminal_state": terminal, "contradiction_or_vacuity_candidates": cvc,
            "candidate_count": cvc, "human_decision_items": 0, "lowering": "reached",
            "weak_clause_checks": [], "iterations": 0, "draft_versions": 1, "changed_clauses": 0,
        }

    def test_cases_without_correct_rows_excluded(self) -> None:
        """A case whose FA rows are routed but which has NO correct-behavior
        rows at all is not discriminatory — routing nothing there proves nothing."""
        rows = [
            # fa-only case: buggy proven in all runs — no correct rows exist
            self._row("fa-only", 1, "proven", "inconclusive", "no_progress", 1),
            self._row("fa-only", 2, "proven", "inconclusive", "no_progress", 1),
        ]
        tables = tabulate({"rows": rows})
        assert tables["discriminatory_routing_case_count"] == 0
        assert "fa-only" not in tables["discriminatory_routing_cases"]

    def test_correct_rows_routed_disqualifies(self) -> None:
        rows = [
            self._row("c", 1, "proven", "refuted", "no_progress", 1),   # FA row routed
            self._row("c", 2, "refuted", "proven", "no_progress", 1),   # correct row ALSO routed
        ]
        tables = tabulate({"rows": rows})
        assert tables["discriminatory_routing_case_count"] == 0

    def test_clean_discrimination_counted(self) -> None:
        rows = [
            self._row("c", 1, "proven", "refuted", "no_progress", 1),       # FA row routed
            self._row("c", 2, "refuted", "proven", "draft_candidate_for_review", 0),  # correct row not routed
        ]
        tables = tabulate({"rows": rows})
        assert tables["discriminatory_routing_case_count"] == 1
        assert "c" in tables["discriminatory_routing_cases"]

    def test_not_benchmark_both_right(self) -> None:
        """A case CAN be benchmark both-right-labeled per-row yet the metric
        is case-level discriminatory routing — different concept, pinned in
        the machine-readable definition."""
        tables = tabulate({"rows": []})
        assert "NOT the benchmark" in tables["discriminatory_routing_definition"]
        assert "both-right" in tables["discriminatory_routing_definition"]


def test_analysis_doc_uses_corrected_vocabulary() -> None:
    """Regression: the headline table must never reintroduce the superseded
    rejection/detection framing — the most-read surface stays honest."""
    doc = (Path(__file__).parent.parent / "docs" / "analysis" / "2026-12-03-draft-refinement-loop-measurement.md").read_text()
    headline = doc.split("## Comparison")[0]
    assert "draft rejection rate" not in headline
    assert "both-right cases |" not in headline
    assert "flagged by loop terminal/candidate evidence" not in headline
    assert "false positives (correct-behavior rows flagged)" not in headline
    assert "routed-to-review rate" in headline
    assert "discriminatory routing cases" in headline
    assert "| **0** |" in headline or "discriminatory routing cases (strict case-level definition) | **0**" in headline

"""#1561 follow-up slice: measurement aggregation semantics — deterministic, no network."""

import json
from pathlib import Path

from scripts.aggregate_replacement_measurement import AGGREGATION_SCHEMA, HONESTY_BOUNDARY, aggregate_rows


def _row(case_id, *, fa=False, correct=False, routed=False, **extra):
    row = {
        "id": case_id,
        "run": 1,
        "is_false_acceptance": fa,
        "is_correct_behavior": correct,
        "routed_to_review": routed,
        "iterations": 0,
        "replacement_outcome": "not_attempted",
        "validation_transitions": None,
    }
    row.update(extra)
    return row


class TestStrictDiscriminatoryDefinition:
    def test_verbatim_1558_definition(self) -> None:
        rows = [
            # case_a: FA routed + correct exists + correct NOT routed -> discriminatory
            _row("case_a", fa=True, routed=True),
            _row("case_a", correct=True, routed=False),
            # case_b: FA routed but correct ALSO routed -> disqualified
            _row("case_b", fa=True, routed=True),
            _row("case_b", correct=True, routed=True),
            # case_c: FA routed but NO correct rows exist -> excluded entirely
            _row("case_c", fa=True, routed=True),
        ]
        agg = aggregate_rows(rows)
        assert agg["discriminatory_routing_cases"] == 1
        assert agg["discriminatory_routing_case_ids"] == ["case_a"]
        assert "cases without correct-behavior rows are excluded" in agg["discriminatory_definition"]

    def test_no_fa_routed_no_discriminatory(self) -> None:
        rows = [
            _row("case_a", fa=True, routed=False),
            _row("case_a", correct=True, routed=False),
        ]
        assert aggregate_rows(rows)["discriminatory_routing_cases"] == 0


class TestRoutedCounts:
    def test_fa_and_correct_counts_separated(self) -> None:
        rows = [
            _row("a", fa=True, routed=True),
            _row("a", fa=True, routed=False),
            _row("a", correct=True, routed=True),
            _row("a", correct=True, routed=False),
        ]
        agg = aggregate_rows(rows)
        assert agg["false_acceptance_rows"] == {"routed_to_review": 1, "total": 2}
        assert agg["correct_behavior_rows"] == {"routed_to_review": 1, "total": 2}


class TestBackendMalformedSeparation:
    def test_outcomes_separated_from_semantics(self) -> None:
        rows = [
            _row("a", replacement_outcome="malformed_replacement_output"),
            _row("b", replacement_outcome="backend_no_output"),
            _row("c", replacement_outcome="validated", iterations=1),
        ]
        agg = aggregate_rows(rows)
        sep = agg["backend_failures_and_malformed_separated"]
        assert sep["malformed_replacement_output"] == 1
        assert sep["backend_no_output"] == 1
        assert "never conflated" in sep["note"]
        assert agg["iterations_total"] == 1


class TestTerminalAndReachability:
    def test_terminal_distribution(self) -> None:
        rows = [
            _row("a", terminal_state="no_progress"),
            _row("b", terminal_state="no_progress"),
            _row("c", terminal_state="input_not_established"),
        ]
        agg = aggregate_rows(rows)
        assert agg["terminal_state_distribution"]["no_progress"] == 2
        assert agg["terminal_state_distribution"]["input_not_established"] == 1

    def test_missing_terminal_is_not_measured_not_imputed(self) -> None:
        agg = aggregate_rows([_row("a")])
        assert agg["terminal_state_distribution"]["not_measured_in_this_slice"] == 1

    def test_proof_attempt_reachability(self) -> None:
        rows = [
            _row("a", proof_attempt_reached=True),
            _row("b", proof_attempt_reached=False),
            _row("c"),
        ]
        agg = aggregate_rows(rows)
        assert agg["proof_attempt_reachability"] == {"reached": 1, "not_reached": 1, "not_applicable": 1}


class TestValidationTransitions:
    def test_transitions_aggregated(self) -> None:
        rows = [
            _row("a", iterations=1, replacement_outcome="validated",
                 validation_transitions={"before": "invalid", "after": "valid"}),
            _row("b"),
        ]
        agg = aggregate_rows(rows)
        assert agg["validation_transitions_count"] == 1
        assert agg["validation_transitions"][0]["before"] == "invalid"


class TestFailClosed:
    def test_missing_base_fields_excluded_not_imputed(self) -> None:
        rows = [
            {"id": "a", "run": 1},  # missing routing/fa/correct fields
            _row("b", fa=True, routed=True),
            _row("b", correct=True, routed=False),
        ]
        agg = aggregate_rows(rows)
        assert agg["malformed_input_rows"] == 1
        assert agg["overall"] == "partially_not_established"
        # discriminatory count is not_established when malformed rows exist —
        # dropped rows could hide correct-behavior rows and manufacture
        # discrimination out of malformed input
        assert agg["discriminatory_routing_cases"] is None
        assert "not_established" in agg["discriminatory_routing_cases_note"]

    def test_non_list_input_not_established(self) -> None:
        agg = aggregate_rows({"not": "a list"})
        assert agg["overall"] == "not_established"

    def test_missing_measurement_fields_outcome_not_established(self) -> None:
        row = _row("a")
        del row["replacement_outcome"]
        agg = aggregate_rows([row])
        assert agg["replacement_outcome_distribution"]["input_not_established"] == 1


class TestReviewerBurden:
    def test_burden_never_invented(self) -> None:
        agg = aggregate_rows([_row("a")])
        assert agg["reviewer_burden"]["resolvable"] is False
        assert "never invented" in agg["reviewer_burden"]["note"]


class TestHonestyBoundary:
    def test_vocabulary_never_detection_or_rejection(self) -> None:
        agg = aggregate_rows([_row("a", fa=True, routed=True)])
        assert agg["honesty_boundary"] == HONESTY_BOUNDARY
        assert "not detection" in agg["honesty_boundary"]
        assert agg["schema"] == AGGREGATION_SCHEMA
        # forbidden vocabulary absent outside the boundary text
        blob = json.dumps(agg).replace(HONESTY_BOUNDARY, "").lower()
        for forbidden in ("defect_rejection", "detection_rate", "approved", "adoption"):
            assert forbidden not in blob

    def test_overall_note_disclaims_effectiveness(self) -> None:
        agg = aggregate_rows([_row("a")])
        assert "says nothing" in agg["overall_note"]

    def test_no_network_surface(self) -> None:
        import socket
        original = socket.socket.connect
        socket.socket.connect = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network attempted"))
        try:
            aggregate_rows([_row("a")])
        finally:
            socket.socket.connect = original


class TestCliAggregationIntegration:
    def test_cli_report_carries_aggregation(self, tmp_path: Path) -> None:
        import hashlib
        import subprocess
        import sys
        from scripts.measure_replacement_iteration import build_config

        rows_content = json.dumps([{
            "id": "c1", "run": 1, "iteration_justified": False,
            "is_false_acceptance": True, "is_correct_behavior": False,
            "routed_to_review": True,
        }])
        config = build_config(
            backend_kind="none",
            benchmark_fixture_sha256=hashlib.sha256(b"bench").hexdigest(),
            rows_sha256=hashlib.sha256(rows_content.encode()).hexdigest(),
            created_at="now",
        )
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config))
        rows_path = tmp_path / "rows.json"
        rows_path.write_text(rows_content)
        bench_path = tmp_path / "bench.json"
        bench_path.write_bytes(b"bench")
        out_path = tmp_path / "out.json"
        result = subprocess.run(
            [sys.executable, "scripts/measure_replacement_iteration.py",
             "--config", str(config_path), "--rows", str(rows_path),
             "--benchmark-fixture", str(bench_path), "--output", str(out_path)],
            capture_output=True, text=True, cwd=Path(__file__).parent.parent,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(out_path.read_text())
        assert report["aggregation"]["schema"] == AGGREGATION_SCHEMA
        assert report["aggregation"]["false_acceptance_rows"]["routed_to_review"] == 1
        assert "honesty_boundary" in report["aggregation"]


class TestShapeValidation:
    def test_type_confusion_rejected_not_coerced(self) -> None:
        # string "false" must never count as routed
        row = _row("a")
        row["routed_to_review"] = "false"
        agg = aggregate_rows([row])
        assert agg["malformed_input_rows"] == 1
        # string iterations must never crash aggregation
        row = _row("a")
        row["iterations"] = "1"
        agg = aggregate_rows([row])
        assert agg["malformed_input_rows"] == 1
        # bool is not an int run number
        row = _row("a")
        row["run"] = True
        assert aggregate_rows([row])["malformed_input_rows"] == 1
        # non-bool proof_attempt_reached
        row = _row("a")
        row["proof_attempt_reached"] = "yes"
        assert aggregate_rows([row])["malformed_input_rows"] == 1
        # negative iterations
        row = _row("a")
        row["iterations"] = -1
        assert aggregate_rows([row])["malformed_input_rows"] == 1
        # unknown outcome vocabulary
        row = _row("a")
        row["replacement_outcome"] = "it_passed_great"
        assert aggregate_rows([row])["malformed_input_rows"] == 1

    def test_valid_shapes_pass(self) -> None:
        row = _row("a", fa=True, routed=True, iterations=1,
                   replacement_outcome="validated", proof_attempt_reached=True,
                   terminal_state="no_progress",
                   validation_transitions={"before": "invalid", "after": "valid"})
        agg = aggregate_rows([row])
        assert agg["malformed_input_rows"] == 0

    def test_malformed_rows_cannot_manufacture_discrimination(self) -> None:
        """Blocking 2: dropping a malformed correct row must not create a
        discriminatory case that honest input would not have."""
        honest = [
            _row("case_a", fa=True, routed=True),
            _row("case_a", correct=True, routed=True),  # routed correct row disqualifies
        ]
        assert aggregate_rows(honest)["discriminatory_routing_cases"] == 0
        # now corrupt the correct row's shape — the count must vanish, not appear
        corrupted = [dict(honest[0]), dict(honest[1])]
        corrupted[1]["routed_to_review"] = "not-a-bool"
        agg = aggregate_rows(corrupted)
        assert agg["malformed_input_rows"] == 1
        assert agg["discriminatory_routing_cases"] is None  # never manufactured as 1

    def test_transition_identity_not_overwritable(self) -> None:
        row = _row("a", iterations=1, replacement_outcome="validated",
                   validation_transitions={"before": "invalid", "after": "valid", "id": "forged", "run": 99})
        agg = aggregate_rows([row])
        detail = agg["validation_transitions"][0]
        assert detail["id"] == "a"  # row identity authoritative, input keys cannot overwrite
        assert detail["run"] == 1
        assert detail["before"] == "invalid"

    def test_non_dict_transitions_no_crash(self) -> None:
        row = _row("a")
        row["validation_transitions"] = "not-a-dict"
        agg = aggregate_rows([row])
        assert agg["malformed_input_rows"] == 1  # shape-invalid, never crashes


class TestPartialMeasurementRows:
    def test_missing_outcome_positive_iterations_contribute_nothing(self) -> None:
        """Rows missing one measurement field are fail-open if half-adopted."""
        row = _row("a", iterations=3)
        del row["replacement_outcome"]
        agg = aggregate_rows([row])
        assert agg["iterations_total"] == 0  # never half-adopted
        assert agg["replacement_outcome_distribution"] == {"input_not_established": 1}
        assert agg["replacement_outcome_distribution"].get("validated", 0) == 0

    def test_missing_iterations_validated_contribute_nothing(self) -> None:
        row = _row("a", replacement_outcome="validated")
        del row["iterations"]
        agg = aggregate_rows([row])
        assert agg["iterations_total"] == 0
        assert agg["replacement_outcome_distribution"] == {"input_not_established": 1}

    def test_complete_rows_still_count(self) -> None:
        agg = aggregate_rows([_row("a", iterations=2, replacement_outcome="validated")])
        assert agg["iterations_total"] == 2
        assert agg["replacement_outcome_distribution"]["validated"] == 1

    def test_transitions_before_after_type_checked(self) -> None:
        row = _row("a", validation_transitions={"before": 42, "after": "valid"})
        assert aggregate_rows([row])["malformed_input_rows"] == 1
        row = _row("a", validation_transitions={"before": "invalid", "after": ["valid"]})
        assert aggregate_rows([row])["malformed_input_rows"] == 1

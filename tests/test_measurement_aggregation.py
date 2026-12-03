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
        """Without references, candidates components are not_established —
        never zero, never absent, never invented."""
        agg = aggregate_rows([_row("a")])
        burden = agg["reviewer_burden"]
        assert burden["components"]["candidates_v0"]["status"] == "not_established"
        assert burden["components"]["candidates_v1"]["status"] == "not_established"
        assert "candidate_count" not in burden["components"]["candidates_v0"]  # never invented as zero
        assert "component-level" in burden["note"]

    def test_transitions_review_not_established_without_validated_rows(self) -> None:
        """Zero validated rows is absence of evidence, never zero burden."""
        agg = aggregate_rows([_row("a")])
        comp = agg["reviewer_burden"]["components"]["validation_transitions_review"]
        assert comp["status"] == "not_established"
        assert "transitions_to_review" not in comp  # never invented as zero
        assert comp["validated_rows"] == 0

    def test_transitions_review_denominators_visible(self) -> None:
        """Validated rows expose with/without-transition denominators; only
        both-non-null transitions count as meaningful."""
        rows = [
            _row("a", replacement_outcome="validated", validation_transitions={"before": "warning", "after": "valid"}),
            _row("b", replacement_outcome="validated", validation_transitions={"before": None, "after": "valid"}),
            _row("c", replacement_outcome="validated", validation_transitions=None),
            _row("d", replacement_outcome="backend_no_output", validation_transitions={"before": "warning", "after": "valid"}),
        ]
        comp = aggregate_rows(rows)["reviewer_burden"]["components"]["validation_transitions_review"]
        assert comp["status"] == "established"
        assert comp["validated_rows"] == 3
        assert comp["rows_with_transitions"] == 1
        assert comp["transitions_to_review"] == 1
        assert comp["rows_without_transitions"] == 2
        # backend-failure row contributes to no count despite carrying transitions
        assert comp["validated_rows"] + 1 == 4

    def test_transitions_review_nonvacuous_zero_meaningful(self) -> None:
        """Validated rows whose transitions are all partial still report
        established with zero meaningful transitions — partial evidence is
        visible, never silent."""
        rows = [_row("a", replacement_outcome="validated", validation_transitions={"before": None, "after": None})]
        comp = aggregate_rows(rows)["reviewer_burden"]["components"]["validation_transitions_review"]
        assert comp["status"] == "established"
        assert comp["transitions_to_review"] == 0
        assert comp["rows_without_transitions"] == 1

    def test_all_components_enumerated(self) -> None:
        agg = aggregate_rows([_row("a")])
        for name in ("candidates_v0", "candidates_v1", "terminal_draft_versions", "validation_transitions_review", "loop_report_components"):
            assert name in agg["reviewer_burden"]["components"], name
        # out-of-scope components are explicit not_established, never absent
        assert agg["reviewer_burden"]["components"]["terminal_draft_versions"]["status"] == "not_established"
        assert agg["reviewer_burden"]["components"]["loop_report_components"]["status"] == "not_established"

    def test_backend_failure_rows_never_contribute_burden(self, tmp_path: Path) -> None:
        """Backend failure/malformed/not_attempted rows are separated — never
        candidate burden even when they carry refs."""
        import hashlib
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        artifact = {"schema": "mumei-agent.spec-refinement-candidates/v1", "created_at": "now", "candidates": []}
        # build a canonical artifact — need valid schema; use minimal valid shape
        ref_row = _row("a", replacement_outcome="malformed_replacement_output")
        ref_row["evidence_refs"] = {"v0_candidates": {"path": "c.json", "sha256": "0" * 64}}
        burden = resolve_reviewer_burden([ref_row], tmp_path)
        # malformed row excluded -> no refs -> not_established, never resolved from backend failure
        assert burden["components"]["candidates_v0"]["status"] == "not_established"


class TestHonestyBoundary:
    def test_vocabulary_never_detection_or_rejection(self) -> None:
        agg = aggregate_rows([_row("a", fa=True, routed=True)])
        assert agg["honesty_boundary"] == HONESTY_BOUNDARY
        assert "not detection" in agg["honesty_boundary"]
        assert agg["schema"] == AGGREGATION_SCHEMA
        # scan machine-countable evidence surfaces only — never the pinned
        # negating prose, which legitimately mentions these terms
        surfaces = json.dumps({
            "outcomes": agg["replacement_outcome_distribution"],
            "terminals": agg["terminal_state_distribution"],
            "ids": agg["discriminatory_routing_case_ids"],
            "fa": agg["false_acceptance_rows"],
            "correct": agg["correct_behavior_rows"],
            "reachability": agg["proof_attempt_reachability"],
        }).lower()
        for forbidden in ("approved", "adopted", "acceptance_rate", "defect_rejection", "detection_rate"):
            assert forbidden not in surfaces, forbidden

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


def _write_candidates(root: Path, name: str, kinds: list[str]) -> tuple[str, str]:
    """Write a canonical candidates artifact; returns (path, sha256)."""
    import hashlib
    candidates = [
        {
            "kind": k,
            "atom": "t",
            "clause": "ensures result >= 0" if k not in ("human_decision_required", "solver_limitation_no_candidate") else None,
            "rationale": "evidence-backed rationale",
            "approval": {"state": "unreviewed"},
            "evidence_refs": [{"path": "spec-validation-v1.json", "sha256": "0" * 64}],
        }
        for k in kinds
    ]
    doc = {"schema": "mumei-agent.spec-refinement-candidates/v1", "created_at": "now", "candidates": candidates}
    data = json.dumps(doc, sort_keys=True).encode()
    (root / name).write_bytes(data)
    return name, hashlib.sha256(data).hexdigest()


def _row_with_ref(case_id, key: str, path: str, sha: str, outcome: str = "validated") -> dict:
    row = _row(case_id, replacement_outcome=outcome, iterations=1)
    row["evidence_refs"] = {key: {"path": path, "sha256": sha}}
    return row


class TestBurdenResolution:
    def test_positive_resolution(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required", "resolve_vacuity", "resolve_contradiction"])
        row = _row_with_ref("a", "v0_candidates", path, sha)
        burden = resolve_reviewer_burden([row], tmp_path)
        comp = burden["components"]["candidates_v0"]
        assert comp["status"] == "established"
        assert comp["candidate_count"] == 3
        assert comp["human_decision_items"] == 1
        assert comp["unresolved_items"] == 2

    def test_stale_digest_unresolvable(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required"])
        row = _row_with_ref("a", "v0_candidates", path, "f" * 64)  # wrong digest
        comp = resolve_reviewer_burden([row], tmp_path)["components"]["candidates_v0"]
        assert comp["status"] == "unresolvable"
        assert "digest mismatch" in comp["reason"] or comp["failed_refs"] == 1

    def test_missing_artifact_unresolvable(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        row = _row_with_ref("a", "v0_candidates", "absent.json", "0" * 64)
        comp = resolve_reviewer_burden([row], tmp_path)["components"]["candidates_v0"]
        assert comp["status"] == "unresolvable"
        assert comp.get("candidate_count") is None  # never invented

    def test_malformed_artifact_unresolvable(self, tmp_path: Path) -> None:
        import hashlib
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        bad = b'{"schema": "wrong-schema", "candidates": "not-a-list"}'
        (tmp_path / "bad.json").write_bytes(bad)
        row = _row_with_ref("a", "v0_candidates", "bad.json", hashlib.sha256(bad).hexdigest())
        comp = resolve_reviewer_burden([row], tmp_path)["components"]["candidates_v0"]
        assert comp["status"] == "unresolvable"
        assert comp.get("candidate_count") is None

    def test_path_traversal_refused(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_candidates_ref
        for evil in ("../secret.json", "/etc/passwd", "a/../../b.json", "staging/x.json", "~/x.json"):
            comp = resolve_candidates_ref({"path": evil, "sha256": "0" * 64}, tmp_path)
            assert comp["status"] == "unresolvable"
            assert "unsafe" in comp["reason"], evil

    def test_malformed_sha_refused(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_candidates_ref
        comp = resolve_candidates_ref({"path": "c.json", "sha256": "ZZZZ"}, tmp_path)
        assert comp["status"] == "unresolvable"

    def test_partially_established_visible_to_consumers(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required"])
        row = _row_with_ref("a", "v0_candidates", path, sha)
        burden = resolve_reviewer_burden([row], tmp_path)
        # v0 established but v1/loop components not_established — partially established
        assert burden["components"]["candidates_v0"]["status"] == "established"
        assert burden["partially_established"] is True
        # partially established is never reported as resolvable (blocking 1)
        assert burden["resolvable"] is False
        assert burden["any_components_established"] is True
        # component-level state is the authority — not_established components explicit
        assert burden["components"]["candidates_v1"]["status"] == "not_established"

    def test_unresolvable_ref_marks_burden_not_fully_resolvable(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        row = _row_with_ref("a", "v0_candidates", "missing.json", "0" * 64)
        burden = resolve_reviewer_burden([row], tmp_path)
        assert burden["resolvable"] is False
        assert burden["components"]["candidates_v0"]["status"] == "unresolvable"

    def test_aggregation_integration_with_evidence_root(self, tmp_path: Path) -> None:
        path, sha = _write_candidates(tmp_path, "c.json", ["resolve_vacuity"])
        row = _row_with_ref("a", "v0_candidates", path, sha)
        agg = aggregate_rows([row], evidence_root=tmp_path)
        comp = agg["reviewer_burden"]["components"]["candidates_v0"]
        assert comp["status"] == "established"
        assert comp["unresolved_items"] == 1

    def test_resolution_no_network(self, tmp_path: Path) -> None:
        import socket
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        original = socket.socket.connect
        socket.socket.connect = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network attempted"))
        try:
            path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required"])
            resolve_reviewer_burden([_row_with_ref("a", "v0_candidates", path, sha)], tmp_path)
        finally:
            socket.socket.connect = original


class TestResolvableSemantics:
    def test_partial_burden_never_resolvable(self, tmp_path: Path) -> None:
        """Blocking 1: burden is resolvable only when every component is
        established — terminal/loop components are not_established in this
        slice, so resolvable is always False here."""
        path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required"])
        rows = [
            _row_with_ref("a", "v0_candidates", path, sha),
            _row_with_ref("a", "v1_candidates", path, sha),
        ]
        agg = aggregate_rows(rows, evidence_root=tmp_path)
        burden = agg["reviewer_burden"]
        # even with both candidates resolved, loop/terminal components are
        # not_established in this slice — never fully resolvable
        assert burden["resolvable"] is False
        assert burden["partially_established"] is True
        assert burden["any_components_established"] is True

    def test_transitions_only_from_validated_rows(self, tmp_path: Path) -> None:
        """Blocking 2: backend failure/malformed rows never manufacture
        transition burden."""
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        trans = {"before": "invalid", "after": "valid"}
        rows = [
            _row("v", replacement_outcome="validated", iterations=1, validation_transitions=trans),
            _row("m", replacement_outcome="malformed_replacement_output", validation_transitions=trans),
            _row("b", replacement_outcome="backend_no_output", validation_transitions=trans),
            _row("n", replacement_outcome="not_attempted", validation_transitions=trans),
        ]
        comp = resolve_reviewer_burden(rows, tmp_path)["components"]["validation_transitions_review"]
        assert comp["transitions_to_review"] == 1  # only the validated row
        assert "excluded" in comp["scope_note"]

    def test_resolvable_true_only_when_all_established(self, tmp_path: Path) -> None:
        """Direct component-state verification: resolvable requires zero
        unestablished components."""
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        burden = resolve_reviewer_burden([], tmp_path)
        # no rows at all — candidates not_established, so never resolvable
        assert burden["resolvable"] is False


class TestDedupAndCoverage:
    def test_duplicate_refs_deduped_by_digest_identity(self, tmp_path: Path) -> None:
        """Same artifact referenced by many rows is one unit of reviewer load."""
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required"])
        rows = [
            _row_with_ref("a", "v0_candidates", path, sha),
            _row_with_ref("b", "v0_candidates", path, sha),
            _row_with_ref("c", "v0_candidates", path, sha),
        ]
        comp = resolve_reviewer_burden(rows, tmp_path)["components"]["candidates_v0"]
        assert comp["status"] == "established"
        assert comp["raw_ref_count"] == 3
        assert comp["unique_artifacts"] == 1
        assert comp["candidate_count"] == 1  # never triple-counted

    def test_distinct_artifacts_counted_separately(self, tmp_path: Path) -> None:
        """Nonvacuous check: genuinely distinct artifacts do count separately."""
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        p1, s1 = _write_candidates(tmp_path, "c1.json", ["human_decision_required"])
        p2, s2 = _write_candidates(tmp_path, "c2.json", ["resolve_vacuity"])
        rows = [
            _row_with_ref("a", "v0_candidates", p1, s1),
            _row_with_ref("b", "v0_candidates", p2, s2),
        ]
        comp = resolve_reviewer_burden(rows, tmp_path)["components"]["candidates_v0"]
        assert comp["unique_artifacts"] == 2
        assert comp["candidate_count"] == 2

    def test_coverage_denominator_machine_readable(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required"])
        rows = [
            _row_with_ref("a", "v0_candidates", path, sha),
            _row("b", replacement_outcome="validated", iterations=1),  # validated but no refs
        ]
        comp = resolve_reviewer_burden(rows, tmp_path)["components"]["candidates_v0"]
        cov = comp["coverage"]
        assert cov["validated_rows"] == 2
        assert cov["refs_present_rows"] == 1
        assert cov["rows_without_refs"] == 1  # partial coverage is machine-readable

    def test_coverage_present_even_when_not_established(self, tmp_path: Path) -> None:
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        rows = [_row("a", replacement_outcome="validated", iterations=1)]
        comp = resolve_reviewer_burden(rows, tmp_path)["components"]["candidates_v0"]
        assert comp["status"] == "not_established"
        assert comp["coverage"]["validated_rows"] == 1
        assert comp["coverage"]["refs_present_rows"] == 0


class TestRowIdentityDenominator:
    def test_same_case_multiple_runs_counted_separately(self, tmp_path: Path) -> None:
        """Blocking: measurement row identity is (id, run) — denominator must
        not collapse distinct runs of the same case."""
        from scripts.aggregate_replacement_measurement import resolve_reviewer_burden
        path, sha = _write_candidates(tmp_path, "c.json", ["human_decision_required"])
        row1 = _row_with_ref("a", "v0_candidates", path, sha)
        row1["run"] = 1
        row2 = _row_with_ref("a", "v0_candidates", path, sha)
        row2["run"] = 2
        comp = resolve_reviewer_burden([row1, row2], tmp_path)["components"]["candidates_v0"]
        assert comp["coverage"]["refs_present_rows"] == 2
        assert comp["coverage"]["validated_rows"] == 2
        # but the artifact burden is still deduped — same artifact, one load unit
        assert comp["unique_artifacts"] == 1

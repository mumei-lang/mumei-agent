"""Negative-plan tests for multi-round iteration semantics (#1569).

Targets the three abuse modes the issue names: stop-rule bypass, version lineage
breaks, and reviewer-burden undercounting — plus config theater rejection.
"""
from __future__ import annotations

from agent.iteration_semantics import (
    DEFAULT_CONFIG,
    SCHEMA,
    classify_round_outcome,
    stop_required,
    validate_burden_series,
    validate_config,
    validate_lineage,
)

H = "a" * 64
H2 = "b" * 64
H3 = "c" * 64


def valid_rounds():
    return [
        {"version_index": 0, "draft_sha256": H},
        {"version_index": 1, "draft_sha256": H2, "parent_version_index": 0, "parent_draft_sha256": H},
        {"version_index": 2, "draft_sha256": H3, "parent_version_index": 1, "parent_draft_sha256": H2},
    ]


class TestConfigValidation:
    def test_default_config_valid(self):
        assert validate_config(DEFAULT_CONFIG) == []

    def test_schema_exact(self):
        problems = validate_config({**DEFAULT_CONFIG, "schema": "mumei-agent.iteration-semantics-config/v1"})
        assert any("schema" in p for p in problems)

    def test_config_theater_bound_rejected(self):
        # raising the bound beyond the honest maximum is config theater
        problems = validate_config({**DEFAULT_CONFIG, "max_versions": 10})
        assert any("config theater" in p for p in problems)

    def test_max_versions_must_allow_iteration(self):
        assert validate_config({**DEFAULT_CONFIG, "max_versions": 1})

    def test_bool_not_int_rejected(self):
        assert validate_config({**DEFAULT_CONFIG, "max_versions": True})

    def test_unlimited_repetition_rejected(self):
        for key in ("max_no_progress_rounds", "max_input_not_established_rounds",
                    "max_backend_failure_rounds", "max_malformed_output_rounds"):
            assert validate_config({**DEFAULT_CONFIG, key: 0}), key
            assert validate_config({**DEFAULT_CONFIG, key: -1}), key

    def test_lineage_and_burden_flags_mandatory(self):
        assert validate_config({**DEFAULT_CONFIG, "require_digest_lineage": False})
        assert validate_config({**DEFAULT_CONFIG, "burden_monotone_across_versions": False})

    def test_non_object_rejected(self):
        assert validate_config("x") == ["config is not a JSON object"]


class TestStopRules:
    def test_final_states_stop(self):
        for state in ("draft_candidate_for_review", "human_decision_required",
                      "solver_limitation", "input_not_established", "loop_bound_exhausted"):
            stop, _ = stop_required(state)
            assert stop, state

    def test_unknown_state_fail_closed_stop(self):
        stop, reason = stop_required("almost_done")
        assert stop and "fail-closed" in reason

    def test_clean_draft_never_continues(self):
        # a clean draft is not a rewrite trigger — iteration stops even below cap
        stop, _ = stop_required("draft_candidate_for_review")
        assert stop

    def test_no_progress_first_time_allows_one_retry(self):
        stop, _ = stop_required("no_progress", no_progress_count=1)
        assert not stop

    def test_identical_no_progress_repeat_stops_immediately(self):
        # stop-rule bypass probe: repeating the same stationary output must not loop
        stop, reason = stop_required("no_progress", repeated_identical_no_progress=True, no_progress_count=1)
        assert stop and "stationary" in reason

    def test_no_progress_cap_stops(self):
        stop, _ = stop_required("no_progress", no_progress_count=2)
        assert stop


class TestLineage:
    def test_valid_chain(self):
        assert validate_lineage(valid_rounds()) == []

    def test_gap_in_indices_breaks(self):
        rounds = valid_rounds()
        rounds[1]["version_index"] = 5
        assert validate_lineage(rounds)

    def test_wrong_parent_digest_breaks(self):
        rounds = valid_rounds()
        rounds[1]["parent_draft_sha256"] = H3
        assert any("parent digest" in p for p in validate_lineage(rounds))

    def test_missing_digest_breaks(self):
        rounds = valid_rounds()
        del rounds[1]["draft_sha256"]
        assert validate_lineage(rounds)

    def test_v0_with_parent_breaks(self):
        rounds = valid_rounds()
        rounds[0]["parent_draft_sha256"] = H2
        assert any("version 0" in p for p in validate_lineage(rounds))

    def test_skipped_intermediate_version_breaks(self):
        # lineage break probe: generating v2 from v0 skipping v1
        rounds = [valid_rounds()[0], valid_rounds()[2]]
        assert validate_lineage(rounds)

    def test_malformed_digest_rejected(self):
        rounds = valid_rounds()
        rounds[0]["draft_sha256"] = "not-hex"
        assert validate_lineage(rounds)

    def test_non_list_rejected(self):
        assert validate_lineage({}) == ["rounds is not a list"]


class TestBurdenUndercounting:
    def test_monotone_series_valid(self):
        assert validate_burden_series([3, 5, 5, 8]) == []

    def test_decrease_is_undercounting(self):
        problems = validate_burden_series([5, 3])
        assert any("undercounting" in p for p in problems)

    def test_reset_to_zero_rejected(self):
        # burden undercounting probe: a successful round resetting burden hides reviewer cost
        assert validate_burden_series([5, 5, 0])

    def test_negative_rejected(self):
        assert validate_burden_series([-1])

    def test_bool_and_nonnumeric_rejected(self):
        assert validate_burden_series([True])
        assert validate_burden_series(["3"])

    def test_non_list_rejected(self):
        assert validate_burden_series(None)


class TestAggregationDiscipline:
    def test_infrastructure_rounds_have_no_semantic_outcome(self):
        for gen in ("backend_not_configured", "backend_failure", "malformed_or_schema_invalid_output"):
            assert classify_round_outcome(gen) is None

    def test_infrastructure_round_with_semantic_label_raises(self):
        # a semantic label on a round that never entered the validation path is a
        # contradictory, malformed record — never silently dropped
        import pytest
        for gen in ("backend_not_configured", "backend_failure", "malformed_or_schema_invalid_output"):
            with pytest.raises(ValueError):
                classify_round_outcome(gen, semantic_outcome="validated_replacement")

    def test_validated_rounds_keep_semantic_outcome(self):
        assert classify_round_outcome(
            "bytes_obtained", validation_outcome="validation_completed",
            semantic_outcome="validated_replacement") == "validated_replacement"

    def test_unknown_generation_outcome_raises(self):
        # fail-closed: unknown generation vocabulary can never smuggle a semantic label
        import pytest
        with pytest.raises(ValueError):
            classify_round_outcome("garbage", validation_outcome="validation_completed",
                                   semantic_outcome="validated_replacement")
        with pytest.raises(ValueError):
            classify_round_outcome("backend_success_but_unvalidated",
                                   validation_outcome="validation_completed",
                                   semantic_outcome="validated_replacement")

    def test_unknown_validation_outcome_raises(self):
        import pytest
        with pytest.raises(ValueError):
            classify_round_outcome("bytes_obtained", validation_outcome="looks_valid",
                                   semantic_outcome="validated_replacement")

    def test_pending_and_admission_refused_never_semantic(self):
        import pytest
        for gen in ("pending", "admission_refused_no_call"):
            assert classify_round_outcome(gen, validation_outcome="validation_completed") is None
            # contradictory: semantic label on a round with no validation-path entry
            with pytest.raises(ValueError):
                classify_round_outcome(gen, validation_outcome="validation_completed",
                                       semantic_outcome="validated_replacement")

    def test_unvalidated_bytes_get_no_semantic_label(self):
        # bytes_obtained alone never means validated — unvalidated bytes launder nothing
        for vo in (None, "validation_not_attempted", "validation_infrastructure_failure"):
            assert classify_round_outcome("bytes_obtained", validation_outcome=vo) is None

    def test_semantic_label_without_validation_completed_raises(self):
        import pytest
        for vo in (None, "validation_not_attempted", "validation_infrastructure_failure"):
            with pytest.raises(ValueError):
                classify_round_outcome("bytes_obtained", validation_outcome=vo,
                                       semantic_outcome="validated_replacement")

    def test_every_production_generation_outcome_mapped(self):
        # the full closed vocabulary is partitioned — none raise without labels, none leak
        for gen in ("not_justified", "pending", "bytes_obtained", "backend_not_configured",
                    "backend_failure", "malformed_or_schema_invalid_output", "admission_refused_no_call"):
            result = classify_round_outcome(gen, validation_outcome="validation_completed")
            if gen == "bytes_obtained":
                assert result is None  # validated but unlabeled contributes nothing
            elif gen == "not_justified":
                assert result == "not_justified"
            else:
                assert result is None, gen

    def test_unknown_semantic_vocabulary_raises(self):
        # unknown semantic vocabulary must surface as malformed, not vanish into None
        import pytest
        with pytest.raises(ValueError):
            classify_round_outcome("bytes_obtained", validation_outcome="validation_completed",
                                   semantic_outcome="proven_correct")

    def test_input_not_established_is_not_generation_vocabulary(self):
        import pytest
        with pytest.raises(ValueError):
            classify_round_outcome("input_not_established", semantic_outcome="validated_no_progress")

    def test_not_justified_is_semantic_by_itself(self):
        assert classify_round_outcome("not_justified", semantic_outcome="not_justified") == "not_justified"
        assert classify_round_outcome("not_justified") == "not_justified"

    def test_not_justified_with_validated_label_raises(self):
        import pytest
        with pytest.raises(ValueError):
            classify_round_outcome("not_justified", semantic_outcome="validated_replacement")

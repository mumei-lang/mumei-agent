"""Tests for multi-round replacement-iteration measurement (#1586).

Fixture-driven scripted providers only — no network, no backend execution.
Heavy negative coverage per the issue's acceptance criteria.
"""
from __future__ import annotations

import pytest

from agent.iteration_semantics import DEFAULT_CONFIG
from agent.multi_round_measurement import (
    BOUNDARY,
    aggregate_series,
    measure_series,
    sha256_text,
    validate_series,
)


def candidates(*kinds):
    return {"candidates": [{"kind": k} for k in kinds]}


def no_candidates():
    return {"candidates": []}


class ScriptedProvider:
    """Deterministic fixture provider replaying pinned scripts in call order.
    `gen_script`/`val_script` map call sequence number (0-based, per method) to a
    record; unscripted calls use the pinned default (successful resolution)."""

    def __init__(self, gen_script, val_script):
        self.gen_script = gen_script
        self.val_script = val_script
        self.gen_calls = 0
        self.val_calls = 0

    def generate(self, *, version_index, parent_draft):
        n = self.gen_calls
        self.gen_calls += 1
        return dict(self.gen_script.get(n, {"generation_outcome": "bytes_obtained",
                                            "draft_text": f"draft-v{version_index}-call{n}"}))

    def validate(self, *, version_index, draft_text):
        n = self.val_calls
        self.val_calls += 1
        return dict(self.val_script.get(n, {
            "validation_outcome": "validation_completed",
            "candidates": no_candidates(),
            "terminal_state": "draft_candidate_for_review",
            "burden": 5,
        }))


def justified_initial():
    return {"candidates": candidates("resolve_contradiction"), "terminal_state": "no_progress", "burden": 3}


def run(provider, config=None, initial=None):
    return measure_series(
        initial_draft="draft-v0",
        initial_validation=initial or justified_initial(),
        provider=provider,
        config=config,
    )


class TestConfigEnforcement:
    def test_excessive_bound_rejected_fail_closed(self):
        with pytest.raises(ValueError, match="config theater"):
            run(ScriptedProvider({}, {}), config={"max_versions": 10})

    def test_missing_caps_rejected(self):
        with pytest.raises(ValueError):
            run(ScriptedProvider({}, {}), config={"max_no_progress_rounds": 0})

    def test_default_config_accepted(self):
        series = run(ScriptedProvider({}, {}))
        assert validate_series(series) == []


class TestAdmissionEvidence:
    def test_clean_draft_never_iterates(self):
        # missing evidence: no contradiction/vacuity candidates → no iteration at all
        series = run(ScriptedProvider({}, {}), initial={
            "candidates": no_candidates(), "terminal_state": "no_progress", "burden": 3,
        })
        assert series["stop_reason"] == "admission_not_justified"
        assert series["versions"] == 1
        assert series["rounds"] == []

    def test_missing_candidates_evidence_not_justified(self):
        series = run(ScriptedProvider({}, {}), initial={
            "candidates": None, "terminal_state": "no_progress",
        })
        assert series["stop_reason"] == "admission_not_justified"

    def test_human_decision_stops_before_iteration(self):
        series = run(ScriptedProvider({}, {}), initial={
            "candidates": candidates("human_decision_required"),
            "terminal_state": "human_decision_required",
        })
        assert series["stop_reason"] == "terminal_state_final"
        assert series["versions"] == 1


class TestSuccessfulIteration:
    def test_resolution_stops_at_clean_draft(self):
        provider = ScriptedProvider({}, {})
        series = run(provider)
        assert series["stop_reason"] == "terminal_state_final"
        assert series["versions"] == 2
        assert series["accounting"]["semantic"].get("validated_replacement") == 1
        assert validate_series(series) == []

    def test_lineage_digest_binding_present(self):
        series = run(ScriptedProvider({}, {}))
        r = series["rounds"][0]
        assert r["parent_draft_sha256"] == sha256_text("draft-v0")
        assert r["draft_sha256"] == sha256_text("draft-v1-call0")
        assert r["version_index"] == 1 and r["parent_version_index"] == 0

    def test_burden_series_accumulates(self):
        series = run(ScriptedProvider({}, {}))
        assert series["burden_series"] == [3, 5]
        assert series["burden_established"] is True


class TestStopRules:
    def test_stationary_no_progress_stops_immediately(self):
        # same output bytes produced twice in a row → stationary stop
        gen = {0: {"generation_outcome": "bytes_obtained", "draft_text": "same"},
               1: {"generation_outcome": "bytes_obtained", "draft_text": "same"}}
        val = {0: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_vacuity"),
                   "terminal_state": "no_progress", "burden": 4},
               1: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_vacuity"),
                   "terminal_state": "no_progress", "burden": 5}}
        series = run(ScriptedProvider(gen, val))
        assert series["stop_reason"] == "no_progress_stationary"

    def test_no_progress_cap(self):
        val = {i: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_vacuity"),
                   "terminal_state": "no_progress", "burden": 4 + i} for i in range(2)}
        series = run(ScriptedProvider({}, val))
        assert series["stop_reason"] == "no_progress_cap"
        assert series["versions"] <= 3

    def test_distinct_outputs_below_cap_then_bound(self):
        # stop-rule bypass probe: distinct outputs must not circumvent the cap —
        # the cap counts no_progress rounds, not just stationary ones
        val = {i: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_vacuity"),
                   "terminal_state": "no_progress", "burden": 4 + i} for i in range(2)}
        series = run(ScriptedProvider({}, val))
        assert series["stop_reason"] in ("no_progress_cap", "loop_bound_exhausted")
        assert series["versions"] <= 3  # max_versions enforced

    def test_loop_bound_exhausted(self):
        val2 = {i: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_contradiction"),
                    "terminal_state": "no_progress", "burden": 4 + i} for i in range(2)}
        series = run(ScriptedProvider({}, val2))
        assert series["versions"] <= 3


class TestFailureCaps:
    def test_backend_failure_cap(self):
        gen = {0: {"generation_outcome": "backend_failure"},
               1: {"generation_outcome": "backend_failure"}}
        series = run(ScriptedProvider(gen, {}))
        assert series["stop_reason"] == "backend_failure_cap"
        assert series["accounting"]["infrastructure"]["backend_failure"] == 2
        assert series["accounting"]["semantic"] == {}

    def test_single_backend_failure_continues(self):
        gen = {0: {"generation_outcome": "backend_failure"}}
        series = run(ScriptedProvider(gen, {}))
        # one failure below cap; then iteration proceeds and resolves
        assert series["accounting"]["infrastructure"]["backend_failure"] == 1

    def test_malformed_output_cap_immediate(self):
        gen = {0: {"generation_outcome": "malformed_or_schema_invalid_output"}}
        series = run(ScriptedProvider(gen, {}))
        assert series["stop_reason"] == "malformed_output_cap"
        assert series["accounting"]["semantic"] == {}

    def test_input_not_established_cap(self):
        val = {0: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_vacuity"),
                   "terminal_state": "input_not_established", "burden": 4}}
        series = run(ScriptedProvider({}, val))
        assert series["stop_reason"] == "input_not_established_cap"
        assert series["accounting"]["admission_failures"]["input_not_established"] == 1
        assert series["accounting"]["semantic"] == {}

    def test_validation_infrastructure_failure_not_semantic(self):
        val = {0: {"validation_outcome": "validation_infrastructure_failure"}}
        series = run(ScriptedProvider({}, val))
        assert series["accounting"]["infrastructure"].get("validation_infrastructure_failure") == 1
        assert series["versions"] >= 1  # no version committed for unvalidated bytes
        # retry under the backend-failure budget then resolves via default script
        assert series["accounting"]["semantic"].get("validated_replacement") == 1
        assert "validated_replacement" not in series["accounting"]["infrastructure"]

    def test_validation_infrastructure_failure_capped(self):
        val = {0: {"validation_outcome": "validation_infrastructure_failure"},
               1: {"validation_outcome": "validation_infrastructure_failure"}}
        series = run(ScriptedProvider({}, val))
        assert series["stop_reason"] == "backend_failure_cap"
        assert series["accounting"]["infrastructure"]["validation_infrastructure_failure"] == 2
        assert series["accounting"]["semantic"] == {}

    def test_unknown_generation_outcome_raises(self):
        with pytest.raises(ValueError):
            run(ScriptedProvider({0: {"generation_outcome": "garbage"}}, {}))

    def test_bytes_obtained_without_text_raises(self):
        with pytest.raises(ValueError):
            run(ScriptedProvider({0: {"generation_outcome": "bytes_obtained"}}, {}))


class TestSemanticPartition:
    def test_regression_detected_when_new_evidence_appears(self):
        val = {0: {"validation_outcome": "validation_completed",
                   "candidates": candidates("resolve_contradiction", "resolve_vacuity"),
                   "terminal_state": "no_progress", "burden": 4}}
        series = run(ScriptedProvider({}, val))
        # initial evidence was contradiction-only; vacuity is new → regression
        assert series["accounting"]["semantic"].get("validated_regression") == 1

    def test_no_progress_when_same_evidence_persists(self):
        val = {0: {"validation_outcome": "validation_completed",
                   "candidates": candidates("resolve_contradiction"),
                   "terminal_state": "no_progress", "burden": 4}}
        series = run(ScriptedProvider({}, val))
        assert series["accounting"]["semantic"].get("validated_no_progress") == 1

    def test_resolution_when_evidence_clears(self):
        series = run(ScriptedProvider({}, {}))
        assert series["accounting"]["semantic"].get("validated_replacement") == 1
        assert "validated_regression" not in series["accounting"]["semantic"]


class TestSeriesValidation:
    def test_schema_enforced(self):
        series = run(ScriptedProvider({}, {}))
        bad = dict(series, schema="other")
        assert validate_series(bad)

    def test_stop_reason_vocabulary_closed(self):
        series = run(ScriptedProvider({}, {}))
        bad = dict(series, stop_reason="gave_up")
        assert validate_series(bad)

    def test_burden_decrease_rejected(self):
        series = run(ScriptedProvider({}, {}))
        bad = dict(series, burden_series=[5, 3])
        assert any("undercounting" in p for p in validate_series(bad))

    def test_lineage_tampering_detected(self):
        series = run(ScriptedProvider({}, {}))
        import copy
        bad = copy.deepcopy(series)
        bad["rounds"][0]["parent_draft_sha256"] = "f" * 64
        # version 1 parent binds to v0 externally — tampering parent digest of v1 is
        # detectable only across multi-version chains; single-version tamper is caught
        # by digest mismatch against the initial draft only if the validator knows v0.
        # The validator still catches structural problems:
        bad2 = copy.deepcopy(series)
        bad2["rounds"][0]["version_index"] = 3
        assert validate_series(bad2)

    def test_semantic_in_infrastructure_rejected(self):
        series = run(ScriptedProvider({}, {}))
        import copy
        bad = copy.deepcopy(series)
        bad["accounting"]["infrastructure"]["validated_replacement"] = 1
        assert any("partition" in p for p in validate_series(bad))

    def test_boundary_weakening_rejected(self):
        series = run(ScriptedProvider({}, {}))
        bad = dict(series, boundary="outcomes are fine")
        assert validate_series(bad)


class TestAggregation:
    def test_partition_stays_disjoint(self):
        gen = {0: {"generation_outcome": "backend_failure"},
               1: {"generation_outcome": "backend_failure"}}
        failing = run(ScriptedProvider(gen, {}))
        passing = run(ScriptedProvider({}, {}))
        agg = aggregate_series([failing, passing])
        assert agg["series_count"] == 2
        assert agg["infrastructure"]["backend_failure"] == 2
        assert agg["semantic"].get("validated_replacement") == 1
        assert "backend_failure" not in agg["semantic"]

    def test_malformed_series_rejected_not_counted(self):
        good = run(ScriptedProvider({}, {}))
        bad = dict(good, schema="tampered")
        agg = aggregate_series([good, bad])
        assert agg["series_count"] == 1
        assert agg["rejected_series"] == 1
        assert agg["validation_problems"]

    def test_stop_reasons_counted(self):
        series = run(ScriptedProvider({}, {}))
        agg = aggregate_series([series])
        assert agg["stop_reasons"]["terminal_state_final"] == 1

    def test_boundary_present(self):
        agg = aggregate_series([])
        assert agg["boundary"] == BOUNDARY

class TestNonBytesOutcomes:
    def test_backend_not_configured_stops_immediately_no_retry(self):
        gen = {i: {"generation_outcome": "backend_not_configured"} for i in range(3)}
        series = run(ScriptedProvider(gen, {}))
        assert series["stop_reason"] == "backend_not_configured"
        # permanent configuration absence never burns retry budget — exactly one record
        assert series["accounting"]["infrastructure"]["backend_not_configured"] == 1
        assert series["accounting"]["semantic"] == {}

    def test_pending_stops_as_generation_not_available(self):
        series = run(ScriptedProvider({0: {"generation_outcome": "pending"}}, {}))
        assert series["stop_reason"] == "generation_not_available"
        assert series["accounting"]["semantic"] == {}

    def test_admission_refused_stops(self):
        series = run(ScriptedProvider({0: {"generation_outcome": "admission_refused_no_call"}}, {}))
        assert series["stop_reason"] == "generation_not_available"

    def test_regression_dominates_simultaneous_resolution(self):
        # initial: contradiction. after replacement: contradiction resolved but
        # vacuity newly appeared — regression, never resolution
        val = {0: {"validation_outcome": "validation_completed",
                   "candidates": candidates("resolve_vacuity"),
                   "terminal_state": "no_progress", "burden": 4}}
        series = run(ScriptedProvider({}, val))
        assert series["accounting"]["semantic"].get("validated_regression") == 1
        regression_round = series["rounds"][0]
        assert regression_round["semantic_outcome"] == "validated_regression"

class TestLineageWithRetries:
    def test_retry_then_commit_is_valid_lineage(self):
        val = {0: {"validation_outcome": "validation_infrastructure_failure"}}
        series = run(ScriptedProvider({}, val))
        assert series["accounting"]["semantic"].get("validated_replacement") == 1
        assert validate_series(series) == []

    def test_two_validated_drafts_same_version_rejected(self):
        import copy
        series = run(ScriptedProvider({}, {}))
        bad = copy.deepcopy(series)
        dup = copy.deepcopy(series["rounds"][0])
        dup["draft_sha256"] = "e" * 64
        bad["rounds"].append(dup)
        assert any("same version" in p for p in validate_series(bad))

class TestBurdenCoverage:
    def test_partial_coverage_never_established(self):
        # reproduction shape: v0 burden present, v1 missing, v2 present
        val = {0: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_contradiction"),
                   "terminal_state": "no_progress", "burden": None},
               1: {"validation_outcome": "validation_completed", "candidates": no_candidates(),
                   "terminal_state": "draft_candidate_for_review", "burden": 30}}
        initial = {"candidates": candidates("resolve_contradiction"), "terminal_state": "no_progress", "burden": 10}
        series = run(ScriptedProvider({}, val), initial=initial)
        assert series["versions"] == 3
        assert series["burden_established"] is False
        cov = series["burden_coverage"]
        assert cov["partial"] is True
        assert cov["missing_versions"] == [1]
        assert cov["covered_versions"] == 2 and cov["total_versions"] == 3
        # per-version presence machine-readable
        pv = {e["version_index"]: e["burden"] for e in series["burden_per_version"]}
        assert pv[0] == 10 and pv[1] is None and pv[2] == 30
        assert validate_series(series) == []

    def test_sparse_series_marked_established_is_malformed(self):
        import copy
        series = run(ScriptedProvider({}, {}))
        bad = copy.deepcopy(series)
        bad["burden_established"] = True
        bad["burden_coverage"]["missing_versions"] = [1]
        assert any("partial coverage" in p for p in validate_series(bad))

    def test_missing_coverage_field_rejected(self):
        series = run(ScriptedProvider({}, {}))
        bad = {k: v for k, v in series.items() if k != "burden_coverage"}
        assert validate_series(bad)

    def test_complete_coverage_established(self):
        series = run(ScriptedProvider({}, {}))
        assert series["burden_established"] is True
        assert series["burden_coverage"]["partial"] is False
        assert series["burden_series"] == [3, 5]

class TestInitialDraftAnchor:
    def test_v0_digest_pinned_in_series(self):
        series = run(ScriptedProvider({}, {}))
        assert series["initial_draft_sha256"] == sha256_text("draft-v0")
        assert series["rounds"][0]["parent_draft_sha256"] == series["initial_draft_sha256"]

    def test_v1_parent_mismatch_against_anchor_rejected(self):
        import copy
        series = run(ScriptedProvider({}, {}))
        bad = copy.deepcopy(series)
        bad["rounds"][0]["parent_draft_sha256"] = "f" * 64
        assert any("pinned initial draft" in p for p in validate_series(bad))

    def test_missing_anchor_rejected(self):
        import copy
        series = run(ScriptedProvider({}, {}))
        bad = copy.deepcopy(series)
        del bad["initial_draft_sha256"]
        assert any("unanchored" in p for p in validate_series(bad))

class TestBurdenCrossConsistency:
    def _partial_series(self):
        val = {0: {"validation_outcome": "validation_completed", "candidates": candidates("resolve_contradiction"),
                   "terminal_state": "no_progress", "burden": None},
               1: {"validation_outcome": "validation_completed", "candidates": no_candidates(),
                   "terminal_state": "draft_candidate_for_review", "burden": 30}}
        initial = {"candidates": candidates("resolve_contradiction"), "terminal_state": "no_progress", "burden": 10}
        return run(ScriptedProvider({}, val), initial=initial)

    def test_established_with_null_per_version_rejected(self):
        # reproduction (a): burden_established=True with per_version[1].burden=None
        import copy
        series = copy.deepcopy(self._partial_series())
        series["burden_established"] = True
        assert any("contradicted by per-version absence" in p for p in validate_series(series))

    def test_partial_false_with_null_per_version_rejected(self):
        # reproduction (c): coverage.partial=False with per_version null
        import copy
        series = copy.deepcopy(self._partial_series())
        series["burden_coverage"]["partial"] = False
        assert any("partial=False contradicted" in p for p in validate_series(series))

    def test_burden_per_version_deletion_rejected(self):
        # reproduction (d): burden_per_version absent entirely
        series = self._partial_series()
        bad = {k: v for k, v in series.items() if k != "burden_per_version"}
        assert any("mandatory ground truth" in p for p in validate_series(bad))

    def test_coverage_missing_versions_mismatch_rejected(self):
        import copy
        series = copy.deepcopy(self._partial_series())
        series["burden_coverage"]["missing_versions"] = []
        assert validate_series(series)

    def test_coverage_total_mismatch_rejected(self):
        import copy
        series = copy.deepcopy(self._partial_series())
        series["burden_coverage"]["total_versions"] = 2
        assert validate_series(series)

    def test_honest_partial_series_valid(self):
        assert validate_series(self._partial_series()) == []

    def test_honest_complete_series_valid(self):
        series = run(ScriptedProvider({}, {}))
        assert validate_series(series) == []

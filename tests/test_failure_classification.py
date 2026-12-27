"""Tests for the failure-classification evidence artifact (mumei-agent#1520)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.failure_triage import parse_failure_triage, triage_stop_reason, triage_summary
from agent.failure_classification import (
    BOUNDARY_TEXT,
    CLASSIFICATION_CATEGORIES,
    SCHEMA,
    build_classification_artifact,
    classify_outcome,
    validate_classification_artifact,
)
from agent.unknown_triage import enrich_verification_result

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(("category", "outcome"), [
    ("contract_violation", "refuted"),
    ("missing_precondition_or_guard", "refuted"),
    ("contradictory_spec", "contradictory_spec"),
    ("vacuous_spec", "vacuous"),
    ("solver_inconclusive", "timeout"),
    ("solver_inconclusive", "resource_limit"),
    ("unsupported_fragment", "unsupported_fragment"),
    ("encoding_or_type_error", "encoding_error"),
    ("underspecified_intent", "unknown"),
])
def test_parse_verifier_triage(category, outcome):
    triage = {
        "category": category,
        "outcome_class": outcome,
        "requires_human_review": True,
        "weakening_warning": True,
        "guidance": ["Inspect the supported fragment."],
        "repair_candidates": [
            {"clause": "b != 0", "validation": "validated", "review_only": False},
            {"clause": "x >= 0", "validation": "rejected"},
            {
                "kind": "postcondition_weakening_review", "review_only": True,
                "weakens_contract": True, "original_clause": "result > 0",
                "validation": "not_validated",
            },
        ],
    }
    assert parse_failure_triage(triage) == triage
    report = {"structured_feedback": [{"failure_triage": triage}]}
    summary = triage_summary(report)
    assert summary["manual_review_required"]["failure_triage"] == [triage]
    assert triage_stop_reason(summary) == "manual_review_required"


def test_triage_absent_or_malformed_does_not_parse_prose():
    assert triage_summary({"message": "underspecified_intent needs human review"}) == {}
    assert triage_summary({"structured_feedback": [{"failure_triage": {"category": []}}]}) == {}
    assert parse_failure_triage(None) is None


def test_classification_scopes_additive_triage_to_diagnostic_atom():
    report = {
        "diagnostics": [{"atom": "f"}],
        "structured_feedback": [{"failure_triage": {
            "category": "underspecified_intent", "outcome_class": "refuted",
        }}],
    }
    kwargs = dict(validation=None, validation_ref=None, verification=report, verification_ref=None)
    assert classify_outcome("f", **kwargs)["manual_review_required"]["status"] == "manual_review_required"
    assert "manual_review_required" not in classify_outcome("g", **kwargs)


def test_candidate_dispositions_count_once_per_feedback_and_do_not_guess_overstrictness():
    feedback = [{"failure_triage": {
        "category": "missing_precondition_or_guard", "outcome_class": "refuted",
        "repair_candidates": [
            {"validation": "validated"},
            {"validation": "rejected", "rationale": "overstrict (prose only)"},
            {"validation": "rejected", "overstrict": True},
            {"validation": "not_validated"},
            {"validation": "validated", "weakens_contract": True, "review_only": True},
        ],
    }}]
    report = {"structured_feedback": feedback, "atom_feedback": feedback}
    assert triage_summary(report)["repair_candidate_metrics"] == {
        "accepted_candidates": 1,
        "rejected_candidates": 2,
        "overstrict_candidates": 1,
        "contract_weakening_candidates": 1,
        "human_review_routed": 1,
    }


def test_contradiction_override_keeps_structured_triage_alongside_legacy_review():
    triage = {
        "category": "contradictory_spec", "outcome_class": "contradictory_spec",
        "guidance": ["Reconcile the contradictory requirements."],
        "requires_human_review": True,
    }
    result = enrich_verification_result({"success": False, "report": {
        "failure_type": "requires_unsat",
        "structured_feedback": [{"failure_triage": triage}],
    }})
    report = result["report"]
    assert report["structured_feedback"]["error_type"] == "spec_contradiction"
    summary = triage_summary(report)
    assert summary["manual_review_required"]["reason"] == "spec_contradiction"
    assert summary["manual_review_required"]["guidance"] == triage["guidance"]


def _validation_file(tmp_path: Path, checks: dict, atom: str = "f") -> Path:
    artifact = {
        "schema": "mumei-agent.spec-validation/v1",
        "atoms": [{"atom": atom, "status": "warning", "checks": checks}],
    }
    path = tmp_path / "validation.json"
    path.write_text(json.dumps(artifact))
    return path


def _solver_valid_checks() -> dict:
    return {
        "precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"},
        "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
    }


def _verification_file(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "verify.json"
    path.write_text(json.dumps(payload))
    return path


def _cex_verify(tmp_path: Path, atom: str = "f") -> Path:
    return _verification_file(tmp_path, {
        "status": "failed",
        "diagnostics": [{"atom": atom, "code": "failed", "message": "Verification Error: Postcondition not satisfied. Counter-example: x = 1"}],
    })


def test_vocabulary_is_pinned() -> None:
    assert CLASSIFICATION_CATEGORIES == {
        "implementation_defect_candidate",
        "specification_defect_candidate",
        "missing_assumption_candidate",
        "weak_or_vacuous_specification",
        "solver_limitation",
        "inconclusive",
        "not_established",
    }


def test_solver_not_checkable_never_becomes_specification_defect(tmp_path: Path) -> None:
    checks = {
        "precondition_satisfiability": {"status": "not_checkable", "findings": ["solver evidence unavailable: verifier binary not found"], "basis": "solver"},
        "postcondition_vacuity": {"status": "not_checkable", "findings": [], "basis": "solver"},
    }
    vpath = _validation_file(tmp_path, checks)
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    entry = artifact["classifications"][0]
    assert entry["category"] == "not_established"
    assert "never a specification defect" in entry["rationale"]


def test_solver_capability_limitation_is_solver_limitation_not_defect(tmp_path: Path) -> None:
    checks = {
        "precondition_satisfiability": {"status": "not_checkable", "findings": [], "basis": "solver"},
    }
    vpath = _validation_file(tmp_path, checks)
    verify = _verification_file(tmp_path, {"status": "unverifiable", "failure_type": "unverifiable"})
    artifact = build_classification_artifact(["f"], validation_path=vpath, verification_path=verify)
    entry = artifact["classifications"][0]
    assert entry["category"] == "solver_limitation"
    assert any(r["kind"] == "solver_capability_evidence" for r in entry["evidence_refs"])


def test_validation_contradiction_is_specification_defect_candidate(tmp_path: Path) -> None:
    checks = _solver_valid_checks()
    checks["precondition_satisfiability"] = {"status": "invalid", "findings": ["requires clause is unsatisfiable"], "basis": "solver"}
    vpath = _validation_file(tmp_path, checks)
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    entry = artifact["classifications"][0]
    assert entry["category"] == "specification_defect_candidate"
    assert any(r["kind"] == "validation_contradiction" for r in entry["evidence_refs"])
    assert "never approval" in entry["rationale"]


def test_vacuity_classified_separately_from_implementation_defect(tmp_path: Path) -> None:
    checks = _solver_valid_checks()
    checks["postcondition_vacuity"] = {"status": "warning", "findings": ["vacuous or near-vacuous specification"], "basis": "solver"}
    vpath = _validation_file(tmp_path, checks)
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    entry = artifact["classifications"][0]
    assert entry["category"] == "weak_or_vacuous_specification"
    assert entry["category"] != "implementation_defect_candidate"


def test_counterexample_with_valid_spec_is_bounded_candidate(tmp_path: Path) -> None:
    vpath = _validation_file(tmp_path, _solver_valid_checks())
    verify = _cex_verify(tmp_path)
    artifact = build_classification_artifact(["f"], validation_path=vpath, verification_path=verify)
    entry = artifact["classifications"][0]
    assert entry["category"] == "implementation_defect_candidate"
    assert "does not by itself prove" in entry["rationale"]
    assert any(r["kind"] == "verification_counterexample" for r in entry["evidence_refs"])


def test_counterexample_with_incomplete_spec_evidence_is_inconclusive(tmp_path: Path) -> None:
    checks = _solver_valid_checks()
    checks["precondition_satisfiability"] = {"status": "unknown", "findings": [], "basis": "solver"}
    vpath = _validation_file(tmp_path, checks)
    verify = _cex_verify(tmp_path)
    artifact = build_classification_artifact(["f"], validation_path=vpath, verification_path=verify)
    entry = artifact["classifications"][0]
    assert entry["category"] == "inconclusive"


def test_missing_assumption_requires_evidence_reference(tmp_path: Path) -> None:
    vpath = _validation_file(tmp_path, _solver_valid_checks())
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    assert artifact["classifications"][0]["category"] != "missing_assumption_candidate"
    entry = classify_outcome(
        "f",
        validation={"solver_not_checkable": False, "has_contradiction": False, "has_vacuity_warning": False, "solver_all_valid": True, "solver_unknown": False},
        validation_ref=None,
        verification=None,
        verification_ref=None,
        missing_assumption_evidence={"ref": "explicit-evidence-artifact"},
    )
    assert entry["category"] == "missing_assumption_candidate"


def test_malformed_validation_input_is_not_established(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    artifact = build_classification_artifact(["f"], validation_path=bad)
    entry = artifact["classifications"][0]
    assert entry["category"] == "not_established"


def test_missing_atom_is_not_established(tmp_path: Path) -> None:
    vpath = _validation_file(tmp_path, _solver_valid_checks(), atom="other")
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    assert artifact["classifications"][0]["category"] == "not_established"


def test_unknown_and_not_checkable_stay_distinct(tmp_path: Path) -> None:
    unknown_checks = _solver_valid_checks()
    unknown_checks["precondition_satisfiability"] = {"status": "unknown", "findings": [], "basis": "solver"}
    vpath = _validation_file(tmp_path, unknown_checks)
    entry_unknown = build_classification_artifact(["f"], validation_path=vpath)["classifications"][0]
    nc_checks = {
        "precondition_satisfiability": {"status": "not_checkable", "findings": [], "basis": "solver"},
    }
    vpath2 = _validation_file(tmp_path, nc_checks)
    entry_nc = build_classification_artifact(["f"], validation_path=vpath2)["classifications"][0]
    assert entry_unknown["category"] == "inconclusive"
    assert entry_nc["category"] == "not_established"


def test_validator_rejects_overclaim_vocabulary_and_approval_laundering() -> None:
    artifact = {
        "schema": SCHEMA,
        "approval": "approved",
        "classifications": [
            {"atom": "f", "category": "inconclusive", "rationale": "x", "evidence_refs": []},
        ],
    }
    problems = validate_classification_artifact(artifact)
    assert any("approval" in p for p in problems)


def test_validator_rejects_unknown_category_and_missing_rationale() -> None:
    artifact = {
        "schema": SCHEMA,
        "classifications": [
            {"atom": "f", "category": "proof_of_correctness", "rationale": "x"},
            {"atom": "g", "category": "inconclusive", "rationale": ""},
        ],
    }
    problems = validate_classification_artifact(artifact)
    assert any("outside pinned vocabulary" in p for p in problems)
    assert any("missing rationale" in p for p in problems)


def test_validator_requires_evidence_refs_for_candidate_categories() -> None:
    artifact = {
        "schema": SCHEMA,
        "classifications": [
            {"atom": "f", "category": "specification_defect_candidate", "rationale": "free text claim", "evidence_refs": []},
        ],
    }
    problems = validate_classification_artifact(artifact)
    assert any("never free-text claims alone" in p for p in problems)


def test_validator_accepts_real_built_artifact(tmp_path: Path) -> None:
    checks = _solver_valid_checks()
    checks["precondition_satisfiability"] = {"status": "invalid", "findings": ["unsat"], "basis": "solver"}
    vpath = _validation_file(tmp_path, checks)
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    assert validate_classification_artifact(artifact) == []


def test_inputs_bound_by_digest_not_free_text(tmp_path: Path) -> None:
    vpath = _validation_file(tmp_path, _solver_valid_checks())
    verify = _cex_verify(tmp_path)
    artifact = build_classification_artifact(["f"], validation_path=vpath, verification_path=verify)
    inputs = artifact["inputs"]
    assert inputs["validation"]["sha256"]
    assert inputs["verification"]["sha256"]
    import hashlib
    assert inputs["validation"]["sha256"] == hashlib.sha256(vpath.read_bytes()).hexdigest()


def test_report_generation_does_not_mutate_inputs(tmp_path: Path) -> None:
    import hashlib
    vpath = _validation_file(tmp_path, _solver_valid_checks())
    verify = _cex_verify(tmp_path)
    before_v = hashlib.sha256(vpath.read_bytes()).hexdigest()
    before_ver = hashlib.sha256(verify.read_bytes()).hexdigest()
    build_classification_artifact(["f"], validation_path=vpath, verification_path=verify)
    assert hashlib.sha256(vpath.read_bytes()).hexdigest() == before_v
    assert hashlib.sha256(verify.read_bytes()).hexdigest() == before_ver


def test_boundary_text_present_and_honest(tmp_path: Path) -> None:
    vpath = _validation_file(tmp_path, _solver_valid_checks())
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    assert artifact["boundary"] == BOUNDARY_TEXT
    assert "not approval" in artifact["boundary"]
    assert "does not by itself" in artifact["boundary"]


def test_cli_end_to_end(tmp_path: Path) -> None:
    checks = _solver_valid_checks()
    checks["precondition_satisfiability"] = {"status": "invalid", "findings": ["unsat"], "basis": "solver"}
    vpath = _validation_file(tmp_path, checks)
    out = tmp_path / "out.json"
    proc = subprocess.run(
        [sys.executable, "-m", "agent", "classify-failure", "--validation", str(vpath), "--output", str(out)],
        capture_output=True, text=True, cwd=REPO, env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO)},
    )
    assert proc.returncode == 0, proc.stderr
    artifact = json.loads(out.read_text())
    assert artifact["schema"] == SCHEMA
    assert artifact["classifications"][0]["category"] == "specification_defect_candidate"
    assert validate_classification_artifact(artifact) == []


def test_cli_fails_closed_on_unusable_validation(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    out = tmp_path / "out.json"
    proc = subprocess.run(
        [sys.executable, "-m", "agent", "classify-failure", "--validation", str(bad), "--output", str(out)],
        capture_output=True, text=True, cwd=REPO, env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO)},
    )
    assert proc.returncode == 1
    assert not out.exists()


def test_unknown_triage_vocabulary_is_pinned() -> None:
    from agent.unknown_triage import CATEGORY_ACTIONS, RECOMMENDED_ACTIONS, UNKNOWN_CATEGORIES

    assert UNKNOWN_CATEGORIES == {
        "quantifier_shape",
        "nonlinear_arithmetic",
        "string_sequence_reasoning",
        "boundedness_insufficient",
        "missing_invariant_or_measure",
        "unsupported_semantic_fragment",
        "solver_timeout_or_resource_limit",
        "genuinely_hard_mathematical_claim",
    }
    assert RECOMMENDED_ACTIONS == {
        "spec_rewrite",
        "fragment_narrowing",
        "manual_invariant",
        "lean_escalation",
        "human_review",
    }
    assert set(CATEGORY_ACTIONS) == UNKNOWN_CATEGORIES
    assert set(CATEGORY_ACTIONS.values()) <= RECOMMENDED_ACTIONS


def test_unknown_triage_nonlinear_arithmetic_recommends_lean_escalation() -> None:
    from agent.unknown_triage import classify_unknown, validate_triage_artifact

    artifact = classify_unknown(
        {"status": "inconclusive", "failure_type": "cover_solver_unknown", "reason": "Z3 unknown"},
        "atom mul(x: i64) -> i64 requires: true; ensures: result == x * x; body: x * x;",
    )
    assert artifact is not None
    assert artifact["primary_category"] == "nonlinear_arithmetic"
    assert artifact["recommended_action"] == "lean_escalation"
    assert validate_triage_artifact(artifact) == []


def test_unknown_triage_missing_measure_recommends_manual_invariant() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown(
        {"status": "inconclusive", "solver_result": "unknown", "reason": "termination measure unknown"},
        "atom f(x: i64) -> i64 requires: x >= 0; ensures: result == 0; body: { while x > 0 invariant: x >= 0 { x = x - 1 } };",
    )
    assert artifact is not None
    assert artifact["primary_category"] == "missing_invariant_or_measure"
    assert artifact["recommended_action"] == "manual_invariant"


def test_unknown_triage_timeout_and_budget_are_operational_non_evidence() -> None:
    from agent.unknown_triage import classify_unknown

    for report in (
        {"status": "inconclusive", "solver_result": "unknown", "reason": "solver timeout"},
        {"status": "inconclusive", "failure_type": "constraint_budget_exceeded", "z3_result_class": "unknown"},
    ):
        artifact = classify_unknown(report)
        assert artifact is not None
        categories = {entry["category"] for entry in artifact["categories"]}
        assert "solver_timeout_or_resource_limit" in categories
        assert artifact["evidence_hygiene"]["timeout_is_proof"] is False
        assert artifact["evidence_hygiene"]["resource_limit_is_proof"] is False


def test_unknown_triage_quantifier_string_boundedness_and_unsupported_routes() -> None:
    from agent.unknown_triage import classify_unknown

    cases = [
        (
            {"status": "inconclusive", "solver_result": "unknown", "reason": "quantifier trigger unknown"},
            "quantifier_shape",
            "fragment_narrowing",
        ),
        (
            {"status": "inconclusive", "solver_result": "unknown", "reason": "string sequence reasoning unknown"},
            "string_sequence_reasoning",
            "fragment_narrowing",
        ),
        (
            {"status": "inconclusive", "solver_result": "unknown", "reason": "array index outside explicit bounds"},
            "boundedness_insufficient",
            "spec_rewrite",
        ),
        (
            {"status": "unknown", "failure_type": "unverifiable", "reason": "unsupported semantic fragment"},
            "unsupported_semantic_fragment",
            "fragment_narrowing",
        ),
    ]
    for report, category, action in cases:
        artifact = classify_unknown(report)
        assert artifact is not None
        assert artifact["primary_category"] == category
        assert artifact["recommended_action"] == action


def test_unknown_triage_genuinely_hard_claim_defaults_to_lean_escalation() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown({"status": "inconclusive", "z3_result_class": "unknown"})
    assert artifact is not None
    assert artifact["primary_category"] == "genuinely_hard_mathematical_claim"
    assert artifact["recommended_action"] == "lean_escalation"


def test_unknown_triage_absent_for_success_and_finite_execution_is_not_promoted() -> None:
    from agent.unknown_triage import classify_unknown

    assert classify_unknown({"status": "success", "exit_code": 0, "finite_execution": "passed"}) is None
    assert classify_unknown({"status": "failed", "exit_code": 1, "finite_replay": "passed"}) is None


def test_unknown_triage_does_not_echo_secret_or_source_text() -> None:
    from agent.unknown_triage import classify_unknown

    sentinel = "fake-sentinel-never-print"
    artifact = classify_unknown(
        {"status": "inconclusive", "solver_result": "unknown", "reason": f"timeout near {sentinel}"},
        f"atom f(x: i64) -> i64 requires: true; ensures: result == x; body: x; // {sentinel}",
    )
    assert artifact is not None
    assert sentinel not in json.dumps(artifact)
    assert artifact["evidence_hygiene"]["secret_presence_is_evidence"] is False


def test_unknown_triage_validator_rejects_promotion_tampering() -> None:
    from agent.unknown_triage import classify_unknown, validate_triage_artifact

    artifact = classify_unknown({"status": "inconclusive", "z3_result_class": "unknown"})
    assert artifact is not None
    artifact["evidence_hygiene"]["timeout_is_proof"] = True
    assert any("timeout_is_proof" in problem for problem in validate_triage_artifact(artifact))


def test_contradiction_overrides_zero_exit_repair_success() -> None:
    from agent.unknown_triage import enrich_verification_result

    result = {
        "success": True,
        "stdout": "verification passed",
        "stderr": "",
        "report": {
            "status": "success",
            "failure_type": "requires_unsat",
            "reason": "requires contradiction; finite execution exited successfully",
        },
    }
    enriched = enrich_verification_result(result)
    assert enriched["success"] is False
    assert enriched["report"]["status"] == "spec_failure"
    assert enriched["report"]["failure_type"] == "spec_contradiction"
    assert enriched["report"]["spec_failure"]["recommended_action"] == "spec_rewrite"
    assert enriched["report"]["manual_review_required"]["reason"] == "spec_contradiction"


def test_contradiction_report_shape_is_machine_readable_without_spec_text() -> None:
    from agent.unknown_triage import contradiction_override

    override = contradiction_override(
        {
            "status": "failed",
            "diagnostics": [{"failure_type": "requires_unsat", "message": "x == 1 && x == 2 is unsatisfiable"}],
        }
    )
    assert override is not None
    assert override["spec_failure"]["kind"] == "spec_contradiction"
    assert "requires_unsat" in override["spec_failure"]["signals"]
    assert "x == 1" not in json.dumps(override)


def test_failure_classification_embeds_unknown_triage_when_verification_unknown(tmp_path: Path) -> None:
    checks = _solver_valid_checks()
    checks["precondition_satisfiability"] = {"status": "unknown", "findings": [], "basis": "solver"}
    vpath = _validation_file(tmp_path, checks)
    verify = _verification_file(
        tmp_path,
        {"status": "inconclusive", "z3_result_class": "unknown", "reason": "solver timeout"},
    )
    artifact = build_classification_artifact(["f"], validation_path=vpath, verification_path=verify)
    entry = artifact["classifications"][0]
    assert entry["category"] == "inconclusive"
    assert entry["unknown_triage"]["schema"] == "mumei-agent.unknown-triage/v1"
    assert entry["unknown_triage"]["evidence_hygiene"]["timeout_is_proof"] is False
    assert validate_classification_artifact(artifact) == []


def test_triage_schema_file_pins_vocabulary() -> None:
    schema = json.loads((REPO / "schema" / "unknown-triage-v1.schema.json").read_text())
    categories = schema["$defs"]["category"]["enum"]
    actions = schema["$defs"]["action"]["enum"]
    assert set(categories) == {
        "quantifier_shape",
        "nonlinear_arithmetic",
        "string_sequence_reasoning",
        "boundedness_insufficient",
        "missing_invariant_or_measure",
        "unsupported_semantic_fragment",
        "solver_timeout_or_resource_limit",
        "genuinely_hard_mathematical_claim",
    }
    assert set(actions) == {
        "spec_rewrite",
        "fragment_narrowing",
        "manual_invariant",
        "lean_escalation",
        "human_review",
    }
    hygiene = schema["properties"]["evidence_hygiene"]["properties"]
    assert hygiene["timeout_is_proof"]["const"] is False
    assert hygiene["finite_execution_is_proof"]["const"] is False
    assert hygiene["process_exit_code_is_proof"]["const"] is False


def test_canonical_contract_schema_is_inspection_input_not_approval() -> None:
    schema = json.loads((REPO / "schema" / "canonical-contract-report-v1.schema.json").read_text())
    assert schema["required"] == ["schema", "version", "file", "boundary", "atoms", "summary"]
    assert schema["properties"]["schema"]["const"] == "mumei.canonical-contract-report/v1"
    assert "not proof approval" in schema["description"]
    assert "verdict-override" in schema["description"]


def test_loop_with_invariant_but_no_decreases_is_missing_measure_from_source() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown(
        {"status": "inconclusive", "z3_result_class": "unknown"},
        "atom f(x: i64) -> i64 requires: x >= 0; ensures: result == 0; body: { while x > 0 invariant: x >= 0 { x = x - 1 } };",
    )
    assert artifact is not None
    assert artifact["primary_category"] == "missing_invariant_or_measure"


def test_false_requires_unsat_field_is_not_contradiction_evidence() -> None:
    from agent.unknown_triage import contradiction_override

    assert contradiction_override({"status": "success", "checks": {"requires_unsat": False}}) is None


def test_plain_unsat_proof_success_is_not_spec_contradiction() -> None:
    from agent.unknown_triage import contradiction_override

    report = {
        "status": "success",
        "z3_check_result": "unsat",
        "reason": "negated postcondition is unsat; proof obligation discharged",
    }
    assert contradiction_override(report) is None


def test_arbitrary_model_value_named_unknown_is_not_solver_unknown() -> None:
    from agent.unknown_triage import classify_unknown

    report = {"status": "failed", "counterexample": {"x": "unknown"}, "failure_type": "postcondition_violated"}
    assert classify_unknown(report) is None


def test_inconclusive_contradiction_check_is_not_spec_contradiction() -> None:
    from agent.unknown_triage import contradiction_override

    report = {
        "status": "inconclusive",
        "observations": [{"status": "inconclusive", "message": "contradiction check inconclusive"}],
    }
    assert contradiction_override(report) is None


def test_generated_unknown_triage_validates_against_json_schema() -> None:
    import jsonschema

    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown({"status": "inconclusive", "z3_result_class": "unknown"})
    assert artifact is not None
    schema = json.loads((REPO / "schema" / "unknown-triage-v1.schema.json").read_text())
    jsonschema.validate(artifact, schema)


def test_minimal_canonical_contract_report_validates_against_consumer_schema() -> None:
    import jsonschema

    schema = json.loads((REPO / "schema" / "canonical-contract-report-v1.schema.json").read_text())
    report = {
        "schema": "mumei.canonical-contract-report/v1",
        "version": "1",
        "file": "example.mm",
        "boundary": "read-only elaborated contract inspection",
        "atoms": [
            {
                "name": "f",
                "surface": {"requires": "true", "ensures": "true", "covers": [], "decreases": None, "effects": [], "effect_pre": {}, "effect_post": {}},
                "canonical": {
                    "signature": {},
                    "clauses": [],
                    "quantifiers": [],
                    "hir_requires_text": "true",
                    "hir_ensures_text": "true",
                    "caller_requires_obligation": "true",
                    "verification_views": {},
                    "decreases": None,
                    "invariant": None,
                    "effects": [],
                    "effect_pre": {},
                    "effect_post": {},
                    "resources": [],
                    "type_contracts": [],
                    "consumed_params": [],
                    "max_unroll": None,
                    "str_bound": None,
                    "trust_level": "verified",
                    "trust_boundaries": [],
                    "semantic_mode": "standard",
                    "unsupported_semantics_value": None,
                    "logic_fragment_tags": [],
                    "decidable_fragment_status": "inside_z3_stable_fragment",
                },
                "canonical_contract_hash": "abc",
                "canonical_contract_hash_algorithm": "sha256",
                "canonical_contract_hash_scope": "canonical representation",
                "atom_content_hash": "def",
                "warnings": [],
            }
        ],
        "summary": {
            "total_atoms": 1,
            "warning_count": 0,
            "unlowerable_clauses": 0,
            "unlowerable_quantifiers": 0,
        },
    }
    jsonschema.validate(report, schema)


def test_spec_comments_do_not_drive_semantic_category() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown(
        {"status": "inconclusive", "z3_result_class": "unknown"},
        "atom f(x: i64) -> i64 requires: true; ensures: result == x; body: x; // nonlinear while string",
    )
    assert artifact is not None
    assert artifact["primary_category"] == "genuinely_hard_mathematical_claim"


def test_z3_timeout_and_resource_limit_classes_are_inconclusive_triage_inputs() -> None:
    from agent.unknown_triage import classify_unknown

    for z3_class in ("timeout", "resource_limit"):
        artifact = classify_unknown({"status": "inconclusive", "z3_result_class": z3_class})
        assert artifact is not None
        categories = {entry["category"] for entry in artifact["categories"]}
        assert "solver_timeout_or_resource_limit" in categories
        assert artifact["evidence_hygiene"]["process_exit_code_is_proof"] is False


def test_unknown_triage_alternatives_are_category_scoped_and_include_human_review() -> None:
    from agent.unknown_triage import classify_unknown, validate_triage_artifact

    artifact = classify_unknown(
        {"status": "inconclusive", "z3_result_class": "unknown"},
        "atom mul(x: i64) -> i64 requires: true; ensures: result == x * x; body: x * x;",
    )
    assert artifact is not None
    assert artifact["recommended_action"] == "lean_escalation"
    assert artifact["alternative_actions"] == ["fragment_narrowing", "human_review"]
    assert validate_triage_artifact(artifact) == []


def test_temporal_merge_budget_exceeded_is_resource_non_evidence() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown(
        {"status": "inconclusive", "failure_type": "temporal_merge_budget_exceeded"}
    )
    assert artifact is not None
    categories = {entry["category"] for entry in artifact["categories"]}
    assert "solver_timeout_or_resource_limit" in categories
    assert artifact["evidence_hygiene"]["resource_limit_is_proof"] is False


def test_core_aggregate_cover_unknown_and_budget_diagnostics_are_triage_inputs() -> None:
    from agent.unknown_triage import classify_unknown

    cover_report = {
        "status": "inconclusive",
        "diagnostics": [{"code": "cover_solver_unknown", "message": "Z3 returned unknown while checking cover clause"}],
    }
    budget_report = {
        "status": "inconclusive",
        "diagnostics": [{"code": "temporal_merge_budget_exceeded", "message": "Constraint budget exceeded for temporal effect merge"}],
    }
    for report in (cover_report, budget_report):
        artifact = classify_unknown(report)
        assert artifact is not None
        assert artifact["evidence_hygiene"]["solver_unknown_is_proof"] is False


def test_contradiction_override_neutralizes_passing_structured_feedback() -> None:
    from agent.unknown_triage import enrich_verification_result

    enriched = enrich_verification_result(
        {
            "success": True,
            "report": {
                "status": "success",
                "failure_type": "ensures_unsat",
                "structured_feedback": {"status": "verification_passed", "error_type": None},
            },
        }
    )
    feedback = enriched["report"]["structured_feedback"]
    assert enriched["success"] is False
    assert feedback["status"] == "verification_failed"
    assert feedback["error_type"] == "spec_contradiction"


def test_vacuous_verification_context_diagnostic_is_contradiction_evidence() -> None:
    from agent.unknown_triage import contradiction_override

    report = {
        "status": "failed",
        "failure_type": "invariant_violated",
        "reason": "Logic contradiction.",
        "diagnostics": [
            "vacuous verification context in atom `f`: requires and body constraints are unsatisfiable together"
        ],
    }
    override = contradiction_override(report)
    assert override is not None
    assert "vacuous_verification_context" in override["spec_failure"]["signals"]


def test_unknown_triage_is_atom_scoped_in_multi_atom_verification_input() -> None:
    verification = {
        "status": "inconclusive",
        "diagnostics": [
            {
                "atom": "g",
                "code": "cover_solver_unknown",
                "message": "Z3 returned unknown while checking cover clause",
                "tags": ["failed", "z3_cover_solver_unknown"],
            }
        ],
    }
    f_entry = classify_outcome("f", validation={"solver_unknown": True}, validation_ref=None, verification=verification, verification_ref=None)
    g_entry = classify_outcome("g", validation={"solver_unknown": True}, validation_ref=None, verification=verification, verification_ref=None)
    assert "unknown_triage" not in f_entry
    assert g_entry["unknown_triage"]["schema"] == "mumei-agent.unknown-triage/v1"


def test_nested_constraint_budget_failure_type_is_triage_input() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown(
        {
            "status": "inconclusive",
            "diagnostics": [{"atom": "f", "failure_type": "constraint_budget_exceeded"}],
        }
    )
    assert artifact is not None
    categories = {entry["category"] for entry in artifact["categories"]}
    assert "solver_timeout_or_resource_limit" in categories


def test_implementation_body_multiplication_is_not_semantic_triage_evidence() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown(
        {"z3_result_class": "unknown"},
        "atom square(x: i64) -> i64\nrequires: x >= 0;\nensures: result >= x;\nbody: x * x;\n",
    )
    assert artifact is not None
    categories = {entry["category"] for entry in artifact["categories"]}
    assert "nonlinear_arithmetic" not in categories


def test_inline_implementation_body_is_not_semantic_triage_evidence() -> None:
    from agent.unknown_triage import classify_unknown

    artifact = classify_unknown(
        {"z3_result_class": "unknown"},
        "atom square(x: i64) -> i64 requires: x >= 0; ensures: result >= x; body: x * x;",
    )
    assert artifact is not None
    categories = {entry["category"] for entry in artifact["categories"]}
    assert "nonlinear_arithmetic" not in categories


def test_raw_error_report_text_is_contradiction_evidence() -> None:
    from agent.unknown_triage import contradiction_override

    override = contradiction_override({"raw": "Verification failed: requires_unsat"})
    assert override is not None
    assert override["failure_type"] == "spec_contradiction"

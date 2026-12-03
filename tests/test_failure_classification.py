"""Tests for the failure-classification evidence artifact (mumei-agent#1520)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.failure_classification import (
    BOUNDARY_TEXT,
    CLASSIFICATION_CATEGORIES,
    SCHEMA,
    build_classification_artifact,
    classify_outcome,
    validate_classification_artifact,
)

REPO = Path(__file__).resolve().parents[1]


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

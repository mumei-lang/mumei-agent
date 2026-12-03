"""Multi-atom verification-input parsing tests (#1530).

Shapes here mirror the real `mumei verify --json` output captured from the
verifier: per-atom evidence lives only in diagnostics keyed by exact atom
name; top-level failure_type echoes the first failure and must never leak
across atoms."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.failure_classification import (
    _validation_atom_signals,
    build_classification_artifact,
    classify_outcome,
)


def _validation(atom: str = "f", contradiction: bool = False, solver_valid: bool = True) -> dict:
    checks = {
        "precondition_satisfiability": {
            "status": "invalid" if contradiction else "valid",
            "findings": [] if not contradiction else ["requires unsatisfiable"],
            "basis": "solver",
        },
        "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
    }
    if not solver_valid:
        checks = {"precondition_satisfiability": {"status": "not_checkable", "findings": [], "basis": "solver"}}
    raw = {"schema": "x", "atoms": [{"atom": atom, "checks": checks, "status": "valid"}]}
    return _validation_atom_signals(raw, atom)


def _real_failed_diag(atom: str, ftype: str = "postcondition_violated") -> dict:
    """Shape captured from real `mumei verify --json` output."""
    return {
        "atom": atom,
        "code": "failed",
        "failure_type": ftype,
        "message": "Verification Error: Postcondition (ensures) is not satisfied.",
        "severity": "error",
        "tags": ["failed", "z3_sat"],
    }


def test_multiatom_counterexample_binds_only_target_atom() -> None:
    verification = {
        "status": "failed",
        "failure_type": "postcondition_violated",  # top-level echo of FIRST failure
        "verified": 1,
        "diagnostics": [_real_failed_diag("bad_atom")],
    }
    out = classify_outcome("good_atom", validation=_validation("good_atom"), validation_ref=None, verification=verification, verification_ref=None)
    # target atom has no diagnostics — top-level echo must not leak in
    assert out["category"] == "inconclusive"
    assert not any(r["kind"] == "verification_counterexample" for r in out["evidence_refs"])

    out_target = classify_outcome("bad_atom", validation=_validation("bad_atom"), validation_ref=None, verification=verification, verification_ref=None)
    assert out_target["category"] == "implementation_defect_candidate"


def test_multiatom_mixed_diagnostics_per_atom_scoping() -> None:
    verification = {
        "status": "failed",
        "failure_type": "postcondition_violated",
        "diagnostics": [
            _real_failed_diag("alpha", "division_by_zero"),
            _real_failed_diag("beta", "postcondition_violated"),
        ],
    }
    a = classify_outcome("alpha", validation=_validation("alpha"), validation_ref=None, verification=verification, verification_ref=None)
    b = classify_outcome("beta", validation=_validation("beta"), validation_ref=None, verification=verification, verification_ref=None)
    assert a["category"] == "implementation_defect_candidate"
    assert b["category"] == "implementation_defect_candidate"
    missing = classify_outcome("gamma", validation=_validation("gamma"), validation_ref=None, verification=verification, verification_ref=None)
    assert missing["category"] == "inconclusive"


def test_target_atom_absent_never_treated_as_evidence() -> None:
    verification = {"status": "failed", "failure_type": "spec_lowering_failed", "diagnostics": [_real_failed_diag("other")]}
    out = classify_outcome("mine", validation=_validation("mine"), validation_ref=None, verification=verification, verification_ref=None)
    assert out["category"] == "inconclusive"


def test_duplicate_conflicting_atom_diagnostics_fail_closed() -> None:
    verification = {
        "status": "failed",
        "diagnostics": [
            _real_failed_diag("f", "postcondition_violated"),
            _real_failed_diag("f", "division_by_zero"),
        ],
    }
    out = classify_outcome("f", validation=_validation("f"), validation_ref=None, verification=verification, verification_ref=None)
    # ambiguous duplicates → no counterexample evidence → inconclusive
    assert out["category"] == "inconclusive"


def test_duplicate_identical_diagnostics_still_evidence() -> None:
    verification = {
        "status": "failed",
        "diagnostics": [_real_failed_diag("f"), dict(_real_failed_diag("f"))],
    }
    out = classify_outcome("f", validation=_validation("f"), validation_ref=None, verification=verification, verification_ref=None)
    assert out["category"] == "implementation_defect_candidate"


def test_file_level_diagnostic_establishes_nothing_per_atom() -> None:
    verification = {
        "status": "input_error",
        "exit_code": 4,
        "diagnostics": [{"atom": "", "code": "input_error", "message": "Syntax error(s)", "severity": "error", "tags": []}],
    }
    out = classify_outcome("f", validation=_validation("f"), validation_ref=None, verification=verification, verification_ref=None)
    assert out["category"] == "inconclusive"
    assert not any(r["kind"] == "verification_counterexample" for r in out["evidence_refs"])


def test_malformed_verification_input_is_inconclusive_not_crash() -> None:
    out = classify_outcome("f", validation=_validation("f"), validation_ref=None, verification="not-a-dict", verification_ref=None)
    assert out["category"] == "inconclusive"
    out2 = classify_outcome("f", validation=_validation("f"), validation_ref=None, verification={"diagnostics": "oops"}, verification_ref=None)
    assert out2["category"] == "inconclusive"


def test_single_atom_toplevel_unverifiable_backward_compatible() -> None:
    verification = {"status": "unverifiable", "failure_type": "unverifiable"}
    out = classify_outcome("f", validation=_validation("f", solver_valid=False), validation_ref=None, verification=verification, verification_ref=None)
    assert out["category"] == "solver_limitation"


def test_toplevel_spec_lowering_scoped_when_other_atoms_present() -> None:
    verification = {
        "status": "failed",
        "failure_type": "spec_lowering_failed",
        "diagnostics": [{"atom": "other", "failure_type": "spec_lowering_failed", "severity": "error", "message": "x", "tags": []}],
    }
    out = classify_outcome("mine", validation=_validation("mine"), validation_ref=None, verification=verification, verification_ref=None)
    assert out["category"] == "inconclusive"


def test_spec_lowering_diag_for_target_is_not_counterexample() -> None:
    verification = {
        "status": "failed",
        "diagnostics": [{"atom": "f", "failure_type": "spec_lowering_failed", "severity": "error", "message": "cannot lower", "tags": []}],
    }
    out = classify_outcome("f", validation=_validation("f", solver_valid=False), validation_ref=None, verification=verification, verification_ref=None)
    # spec lowering failure means no proof attempt — nothing established (F1-honest),
    # and critically never counterexample evidence
    assert out["category"] == "not_established"
    assert not any(r["kind"] == "verification_counterexample" for r in out["evidence_refs"])


def test_digest_binding_stable_and_change_sensitive(tmp_path: Path) -> None:
    validation_payload = {"schema": "x", "atoms": [{"atom": "f", "checks": {"precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"}, "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"}}, "status": "valid"}]}
    vpath = tmp_path / "validation.json"
    vpath.write_text(json.dumps(validation_payload))
    verification = {"status": "failed", "diagnostics": [_real_failed_diag("f")]}
    vf = tmp_path / "verify.json"
    vf.write_text(json.dumps(verification))
    a1 = build_classification_artifact(["f"], validation_path=vpath, verification_path=vf)
    a2 = build_classification_artifact(["f"], validation_path=vpath, verification_path=vf)
    assert a1["inputs"]["verification"]["sha256"] == a2["inputs"]["verification"]["sha256"]
    assert a1["inputs"]["verification"]["sha256"] == hashlib.sha256(vf.read_bytes()).hexdigest()
    verification["verified"] = 99
    vf.write_text(json.dumps(verification))
    a3 = build_classification_artifact(["f"], validation_path=vpath, verification_path=vf)
    assert a3["inputs"]["verification"]["sha256"] != a1["inputs"]["verification"]["sha256"]


def test_real_shape_counterexample_end_to_end(tmp_path: Path) -> None:
    """Full shape captured verbatim from real `mumei verify --json` multi-atom output."""
    validation_payload = {"schema": "x", "atoms": [
        {"atom": "good", "checks": {"precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"}, "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"}}, "status": "valid"},
        {"atom": "wrong_ensures", "checks": {"precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"}, "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"}}, "status": "valid"},
    ]}
    vpath = tmp_path / "validation.json"
    vpath.write_text(json.dumps(validation_payload))
    # verbatim shape from real verifier run (multi2.mm)
    verify_real = {
        "diagnostics": [{"atom": "wrong_ensures", "code": "failed", "failure_type": "postcondition_violated",
                          "message": "Verification Error: Postcondition (ensures) is not satisfied.",
                          "severity": "error", "tags": ["failed", "z3_sat"]}],
        "escalation_candidates": 0, "exit_code": 1, "failed": 1, "failure_type": "postcondition_violated",
        "inferred_invariants": {}, "infra_errors": 0, "skipped": 0, "skipped_clauses": 0,
        "status": "failed", "unverifiable": 0, "verified": 1, "warnings": [], "z3_version": "4.14.1.0",
    }
    vf = tmp_path / "verify.json"
    vf.write_text(json.dumps(verify_real))
    artifact = build_classification_artifact(["good", "wrong_ensures"], validation_path=vpath, verification_path=vf)
    by_atom = {c["atom"]: c for c in artifact["classifications"]}
    assert by_atom["wrong_ensures"]["category"] == "implementation_defect_candidate"
    assert by_atom["good"]["category"] == "inconclusive"
    assert not any(r["kind"] == "verification_counterexample" for r in by_atom["good"]["evidence_refs"])

"""Audit-layer failure-classification evidence integration tests (#1532)."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.failure_classification import build_classification_artifact
from agent.spec_quality_evidence import (
    assess_failure_classification,
    assess_spec_quality,
)


def _evidence_dir(tmp_path: Path, categories: list[str] | None = None, atoms: list[str] | None = None) -> Path:
    atoms = atoms or ["f"]
    checks = {
        "precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"},
        "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
    }
    validation = {"schema": "x", "atoms": [{"atom": a, "checks": checks, "status": "valid"} for a in atoms]}
    vpath = tmp_path / "spec-validation.json"
    vpath.write_text(json.dumps(validation))
    verification = {
        "status": "failed",
        "diagnostics": [
            {"atom": a, "code": "failed", "failure_type": "postcondition_violated",
             "message": "Verification Error: Postcondition (ensures) is not satisfied.",
             "severity": "error", "tags": ["failed", "z3_sat"]}
            for a in atoms
        ],
    } if categories is None else None
    vf = tmp_path / "verify.json"
    if verification:
        vf.write_text(json.dumps(verification))
    artifact = build_classification_artifact(atoms, validation_path=vpath, verification_path=vf if verification else None)
    (tmp_path / "failure-classification.json").write_text(json.dumps(artifact))
    return tmp_path


def test_missing_artifact_is_not_established(tmp_path: Path) -> None:
    out = assess_failure_classification(tmp_path / "failure-classification.json")
    assert out["status"] == "not_established"
    assert "not supplied" in out["reason"]


def test_malformed_artifact_is_not_established(tmp_path: Path) -> None:
    (tmp_path / "failure-classification.json").write_text("{broken")
    out = assess_failure_classification(tmp_path / "failure-classification.json")
    assert out["status"] == "not_established"


def test_invalid_schema_is_not_established(tmp_path: Path) -> None:
    (tmp_path / "failure-classification.json").write_text(json.dumps({"schema": "bogus", "classifications": []}))
    out = assess_failure_classification(tmp_path / "failure-classification.json")
    assert out["status"] == "not_established"


def test_candidate_evidence_established_with_exact_categories(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path)
    out = assess_failure_classification(d / "failure-classification.json")
    assert out["status"] == "established"
    assert out["category_counts"]["implementation_defect_candidate"] == 1
    assert out["per_atom"]["f"] == "implementation_defect_candidate"
    # categories surfaced verbatim — never reinterpreted
    assert "correctness" not in json.dumps(out).lower() or "never implementation correctness" in out["reason"]


def test_multi_atom_categories_not_mixed(tmp_path: Path) -> None:
    atoms = ["alpha", "beta"]
    d = _evidence_dir(tmp_path, atoms=atoms)
    # break beta: remove its diagnostics so only alpha has counterexample evidence
    artifact = json.loads((d / "failure-classification.json").read_text())
    verify = json.loads((d / "verify.json").read_text())
    verify["diagnostics"] = [x for x in verify["diagnostics"] if x["atom"] == "alpha"]
    (d / "verify.json").write_text(json.dumps(verify))
    artifact = build_classification_artifact(atoms, validation_path=d / "spec-validation.json", verification_path=d / "verify.json")
    (d / "failure-classification.json").write_text(json.dumps(artifact))
    out = assess_failure_classification(d / "failure-classification.json")
    assert out["per_atom"]["alpha"] == "implementation_defect_candidate"
    assert out["per_atom"]["beta"] == "inconclusive"
    assert out["status"] == "weak"  # partial evidence never reads established


def test_all_inconclusive_is_unsupported(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path, categories=[])
    out = assess_failure_classification(d / "failure-classification.json")
    assert out["status"] == "unsupported"


def test_artifact_digest_binding_exact_bytes(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path)
    out = assess_failure_classification(d / "failure-classification.json")
    expected = hashlib.sha256((d / "failure-classification.json").read_bytes()).hexdigest()
    assert out["artifact_sha256"] == expected


def test_input_digest_mismatch_is_stale_not_established(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path)
    # mutate the validation input after classification was built — binding now stale
    validation = json.loads((d / "spec-validation.json").read_text())
    validation["touched"] = True
    (d / "spec-validation.json").write_text(json.dumps(validation))
    out = assess_failure_classification(d / "failure-classification.json")
    assert out["status"] == "not_established"
    assert "stale" in out["reason"]


def test_unresolvable_input_fails_closed_not_established(tmp_path: Path) -> None:
    """Producer self-report is never trusted: input bytes that cannot be
    re-verified degrade the layer to not_established (#1532 review)."""
    d = _evidence_dir(tmp_path)
    (d / "spec-validation.json").unlink()
    (d / "verify.json").unlink()
    out = assess_failure_classification(d / "failure-classification.json")
    assert out["status"] == "not_established"
    assert "re-verified" in out["reason"]
    assert any("not resolvable" in n for n in out["binding_notes"])
    # degradation is layer-local: other layers unaffected
    quality = assess_spec_quality(d)
    assert quality["layers"]["failure_classification"]["status"] == "not_established"


def test_contradiction_candidate_path(tmp_path: Path) -> None:
    checks = {
        "precondition_satisfiability": {"status": "invalid", "findings": ["requires unsatisfiable"], "basis": "solver"},
        "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
    }
    validation = {"schema": "x", "atoms": [{"atom": "f", "checks": checks, "status": "invalid"}]}
    vpath = tmp_path / "spec-validation.json"
    vpath.write_text(json.dumps(validation))
    artifact = build_classification_artifact(["f"], validation_path=vpath)
    (tmp_path / "failure-classification.json").write_text(json.dumps(artifact))
    out = assess_failure_classification(tmp_path / "failure-classification.json")
    assert out["per_atom"]["f"] == "specification_defect_candidate"
    assert out["status"] == "established"


def test_solver_limitation_is_checkability_evidence(tmp_path: Path) -> None:
    checks = {
        "precondition_satisfiability": {"status": "not_checkable", "findings": [], "basis": "solver"},
    }
    validation = {"schema": "x", "atoms": [{"atom": "f", "checks": checks, "status": "unknown"}]}
    vpath = tmp_path / "spec-validation.json"
    vpath.write_text(json.dumps(validation))
    verification = {"status": "unverifiable", "failure_type": "unverifiable"}
    vf = tmp_path / "verify.json"
    vf.write_text(json.dumps(verification))
    artifact = build_classification_artifact(["f"], validation_path=vpath, verification_path=vf)
    (tmp_path / "failure-classification.json").write_text(json.dumps(artifact))
    out = assess_failure_classification(tmp_path / "failure-classification.json")
    assert out["per_atom"]["f"] == "solver_limitation"


def test_spec_quality_aggregates_layer(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path)
    out = assess_spec_quality(d)
    assert "failure_classification" in out["layers"]
    assert out["layers"]["failure_classification"]["status"] == "established"


def test_absent_layer_backward_compatible(tmp_path: Path) -> None:
    out = assess_spec_quality(tmp_path)
    layer = out["layers"]["failure_classification"]
    assert layer["status"] == "not_established"
    assert layer["reason"] == "artifact not supplied"


def test_overclaim_vocabulary_rejected_in_artifact(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path)
    artifact = json.loads((d / "failure-classification.json").read_text())
    artifact["classifications"][0]["approval"] = {"state": "approved"}
    (d / "failure-classification.json").write_text(json.dumps(artifact))
    out = assess_failure_classification(d / "failure-classification.json")
    assert out["status"] == "not_established"


def test_layer_never_changes_other_layers_or_verdict(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path)
    with_fc = assess_spec_quality(d)
    (d / "failure-classification.json").unlink()
    without_fc = assess_spec_quality(d)
    for layer in ("requirement_traceability", "spec_refinement_review", "spec_validation", "contract_fidelity"):
        assert with_fc["layers"][layer] == without_fc["layers"][layer]


def test_input_ref_without_digest_fails_closed(tmp_path: Path) -> None:
    d = _evidence_dir(tmp_path)
    artifact = json.loads((d / "failure-classification.json").read_text())
    artifact["inputs"]["validation"] = {"note": "no path or digest"}
    (d / "failure-classification.json").write_text(json.dumps(artifact))
    out = assess_failure_classification(d / "failure-classification.json")
    assert out["status"] == "not_established"

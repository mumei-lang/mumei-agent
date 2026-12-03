"""Refinement-candidate artifact tests (#1534)."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.failure_classification import build_classification_artifact
from agent.spec_refinement_candidates import (
    CANDIDATE_KINDS,
    build_candidates_artifact,
    generate_candidates,
    validate_candidates_artifact,
)


def _validation_file(tmp_path: Path, checks: dict, atom: str = "f") -> Path:
    validation = {"schema": "x", "atoms": [{"atom": atom, "checks": checks, "status": "valid"}]}
    p = tmp_path / "spec-validation.json"
    p.write_text(json.dumps(validation))
    return p


VALID = {
    "precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"},
    "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
}
CONTRA = {
    "precondition_satisfiability": {"status": "invalid", "findings": ["requires unsat"], "basis": "solver"},
    "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
}
VACUOUS = {
    "precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"},
    "postcondition_vacuity": {"status": "warning", "findings": ["vacuity witness"], "basis": "solver"},
}
NOTCHECK = {"precondition_satisfiability": {"status": "not_checkable", "findings": [], "basis": "solver"}}


def _build(tmp_path, checks=VALID, with_cex=False):
    vpath = _validation_file(tmp_path, checks)
    cpath = None
    if with_cex:
        verification = {"status": "failed", "diagnostics": [
            {"atom": "f", "code": "failed", "failure_type": "postcondition_violated", "message": "cex", "severity": "error", "tags": ["failed", "z3_sat"]}]}
        vf = tmp_path / "verify.json"
        vf.write_text(json.dumps(verification))
        cpath = tmp_path / "failure-classification.json"
        cpath.write_text(json.dumps(build_classification_artifact(["f"], validation_path=vpath, verification_path=vf)))
    return vpath, cpath


def test_vacuity_warning_yields_reviewable_candidate(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VACUOUS)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    assert len(art["candidates"]) == 1
    c = art["candidates"][0]
    assert c["kind"] == "resolve_vacuity"
    assert c["clause"] == "ensures"
    assert c["proposed_clause_text"] is None  # never guessed
    assert c["approval"] == {"state": "unreviewed"}
    assert validate_candidates_artifact(art) == []


def test_contradiction_candidate(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, CONTRA)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    c = art["candidates"][0]
    assert c["kind"] == "resolve_contradiction"
    assert c["clause"] == "requires"
    assert c["proposed_clause_text"] is None


def test_clean_validation_yields_no_candidates(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VALID)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    assert art["candidates"] == []
    assert art["generation_status"] == "complete"


def test_solver_limitation_produces_no_spec_edit(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, NOTCHECK)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    assert len(art["candidates"]) == 1
    c = art["candidates"][0]
    assert c["kind"] == "solver_limitation_no_candidate"
    assert c["proposed_clause_text"] is None
    assert "never" in c["expected_impact"]


def test_counterexample_is_human_decision_not_spec_edit(tmp_path: Path) -> None:
    vpath, cpath = _build(tmp_path, VALID, with_cex=True)
    art = build_candidates_artifact(validation_path=vpath, classification_path=cpath, created_at="t")
    assert len(art["candidates"]) == 1
    c = art["candidates"][0]
    assert c["kind"] == "human_decision_required"
    assert c["proposed_clause_text"] is None
    assert "does not by itself distinguish" in c["rationale"]


def test_missing_validation_fails_closed(tmp_path: Path) -> None:
    art = build_candidates_artifact(validation_path=tmp_path / "nope.json", created_at="t")
    assert art["generation_status"] == "not_established"
    assert art["candidates"] == []


def test_malformed_validation_fails_closed(tmp_path: Path) -> None:
    bad = tmp_path / "spec-validation.json"
    bad.write_text("{broken")
    art = build_candidates_artifact(validation_path=bad, created_at="t")
    assert art["generation_status"] == "not_established"
    assert art["candidates"] == []


def test_malformed_classification_excluded_not_fabricated(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VACUOUS)
    bad = tmp_path / "failure-classification.json"
    bad.write_text("{broken")
    art = build_candidates_artifact(validation_path=vpath, classification_path=bad, created_at="t")
    # validation-only candidates survive; malformation noted, never crash
    assert art["generation_status"] == "complete"
    assert "malformed" in art["generation_note"]
    assert art["candidates"][0]["kind"] == "resolve_vacuity"


def test_digest_binding_stable_and_change_sensitive(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VALID)
    a1 = build_candidates_artifact(validation_path=vpath, created_at="t")
    assert a1["inputs"]["validation"]["sha256"] == hashlib.sha256(vpath.read_bytes()).hexdigest()
    vpath.write_text(json.dumps({"schema": "x", "atoms": [{"atom": "f", "checks": CONTRA, "status": "invalid"}]}))
    a2 = build_candidates_artifact(validation_path=vpath, created_at="t")
    assert a2["inputs"]["validation"]["sha256"] != a1["inputs"]["validation"]["sha256"]


def test_approval_fabrication_is_structural_failure(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VACUOUS)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    art["candidates"][0]["approval"] = {"state": "human_reviewed"}
    assert validate_candidates_artifact(art) != []
    art2 = build_candidates_artifact(validation_path=vpath, created_at="t")
    art2["candidates"][0]["approved"] = True
    assert validate_candidates_artifact(art2) != []


def test_out_of_vocabulary_kind_rejected(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VACUOUS)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    art["candidates"][0]["kind"] = "auto_fix"
    assert validate_candidates_artifact(art) != []


def test_candidate_without_evidence_refs_rejected(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VACUOUS)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    art["candidates"][0]["evidence_refs"] = []
    assert validate_candidates_artifact(art) != []


def test_multiatom_scoping(tmp_path: Path) -> None:
    validation = {"schema": "x", "atoms": [
        {"atom": "alpha", "checks": CONTRA, "status": "invalid"},
        {"atom": "beta", "checks": VACUOUS, "status": "warning"},
        {"atom": "gamma", "checks": VALID, "status": "valid"},
    ]}
    vpath = tmp_path / "spec-validation.json"
    vpath.write_text(json.dumps(validation))
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    by_atom = {c["atom"]: c["kind"] for c in art["candidates"]}
    assert by_atom == {"alpha": "resolve_contradiction", "beta": "resolve_vacuity"}
    assert "gamma" not in by_atom  # explicit absence


def test_kinds_pinned() -> None:
    assert CANDIDATE_KINDS == {
        "strengthen_postcondition", "add_missing_precondition", "resolve_vacuity",
        "resolve_contradiction", "human_decision_required", "solver_limitation_no_candidate",
    }


def test_end_to_end_discover_spec(tmp_path: Path) -> None:
    """Pipeline integration: candidates artifact emitted atomically with validation."""
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# Requirements\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
    out = tmp_path / "out"
    import argparse
    parser = build_parser(argparse.ArgumentParser())
    args = parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec), "--validate-spec", "--no-solver"])
    main(args)
    candidates_file = out / "spec-refinement-candidates.json"
    assert candidates_file.exists()
    art = json.loads(candidates_file.read_text())
    assert art["schema"] == "mumei-agent.spec-refinement-candidates/v1"
    assert validate_candidates_artifact(art) == []
    # inputs digest-bound
    assert art["inputs"]["validation"]["sha256"] == hashlib.sha256((out / "spec-validation.json").read_bytes()).hexdigest()


def _valid_artifact(tmp_path: Path):
    vpath, _ = _build(tmp_path, VACUOUS)
    return build_candidates_artifact(validation_path=vpath, created_at="t")


def test_canonical_unreviewed_approval_accepted(tmp_path: Path) -> None:
    art = _valid_artifact(tmp_path)
    assert validate_candidates_artifact(art) == []
    assert art["candidates"][0]["approval"] == {"state": "unreviewed"}


def test_approval_adjacent_key_smuggling_rejected(tmp_path: Path) -> None:
    smuggled_keys = [
        "approval_actor",
        "approvalState",
        "approval_state",
        "approved_by",
        "ApprovalActor",
        "approvedat",
        "APPROVAL",
    ]
    for key in smuggled_keys:
        art = _valid_artifact(tmp_path)
        art["candidates"][0][key] = "smuggled"
        problems = validate_candidates_artifact(art)
        assert problems != [], f"{key} must be rejected"
        assert any("approval-state field" in problem for problem in problems), (key, problems)


def test_extra_keys_inside_canonical_approval_object_rejected(tmp_path: Path) -> None:
    for extra in ["actor", "timestamp", "state_note"]:
        art = _valid_artifact(tmp_path)
        art["candidates"][0]["approval"] = {"state": "unreviewed", extra: "x"}
        problems = validate_candidates_artifact(art)
        assert problems != [], f"approval.{extra} must be rejected"
        assert any(f"approval.{extra}" in problem for problem in problems), problems


def test_nested_approval_smuggling_rejected(tmp_path: Path) -> None:
    for location in [
        {"metadata": {"approvalState": "x"}},
        {"metadata": {"nested": {"approval_actor": "x"}}},
        {"notes": [{"approval": "x"}]},
        {"evidence_detail": {"approved_by": "x"}},
    ]:
        art = _valid_artifact(tmp_path)
        art["candidates"][0].update(location)
        problems = validate_candidates_artifact(art)
        assert problems != [], f"{location} must be rejected"


def test_unrelated_keys_not_over_rejected(tmp_path: Path) -> None:
    # Legitimate keys without approval semantics must not trip the conservative
    # matcher — the rule is narrow machine-key matching, not english stemming.
    art = _valid_artifact(tmp_path)
    art["candidates"][0]["note"] = "a reviewer-facing note"
    art["candidates"][0]["priority"] = "low"
    art["candidates"][0]["state_of_the_art"] = "mentioned but not approval state"
    assert validate_candidates_artifact(art) == []


def test_fabricated_approved_state_variants_rejected(tmp_path: Path) -> None:
    for state in ["approved", "reviewed", "human_reviewed", "accepted"]:
        art = _valid_artifact(tmp_path)
        art["candidates"][0]["approval"] = {"state": state}
        assert validate_candidates_artifact(art) != [], state


def test_vacuity_rationale_does_not_claim_trivial_satisfiability(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, VACUOUS)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    vacuity = [c for c in art["candidates"] if c["kind"] == "resolve_vacuity"]
    assert len(vacuity) == 1
    rationale = vacuity[0]["rationale"]
    assert "satisfied trivially" not in rationale
    assert "trivially" not in rationale
    # the accurate claim survives: weak discrimination in measured dimensions
    assert "measured dimensions" in rationale
    assert "not logical trivial satisfiability" in rationale


def test_contradiction_rationale_unchanged(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, CONTRA)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    contradiction = [c for c in art["candidates"] if c["kind"] == "resolve_contradiction"]
    assert len(contradiction) == 1
    assert "jointly unsatisfiable" in contradiction[0]["rationale"]
    assert "human decision" in contradiction[0]["rationale"]


def test_solver_limitation_and_human_decision_candidates_unchanged(tmp_path: Path) -> None:
    vpath, _ = _build(tmp_path, NOTCHECK)
    art = build_candidates_artifact(validation_path=vpath, created_at="t")
    kinds = [c["kind"] for c in art["candidates"]]
    assert "solver_limitation_no_candidate" in kinds
    for candidate in art["candidates"]:
        assert candidate["proposed_clause_text"] is None
        assert candidate["approval"] == {"state": "unreviewed"}


def test_digest_stability_after_hardening(tmp_path: Path) -> None:
    # Same inputs still produce byte-identical artifacts; changing inputs still
    # change digests — hardening must not perturb the binding discipline.
    first = _valid_artifact(tmp_path)
    second = _valid_artifact(tmp_path)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_malformed_inputs_still_fail_closed(tmp_path: Path) -> None:
    assert validate_candidates_artifact(None) != []
    assert validate_candidates_artifact([]) != []
    assert validate_candidates_artifact({"schema": "wrong"}) != []
    art = _valid_artifact(tmp_path)
    art["candidates"][0]["rationale"] = ""
    assert validate_candidates_artifact(art) != []

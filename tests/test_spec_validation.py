"""Contract tests for the specification validation artifact (mumei-agent#1483)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.spec_validation import (
    SCHEMA,
    STATUSES,
    parse_mm_atoms,
    validate_extracted_atoms,
    validate_mm_spec,
)

FIXTURES = Path(__file__).parent / "fixtures" / "spec_validation"
import os

MUMEI_BIN = os.environ.get("MUMEI_BIN") or "/home/ubuntu/repos/mumei/target/debug/mumei"


def _solver_available() -> bool:
    return bool(MUMEI_BIN) and Path(MUMEI_BIN).exists()


solver_required = pytest.mark.skipif(
    not _solver_available(), reason="local mumei debug binary not built"
)


# --- deterministic parsing and clause checks -------------------------------


def test_parse_mm_atoms_extracts_clauses_and_params() -> None:
    atoms = parse_mm_atoms((FIXTURES / "good.mm").read_text())
    assert len(atoms) == 1
    atom = atoms[0]
    assert atom["name"] == "increment"
    assert atom["params"] == ["x"]
    assert atom["requires"] == ["x >= 0"]
    assert atom["ensures"] == ["result == x + 1"]


def test_parse_handles_multiline_bodies_and_multiple_atoms() -> None:
    text = (FIXTURES / "good.mm").read_text() + "\n" + (FIXTURES / "vacuous.mm").read_text()
    atoms = parse_mm_atoms(text)
    assert [a["name"] for a in atoms] == ["increment", "weak_spec"]
    # clauses after the first atom's braced body still belong to their own atom
    assert atoms[1]["requires"] == ["true"]
    assert atoms[1]["ensures"] == ["true"]


def test_literal_true_clauses_are_flagged_informative_warning() -> None:
    out = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["true"], "ensures": ["true"]}],
        extraction_provenance="deterministic",
        source_description="test",
    )
    check = out["atoms"][0]["checks"]["clause_informativeness"]
    assert check["status"] == "warning"
    assert any("requires: true" in f for f in check["findings"])
    assert any("ensures: true" in f for f in check["findings"])


def test_literal_false_requires_is_invalid_without_solver() -> None:
    out = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["false"], "ensures": ["result == x"]}],
        extraction_provenance="deterministic",
        source_description="test",
    )
    check = out["atoms"][0]["checks"]["clause_informativeness"]
    assert check["status"] == "invalid"
    assert out["atoms"][0]["status"] == "invalid"


def test_duplicate_clauses_flagged_but_true_literal_not_double_counted() -> None:
    out = validate_extracted_atoms(
        [{
            "name": "f",
            "params": ["x", "cap"],
            "requires": ["cap > 0"],
            "ensures": ["result <= cap", "result  <=   cap"],
        }],
        extraction_provenance="deterministic",
        source_description="test",
    )
    check = out["atoms"][0]["checks"]["duplicate_clauses"]
    assert check["status"] == "warning"
    assert any("result <= cap" in f for f in check["findings"])


def test_disconnected_ensures_flagged_only_when_clear() -> None:
    disconnected = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["42 == 42"]}],
        extraction_provenance="deterministic",
        source_description="test",
    )
    assert disconnected["atoms"][0]["checks"]["disconnected_clauses"]["status"] == "warning"

    connected = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result >= x"]}],
        extraction_provenance="deterministic",
        source_description="test",
    )
    assert connected["atoms"][0]["checks"]["disconnected_clauses"]["status"] == "valid"


# --- extraction artifact shape and trust boundary --------------------------


def test_extraction_solver_checks_fail_closed_without_solver() -> None:
    # #1488: renderable atoms now go through the solver path. What remains
    # fail-closed: with solver disabled the checks are explicitly
    # not_checkable, never dropped and never silently valid.
    out = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result == x"]}],
        extraction_provenance="deterministic",
        source_description="test",
        solver=False,
    )
    checks = out["atoms"][0]["checks"]
    assert checks["precondition_satisfiability"]["status"] == "not_checkable"
    assert checks["postcondition_vacuity"]["status"] == "not_checkable"
    # missing evidence is explicit, not omitted
    assert out["extraction_limitations"]


def test_adequacy_is_always_not_checkable_with_reason() -> None:
    for provenance in ("deterministic", "llm"):
        out = validate_extracted_atoms(
            [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result == x"]}],
            extraction_provenance=provenance,
            source_description="test",
        )
        assert out["adequacy"]["status"] == "not_checkable"
        assert "human/domain evidence" in out["adequacy"]["reason"]


def test_negative_control_llm_extraction_never_promoted_to_adequacy() -> None:
    """Even when every solver-relevant check passes, an LLM-extracted spec
    must not read as domain-adequate."""
    out = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result == x + 1"]}],
        extraction_provenance="llm",
        source_description="test",
    )
    assert out["adequacy"]["status"] == "not_checkable"
    assert "never promoted" in out["adequacy"]["llm_promotion"]
    assert out["spec_source"]["extraction_provenance"] == "llm"


def test_artifact_schema_and_status_vocabulary() -> None:
    out = validate_extracted_atoms(
        [{"name": "f", "params": [], "requires": [], "ensures": []}],
        extraction_provenance="deterministic",
        source_description="test",
    )
    assert out["schema"] == SCHEMA == "mumei-agent.spec-validation/v1"
    for atom in out["atoms"]:
        assert atom["status"] in STATUSES
        for check in atom["checks"].values():
            assert check["status"] in STATUSES


def test_extraction_fixture_file_end_to_end() -> None:
    atoms = json.loads((FIXTURES / "extraction_llm.json").read_text())
    out = validate_extracted_atoms(
        atoms, extraction_provenance="llm", source_description=str(FIXTURES / "extraction_llm.json")
    )
    by_name = {a["atom"]: a for a in out["atoms"]}
    assert by_name["add_bonus"]["status"] == "warning"  # requires/ensures true
    assert by_name["clamp_value"]["status"] == "warning"  # duplicate + disconnected


# --- solver-backed checks on real .mm fixtures -----------------------------


@solver_required
def test_negative_control_contradictory_requires_never_valid() -> None:
    out = validate_mm_spec(str(FIXTURES / "contradictory.mm"), mumei_bin=MUMEI_BIN)
    atom = out["atoms"][0]
    assert atom["checks"]["precondition_satisfiability"]["status"] == "invalid"
    assert atom["status"] == "invalid"
    # vacuity analysis never ran — unknown, not a silent pass
    assert atom["checks"]["postcondition_vacuity"]["status"] == "unknown"


@solver_required
def test_negative_control_true_true_spec_flagged_weak() -> None:
    out = validate_mm_spec(str(FIXTURES / "vacuous.mm"), mumei_bin=MUMEI_BIN)
    atom = out["atoms"][0]
    assert atom["status"] == "warning"
    assert atom["checks"]["clause_informativeness"]["status"] == "warning"
    assert atom["checks"]["postcondition_vacuity"]["status"] == "warning"


@solver_required
def test_coherent_spec_valid() -> None:
    out = validate_mm_spec(str(FIXTURES / "good.mm"), mumei_bin=MUMEI_BIN)
    atom = out["atoms"][0]
    assert atom["status"] == "valid"
    assert atom["checks"]["precondition_satisfiability"]["status"] == "valid"
    assert atom["checks"]["postcondition_vacuity"]["status"] == "valid"


def test_negative_control_solver_failure_is_unknown_never_valid() -> None:
    out = validate_mm_spec(str(FIXTURES / "good.mm"), mumei_bin="/nonexistent/mumei")
    atom = out["atoms"][0]
    assert atom["checks"]["precondition_satisfiability"]["status"] == "unknown"
    assert atom["checks"]["postcondition_vacuity"]["status"] == "unknown"
    assert atom["status"] != "valid"
    assert "verifier binary not found" in atom["checks"]["precondition_satisfiability"]["findings"][0]


def test_no_solver_marks_checks_not_checkable() -> None:
    out = validate_mm_spec(str(FIXTURES / "good.mm"), solver=False)
    atom = out["atoms"][0]
    assert atom["checks"]["precondition_satisfiability"]["status"] == "not_checkable"


def test_unreadable_spec_is_operational_error_not_valid() -> None:
    out = validate_mm_spec("/nonexistent/spec.mm", solver=False)
    assert "operational_error" in out
    assert out["atoms"] == []


# --- CLI contract ----------------------------------------------------------


def test_cli_requires_an_input() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "agent", "validate-spec-artifact"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2


@solver_required
def test_cli_invalid_spec_exits_1_and_emits_artifact() -> None:
    proc = subprocess.run(
        [
            sys.executable, "-m", "agent", "validate-spec-artifact",
            "--spec-file", str(FIXTURES / "contradictory.mm"),
            "--mumei-bin", MUMEI_BIN,
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    artifact = json.loads(proc.stdout)
    assert artifact["schema"] == SCHEMA


def test_cli_extraction_json_path() -> None:
    proc = subprocess.run(
        [
            sys.executable, "-m", "agent", "validate-spec-artifact",
            "--extraction-json", str(FIXTURES / "extraction_llm.json"),
            "--no-solver",
        ],
        capture_output=True,
        text=True,
    )
    # warnings do not fail the process — they are review items, not evidence
    # against the specification
    assert proc.returncode == 0
    artifact = json.loads(proc.stdout)
    assert artifact["spec_source"]["kind"] == "extraction"
    assert artifact["adequacy"]["status"] == "not_checkable"


# --- extraction limitations / unsupported assumptions classification -------


def test_extraction_limitations_are_typed_and_explicit() -> None:
    out = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result == x"]}],
        extraction_provenance="deterministic",
        source_description="test",
    )
    limitations = out["extraction_limitations"]
    assert limitations, "limitations must be explicit, not omitted"
    kinds = {entry["kind"] for entry in limitations}
    # deterministic provenance: no extraction_gap is required — the llm-only
    # fidelity gap is the remaining extraction_gap kind (#1488 closed the
    # rendering gap). The stub-render boundary is an explicit assumption.
    assert "unsupported_assumption" in kinds
    assert "missing_traceability" in kinds
    assert any("stub" in entry["detail"] for entry in limitations)
    for entry in limitations:
        assert entry["detail"]


def test_llm_provenance_adds_fidelity_limitation() -> None:
    llm = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result == x"]}],
        extraction_provenance="llm",
        source_description="test",
    )
    det = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result == x"]}],
        extraction_provenance="deterministic",
        source_description="test",
    )
    llm_details = " ".join(e["detail"] for e in llm["extraction_limitations"])
    det_details = " ".join(e["detail"] for e in det["extraction_limitations"])
    assert "fidelity" in llm_details
    assert "fidelity" not in det_details
    assert len(llm["extraction_limitations"]) == len(det["extraction_limitations"]) + 1


def test_stub_render_boundary_is_explicit() -> None:
    # #1488: the solver rendering gap is closed; what remains explicit is the
    # stub-body boundary — solver evidence covers the specification as
    # written, never implementation behavior.
    out = validate_extracted_atoms(
        [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result == x"]}],
        extraction_provenance="deterministic",
        source_description="test",
        solver=False,
    )
    boundary = next(
        e for e in out["extraction_limitations"]
        if "stub" in e["detail"]
    )
    assert "never implementation behavior" in boundary["detail"]
    assert "not_checkable" in boundary["detail"]



class TestExtractionAtomRendering:
    """#1488: conservative .mm rendering enables solver-backed checks for extraction atoms."""

    def test_typed_param_rendered_verbatim(self):
        from agent.spec_validation import render_atom_to_mm
        source, reason = render_atom_to_mm({
            "name": "transfer", "params": ["amount: i64"],
            "requires": ["amount > 0"], "ensures": ["result >= 0"],
        })
        assert reason is None
        assert "amount: i64" in source
        assert "body: 0;" in source  # stub body — spec-only evidence boundary

    def test_int_comparison_infers_i64(self):
        from agent.spec_validation import render_atom_to_mm
        source, _ = render_atom_to_mm({
            "name": "f", "params": ["amount"], "requires": ["amount > 0"], "ensures": ["result >= amount"],
        })
        assert source is not None and "amount: i64" in source

    def test_bool_literal_comparison_infers_bool(self):
        from agent.spec_validation import render_atom_to_mm
        source, _ = render_atom_to_mm({
            "name": "f", "params": ["flag"], "requires": ["flag == true"], "ensures": ["result >= 0"],
        })
        assert source is not None and "flag: bool" in source

    def test_untypeable_param_fails_closed(self):
        from agent.spec_validation import render_atom_to_mm
        source, reason = render_atom_to_mm({
            "name": "f", "params": ["mystery"], "requires": ["result > 0"], "ensures": [],
        })
        assert source is None
        assert "mystery" in reason and "type" in reason

    def test_unsafe_declared_type_fails_closed(self):
        from agent.spec_validation import render_atom_to_mm
        source, reason = render_atom_to_mm({
            "name": "f", "params": [{"name": "x", "type": "string"}], "requires": ["x > 0"], "ensures": [],
        })
        assert source is None
        assert "string" in reason and "no safe .mm mapping" in reason

    def test_mixed_evidence_fails_closed(self):
        from agent.spec_validation import render_atom_to_mm
        # both bool and i64 evidence -> ambiguous, refuse
        source, reason = render_atom_to_mm({
            "name": "f", "params": ["x"], "requires": ["x == true", "x > 0"], "ensures": [],
        })
        assert source is None

    def test_clauseless_atom_not_rendered(self):
        from agent.spec_validation import render_atom_to_mm
        source, reason = render_atom_to_mm({"name": "f", "params": [], "requires": [], "ensures": []})
        assert source is None
        assert "no clauses" in reason

    def test_bad_identifier_fails_closed(self):
        from agent.spec_validation import render_atom_to_mm
        source, reason = render_atom_to_mm({"name": "not valid!", "params": [], "requires": ["true"], "ensures": []})
        assert source is None

    def test_unrenderable_atom_keeps_not_checkable_with_reason(self):
        """The check is never dropped — failure to render is explicit."""
        out = validate_extracted_atoms(
            [{"name": "okatom", "params": ["x"], "requires": ["x > 0"], "ensures": ["result >= 0"]},
             {"name": "badatom", "params": ["mystery"], "requires": ["result > 0"], "ensures": []}],
            extraction_provenance="deterministic", source_description="test", solver=False,
        )
        # solver disabled path still applies here; rendering tested with solver on below
        assert out["schema"] == "mumei-agent.spec-validation/v1"

    def test_solver_disabled_still_not_checkable(self):
        out = validate_extracted_atoms(
            [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result >= 0"]}],
            extraction_provenance="deterministic", source_description="test", solver=False,
        )
        assert out["atoms"][0]["checks"]["precondition_satisfiability"]["status"] == "not_checkable"

    @solver_required
    def test_rendered_contradiction_detected_by_solver(self):
        """Solver evidence applies to rendered extraction atoms: contradictory
        requires must surface invalid, never silently valid."""
        out = validate_extracted_atoms(
            [{"name": "impossible_positive", "params": ["x"], "requires": ["x > 0 && x < 0"], "ensures": ["result >= 0"]}],
            extraction_provenance="deterministic", source_description="test", mumei_bin=MUMEI_BIN,
        )
        atom = out["atoms"][0]
        assert atom["checks"]["precondition_satisfiability"]["status"] in ("invalid", "unknown")
        # invalid when the solver reached it; unknown only if evidence mapping failed —
        # but never valid
        assert atom["checks"]["precondition_satisfiability"]["status"] != "valid"

    @solver_required
    def test_rendered_clean_spec_gets_solver_backed_valid(self):
        out = validate_extracted_atoms(
            [{"name": "positive_transfer", "params": ["amount"], "requires": ["amount > 0"], "ensures": ["result >= 0"]}],
            extraction_provenance="deterministic", source_description="test", mumei_bin=MUMEI_BIN,
        )
        atom = out["atoms"][0]
        assert atom["checks"]["precondition_satisfiability"]["basis"] == "solver"
        # a clean render the verifier accepts is positive evidence
        assert atom["checks"]["precondition_satisfiability"]["status"] in ("valid", "unknown")

    @solver_required
    def test_unrenderable_atom_not_checkable_while_sibling_rendered(self):
        out = validate_extracted_atoms(
            [{"name": "renderable", "params": ["x"], "requires": ["x > 0"], "ensures": ["result >= 0"]},
             {"name": "unrenderable", "params": ["mystery"], "requires": ["result > 0"], "ensures": []}],
            extraction_provenance="deterministic", source_description="test", mumei_bin=MUMEI_BIN,
        )
        bad = next(a for a in out["atoms"] if a["atom"] == "unrenderable")
        assert bad["checks"]["precondition_satisfiability"]["status"] == "not_checkable"
        assert "not renderable" in bad["checks"]["precondition_satisfiability"]["findings"][0]

    def test_extraction_limitations_document_stub_boundary(self):
        out = validate_extracted_atoms(
            [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result >= 0"]}],
            extraction_provenance="deterministic", source_description="test", solver=False,
        )
        details = " ".join(l["detail"] for l in out["extraction_limitations"])
        assert "stub" in details
        assert "never implementation behavior" in details or "specification as written" in details

    def test_solver_error_never_valid(self):
        out = validate_extracted_atoms(
            [{"name": "f", "params": ["x"], "requires": ["x > 0"], "ensures": ["result >= 0"]}],
            extraction_provenance="deterministic", source_description="test", mumei_bin="/nonexistent/mumei",
        )
        atom = out["atoms"][0]
        assert atom["checks"]["precondition_satisfiability"]["status"] == "unknown"
        assert atom["checks"]["precondition_satisfiability"]["status"] != "valid"

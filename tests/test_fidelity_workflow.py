"""End-to-end deterministic extraction workflow fidelity tests (mumei-agent#1494)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent.mutation_producer import assemble_fidelity_inputs, produce_mutation_evidence
from agent.spec_validation import parse_mm_atoms

FIXTURES = Path(__file__).parent / "fixtures" / "spec_validation"
MUMEI_BIN = os.environ.get("MUMEI_BIN") or "/home/ubuntu/repos/mumei/target/debug/mumei"
def _solver_available() -> bool:
    if not MUMEI_BIN:
        return False
    try:
        return Path(MUMEI_BIN).exists()
    except OSError:
        return False


solver_required = pytest.mark.skipif(not _solver_available(), reason="local mumei debug binary not built")


# --- producer semantics -----------------------------------------------------


@solver_required
def test_strong_contract_rejects_body_mutation() -> None:
    out = produce_mutation_evidence(str(FIXTURES / "good.mm"), mumei_bin=MUMEI_BIN)
    assert out["mutations"], "expected at least one mutant for a body with operators"
    assert all(m["observed"] == "rejected" for m in out["mutations"])
    assert all(m["should_reject"] for m in out["mutations"])
    assert all(m["atoms"] for m in out["mutations"])


@solver_required
def test_negative_control_vacuous_contract_accepts_mutation() -> None:
    """The vacuity analysis is off in the producer on purpose: the vacuous
    contract fails verification regardless of the body, so sensitivity must
    be measured on postconditions alone — and ensures:true is blind."""
    out = produce_mutation_evidence(str(FIXTURES / "vacuous.mm"), mumei_bin=MUMEI_BIN)
    accepted = [m for m in out["mutations"] if m["observed"] == "accepted"]
    assert accepted, "a vacuous contract must accept body mutations — that is the fidelity gap"


def test_negative_control_missing_solver_is_invalid_mutants_not_evidence() -> None:
    out = produce_mutation_evidence(str(FIXTURES / "good.mm"), mumei_bin="/nonexistent/mumei")
    assert out["mutations"] == []
    assert out["invalid_mutants"], "solver failure must surface as invalid mutants, never as rejection evidence"


def test_mutation_ids_are_deterministic() -> None:
    from agent.mutation_producer import generate_mutants
    src = (FIXTURES / "good.mm").read_text()
    first = [m["mutation_id"] for m in generate_mutants(src)]
    second = [m["mutation_id"] for m in generate_mutants(src)]
    assert first == second
    assert len(first) == len(set(first))


def test_atom_spans_cover_bodies() -> None:
    atoms = parse_mm_atoms((FIXTURES / "good.mm").read_text())
    span = (FIXTURES / "good.mm").read_text()[atoms[0]["span_start"] : atoms[0]["span_end"]]
    assert "body" in span and "x + 1" in span


# --- end-to-end assembly ------------------------------------------------------


@solver_required
def test_assembled_workflow_strong_contract_supported() -> None:
    traceability = {
        "schema": "mumei-agent.requirement-traceability/v1",
        "requirements": [
            {
                "requirement_id": "REQ-1",
                "status": "formalized",
                "linked_clauses": [{"atom": "increment", "clause_type": "ensures", "clause_text": "result == x + 1"}],
                "approval": {"state": "approved"},
            }
        ],
    }
    artifact = assemble_fidelity_inputs(str(FIXTURES / "good.mm"), mumei_bin=MUMEI_BIN, traceability=traceability)
    assert artifact["schema"] == "mumei-agent.contract-fidelity/v1"
    assert artifact["contracts"][0]["status"] == "supported"
    assert artifact["mutation_production"]["producer"] == "deterministic-operator-mutations/v1"


@solver_required
def test_negative_control_assembled_vacuous_contract_not_supported() -> None:
    artifact = assemble_fidelity_inputs(str(FIXTURES / "vacuous.mm"), mumei_bin=MUMEI_BIN, traceability=None)
    status = artifact["contracts"][0]["status"]
    # vacuous spec-validation warning -> weak, and accepted mutations -> unsupported; never supported
    assert status in ("weak", "unsupported")
    assert status != "supported"


@solver_required
def test_negative_control_assembled_without_traceability_explicit() -> None:
    artifact = assemble_fidelity_inputs(str(FIXTURES / "good.mm"), mumei_bin=MUMEI_BIN)
    assert artifact["inputs"]["traceability"] == "not_established"
    assert artifact["contracts"][0]["status"] != "supported"


def test_trust_boundary_in_assembled_artifact() -> None:
    artifact = assemble_fidelity_inputs(str(FIXTURES / "good.mm"), mumei_bin="/nonexistent/mumei")
    assert "not semantic equivalence" in artifact["trust_boundary"]
    # solver absent: supported must be impossible
    assert artifact["contracts"][0]["status"] != "supported"


def test_assembly_threads_traceability_into_spec_validation(tmp_path) -> None:
    spec = tmp_path / "s.mm"
    spec.write_text(
        "atom inc(x: i64)\n"
        "    requires: x >= 0;\n"
        "    ensures: result == x + 1;\n"
        "    body: {\n"
        "        x + 1\n"
        "    };\n"
    )
    traceability = {
        "schema": "mumei-agent.requirement-traceability/v1",
        "requirements": [
            {
                "requirement_id": "REQ-1",
                "status": "formalized",
                "linked_clauses": [{"atom": "inc", "clause_type": "ensures", "clause_text": "result == x + 1"}],
                "approval": {"state": "approved", "actor": "test"},
            }
        ],
    }
    out = assemble_fidelity_inputs(str(spec), mumei_bin=None, traceability=traceability)
    embedded = out["spec_validation_artifact"]
    assert embedded["requirements"][0]["requirement_id"] == "REQ-1"
    assert embedded["atoms"][0]["traceability"]["status"] == "linked"

"""Contract tests for the contract fidelity artifact (mumei-agent#1491)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from agent.contract_fidelity import SCHEMA, FIDELITY_STATUSES, assess_contract, assess_contracts

FIXTURES = Path(__file__).parent / "fixtures" / "contract_fidelity"


def _fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


def _contracts():
    return {c["name"]: c for c in _fixture("contracts.json")}


def _sv():
    return _fixture("spec_validation.json")


def _mutations():
    return _fixture("mutations.json")


def _traceability(status: str = "formalized", approval: str = "approved") -> dict:
    return {
        "schema": "mumei-agent.requirement-traceability/v1",
        "requirements": [
            {
                "requirement_id": "REQ-1",
                "status": status,
                "linked_clauses": [{"atom": "increment", "clause_type": "ensures", "clause_text": "result == x + 1"}],
                "approval": {"state": approval},
            }
        ],
    }


def assess_one(name: str, **overrides):
    c = _contracts()[name]
    kwargs = dict(spec_validation=_sv(), traceability=_traceability(), mutations=_mutations())
    kwargs.update(overrides)
    return assess_contract(c, **kwargs)


# --- positive classification ----------------------------------------------

def test_strong_deterministic_contract_supported() -> None:
    out = assess_one("strong_deterministic")
    assert out["status"] == "supported"
    assert "adequacy" in out["interpretation"]  # supported is never adequacy


def test_full_artifact_schema_and_vocabulary() -> None:
    out = assess_contracts(
        list(_contracts().values()), spec_validation=_sv(), traceability=_traceability(), mutations=_mutations()
    )
    assert out["schema"] == SCHEMA == "mumei-agent.contract-fidelity/v1"
    for entry in out["contracts"]:
        assert entry["status"] in FIDELITY_STATUSES


# --- negative controls (issue acceptance criteria) -------------------------

def test_negative_control_vacuous_true_true_never_supported() -> None:
    out = assess_one("vacuous_contract")
    assert out["status"] == "weak"
    assert any("vacuous" in r or "weak" in r for r in out["reasons"])


def test_negative_control_contradictory_is_contradicted() -> None:
    out = assess_one("contradictory_contract")
    assert out["status"] == "contradicted"


def test_negative_control_missing_spec_validation_not_silently_supported() -> None:
    out = assess_one("strong_deterministic", spec_validation=None)
    assert out["status"] != "supported"
    assert out["inputs"]["spec_validation"] == "not_established"
    assert any(g["kind"] == "missing_input" for g in out["evidence_gaps"])


def test_negative_control_missing_mutation_evidence_not_supported() -> None:
    out = assess_one("strong_deterministic", mutations=None)
    assert out["status"] != "supported"
    assert out["inputs"]["mutation_evidence"] == "not_established"


def test_negative_control_accepted_mutation_is_unsupported() -> None:
    out = assess_one("strong_deterministic", mutations=_fixture("mutations_with_accepted.json"))
    assert out["status"] == "unsupported"
    assert any("mut-off-by-one" in r for r in out["reasons"])


def test_negative_control_unrun_mutation_not_supported() -> None:
    mutations = [{"mutation_id": "m", "should_reject": True, "observed": "not_run"}]
    out = assess_one("strong_deterministic", mutations=mutations)
    assert out["status"] != "supported"


def test_negative_control_llm_contract_capped_at_needs_review() -> None:
    out = assess_one("llm_contract")
    assert out["status"] == "needs_review"
    assert any("LLM" in r for r in out["reasons"])


def test_negative_control_unformalized_requirement_blocks_supported() -> None:
    out = assess_one("strong_deterministic", traceability=_traceability(status="unformalized"))
    assert out["status"] != "supported"
    assert any("unformalized" in r for r in out["reasons"])


def test_negative_control_missing_traceability_not_silently_supported() -> None:
    out = assess_one("strong_deterministic", traceability=None)
    assert out["status"] != "supported"
    assert out["inputs"]["traceability"] == "not_established"


# --- trust boundary ---------------------------------------------------------

def test_trust_boundary_never_claims_adequacy_or_equivalence() -> None:
    out = assess_contracts(
        list(_contracts().values()), spec_validation=_sv(), traceability=_traceability(), mutations=_mutations()
    )
    boundary = out["trust_boundary"]
    assert "not semantic equivalence" in boundary
    assert "adequacy" in boundary


def test_fixture_end_to_end() -> None:
    out = assess_contracts(
        list(_contracts().values()), spec_validation=_sv(), traceability=_traceability(), mutations=_mutations()
    )
    by_name = {c["contract"]: c["status"] for c in out["contracts"]}
    assert by_name["strong_deterministic"] == "supported"
    assert by_name["vacuous_contract"] == "weak"
    assert by_name["contradictory_contract"] == "contradicted"
    assert by_name["llm_contract"] == "needs_review"


# --- report-only CLI ---------------------------------------------------------


def test_cli_report_only_exits_zero_even_with_bad_contracts() -> None:
    proc = subprocess.run(
        [
            sys.executable, "-m", "agent", "validate-contract-fidelity",
            "--contracts-json", str(FIXTURES / "contracts.json"),
            "--spec-validation-json", str(FIXTURES / "spec_validation.json"),
            "--mutations-json", str(FIXTURES / "mutations.json"),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    artifact = json.loads(proc.stdout)
    assert artifact["schema"] == SCHEMA
    assert artifact["inputs"]["traceability"] == "not_established"


def test_cli_unreadable_input_is_operational_error() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "agent", "validate-contract-fidelity", "--contracts-json", "/nonexistent.json"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2


def test_mutation_attribution_atoms_without_coverage_not_supported() -> None:
    """Mutation suites attributed to other atoms cannot evidence this contract."""
    out = assess_one("mutation_blind")
    assert out["status"] != "supported"


def test_unattributed_mutations_cover_all_atoms() -> None:
    unattributed = [{"mutation_id": "m", "should_reject": True, "observed": "rejected"}]
    out = assess_one("strong_deterministic", mutations=unattributed)
    assert out["status"] == "supported"

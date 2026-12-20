"""Tests for agent/evidence_authority.py and scripts/check_authority_and_dependency_gate.py (#2073)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.evidence_authority import (
    AcceptancePath,
    AgentReusePolicy,
    EvidenceAcceptanceAuthority,
    EvidenceAcceptancePermit,
    EvidenceAuthorityError,
)
from agent.evidence_producer import compute_producer_descriptor

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_authority_and_dependency_gate.py"


def _run_gate(repo_root: Path) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(GATE_SCRIPT), "--repo-root", str(repo_root), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_direct_construction_of_permit_and_authority_is_rejected() -> None:
    with pytest.raises(EvidenceAuthorityError):
        EvidenceAcceptancePermit(
            atom_name="a",
            path=AcceptancePath.FRESH_Z3,
            z3_check_result="unsat",
            status="verified",
            reused_from_store=False,
            verification_reuse=None,
        )

    with pytest.raises(EvidenceAuthorityError):
        EvidenceAcceptanceAuthority(AgentReusePolicy.no_reuse())


def test_no_reuse_policy_rejects_every_reuse_path() -> None:
    authority = EvidenceAcceptanceAuthority.for_policy(AgentReusePolicy.no_reuse())

    for atom in [
        {
            "name": "cached",
            "status": "verified",
            "z3_check_result": "unsat",
            "reused_from_store": False,
            "verification_reuse": "project_cache",
            "acceptance_path": "project_cache",
        },
        {
            "name": "stored",
            "status": "verified",
            "z3_check_result": "unsat",
            "reused_from_store": True,
            "acceptance_path": "proof_store",
        },
        {
            "name": "imported_z3",
            "status": "skipped",
            "z3_check_result": "skipped",
            "reused_from_store": False,
            "verification_reuse": "import",
            "acceptance_path": "import",
        },
        {
            "name": "imported_lean",
            "status": "verified",
            "z3_check_result": "lean_verified",
            "reused_from_store": False,
            "verification_reuse": "import",
            "acceptance_path": "import",
        },
    ]:
        with pytest.raises(EvidenceAuthorityError, match="disallowed by policy"):
            authority.permit_from_certificate_atom(atom)


def test_lean_reuse_toggle_separates_z3_import_from_lean_import() -> None:
    policy = AgentReusePolicy(allow_import=True, allow_lean_reuse=False)
    authority = EvidenceAcceptanceAuthority.for_policy(policy)

    z3_import = authority.permit_from_certificate_atom(
        {
            "name": "imp_z3",
            "status": "skipped",
            "z3_check_result": "skipped",
            "reused_from_store": False,
            "verification_reuse": "import",
            "acceptance_path": "import",
        }
    )
    assert z3_import.path is AcceptancePath.IMPORT

    with pytest.raises(EvidenceAuthorityError, match="disallowed by policy"):
        authority.permit_from_certificate_atom(
            {
                "name": "imp_lean",
                "status": "verified",
                "z3_check_result": "lean_verified",
                "reused_from_store": False,
                "verification_reuse": "import",
                "acceptance_path": "import",
            }
        )


def test_evaluates_all_eight_acceptance_paths_and_rejects_tampering() -> None:
    authority = EvidenceAcceptanceAuthority.for_policy(AgentReusePolicy.allow_all())
    cert = {
        "atoms": [
            {
                "name": "a_fresh_z3",
                "status": "verified",
                "z3_check_result": "unsat",
                "acceptance_path": "fresh_z3",
            },
            {
                "name": "a_fresh_lean",
                "status": "verified",
                "z3_check_result": "lean_verified",
                "acceptance_path": "fresh_lean",
            },
            {
                "name": "a_cache",
                "status": "verified",
                "z3_check_result": "unsat",
                "verification_reuse": "project_cache",
                "acceptance_path": "project_cache",
            },
            {
                "name": "a_store",
                "status": "verified",
                "z3_check_result": "unsat",
                "reused_from_store": True,
                "acceptance_path": "proof_store",
            },
            {
                "name": "a_import",
                "status": "skipped",
                "z3_check_result": "skipped",
                "verification_reuse": "import",
                "acceptance_path": "import",
            },
            {
                "name": "a_trusted",
                "status": "trusted",
                "z3_check_result": "skipped",
                "acceptance_path": "trusted",
            },
            {
                "name": "a_assumed",
                "status": "verified",
                "z3_check_result": "unsat",
                "assumed_clauses": ["x > 0"],
                "acceptance_path": "assumed",
            },
            {
                "name": "a_failed",
                "status": "failed",
                "z3_check_result": "sat",
                "acceptance_path": "not_accepted",
            },
        ]
    }
    permits = authority.evaluate_certificate(cert)
    assert permits["a_fresh_z3"].path is AcceptancePath.FRESH_Z3
    assert permits["a_fresh_lean"].path is AcceptancePath.FRESH_LEAN
    assert permits["a_cache"].path is AcceptancePath.PROJECT_CACHE
    assert permits["a_store"].path is AcceptancePath.PROOF_STORE
    assert permits["a_import"].path is AcceptancePath.IMPORT
    assert permits["a_trusted"].path is AcceptancePath.TRUSTED
    assert permits["a_assumed"].path is AcceptancePath.ASSUMED
    assert permits["a_failed"].path is AcceptancePath.NOT_ACCEPTED

    # Tampering acceptance_path to claim fresh_z3 on a cached atom is rejected.
    with pytest.raises(EvidenceAuthorityError, match="disagrees with derived path"):
        authority.permit_from_certificate_atom(
            {
                "name": "tampered",
                "status": "verified",
                "z3_check_result": "unsat",
                "verification_reuse": "project_cache",
                "acceptance_path": "fresh_z3",
            }
        )

    # Contradictory reuse flags are rejected.
    with pytest.raises(EvidenceAuthorityError, match="cannot both be set"):
        authority.permit_from_certificate_atom(
            {
                "name": "both",
                "status": "verified",
                "z3_check_result": "unsat",
                "reused_from_store": True,
                "verification_reuse": "project_cache",
            }
        )

    # Invalid verdict pair is rejected.
    with pytest.raises(EvidenceAuthorityError, match="invalid verdict pair"):
        authority.permit_from_certificate_atom(
            {
                "name": "bogus",
                "status": "verified",
                "z3_check_result": "sat",
            }
        )

    # Non-bool reused_from_store is rejected instead of truthy coercion.
    with pytest.raises(EvidenceAuthorityError, match="reused_from_store must be a boolean"):
        authority.permit_from_certificate_atom(
            {
                "name": "nonbool",
                "status": "verified",
                "z3_check_result": "unsat",
                "reused_from_store": "false",
            }
        )


def test_producer_descriptor_never_promotes_to_fresh_credit(tmp_path: Path) -> None:
    evidence_file = tmp_path / "evidence.json"
    evidence_file.write_text(
        json.dumps(
            {
                "schema_version": "mumei.verification-evidence/v1",
                "provenance": {
                    "adapter": {
                        "id": "mumei-agent",
                        "version": "1.0.0",
                        "protocol_version": "1",
                    },
                    "tool": {"name": "mumei", "version": "0.7.6"},
                    "configuration_fingerprint": "0" * 64,
                },
            }
        ),
        encoding="utf-8",
    )
    descriptor = compute_producer_descriptor(
        str(evidence_file),
        {"tool.name": "mumei", "adapter.id": "mumei-agent"},
    )
    assert descriptor["identity"] == "match"

    authority = EvidenceAcceptanceAuthority.for_policy(AgentReusePolicy.allow_all())
    permit = authority.permit_from_producer_descriptor(descriptor, atom_name="f")
    assert permit.path is AcceptancePath.NOT_ACCEPTED
    assert not permit.path.is_fresh_proof


def test_mechanical_gate_passes_on_real_repository() -> None:
    rc, payload = _run_gate(REPO_ROOT)
    assert rc == 0, payload
    assert payload["status"] == "passed"
    assert payload["violation_count"] == 0


def test_mechanical_gate_rejects_disallowed_imports_and_constructors(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "agent" / "evidence_authority.py", "def ok(): pass\n")
    _write(
        tmp_path / "agent" / "evidence_producer.py",
        "import subprocess\nfrom . import llm_provider\nfrom agent.prompts import base\n",
    )
    _write(
        tmp_path / "agent" / "other.py",
        (
            "from agent.evidence_authority import EvidenceAcceptancePermit\n"
            "SCHEMA = 'mumei.evidence-producer-identity/v1'\n"
            "def forge(): return EvidenceAcceptancePermit()\n"
        ),
    )

    rc, payload = _run_gate(tmp_path)
    assert rc == 1
    rules = {v["rule"] for v in payload["violations"]}
    assert "disallowed_verifier_boundary_import" in rules
    assert "disallowed_producer_import" in rules
    assert "unauthorized_authority_construction" in rules
    assert "unauthorized_producer_descriptor_schema" in rules

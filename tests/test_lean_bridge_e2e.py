"""Live E2E tests for the mumei-agent → mumei-lean fallback path.

These tests exercise the real Lean toolchain: they need the mumei-lean
checkout (``MUMEI_LEAN_REPO``, default ``/home/ubuntu/repos/mumei-lean``)
with a warmed ``.lake`` build cache — a cold mathlib build takes 30+
minutes. They run in the cached weekly lane of ``proliferate.yml`` (the
mathlib cache makes them PR-gating-prohibitive but weekly-feasible);
run them locally with::

    MUMEI_BIN=/path/to/mumei PYTHONPATH=$PWD \
      .venv/bin/python -m pytest tests/test_lean_bridge_e2e.py --run-integration

The ``mumei_lean_repo`` fixture skips cleanly when the toolchain or the
checkout is unavailable, and prepends ``~/.elan/bin`` to ``PATH`` when
``lake`` is only installed there.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent import lean_bridge
from agent import proliferate as proliferate_mod
from tests.evidence_generation_fixtures import synthesize_exact_v1_evidence_certificate

pytestmark = pytest.mark.integration


LEAN_PROOF_ATOM = "abs_saturating"
ABS_SATURATING_BODY = (
    "if x == (0 - 9223372036854775807 - 1) then 9223372036854775807 "
    "else if x >= 0 then x else 0 - x"
)


def _translator_constants(repo: Path) -> dict:
    """Read the current translator provenance constants from mumei-lean.

    Production proof certificates carry ``translator_version`` and
    ``bridge_lemma_hash`` on every atom; the mumei-lean stale-translator
    gate refuses to promote atoms that lack matching provenance. Reading
    the constants at runtime keeps these fixtures valid across mumei-lean
    translator bumps instead of hardcoding a hash that silently rotts.
    """
    source = (repo / "scripts" / "expr_translator.py").read_text(encoding="utf-8")
    values = {}
    for line in source.splitlines():
        for key in ("TRANSLATOR_VERSION", "BRIDGE_LEMMA_HASH"):
            if line.startswith(f'{key} = "'):
                values[key.lower()] = line.split('"')[1]
    if len(values) != 2:
        pytest.skip("translator constants not found in mumei-lean expr_translator.py")
    return values


@pytest.fixture()
def mumei_lean_repo() -> Path:
    repo = Path(
        os.environ.get("MUMEI_LEAN_REPO", "/home/ubuntu/repos/mumei-lean")
    ).resolve()
    if not (repo / "scripts" / "bridge.py").exists():
        pytest.skip(f"mumei-lean bridge.py not found at {repo}")
    if shutil.which("lake") is None:
        elan_bin = Path.home() / ".elan" / "bin"
        if shutil.which("lake", path=f"{elan_bin}:{os.environ.get('PATH', '')}"):
            os.environ["PATH"] = f"{elan_bin}:{os.environ.get('PATH', '')}"
    if shutil.which("lake") is None:
        pytest.skip("lake not on PATH; skipping live Lean fallback E2E")
    return repo


@pytest.fixture()
def std_abs_unknown_cert() -> dict:
    return synthesize_exact_v1_evidence_certificate({
        "file": "std/math/abs.mm",
        "all_verified": False,
        "atoms": [
            {
                "name": LEAN_PROOF_ATOM,
                "z3_check_result": "unknown",
                "status": "unknown",
                "requires": "true",
                "ensures": "result >= 0",
                "body_expr": ABS_SATURATING_BODY,
                "z3_result_class": "unknown",
                "escalation_reason": "timeout",
                "content_hash": "fixture-abs-saturating",
                **_translator_constants(
                    Path(
                        os.environ.get("MUMEI_LEAN_REPO", "/home/ubuntu/repos/mumei-lean")
                    ).resolve()
                ),
            }
        ],
    })


@pytest.fixture()
def std_multi_unknown_cert() -> dict:
    return synthesize_exact_v1_evidence_certificate({
        "file": "std/math/abs.mm",
        "all_verified": False,
        "atoms": [
            {
                "name": "abs_saturating",
                "z3_check_result": "unknown",
                "status": "unknown",
                "requires": "true",
                "ensures": "result >= 0",
                "body_expr": ABS_SATURATING_BODY,
                "z3_result_class": "unknown",
                "escalation_reason": "timeout",
                "content_hash": "fixture-abs-saturating",
                **_translator_constants(
                    Path(
                        os.environ.get("MUMEI_LEAN_REPO", "/home/ubuntu/repos/mumei-lean")
                    ).resolve()
                ),
            },
            {
                "name": "list_length",
                "z3_check_result": "unknown",
                "status": "unknown",
                "requires": "listTag >= 0",
                "ensures": "result >= 0",
                "body_expr": "listTag",
                "z3_result_class": "unknown",
                "escalation_reason": "timeout",
                "content_hash": "fixture-list-length",
                **_translator_constants(
                    Path(
                        os.environ.get("MUMEI_LEAN_REPO", "/home/ubuntu/repos/mumei-lean")
                    ).resolve()
                ),
            },
        ],
    })


def test_lean_fallback_upgrades_unknown_to_lean_verified(
    tmp_path: Path,
    mumei_lean_repo: Path,
    std_abs_unknown_cert: dict,
) -> None:
    cert_path = tmp_path / "std-abs.proof-cert.json"
    lean_cert_out = tmp_path / "std-abs.lean-cert.json"
    cert_path.write_text(json.dumps(std_abs_unknown_cert), encoding="utf-8")

    bridge_result = lean_bridge.run_lean_bridge(
        cert_path=cert_path,
        lean_cert_out=lean_cert_out,
        mumei_lean_repo=mumei_lean_repo,
    )

    assert bridge_result["success"] is True, bridge_result.get("stderr", "")
    assert isinstance(bridge_result["lean_cert"], dict)
    lean_verified = [
        atom
        for atom in bridge_result["lean_cert"]["atoms"]
        if atom["z3_check_result"] == "lean_verified"
    ]
    assert len(lean_verified) > 0
    upgraded = lean_bridge.merge_lean_cert_into_proof_cert(
        std_abs_unknown_cert,
        bridge_result["lean_cert"],
    )
    atom = next(a for a in upgraded["atoms"] if a["name"] == LEAN_PROOF_ATOM)
    assert atom["z3_check_result"] == "lean_verified"
    assert atom["status"] == "verified"
    assert atom["lean_metadata"]["lean_theorem_name"] == (
        "Generated.Std.Math.Abs.abs_saturating_correct"
    )
    assert atom["lean_metadata"]["known_witness_used"] is False
    assert upgraded["all_verified"] is True


def test_lean_bridge_rejects_legacy_escalation_bundle_fixture(
    tmp_path: Path,
    mumei_lean_repo: Path,
) -> None:
    bundle_path = (
        mumei_lean_repo
        / "tests"
        / "fixtures"
        / "abs_saturating.escalation-bundle.json"
    )
    if not bundle_path.exists():
        pytest.skip(f"escalation-bundle fixture not found at {bundle_path}")

    lean_cert_out = tmp_path / "abs_saturating.lean-cert.json"
    bridge_result = lean_bridge.run_lean_bridge(
        cert_path=None,
        lean_cert_out=lean_cert_out,
        mumei_lean_repo=mumei_lean_repo,
        escalation_bundle_path=bundle_path,
    )

    assert bridge_result["success"] is False
    assert bridge_result["error_code"] == "unknown_generation_evidence"
    assert not lean_cert_out.exists()


def test_lean_fallback_upgrades_multiple_unknown_atoms(
    tmp_path: Path,
    mumei_lean_repo: Path,
    std_multi_unknown_cert: dict,
) -> None:
    cert_path = tmp_path / "std-multi.proof-cert.json"
    lean_cert_out = tmp_path / "std-multi.lean-cert.json"
    cert_path.write_text(json.dumps(std_multi_unknown_cert), encoding="utf-8")

    bridge_result = lean_bridge.run_lean_bridge(
        cert_path=cert_path,
        lean_cert_out=lean_cert_out,
        mumei_lean_repo=mumei_lean_repo,
    )

    assert bridge_result["success"] is True, bridge_result.get("stderr", "")
    upgraded = lean_bridge.merge_lean_cert_into_proof_cert(
        std_multi_unknown_cert,
        bridge_result["lean_cert"],
    )
    atoms = {atom["name"]: atom for atom in upgraded["atoms"]}
    assert atoms["abs_saturating"]["z3_check_result"] == "lean_verified"
    assert atoms["abs_saturating"]["lean_metadata"]["known_witness_used"] is False
    assert atoms["list_length"]["z3_check_result"] == "lean_verified"
    assert upgraded["all_verified"] is True


def test_proliferate_lean_fallback_uses_persisted_exact_certificate(
    tmp_path: Path,
    mumei_lean_repo: Path,
    std_abs_unknown_cert: dict,
) -> None:
    cert_path = tmp_path / "input.proof.json"
    cert_path.write_text(json.dumps(std_abs_unknown_cert), encoding="utf-8")
    results = [
        {
            "success": True,
            "publish_result": {
                "success": True,
                "proof_certificate_file": str(cert_path),
            },
        }
    ]

    proliferate_mod._run_lean_fallback_inner(
        results,
        mumei_lean_repo=str(mumei_lean_repo),
        certificate_root=tmp_path,
    )

    fallback = results[0]["lean_fallback"]
    assert fallback["success"] is True, fallback.get("diagnostics")
    assert fallback["proved"] == 1
    upgraded = results[0]["upgraded_cert"]["atoms"][0]
    assert upgraded["z3_check_result"] == "lean_verified"


def test_proliferate_lean_fallback_dry_run_does_not_use_report_as_certificate(
    tmp_path: Path,
    std_abs_unknown_cert: dict,
) -> None:
    std = tmp_path / "std"
    std.mkdir()
    summary_path = tmp_path / "summary.json"
    fake_code = "atom core_ok(x: i64) ensures: true; body: x;\n"

    with patch("agent.proliferate.generate_code") as gen_mock, patch(
        "agent.proliferate.AgentConfig"
    ) as cfg_mock, patch(
        "agent.proliferate.create_mumei_client"
    ) as client_mock, patch(
        "agent.proliferate.analyze_gaps"
    ) as gaps_mock, patch(
        "agent.proliferate.generate_specs_from_gaps"
    ) as specs_mock:
        gaps_mock.return_value = {"proposals": [{"name": "std/core.mm"}]}
        specs_mock.return_value = [
            {"task_id": "lean-fallback-e2e", "target_file": "std/core.mm"}
        ]
        gen_mock.return_value = (fake_code, True)
        cfg = MagicMock()
        cfg.mumei_bin = "mumei"
        cfg.model = "gpt-test"
        cfg.max_retries = 1
        cfg.lean_ai_proof_max_attempts = 1
        cfg.mumei_lean_repo = str(tmp_path / "missing-lean-repo")
        cfg.create_client.return_value = MagicMock()
        cfg_mock.return_value = cfg
        client = MagicMock()
        client.verify.return_value = {
            "success": True,
            "report": {"status": "inconclusive", "atoms": std_abs_unknown_cert["atoms"]},
        }
        client_mock.return_value = client

        results = proliferate_mod.proliferate(
            tmp_path,
            dry_run=True,
            max_proposals=1,
            output_json=summary_path,
            enable_lean_fallback=True,
        )

    assert results[0]["success"] is True
    publish_result = results[0]["publish_result"]
    assert publish_result["proof_certificate"]["atoms"][0]["z3_check_result"] == "unknown"
    assert "certificate" not in publish_result
    fallback = results[0]["lean_fallback"]
    assert fallback["attempted"] is False
    assert fallback["error_code"] == "no_certificate"
    assert "same-run verify report" in fallback["diagnostics"][0]

    data = json.loads(summary_path.read_text(encoding="utf-8"))
    detail = data["details"][0]
    assert detail["lean_fallback"]["error_code"] == "no_certificate"
    assert detail["publish_result"]["proof_certificate_summary"]["atom_count"] == 1
    assert "upgraded_cert_summary" not in detail


def test_lean_fallback_summary_records_no_unknowns(tmp_path: Path) -> None:
    cert_path = tmp_path / "proved.proof.json"
    cert_path.write_text(json.dumps({"atoms": [{"name": "already_proved", "z3_check_result": "unsat", "status": "verified"}]}), encoding="utf-8")
    results = [
        {
            "success": True,
            "publish_result": {
                "success": True,
                "proof_certificate_file": str(cert_path),
            },
        }
    ]

    proliferate_mod._run_lean_fallback(results, mumei_lean_repo=None)

    fallback = results[0]["lean_fallback"]
    assert fallback["attempted"] is False
    assert fallback["unknown_count"] == 0
    assert fallback["proved"] == 0
    assert fallback["failed"] == 0
    assert fallback["success"] is True


def test_lean_fallback_gracefully_records_unavailable_repo(
    tmp_path: Path,
    std_abs_unknown_cert: dict,
) -> None:
    cert_path = tmp_path / "unknown.proof.json"
    cert_path.write_text(json.dumps(std_abs_unknown_cert), encoding="utf-8")
    results = [
        {
            "success": True,
            "publish_result": {
                "success": True,
                "proof_certificate_file": str(cert_path),
            },
        }
    ]

    proliferate_mod._run_lean_fallback(results, mumei_lean_repo=None)

    fallback = results[0]["lean_fallback"]
    assert fallback["attempted"] is True
    assert fallback["unknown_count"] == 1
    assert fallback["proved"] == 0
    assert fallback["failed"] == 1
    assert fallback["success"] is False
    assert fallback["error_code"] == "lean_unavailable"


def test_lean_bridge_gracefully_degrades_without_lake(
    tmp_path: Path,
    mumei_lean_repo: Path,
    std_abs_unknown_cert: dict,
) -> None:
    cert_path = tmp_path / "std-abs.proof-cert.json"
    lean_cert_out = tmp_path / "std-abs.lean-cert.json"
    cert_path.write_text(json.dumps(std_abs_unknown_cert), encoding="utf-8")

    with patch("agent.lean_bridge.shutil.which", return_value=None):
        bridge_result = lean_bridge.run_lean_bridge(
            cert_path=cert_path,
            lean_cert_out=lean_cert_out,
            mumei_lean_repo=mumei_lean_repo,
        )

    assert bridge_result["success"] is False
    assert bridge_result["error_code"] == "lake_missing"
    assert bridge_result["retryable"] is True

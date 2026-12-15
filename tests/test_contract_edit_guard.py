from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.contract_edit_guard import TrustEditCheck
from agent.erosion_guard import ErosionGuard
from agent.mcp_server import _check_heal_edit
from agent.mumei_client import MumeiClient

BASELINE = (Path(__file__).parent / "fixtures" / "contract_edit_baseline.mm").read_text(encoding="utf-8")
TRUSTED = {"module": "app.mm", "kind": "trusted_atom", "atom": "boundary"}
ASSUMED = {"module": "app.mm", "kind": "assumed_clause", "atom": "boundary", "detail": "requires: x >= 0"}


def _book(entries, atoms=("boundary",), gate=None):
    report = {
        "trust_inventory": {"schema": "mumei.trust-inventory/v1", "entries": entries},
        "claims": [{"atom": name} for name in atoms],
    }
    if gate is not None:
        report["trust_gate"] = {"schema": "mumei.trust-gate/v1", **gate}
    return report


@pytest.mark.parametrize(
    ("entries", "atoms", "result", "reason"),
    [
        ([], ("boundary",), {"accepted": True, "added": []}, None),
        ([TRUSTED], ("boundary",), {"accepted": True, "added": []}, "inconsistent"),
        ([ASSUMED], ("boundary",), {"accepted": False, "added": []}, "rejected"),
        ([], (), {"accepted": True, "added": []}, "deleted"),
    ],
    ids=["unchanged", "unreported-trust", "core-rejection", "deleted"],
)
def test_inventory_cross_check(tmp_path, entries, atoms, result, reason):
    client = Mock()
    client.claims.side_effect = [
        {"returncode": 0, "report": _book([])},
        {"returncode": 0 if result["accepted"] else 1, "report": _book(entries, atoms, result)},
    ]
    check = TrustEditCheck(client, tmp_path / "app.mm", tmp_path)
    outcome, _kinds = check.check(client, tmp_path / "app.mm")
    if reason is None:
        assert outcome is None
    else:
        assert reason in outcome


def test_rejected_heal_restores_original_without_echoing_core_diagnostics(tmp_path):
    source = tmp_path / "app.mm"
    source.write_text(BASELINE, encoding="utf-8")
    client = Mock()
    client.claims.side_effect = [
        {"returncode": 0, "report": _book([])},
        {"returncode": 4, "report": None, "stderr": "FAKE_PRIVATE_SENTINEL"},
    ]
    outcome = _check_heal_edit(
        source, BASELINE.replace("atom boundary", "trusted atom boundary"),
        SimpleNamespace(enable_erosion_guard=False), client,
    )
    assert "unavailable" in outcome
    assert "FAKE_PRIVATE_SENTINEL" not in outcome
    assert source.read_text(encoding="utf-8") == BASELINE
    client.erosion_check.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("candidate", "approval", "reason"),
    [
        (BASELINE.replace("{ x }", "{ x + 0 }"), None, None),
        (BASELINE.replace("result == x", "result >= 0"), None, "weakened"),
        (BASELINE.replace("x >= 0", "x > 0"), None, "weakened"),
        (BASELINE.replace("atom boundary", "trusted atom boundary"), None, "trust gate rejected"),
        (BASELINE.replace("requires:", "requires assume:"), None, "trust gate rejected"),
        ("atom replacement() -> i64 body: { 0 }", None, "deleted"),
        (BASELINE.replace("atom boundary", "trusted atom boundary"), TRUSTED, None),
        (BASELINE.replace("requires:", "requires assume:"), ASSUMED, None),
        (
            BASELINE.replace("atom boundary", "trusted atom boundary").replace("result == x", "result >= 0"),
            TRUSTED, "weakened",
        ),
    ],
    ids=[
        "body-only", "weakened-ensures", "strengthened-requires", "trusted-no-approval",
        "assume-no-approval", "atom-deleted", "trusted-approved", "assume-approved",
        "trust-approval-does-not-approve-weakening",
    ],
)
def test_real_core_repair_acceptance(mumei_executable, tmp_path, monkeypatch, candidate, approval, reason):
    monkeypatch.chdir(tmp_path)
    path = Path("app.mm")
    path.write_text(BASELINE, encoding="utf-8")
    if approval is not None:
        path.with_suffix(".trust-approvals.json").write_text(
            json.dumps({
                "schema": "mumei.trust-approvals/v1",
                "approvals": [{
                    **approval,
                    "reason": "Reviewed contract boundary",
                    "approver": "Test reviewer",
                    "revisit_trigger": "When a proof is available",
                }],
            }),
            encoding="utf-8",
        )
    client = MumeiClient(mumei_executable)
    guard = ErosionGuard.create(path, client=client)
    try:
        path.write_text(candidate, encoding="utf-8")
        outcome = guard.check(client, path)
    finally:
        guard.close()
    assert outcome.passed is (reason is None), outcome.summary
    if reason is not None:
        assert reason in outcome.summary

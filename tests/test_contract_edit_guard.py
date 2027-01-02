from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.contract_edit_guard import TrustEditCheck
from agent.erosion_guard import ErosionGuard
from agent.mcp_server import _check_heal_edit
from agent.mumei_client import MumeiClient
from agent.nlae_pipeline import ConfiguredSelfCorrectionRunner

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


def _write_approval(path, boundary):
    path.write_text(
        json.dumps({
            "schema": "mumei.trust-approvals/v1",
            "approvals": [{
                **boundary,
                "reason": "Reviewed contract boundary",
                "approver": "Test reviewer",
                "revisit_trigger": "When a proof is available",
            }],
        }),
        encoding="utf-8",
    )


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
    source = tmp_path / "app.mm"
    source.write_text(BASELINE, encoding="utf-8")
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


@pytest.mark.parametrize("stage", ["baseline claims", "candidate claims", "erosion"])
def test_core_timeout_rejects_edit_and_restores_original(tmp_path, monkeypatch, stage):
    source = tmp_path / "app.mm"
    source.write_text(BASELINE, encoding="utf-8")
    timed_out = []

    def run(command, **options):
        assert options["timeout"] > 0
        if command[1] == "claims":
            mode = "candidate claims" if "--trust-baseline" in command else "baseline claims"
        else:
            assert command[1] == "erosion"
            mode = "erosion"
        if mode == stage:
            timed_out.append(mode)
            raise subprocess.TimeoutExpired(command, options["timeout"], stderr="FAKE_PRIVATE_SENTINEL")
        gate = {"accepted": True, "added": []} if mode == "candidate claims" else None
        return subprocess.CompletedProcess(command, 0, json.dumps(_book([], gate=gate)), "")

    monkeypatch.setattr("agent.mumei_client.subprocess.run", run)
    outcome = _check_heal_edit(
        source, BASELINE.replace("{ x }", "{ x + 0 }"),
        SimpleNamespace(enable_erosion_guard=True), MumeiClient("mumei"),
    )
    assert timed_out == [stage]
    assert "unavailable" in outcome
    assert "FAKE_PRIVATE_SENTINEL" not in outcome
    assert str(tmp_path) not in outcome
    assert source.read_text(encoding="utf-8") == BASELINE


def test_malformed_erosion_atom_list_rejects_edit(tmp_path):
    source = tmp_path / "app.mm"
    source.write_text(BASELINE, encoding="utf-8")
    client = Mock()
    client.claims.side_effect = [
        {"returncode": 0, "report": _book([])},
        {"returncode": 0, "report": _book([], gate={"accepted": True, "added": []})},
    ]
    client.erosion_check.return_value = {
        "returncode": 0,
        "report": {"schema": "mumei.erosion-report/v1", "status": "pass", "atoms": {}},
    }
    outcome = _check_heal_edit(
        source, BASELINE.replace("{ x }", "{ x + 0 }"),
        SimpleNamespace(enable_erosion_guard=True), client,
    )
    assert "inconsistent" in outcome
    assert source.read_text(encoding="utf-8") == BASELINE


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
        _write_approval(path.with_suffix(".trust-approvals.json"), approval)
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


@pytest.mark.integration
@pytest.mark.parametrize("symlink", [False, True], ids=["absent", "symlink"])
def test_real_core_enforces_trust_even_without_erosion(mumei_executable, tmp_path, monkeypatch, symlink):
    monkeypatch.chdir(tmp_path)
    source = Path("app.mm")
    source.write_text(BASELINE, encoding="utf-8")
    if symlink:
        reviewed = Path("reviewed.json")
        _write_approval(reviewed, TRUSTED)
        source.with_suffix(".trust-approvals.json").symlink_to(reviewed)

    client = MumeiClient(mumei_executable)
    erosion = Mock(side_effect=AssertionError("erosion must remain disabled"))
    monkeypatch.setattr(client, "erosion_check", erosion)
    outcome = _check_heal_edit(
        source, BASELINE.replace("atom boundary", "trusted atom boundary"),
        SimpleNamespace(enable_erosion_guard=False), client,
    )
    assert ("unavailable" if symlink else "trust gate rejected") in outcome
    assert source.read_text(encoding="utf-8") == BASELINE
    erosion.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize("remove_declaration", [False, True], ids=["unused-instance", "deleted-generic"])
def test_real_core_distinguishes_generic_instances_from_declarations(
    mumei_executable, tmp_path, monkeypatch, remove_declaration,
):
    monkeypatch.chdir(tmp_path)
    source = Path("app.mm")
    declaration = "atom identity<T>(x: T) -> T ensures: result == x; body: x;\n"
    caller = "atom caller(x: i64) -> i64 ensures: result == x; body: identity<i64>(x);\n"
    before = declaration + caller
    after = ("" if remove_declaration else declaration) + caller.replace("identity<i64>(x)", "x")
    source.write_text(before, encoding="utf-8")
    outcome = _check_heal_edit(
        source, after, SimpleNamespace(enable_erosion_guard=not remove_declaration),
        MumeiClient(mumei_executable),
    )
    if remove_declaration:
        assert "deleted" in outcome
    else:
        assert outcome is None
    assert source.read_text(encoding="utf-8") == (before if remove_declaration else after)


@pytest.mark.integration
@pytest.mark.parametrize("weaken", [False, True], ids=["same-expression", "weaker-expression"])
def test_real_core_normalizes_explicit_check_for_approved_assumption(
    mumei_executable, tmp_path, monkeypatch, weaken,
):
    monkeypatch.chdir(tmp_path)
    source = Path("app.mm")
    original = BASELINE.replace("requires:", 'requires check "input":')
    source.write_text(original, encoding="utf-8")
    edit = original.replace("requires check", "requires assume")
    if weaken:
        edit = edit.replace("result == x", "result >= 0")
    _write_approval(source.with_suffix(".trust-approvals.json"), ASSUMED)
    error = _check_heal_edit(
        source, edit, SimpleNamespace(enable_erosion_guard=True), MumeiClient(mumei_executable),
    )
    if weaken:
        assert "weakened contract" in error
    else:
        assert error is None
    assert source.read_text(encoding="utf-8") == (original if weaken else edit)


@pytest.mark.integration
@pytest.mark.parametrize("weaken", [False, True], ids=["valid-last-edit", "eroded-last-edit"])
def test_real_core_checks_last_nlae_repair(mumei_executable, tmp_path, monkeypatch, weaken):
    monkeypatch.setenv("ENABLE_EROSION_GUARD", "true")
    original = "atom boundary() -> i64 requires: true; ensures: result == 0; body: { 1 }\n"
    edit = original.replace("result == 0", "result >= 0") if weaken else original.replace("{ 1 }", "{ 0 }")
    client = MumeiClient(mumei_executable)
    candidate = tmp_path / "candidate.mm"
    candidate.write_text(edit, encoding="utf-8")
    assert client.verify(str(candidate))["success"] is True

    fix = Mock(return_value=edit)
    monkeypatch.setattr(
        "agent.nlae_pipeline.ConfiguredLossVectorFixClient",
        lambda *_: SimpleNamespace(fix_with_loss_vector=fix),
    )
    result = ConfiguredSelfCorrectionRunner(client, tmp_path, max_iterations=1).run(original, {})
    fix.assert_called_once()
    assert result["success"] is not weaken
    assert result["code"] == (original if weaken else edit)


@pytest.mark.integration
def test_real_core_stops_on_manual_review_before_nlae_repair(mumei_executable, tmp_path, monkeypatch):
    monkeypatch.setenv("ENABLE_EROSION_GUARD", "true")
    original = BASELINE.replace("{ x }", "{ x + 1 }")
    client = MumeiClient(mumei_executable)
    fix = Mock(return_value=BASELINE)
    monkeypatch.setattr(
        "agent.nlae_pipeline.ConfiguredLossVectorFixClient",
        lambda *_: SimpleNamespace(fix_with_loss_vector=fix),
    )
    result = ConfiguredSelfCorrectionRunner(client, tmp_path, max_iterations=1).run(original, {})
    fix.assert_not_called()
    assert result["stop_reason"] == "manual_review_required"
    assert any(
        triage["requires_human_review"] and triage["weakening_warning"]
        for triage in result["failure_triage_summary"]
    )
    assert result["success"] is False
    assert result["code"] == original

"""Tests for the exact_identity_pinned registration advancement (#1620).

No network, no credentials, no transport calls — every execution attempt in
these tests uses a counting fake transport and must observe zero calls.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from agent.live_measurement_driver import run_live_measurement
from scripts.pin_exact_identity_registration import (
    build_control_fixture,
    derive_backend_identity,
)
from scripts.validate_live_backend_preregistration import validate_live_preregistration

REPO = Path(__file__).resolve().parents[1]
REGISTRATION_PATH = REPO / "docs" / "analysis" / "live-backend-measurement-preregistration.json"
BENCHMARK = REPO / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json"
ROWS = REPO / "artifacts" / "replacement_measurement" / "measurement_rows.json"
CONTROL = REPO / "artifacts" / "replacement_measurement" / "control_fixture.json"


def load_registration() -> dict:
    return json.loads(REGISTRATION_PATH.read_bytes())


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestRegistrationValidates:
    def test_committed_registration_validates_fail_closed_clean(self):
        assert validate_live_preregistration(load_registration()) == []

    def test_stage_is_approved_with_digest_bound_ref(self):
        # the registration advanced to approved_for_execution on the externally
        # recorded user approval (#1623) — the exact_identity_pinned stage
        # semantics are preserved in the vendored pre-approval bytes at
        # docs/approval/live-backend-preregistration-exact-identity-pinned.json
        reg = load_registration()
        assert reg["registration_status"] == "approved_for_execution"
        assert reg["execution_permitted"] is True
        ref = reg["approval_artifact_ref"]
        assert isinstance(ref, dict) and len(ref.get("sha256", "")) == 64

    def test_exact_identity_not_placeholder(self):
        backend = load_registration()["backend"]
        assert "to-be-pinned" not in backend["provider"]
        assert "to-be-pinned" not in backend["model"]
        assert backend["provider"] and backend["model"]

    def test_identity_derived_from_benchmark_evidence(self):
        identity, error = derive_backend_identity(BENCHMARK.read_bytes())
        assert error is None
        backend = load_registration()["backend"]
        assert (backend["provider"], backend["model"]) == identity

    def test_digest_pins_match_real_input_bytes(self):
        # round-scoped registration: the approved round-1 registration pins the
        # FROZEN round-1 input bytes, never the live extending fixture. The live
        # fixture (216 cases) is round-2 input and gets its own registration in
        # the round-2 pre-registration cadence — round-1 bytes are immutable.
        round1_frozen = REPO / "artifacts" / "replacement_measurement" / "round1_inputs" / "llm_contract_benchmark.json"
        digests = load_registration()["input_digests"]
        assert digests["benchmark_fixture"] == sha256(round1_frozen.read_bytes())
        assert digests["benchmark_fixture"] != sha256(BENCHMARK.read_bytes()), (
            "round-1 registration must not silently track the extended live fixture"
        )
        assert digests["rows"] == sha256(ROWS.read_bytes())
        assert digests["control_fixture"] == sha256(CONTROL.read_bytes())
        for pin in digests.values():
            assert pin != "0" * 64
            assert len(pin) == 64 and pin == pin.lower()

    def test_cost_redaction_honesty_intact(self):
        reg = load_registration()
        assert reg["cost_controls"]["requires_explicit_user_approval"] is True
        assert reg["cost_controls"]["max_iterations_per_case"] == 1
        assert reg["stop_policy"] == "single_step"
        assert reg["ci_execution"] is False
        assert reg["negative_results_policy"]["publish_regardless_of_outcome"] is True
        assert "untrusted draft bytes only" in reg["honesty_boundary"]
        assert len(reg["redaction_rules"]) == 5


class TestNegativeStageViolations:
    def test_placeholder_identity_rejected_at_exact_stage(self):
        reg = load_registration()
        reg["backend"]["model"] = "to-be-pinned-at-execution-time"
        assert validate_live_preregistration(reg)

    def test_zero_digest_rejected_at_exact_stage(self):
        reg = load_registration()
        reg["input_digests"]["rows"] = "0" * 64
        assert validate_live_preregistration(reg)

    def test_approval_ref_removed_at_approved_stage_rejected(self):
        reg = load_registration()
        reg["approval_artifact_ref"] = None
        problems = validate_live_preregistration(reg)
        assert any("approval" in p for p in problems)

    def test_exact_identity_stage_rejects_execution_permitted_and_ref(self):
        # the pre-approval stage semantics still hold for exact_identity_pinned
        reg = load_registration()
        reg["registration_status"] = "exact_identity_pinned"
        reg["execution_permitted"] = False
        reg["approval_artifact_ref"] = None
        assert validate_live_preregistration(reg) == []
        reg["approval_artifact_ref"] = {"path": "docs/approval.json", "sha256": "a" * 64}
        assert validate_live_preregistration(reg)

    def test_execution_permitted_false_at_approved_stage_rejected(self):
        reg = load_registration()
        reg["execution_permitted"] = False
        assert validate_live_preregistration(reg)

    @pytest.mark.parametrize("bad", [
        "https://user:pw@example.com/v1",
        "https://example.com/v1?key=abc",
        "https://example.com/v1#frag",
    ])
    def test_endpoint_with_credentials_or_extras_rejected(self, bad):
        reg = load_registration()
        reg["backend"]["endpoint_disclosure"] = bad
        assert validate_live_preregistration(reg)

    def test_mutated_input_byte_invalidates_digest_binding(self):
        digests = load_registration()["input_digests"]
        mutated = bytearray(ROWS.read_bytes())
        mutated[0] ^= 0xFF
        assert sha256(bytes(mutated)) != digests["rows"]


class TestDriverRefusalAtExactStage:
    def test_driver_refuses_before_any_transport_call(self):
        reg = load_registration()
        calls = []

        def counting_transport(prompt, *, max_tokens):
            calls.append(1)
            return {"status": "ok", "body": b"{}", "usage": None}

        report = run_live_measurement(
            registration=reg,
            inputs={
                "benchmark_fixture": BENCHMARK.read_bytes(),
                "rows": ROWS.read_bytes(),
                "control_fixture": CONTROL.read_bytes(),
            },
            transport=counting_transport,
            validate_fn=lambda atoms, row: {"atoms": []},
            approval_artifact_bytes=None,
        )
        assert report["overall"] == "not_established"
        assert report["transport_calls"] == 0
        assert calls == []
        assert "approval artifact" in report["reason"]

    def test_no_live_measurement_has_occurred(self):
        reg = load_registration()
        # the artifact carries no execution results — review must make clear
        # no live measurement happened
        assert "rows" not in reg or not isinstance(reg.get("rows"), list)
        assert "transport_calls" not in reg
        assert "measured_at" not in reg


class TestControlFixture:
    def test_control_fixture_schema_and_entries(self):
        control = json.loads(CONTROL.read_bytes())
        assert control["schema"] == "mumei-agent.live-measurement-control-fixture/v1"
        assert len(control["entries"]) >= 3
        for entry in control["entries"]:
            assert isinstance(entry["atoms"], list) and entry["atoms"]
            assert isinstance(entry["expected_statuses"], list) and entry["expected_statuses"]
            assert len(entry["atoms"]) == len(entry["expected_statuses"])

    def test_control_entries_derived_from_committed_evidence(self):
        control = json.loads(CONTROL.read_bytes())
        fixture = json.loads((REPO / "artifacts" / "replacement_measurement" / "replacement_fixture.json").read_bytes())
        fixture_index = {(e["id"], e["run"]): e["atoms"] for e in fixture["replacements"]}
        for entry in control["entries"]:
            assert fixture_index[(entry["id"], entry["run"])] == entry["atoms"]
            val = json.loads((REPO / "artifacts" / "replacement_measurement" / "validation_v1" / f"{entry['id']}_run{entry['run']}.json").read_bytes())
            assert [a.get("status") for a in val["atoms"]] == entry["expected_statuses"]

    def test_build_control_fixture_deterministic(self):
        control_bytes = CONTROL.read_bytes()
        created = json.loads(control_bytes)["created_at"]
        rebuilt, error = build_control_fixture(created)
        assert error is None
        assert rebuilt == control_bytes

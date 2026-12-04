"""Tests for approval-registration linkage verification (#1623).

Prevents approval reuse across registrations: the approval binds the exact
pre-approval registration bytes, and the approved registration may differ
only in the three transition keys. No network, no credentials.
"""
from __future__ import annotations

import copy
import os
import hashlib
import json
from pathlib import Path

import pytest

from agent.live_measurement_driver import verify_approval_linkage

REPO = Path(__file__).resolve().parents[1]
APPROVAL = REPO / "docs" / "approval" / "live-backend-measurement-approval.json"
PRE = REPO / "docs" / "approval" / "live-backend-preregistration-exact-identity-pinned.json"
REGISTRATION = REPO / "docs" / "analysis" / "live-backend-measurement-preregistration.json"


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@pytest.fixture()
def real_artifacts():
    return {
        "approval": APPROVAL.read_bytes(),
        "pre": PRE.read_bytes(),
        "approved": json.loads(REGISTRATION.read_bytes()),
    }


class TestRealApprovalLinkage:
    def test_committed_approval_links_cleanly(self, real_artifacts):
        problems = verify_approval_linkage(
            approval_artifact_bytes=real_artifacts["approval"],
            pre_approval_registration_bytes=real_artifacts["pre"],
            approved_registration=real_artifacts["approved"],
        )
        assert problems == []

    def test_approval_digest_matches_committed_binding(self, real_artifacts):
        ref = real_artifacts["approved"]["approval_artifact_ref"]
        assert ref["sha256"] == sha256(real_artifacts["approval"])
        assert ref["path"].startswith("https://github.com/")

    def test_approval_registration_pin_matches_pre_bytes(self, real_artifacts):
        approval = json.loads(real_artifacts["approval"])
        assert approval["registration_sha256"] == sha256(real_artifacts["pre"])


def make_approval(reg_bytes: bytes) -> bytes:
    return json.dumps({
        "schema": "mumei-agent.live-backend-measurement-approval/v0",
        "registration_sha256": sha256(reg_bytes),
        "approval": "approve_network_and_cost_use",
    }, sort_keys=True).encode()


def make_pair():
    pre = json.loads(PRE.read_bytes())
    pre_bytes = json.dumps(pre, indent=2, sort_keys=True).encode()
    approval = make_approval(pre_bytes)
    approved = copy.deepcopy(pre)
    approved["registration_status"] = "approved_for_execution"
    approved["execution_permitted"] = True
    approved["approval_artifact_ref"] = {"path": "https://example.com/approval", "sha256": sha256(approval)}
    return pre_bytes, approval, approved


class TestNegativeFailClosed:
    def test_approval_for_different_registration_rejected(self):
        pre_bytes, approval, approved = make_pair()
        other_pre = pre_bytes.replace(b"openai", b"otherx", 1)
        problems = verify_approval_linkage(
            approval_artifact_bytes=approval,
            pre_approval_registration_bytes=other_pre,
            approved_registration=approved,
        )
        assert any("different registration" in p for p in problems)

    def test_mutated_cost_controls_rejected(self):
        pre_bytes, approval, approved = make_pair()
        approved["cost_controls"]["max_attempts"] = 99
        problems = verify_approval_linkage(
            approval_artifact_bytes=approval,
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert any("cost_controls" in p for p in problems)

    def test_mutated_input_digests_rejected(self):
        pre_bytes, approval, approved = make_pair()
        approved["input_digests"]["rows"] = "f" * 64
        problems = verify_approval_linkage(
            approval_artifact_bytes=approval,
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert any("input_digests" in p for p in problems)

    def test_mutated_backend_identity_rejected(self):
        pre_bytes, approval, approved = make_pair()
        approved["backend"]["model"] = "different-model"
        problems = verify_approval_linkage(
            approval_artifact_bytes=approval,
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert any("backend" in p for p in problems)

    def test_swapped_approval_bytes_rejected(self):
        pre_bytes, _approval, approved = make_pair()
        forged = make_approval(pre_bytes) + b" "
        problems = verify_approval_linkage(
            approval_artifact_bytes=forged,
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert problems

    def test_malformed_approval_json_rejected(self):
        pre_bytes, _approval, approved = make_pair()
        problems = verify_approval_linkage(
            approval_artifact_bytes=b"not json",
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert problems

    def test_wrong_approval_schema_rejected(self):
        pre_bytes, approval, approved = make_pair()
        doc = json.loads(approval)
        doc["schema"] = "other"
        problems = verify_approval_linkage(
            approval_artifact_bytes=json.dumps(doc).encode(),
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert problems

    def test_missing_registration_pin_rejected(self):
        pre_bytes, approval, approved = make_pair()
        doc = json.loads(approval)
        del doc["registration_sha256"]
        problems = verify_approval_linkage(
            approval_artifact_bytes=json.dumps(doc).encode(),
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert problems

    def test_ref_not_binding_approval_rejected(self):
        pre_bytes, approval, approved = make_pair()
        approved["approval_artifact_ref"]["sha256"] = "0" * 64
        problems = verify_approval_linkage(
            approval_artifact_bytes=approval,
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert problems

    def test_extra_field_mutation_rejected(self):
        pre_bytes, approval, approved = make_pair()
        approved["stop_policy"] = "fixed_bound"
        problems = verify_approval_linkage(
            approval_artifact_bytes=approval,
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        )
        assert any("stop_policy" in p for p in problems)


class TestPositive:
    def test_clean_pair_verifies(self):
        pre_bytes, approval, approved = make_pair()
        assert verify_approval_linkage(
            approval_artifact_bytes=approval,
            pre_approval_registration_bytes=pre_bytes,
            approved_registration=approved,
        ) == []


class TestTransportRedaction:
    def test_credential_never_in_transport_outputs(self, monkeypatch):
        from scripts.run_live_backend_measurement import openai_compatible_transport

        sentinel = "sk-test-sentinel-value"
        seen_auth = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"content": "{\"atoms\": []}"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }).encode()

        def fake_urlopen(request, timeout=0):
            seen_auth["header"] = request.headers.get("Authorization")
            return FakeResponse()

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        transport = openai_compatible_transport(base_url="https://api.example.com/v1", api_key=sentinel, model="m")
        result = transport("prompt", max_tokens=10)
        blob = json.dumps(result, default=lambda o: "<bytes>")
        assert sentinel not in blob
        assert sentinel.encode() not in (result.get("body") or b"")
        assert seen_auth["header"] == f"Bearer {sentinel}"  # credential only in the auth header, never in outputs

    def test_http_error_classified_without_body_leak(self, monkeypatch):
        import urllib.error

        from scripts.run_live_backend_measurement import openai_compatible_transport

        def fake_urlopen(request, timeout=0):
            raise urllib.error.HTTPError("url", 500, "server error with maybe-sensitive detail", {}, None)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        transport = openai_compatible_transport(base_url="https://api.example.com/v1", api_key="k", model="m")
        result = transport("prompt", max_tokens=10)
        assert result["status"] == "failure"
        assert result["error_kind"] == "http_error"
        assert "maybe-sensitive detail" not in json.dumps(result)

    def test_rate_limited_classified(self, monkeypatch):
        import urllib.error

        from scripts.run_live_backend_measurement import openai_compatible_transport

        def fake_urlopen(request, timeout=0):
            raise urllib.error.HTTPError("url", 429, "rate limited", {}, None)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        transport = openai_compatible_transport(base_url="https://api.example.com/v1", api_key="k", model="m")
        assert transport("p", max_tokens=1)["error_kind"] == "rate_limited"

    def test_connection_failure_classified(self, monkeypatch):
        import urllib.error

        from scripts.run_live_backend_measurement import openai_compatible_transport

        def fake_urlopen(request, timeout=0):
            raise urllib.error.URLError("refused")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        transport = openai_compatible_transport(base_url="https://api.example.com/v1", api_key="k", model="m")
        assert transport("p", max_tokens=1)["error_kind"] == "connection"

    def test_empty_content_is_no_output(self, monkeypatch):
        from scripts.run_live_backend_measurement import openai_compatible_transport

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": []}).encode()

        monkeypatch.setattr("urllib.request.urlopen", lambda r, timeout=0: FakeResponse())
        transport = openai_compatible_transport(base_url="https://api.example.com/v1", api_key="k", model="m")
        result = transport("p", max_tokens=1)
        assert result["status"] == "ok" and result["body"] is None

    def test_redact_url_strips_userinfo_query_fragment(self):
        from scripts.run_live_backend_measurement import _redact_url

        assert _redact_url("https://user:pw@example.com:8443/v1?key=x#frag") == "https://example.com:8443/v1"


class TestMumeiBinPreflight:
    """The pre-flight provisioning gate refuses execution before any
    validation or network use when the verifier binary pin is missing or
    unresolvable — control validation must measure the real harness."""

    def _run_main(self, env_extra, output_path):
        import subprocess
        from pathlib import Path

        repo = Path(__file__).resolve().parents[1]
        env = dict(os.environ)
        env.pop("MUMEI_BIN", None)
        env.pop("LLM_BASE_URL", None)
        # environment independence: the preflight gate must fire regardless of
        # credential presence — a fake sentinel proves ordering, and since the
        # run refuses before any transport it never reaches the network
        env["OPENAI_API_KEY"] = "fake-sentinel-not-a-real-credential"
        env.update(env_extra)
        env["PYTHONPATH"] = str(repo)
        return subprocess.run(
            [str(repo / ".venv" / "bin" / "python"), "scripts/run_live_backend_measurement.py", "--output", str(output_path)],
            capture_output=True, text=True, cwd=repo, env=env, timeout=120,
        )

    def test_unset_mumei_bin_refused_before_report(self, tmp_path):
        out = tmp_path / "probe.json"
        result = self._run_main({}, out)
        assert result.returncode == 1
        assert "pre-flight refused: MUMEI_BIN unset" in result.stderr
        # refusal happens before any network use — no report is ever written
        assert not out.exists()
        # the fake sentinel credential never appears in any output
        assert "fake-sentinel-not-a-real-credential" not in result.stderr + result.stdout

    def test_relative_or_missing_path_refused(self, tmp_path):
        result = self._run_main({"MUMEI_BIN": "relative/path/mumei"}, tmp_path / "p.json")
        assert result.returncode == 1
        assert "pre-flight refused" in result.stderr

    def test_nonexistent_absolute_path_refused(self, tmp_path):
        result = self._run_main({"MUMEI_BIN": "/nonexistent/definitely-not-here/mumei"}, tmp_path / "p.json")
        assert result.returncode == 1
        assert "pre-flight refused" in result.stderr

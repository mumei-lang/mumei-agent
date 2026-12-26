"""Unit tests for ``agent.mcp_server`` (P10).

Each MCP tool is exercised directly as a Python function — the MCP
transport is not booted.  External dependencies (``MumeiClient``,
``AgentConfig``, ``MumeiForge``) are patched so the suite stays
hermetic: no LLM calls, no mumei binary required.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from mcp import types as mcp_types
from openai import AuthenticationError

from agent import mcp_server


def _payload(raw: str) -> dict:
    """Parse the JSON-encoded tool result."""
    assert isinstance(raw, str)
    return json.loads(raw)


def _healthy_verify(source_path, report_dir=None, extra_args=None, **kwargs):
    if extra_args:
        for index, arg in enumerate(extra_args):
            if arg == "--output" and index + 1 < len(extra_args):
                Path(extra_args[index + 1]).write_text(
                    json.dumps(
                        {
                            "atoms": [
                                {
                                    "name": "foreign",
                                    "spec_validation_result": {
                                        "is_satisfiable": True,
                                    },
                                    "unused_hypotheses": {
                                        "unused_requires": [],
                                        "unused_invariants": [],
                                        "unused_effect_constraints": [],
                                    },
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
    return {"success": True, "report": {}, "stdout": "", "stderr": ""}


# ---------------------------------------------------------------------------
# get_agent_status
# ---------------------------------------------------------------------------


class TestGetAgentStatus:
    def test_returns_expected_fields(self) -> None:
        result = _payload(mcp_server.get_agent_status())
        assert result["status"] == "ok"
        assert "model" in result
        assert "mumei_bin" in result
        assert "mcp-server" in result["subcommands"]
        assert set(result["mcp_tools"]) >= {
            "forge_task",
            "heal_file",
            "measure_std_health",
            "propose_forge_tasks",
            "list_forge_log",
            "get_agent_status",
            "get_spec_guide_summary",
            "get_spec_guidelines",
            "extract_spec_from_code",
            "validate_code",
            "verify_foreign_code",
            "verify_code_spec_traceability",
            "validate_nl_spec",
            "validate_foreign_code",
            "validate_spec_to_code",
            "validate_code_to_spec",
            "scan_and_fix",
            "evidence_accept_list",
            "send_latent_message",
            "send_latent_message_batch",
            "async_send_latent_message",
            "run_nlae_pipeline",
            "evidence_acceptance_eval",
            "freshness_eval",
            "binding_eval",
            "recovery_eval",
            "signature_eval",
            "signature_verify",
        }
        assert "PREFER_MCP_GAPS" in result["feature_flags"]
        assert "ENABLE_LATENT_PROTOCOL" in result["feature_flags"]
        assert "ENABLE_CODE_TO_SPEC" in result["feature_flags"]
        assert "USE_MCP_SAMPLING" in result["feature_flags"]

    def test_reports_configured_agent_preset(self, monkeypatch) -> None:
        monkeypatch.setenv("MUMEI_AGENT_PRESET", "experimental")
        monkeypatch.delenv("ENABLE_LATENT_DEBUG", raising=False)

        result = _payload(mcp_server.get_agent_status())

        assert result["agent_preset"] == "experimental"
        assert result["feature_flags"]["ENABLE_LATENT_DEBUG"] == ""

    def test_reports_unset_agent_preset(self, monkeypatch) -> None:
        monkeypatch.delenv("MUMEI_AGENT_PRESET", raising=False)

        result = _payload(mcp_server.get_agent_status())

        assert result["agent_preset"] is None

    def test_without_context_reports_no_mcp_client_capabilities(self) -> None:
        result = _payload(mcp_server.get_agent_status())
        assert result["mcp_client"] == {
            "name": None,
            "version": None,
            "protocol_version": None,
            "supports_sampling": False,
            "supports_sampling_tools": False,
        }

    def test_reports_connected_mcp_client_sampling_capabilities(self) -> None:
        client_params = SimpleNamespace(
            clientInfo=mcp_types.Implementation(name="devin", version="1.0"),
            protocolVersion="2025-06-18",
            capabilities=mcp_types.ClientCapabilities(
                sampling=mcp_types.SamplingCapability()
            ),
        )

        def check_client_capability(capabilities) -> bool:
            sampling = capabilities.sampling
            return sampling is not None and sampling.tools is None

        ctx = SimpleNamespace(
            session=SimpleNamespace(
                client_params=client_params,
                check_client_capability=check_client_capability,
            )
        )

        result = _payload(mcp_server.get_agent_status(ctx=ctx))
        assert result["mcp_client"] == {
            "name": "devin",
            "version": "1.0",
            "protocol_version": "2025-06-18",
            "supports_sampling": True,
            "supports_sampling_tools": False,
        }

    def test_status_tools_match_registered_tools(self) -> None:
        result = _payload(mcp_server.get_agent_status())
        registered = set(mcp_server.mcp._tool_manager._tools)
        assert set(result["mcp_tools"]) == registered
        assert "extract_spec_from_code" in registered
        assert "get_spec_guide_summary" in registered
        assert "get_spec_guidelines" in registered
        assert "evidence_check_schedule" in registered
        assert "evidence_check_attempt_acceptance" in registered
        assert "evidence_check_adapter" in registered
        assert "evidence_accept_list" in registered
        assert "native_observations_accept" in registered
        assert "native_observations_recheck" in registered
        assert "native_object_accept" in registered
        assert "native_object_acceptance_recheck" in registered
        assert "native_object_recheck" in registered
        assert "native_machine_tv_recheck" in registered
        assert "send_latent_message" in registered
        assert "verify_code_spec_traceability" in registered
        assert "evidence_acceptance_eval" in registered
        assert "freshness_eval" in registered
        assert "binding_eval" in registered
        assert "recovery_eval" in registered
        assert "signature_eval" in registered
        assert "signature_verify" in registered
        assert "signature_sign" not in registered


# ---------------------------------------------------------------------------
# cross_validation MCP tools
# ---------------------------------------------------------------------------


class TestCrossValidationTools:
    def test_validate_nl_spec_returns_dataclass_payload(self) -> None:
        result = _payload(
            mcp_server.validate_nl_spec(
                "requires: x >= 0; ensures: result >= x",
                use_llm=False,
                run_mumei=False,
            )
        )

        assert result["status"] == "ok"
        assert result["success"] is True
        assert result["inferred_atoms"][0]["requires"] == "x >= 0"
        assert result["verification"] is None

    def test_validate_nl_spec_returns_fix_suggestions(self) -> None:
        result = _payload(
            mcp_server.validate_nl_spec(
                "requires: x > 0 && x < 0; ensures: result == x",
                use_llm=False,
                run_mumei=False,
            )
        )

        assert result["status"] == "ok"
        assert result["success"] is False
        assert result["fix_suggestions"]
        assert result["overconstraints"][0]["fix_suggestion"]

    def test_validate_nl_spec_multi_returns_cross_spec_conflicts(self) -> None:
        result = _payload(
            mcp_server.validate_nl_spec_multi(
                json.dumps(
                    [
                        "requires: true; ensures: result > 0",
                        "requires: true; ensures: result < 0",
                    ]
                ),
                use_llm=False,
            )
        )

        assert result["status"] == "ok"
        assert result["success"] is False
        assert result["cross_spec_conflicts"]

    def test_validate_foreign_code_returns_inferred_contracts(self) -> None:
        result = _payload(
            mcp_server.validate_foreign_code(
                "def add(a: int, b: int) -> int:\n    return a + b\n",
                "python",
                use_llm=False,
                run_mumei=False,
            )
        )

        assert result["status"] == "ok"
        assert result["success"] is True
        assert result["language"] == "python"
        assert result["inferred_atoms"][0]["name"] == "add"
        assert "trusted atom add" in result["mumei_source"]
        assert result["verification"] is None

    def test_validate_spec_to_code_returns_alignment_result(
        self, tmp_path: Path
    ) -> None:
        code_path = tmp_path / "calc.py"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        result = _payload(
            mcp_server.validate_spec_to_code(
                "requires: a >= 0; ensures: result >= a",
                str(code_path),
                language="python",
                use_llm=False,
                run_mumei=False,
            )
        )

        assert result["status"] == "ok"
        assert result["code_path"] == str(code_path)
        assert result["language"] == "python"
        assert result["spec_atoms"][0]["name"] == "nl_spec_contract"
        assert result["code_atoms"][0]["name"] == "add"
        assert "constraint_violations" in result
        assert "extra_behaviors" in result

    def test_validate_code_to_spec_returns_drift_result(self, tmp_path: Path) -> None:
        code_path = tmp_path / "calc.py"
        spec_path = tmp_path / "spec.txt"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        spec_path.write_text(
            "requires: a >= 0; ensures: result >= a",
            encoding="utf-8",
        )

        result = _payload(
            mcp_server.validate_code_to_spec(
                str(code_path),
                str(spec_path),
                language="python",
                use_llm=False,
                run_mumei=False,
            )
        )

        assert result["status"] == "ok"
        assert result["code_path"] == str(code_path)
        assert result["spec_path"] == str(spec_path)
        assert result["language"] == "python"
        assert result["spec_atoms"][0]["name"] == "nl_spec_contract"
        assert result["code_atoms"][0]["name"] == "add"


# ---------------------------------------------------------------------------
# get_spec_guidelines
# ---------------------------------------------------------------------------


class TestGetSpecGuidelines:
    def test_returns_agent_facing_spec_guide_summary(self) -> None:
        result = _payload(mcp_server.get_spec_guide_summary())
        assert result["status"] == "ok"
        assert "outside_decidable_fragment" in result["summary"]
        assert "Z3-stable specification fragment" in result["summary"]

    def test_returns_decidable_fragment_guidance(self) -> None:
        result = _payload(mcp_server.get_spec_guidelines())
        assert result["status"] == "ok"
        guidelines = result["guidelines"]
        assert guidelines["warning"]["code"] == "outside_decidable_fragment"
        assert any(
            item["name"] == "array_and_sequence_access"
            for item in guidelines["fragment_catalog"]
        )
        assert "P8-C metrics" in guidelines["metric_refresh"]["source"]


# ---------------------------------------------------------------------------
# forge_task
# ---------------------------------------------------------------------------


class TestForgeTask:
    def test_invalid_json_returns_error(self, tmp_path: Path) -> None:
        result = _payload(
            mcp_server.forge_task("{not json", str(tmp_path), dry_run=True)
        )
        assert result["status"] == "error"
        assert "valid JSON" in result["error"]

    def test_missing_repo_returns_error(self) -> None:
        result = _payload(
            mcp_server.forge_task('{"task_id":"x"}', "/no/such/path/exists")
        )
        assert result["status"] == "error"
        assert "does not exist" in result["error"]

    def test_dry_run_short_circuits(self, tmp_path: Path) -> None:
        result = _payload(
            mcp_server.forge_task(
                json.dumps(
                    {
                        "task_id": "demo",
                        "target_file": "std/demo.mm",
                        "atoms": [{"name": "demo"}],
                    }
                ),
                str(tmp_path),
                dry_run=True,
            )
        )
        assert result["task_id"] == "demo"
        assert result["status"] == "skipped"
        assert result["error"] == "dry-run"
        assert result["code_length"] == 0
        assert result["dry_run"] is True

    def test_real_run_calls_forge_one(self, tmp_path: Path) -> None:
        # Pretend the LLM is available and a fake MumeiForge produces a
        # successful ForgeResult.
        from agent.forge import ForgeResult

        target = tmp_path / "std" / "demo.mm"
        target.parent.mkdir(parents=True)
        target.write_text("// generated\n", encoding="utf-8")

        fake_result = ForgeResult(
            task_id="demo",
            status="success",
            attempts=1,
            target_file="std/demo.mm",
            atoms_added=["demo"],
        )

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.create_client.return_value = MagicMock()

        fake_forge = MagicMock()
        fake_forge.forge_one.return_value = fake_result

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.forge.MumeiForge", return_value=fake_forge),
            patch("agent.mumei_client.MumeiClient"),
        ):
            result = _payload(
                mcp_server.forge_task(
                    json.dumps(
                        {
                            "task_id": "demo",
                            "target_file": "std/demo.mm",
                            "atoms": [{"name": "demo"}],
                        }
                    ),
                    str(tmp_path),
                    dry_run=False,
                )
            )

        assert result["status"] == "success"
        assert result["task_id"] == "demo"
        assert result["target_file"] == "std/demo.mm"
        assert result["code_length"] == len("// generated\n")
        fake_forge.forge_one.assert_called_once()


# ---------------------------------------------------------------------------
# heal_file
# ---------------------------------------------------------------------------


class TestHealFile:
    @pytest.fixture(autouse=True)
    def _accept_repair_for_transport_tests(self, monkeypatch):
        monkeypatch.setattr(mcp_server, "_check_heal_edit", lambda *_args: None)

    def test_empty_source_returns_error(self) -> None:
        result = _payload(mcp_server.heal_file("   "))
        assert result["status"] == "error"

    def test_calls_get_fix(self) -> None:
        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.create_client.return_value = MagicMock()

        fake_mumei = MagicMock()

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch(
                "agent.mumei_client.create_mumei_client",
                return_value=fake_mumei,
            ) as mock_create_mumei,
            patch(
                "agent.strategies.fix_strategy.get_fix",
                return_value="atom fixed() ensures: true; body: 0;",
            ) as mock_fix,
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=json.dumps({"failure_type": "postcondition"}),
                )
            )

        mock_fix.assert_called_once()
        mock_create_mumei.assert_called_once_with("mumei")
        assert mock_fix.call_args.kwargs["mumei_client"] is fake_mumei
        assert result["status"] == "ok"
        assert result["success"] is True
        assert "atom fixed" in result["healed_code"]

    def test_uses_mcp_sampling_without_openai_client(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.use_mcp_sampling = True
        fake_config.create_client.side_effect = AssertionError("OpenAI fallback was used")

        async def create_message(messages, **kwargs):
            assert messages[0].role == "user"
            assert kwargs["model_preferences"].hints[0].name == "gpt-4o"
            return mcp_types.CreateMessageResult(
                role="assistant",
                content=mcp_types.TextContent(
                    type="text",
                    text="```mumei\natom fixed() ensures: true; body: 0;\n```",
                ),
                model="client-model",
            )

        fake_ctx = SimpleNamespace(
            session=SimpleNamespace(
                create_message=create_message,
                _client_params={"capabilities": {"sampling": {}}},
            )
        )

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=json.dumps({"failure_type": "postcondition"}),
                    ctx=fake_ctx,
                )
            )

        assert result["status"] == "ok"
        assert result["success"] is True
        assert "atom fixed" in result["healed_code"]
        fake_config.create_client.assert_not_called()

    def test_sampling_failure_falls_back_to_openai_client(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="```mumei\natom fallback() ensures: true; body: 0;\n```"
                    )
                )
            ]
        )
        fake_openai = MagicMock()
        fake_openai.chat.completions.create.return_value = fake_response

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.use_mcp_sampling = True
        fake_config.create_client.return_value = fake_openai

        async def create_message(*args, **kwargs):
            raise RuntimeError("sampling unsupported")

        fake_ctx = SimpleNamespace(
            session=SimpleNamespace(create_message=create_message)
        )

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=json.dumps({"failure_type": "postcondition"}),
                    ctx=fake_ctx,
                )
            )

        assert result["status"] == "ok"
        assert result["success"] is True
        assert "atom fallback" in result["healed_code"]
        fake_config.create_client.assert_called_once()
        fake_openai.chat.completions.create.assert_called_once()

    def test_missing_sampling_capability_falls_back_to_openai_client(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="```mumei\natom fallback() ensures: true; body: 0;\n```"
                    )
                )
            ]
        )
        fake_openai = MagicMock()
        fake_openai.chat.completions.create.return_value = fake_response

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.use_mcp_sampling = True
        fake_config.create_client.return_value = fake_openai

        fake_session = SimpleNamespace(
            create_message=MagicMock(side_effect=AssertionError("sampling was called")),
            _client_params=SimpleNamespace(
                capabilities=SimpleNamespace(sampling=None),
            ),
        )
        fake_ctx = SimpleNamespace(session=fake_session)

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=json.dumps({"failure_type": "postcondition"}),
                    ctx=fake_ctx,
                )
            )

        assert result["status"] == "ok"
        assert "atom fallback" in result["healed_code"]
        fake_session.create_message.assert_not_called()
        fake_openai.chat.completions.create.assert_called_once()

    # -- public API capability detection tests ------------------------------

    def test_public_api_sampling_declared_uses_sampling(self, monkeypatch) -> None:
        """Public client_params + check_client_capability declares sampling."""
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.use_mcp_sampling = True
        fake_config.create_client.side_effect = AssertionError("OpenAI used")

        async def create_message(messages, **kwargs):
            return mcp_types.CreateMessageResult(
                role="assistant",
                content=mcp_types.TextContent(
                    type="text",
                    text="```mumei\natom pub_ok() ensures: true; body: 0;\n```",
                ),
                model="client-model",
            )

        class _Session:
            def __init__(self):
                self.create_message = create_message
                self._check_called = False

            @property
            def client_params(self):
                return SimpleNamespace(
                    capabilities=SimpleNamespace(sampling=SimpleNamespace())
                )

            def check_client_capability(self, cap):
                self._check_called = True
                return True

        session = _Session()
        fake_ctx = SimpleNamespace(session=session)

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=json.dumps({"failure_type": "postcondition"}),
                    ctx=fake_ctx,
                )
            )

        assert result["status"] == "ok"
        assert result["success"] is True
        assert "atom pub_ok" in result["healed_code"]
        assert session._check_called, "check_client_capability not invoked"
        fake_config.create_client.assert_not_called()

    def test_public_api_no_sampling_falls_back_to_openai(self, monkeypatch) -> None:
        """Public API declares no sampling → OpenAI fallback."""
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="```mumei\natom pub_fb() ensures: true; body: 0;\n```"
                    )
                )
            ]
        )
        fake_openai = MagicMock()
        fake_openai.chat.completions.create.return_value = fake_response

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.use_mcp_sampling = True
        fake_config.create_client.return_value = fake_openai

        class _Session:
            def __init__(self):
                self.create_message = MagicMock(
                    side_effect=AssertionError("sampling was called")
                )
                self._check_called = False

            @property
            def client_params(self):
                return SimpleNamespace(
                    capabilities=SimpleNamespace(sampling=None)
                )

            def check_client_capability(self, cap):
                self._check_called = True
                return False

        session = _Session()
        fake_ctx = SimpleNamespace(session=session)

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=json.dumps({"failure_type": "postcondition"}),
                    ctx=fake_ctx,
                )
            )

        assert result["status"] == "ok"
        assert "atom pub_fb" in result["healed_code"]
        assert session._check_called, "check_client_capability not invoked"
        session.create_message.assert_not_called()
        fake_openai.chat.completions.create.assert_called_once()

    def test_public_api_preferred_over_private_attr(self, monkeypatch) -> None:
        """Public API (True) wins when private _client_params says no sampling."""
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.use_mcp_sampling = True
        fake_config.create_client.side_effect = AssertionError("OpenAI used")

        async def create_message(messages, **kwargs):
            return mcp_types.CreateMessageResult(
                role="assistant",
                content=mcp_types.TextContent(
                    type="text",
                    text="```mumei\natom priority() ensures: true; body: 0;\n```",
                ),
                model="client-model",
            )

        class _Session:
            def __init__(self):
                self.create_message = create_message
                # Private attr says no sampling — should be ignored.
                self._client_params = SimpleNamespace(
                    capabilities=SimpleNamespace(sampling=None)
                )

            @property
            def client_params(self):
                return SimpleNamespace(
                    capabilities=SimpleNamespace(sampling=SimpleNamespace())
                )

            def check_client_capability(self, cap):
                return True

        fake_ctx = SimpleNamespace(session=_Session())

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=json.dumps({"failure_type": "postcondition"}),
                    ctx=fake_ctx,
                )
            )

        assert result["status"] == "ok"
        assert "atom priority" in result["healed_code"]
        fake_config.create_client.assert_not_called()


# ---------------------------------------------------------------------------
# measure_std_health
# ---------------------------------------------------------------------------


class TestMeasureStdHealth:
    def test_missing_std_returns_error(self, tmp_path: Path) -> None:
        result = _payload(mcp_server.measure_std_health(str(tmp_path)))
        assert result["status"] == "error"
        assert "std directory not found" in result["error"]

    def test_calls_measure_health(self, tmp_path: Path) -> None:
        std = tmp_path / "std"
        std.mkdir()
        sentinel = {
            "total_files": 0,
            "verified_files": 0,
            "failed_files": 0,
            "total_atoms": 0,
            "verified_atoms": 0,
            "trusted_atoms": 0,
            "health_score": 0.0,
            "todo_count": 0,
            "details": [],
        }
        with patch(
            "agent.std_health.measure_health", return_value=sentinel
        ) as mock_measure:
            result = _payload(mcp_server.measure_std_health(str(tmp_path)))
        mock_measure.assert_called_once()
        assert result["status"] == "ok"
        assert result["health_score"] == 0.0


# ---------------------------------------------------------------------------
# propose_forge_tasks
# ---------------------------------------------------------------------------


class TestProposeForgeTasks:
    def test_invalid_max_returns_error(self, tmp_path: Path) -> None:
        std = tmp_path / "std"
        std.mkdir()
        result = _payload(
            mcp_server.propose_forge_tasks(str(tmp_path), max_proposals=0)
        )
        assert result["status"] == "error"

    def test_missing_std_returns_error(self, tmp_path: Path) -> None:
        result = _payload(mcp_server.propose_forge_tasks(str(tmp_path)))
        assert result["status"] == "error"

    def test_returns_proposals_and_specs(self, tmp_path: Path) -> None:
        std = tmp_path / "std"
        std.mkdir()
        result = _payload(
            mcp_server.propose_forge_tasks(str(tmp_path), max_proposals=2)
        )
        assert result["status"] == "ok"
        assert isinstance(result["proposals"], list)
        assert isinstance(result["specs"], list)
        # Empty std/ triggers at least the std/core.mm rule.
        assert any(p["name"] == "std/core.mm" for p in result["proposals"])


# ---------------------------------------------------------------------------
# list_forge_log
# ---------------------------------------------------------------------------


class TestListForgeLog:
    def test_missing_log_is_ok(self, tmp_path: Path) -> None:
        result = _payload(mcp_server.list_forge_log(str(tmp_path / "nope.json")))
        assert result["status"] == "ok"
        assert result["count"] == 0
        assert result["entries"] == []

    def test_reads_list_log(self, tmp_path: Path) -> None:
        log = tmp_path / "forge_log.json"
        entries = [
            {"task_id": "a", "status": "success"},
            {"task_id": "b", "status": "failed"},
        ]
        log.write_text(json.dumps(entries), encoding="utf-8")
        result = _payload(mcp_server.list_forge_log(str(log)))
        assert result["count"] == 2
        assert result["entries"][0]["task_id"] == "a"

    def test_reads_dict_log(self, tmp_path: Path) -> None:
        log = tmp_path / "forge_log.json"
        log.write_text(
            json.dumps({"entries": [{"task_id": "x", "status": "success"}]}),
            encoding="utf-8",
        )
        result = _payload(mcp_server.list_forge_log(str(log)))
        assert result["count"] == 1
        assert result["entries"][0]["task_id"] == "x"

    def test_invalid_json_returns_error(self, tmp_path: Path) -> None:
        log = tmp_path / "forge_log.json"
        log.write_text("not json", encoding="utf-8")
        result = _payload(mcp_server.list_forge_log(str(log)))
        assert result["status"] == "error"


# ---------------------------------------------------------------------------
# scan_and_fix
# ---------------------------------------------------------------------------


class TestScanAndFix:
    def test_audits_with_auto_migrate_enabled(self, tmp_path: Path) -> None:
        from agent.audit import AuditResult

        source = tmp_path / "impl.py"
        source.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        audit_result = AuditResult(
            success=True,
            source_file=str(source),
            language="python",
            spec_extracted=True,
            migration_hints=[],
            report="Audit passed",
        )

        with patch("agent.audit.AuditPipeline") as pipeline_cls:
            pipeline_cls.return_value.audit_file.return_value = audit_result
            result = mcp_server.scan_and_fix(
                str(source),
                "python",
                auto_heal=True,
                heal_output_dir=str(tmp_path / "healed"),
                domain_hint="finance",
            )

        assert result["audit"]["success"] is True
        assert result["spec_alignment"] is None
        assert result["conformance_verification"] is None
        assert result["audit_schema"] == [
            "spec_health_issues",
            "verification_violations",
            "verification_status",
            "cross_validation_gaps",
            "next_steps",
            "migration_hints",
            "healed_files",
            "heal_errors",
            "trusted_atoms",
        ]
        assert result["contract_terms"]["verification_violations"].startswith(
            "existing-code bugs or unsafe paths"
        )
        assert result["contract_terms"] == {
            "spec_health_issues": "spec-only contradictions, overconstraints, vacuity, or ambiguity",
            "verification_violations": "existing-code bugs or unsafe paths found before .mm migration",
            "verification_status": "machine-readable code-safety verdict for the audited source: verified, refuted, unverifiable, or no_runtime_atoms",
            "cross_validation_gaps": "spec/code mismatches or cross-spec drift discovered during audit",
            "next_steps": "human-review entrypoint for audit -> migrate-suggest -> heal",
            "migration_hints": "generated .mm skeleton advice from migrate-suggest or audit --auto-migrate",
            "healed_files": "generated .mm skeletons accepted or rewritten by the self-healing loop",
            "heal_errors": "per-skeleton self-healing failures and diagnostics",
            "trusted_atoms": "trusted atom declarations in .mm sources that bypass Z3 verification (advisory warnings)",
            "contradiction_type": "stable spec contradiction classifier",
        }
        for key in result["audit_schema"]:
            assert key in result
            assert key in result["audit"]
        assert "human-review entrypoint" in result["contract_terms"]["next_steps"]
        call_kwargs = pipeline_cls.call_args
        assert call_kwargs.kwargs["heal_output_dir"] == str(tmp_path / "healed")
        pipeline_cls.return_value.audit_file.assert_called_once_with(
            str(source),
            "python",
            domain_hint="finance",
            auto_migrate=True,
            auto_heal=True,
        )

    def test_exposes_fixed_audit_keys_without_aliases(self, tmp_path: Path) -> None:
        from agent.audit import AuditResult

        source = tmp_path / "impl.py"
        source.write_text("def sub(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
        audit_result = AuditResult(
            success=False,
            source_file=str(source),
            language="python",
            spec_extracted=True,
            verification_violations=["balance can go negative"],
            next_steps=[
                {
                    "priority": "high",
                    "action": "migrate-suggest で.mm skeleton 生",
                    "command": "mumei-agent migrate-suggest --code-file <file>",
                }
            ],
            migration_hints=[{"function_name": "sub"}],
            healed_files=[str(tmp_path / "sub.mm")],
            heal_errors=[],
        )

        with patch("agent.audit.AuditPipeline") as pipeline_cls:
            pipeline_cls.return_value.audit_file.return_value = audit_result
            result = mcp_server.scan_and_fix(str(source), "python", auto_heal=True)

        assert result["verification_violations"] == ["balance can go negative"]
        assert result["migration_hints"] == [{"function_name": "sub"}]
        assert result["healed_files"] == [str(tmp_path / "sub.mm")]
        assert result["heal_errors"] == []
        assert result["next_steps"] == audit_result.next_steps
        assert "recommendations" not in result
        assert "actions" not in result
        assert "review_actions" not in result
        assert "human_review" not in result
        assert "repair_hints" not in result

    def test_multilanguage_scan_and_fix_keeps_gate_order_and_schema(
        self, tmp_path: Path
    ) -> None:
        from agent.audit import AUDIT_SCHEMA_KEYS

        fixtures = {
            "rust": (
                "calc.rs",
                (
                    "pub fn add(a: i64, b: i64) -> i64 { a + b }\n"
                    "pub fn nth(values: Vec<i64>, idx: i64) -> i64 { values[idx] }\n"
                ),
                ("can overflow", "bounds contract"),
            ),
            "typescript": (
                "names.ts",
                "export function len(name?: string): number { return name!.length; }\n",
                ("non-null contract",),
            ),
            "go": (
                "lists.go",
                "package lists\nfunc nth(values []int, idx int) int { return values[idx] }\n",
                ("bounds contract",),
            ),
        }
        forbidden_aliases = {
            "recommendations",
            "actions",
            "audit_issues",
            "verification_gaps",
            "repair_hints",
            "review_actions",
            "human_review",
        }

        for language, (filename, source_text, expected_violations) in fixtures.items():
            source = tmp_path / filename
            source.write_text(source_text, encoding="utf-8")
            mumei = MagicMock()
            mumei.verify.side_effect = _healthy_verify

            with (
                patch("agent.audit.create_mumei_client", return_value=mumei),
                patch(
                    "agent.strategies.foreign_code_strategy.create_mumei_client",
                    return_value=mumei,
                ),
            ):
                result = mcp_server.scan_and_fix(str(source), language)

            assert result["audit_schema"] == AUDIT_SCHEMA_KEYS
            assert [key for key in AUDIT_SCHEMA_KEYS if key in result] == AUDIT_SCHEMA_KEYS
            assert [key for key in AUDIT_SCHEMA_KEYS if key in result["audit"]] == AUDIT_SCHEMA_KEYS
            assert forbidden_aliases.isdisjoint(result)
            assert forbidden_aliases.isdisjoint(result["audit"])
            assert result["verification_violations"]
            assert result["migration_hints"]
            assert result["healed_files"] == []
            assert result["heal_errors"] == []
            assert result["next_steps"] == result["audit"]["next_steps"]
            assert result["contract_terms"]["next_steps"].startswith(
                "human-review entrypoint"
            )
            for expected_violation in expected_violations:
                assert any(
                    expected_violation in issue
                    for issue in result["verification_violations"]
                )
            assert all(
                "Z3 counterexample" in issue
                or issue.startswith("Z3 Counter-example")
                for issue in result["verification_violations"]
            )
            assert result["audit_schema"].index(
                "verification_violations"
            ) < result["audit_schema"].index("migration_hints")
            assert result["audit_schema"].index(
                "migration_hints"
            ) < result["audit_schema"].index("healed_files")
            assert "human_review" not in json.dumps(result)

    def test_runs_spec_alignment_when_spec_is_provided(self, tmp_path: Path) -> None:
        from agent.audit import AuditResult
        from agent.cross_validation import SpecCodeAlignmentResult

        source = tmp_path / "impl.py"
        source.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        spec = tmp_path / "spec.txt"
        spec.write_text("requires: true; ensures: result == a + b", encoding="utf-8")
        audit_result = AuditResult(
            success=True,
            source_file=str(source),
            language="python",
            spec_extracted=True,
            report="Audit passed",
        )
        alignment_result = SpecCodeAlignmentResult(
            success=True,
            code_path=str(source),
            language="python",
            spec_atoms=[],
            code_atoms=[],
            missing_constraints=[],
            divergences=[],
            satisfiable=True,
            report="Aligned",
        )

        with (
            patch("agent.audit.AuditPipeline") as pipeline_cls,
            patch(
                "agent.cross_validation.validate_spec_to_code",
                return_value=alignment_result,
            ) as validate,
        ):
            pipeline_cls.return_value.audit_file.return_value = audit_result
            result = mcp_server.scan_and_fix(
                str(source),
                "python",
                spec=str(spec),
                output_format="human",
            )

        assert result["audit"]["source_file"] == str(source)
        assert result["spec_alignment"]["success"] is True
        assert result["spec_alignment"]["satisfiable"] is True
        assert result["conformance_verification"]["success"] is True
        assert result["conformance_verification"]["next_steps"] == []
        assert "### next_steps (V1-E-1)" in result["conformance_verification"]["report"]
        assert "scan_and_fix role split" in result["formatted_report"]
        assert "`audit`" in result["formatted_report"]
        assert "`spec_alignment`" in result["formatted_report"]
        assert "`conformance_verification`" in result["formatted_report"]
        assert result["formatted_report"].index("### next_steps (V1-E-1)") < result[
            "formatted_report"
        ].index("### Human review entrypoints")
        assert "recommendations" not in result["formatted_report"]
        assert "review_actions" not in result["formatted_report"]
        assert "human_review" not in result["formatted_report"]
        assert "recommendations" not in result["conformance_verification"]
        assert "review_actions" not in result["conformance_verification"]
        assert "human_review" not in result["conformance_verification"]
        assert validate.call_count == 1
        assert validate.call_args.args == (
            "requires: true; ensures: result == a + b",
            str(source),
        )
        assert validate.call_args.kwargs["language"] == "python"

    def test_verify_conformance_exposes_next_steps_without_aliases(self, tmp_path: Path) -> None:
        source = tmp_path / "impl.py"
        source.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

        result = mcp_server.verify_conformance(
            "requires: true;\nensures: result == x + 1;",
            str(source),
            language="python",
            use_llm=False,
            run_mumei=False,
        )

        assert result["status"] == "needs_review"
        assert result["unimplemented_conditions"]
        assert result["verification_violations"]
        assert result["cross_validation_gaps"]
        assert result["next_steps"]
        assert "human_review" not in result
        assert "recommendations" not in result
        assert "review_actions" not in result

    def test_verify_code_spec_traceability_exposes_next_steps_without_aliases(
        self,
        tmp_path: Path,
    ) -> None:
        source = tmp_path / "impl.py"
        source.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

        result = mcp_server.verify_code_spec_traceability(
            str(source),
            "requires: x >= 0;\nensures: result == x + 1;",
            language="python",
            use_llm=False,
            run_mumei=False,
        )
        serialized = json.dumps(result)

        assert result["status"] == "needs_review"
        assert result["conformance"]["unimplemented_conditions"]
        assert result["drift"]["spec_gaps"]
        assert result["cross_validation_gaps"]
        assert result["next_steps"]
        assert result["spec_path"] == "<spec>"
        assert "--spec <spec>" in result["next_steps"][0]["command"]
        assert "- Spec: `<spec>`" in result["report"]
        assert "--spec /tmp/" not in result["report"]
        assert "human_review" not in result
        assert "recommendations" not in serialized
        assert "review_actions" not in serialized


# ---------------------------------------------------------------------------
# extract_spec_from_code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ["natural-language", "contradiction", "directory"])
def test_spec_mcp_provider_error_omits_credentials(tmp_path, monkeypatch, capsys, caplog, route):
    from agent.config import AgentConfig

    sentinel = "sentinel-test-only"
    monkeypatch.setenv("LLM_API_KEY", sentinel)
    monkeypatch.setenv("USE_MCP_SAMPLING", "false")
    client = MagicMock()
    client.chat.completions.create.side_effect = AuthenticationError(
        f"Rejected {sentinel}", response=MagicMock(status_code=401), body=None,
    )
    monkeypatch.setattr(AgentConfig, "create_client", lambda self: client)
    monkeypatch.setattr("agent.mumei_client.create_mumei_client", MagicMock())
    if route == "directory":
        (tmp_path / "lib.py").write_text("def identity(x): return x\n", encoding="utf-8")
        raw = mcp_server.extract_spec_from_code(str(tmp_path))
    elif route == "contradiction":
        raw = mcp_server.check_spec_contradiction("Return the input")
    else:
        raw = mcp_server.extract_spec("Return the input")

    result = _payload(raw)
    assert result["status"] == "error"
    assert "status 401" in raw
    captured = capsys.readouterr()
    assert sentinel not in raw + captured.out + captured.err + caplog.text
    assert "spec" not in result


class TestExtractSpecFromCode:
    @pytest.mark.parametrize("mismatch", [False, True])
    def test_generation_passes_target_signature(self, tmp_path, monkeypatch, mismatch):
        from agent.config import AgentConfig
        from agent.target_signature import SignatureMismatchError, check_target_signature, parse_target_signature

        monkeypatch.setenv("LLM_API_KEY", "test-only")
        monkeypatch.setattr(AgentConfig, "create_client", lambda self: MagicMock())
        monkeypatch.setattr("agent.mumei_client.create_mumei_client", MagicMock())
        source = tmp_path / "lib.py"
        source.write_text("def identity(x): return x\n", encoding="utf-8")
        spec = {"task_id": "identity", "atoms": [{"name": "identity"}]}
        extractor = MagicMock()
        extractor.extract_from_file.return_value = SimpleNamespace(
            success=True, forge_task_spec=spec, natural_language_spec="identity",
            detected_language="python", warnings=[],
        )
        monkeypatch.setattr("agent.code_to_spec.CodeToSpecExtractor", lambda *args, **kwargs: extractor)
        expected = parse_target_signature("identity(x: i64) -> i64")
        code = "atom identity(x: i64) -> i64 body: x;"
        refine = MagicMock(return_value=(code, True, spec))
        if mismatch:
            refine.side_effect = SignatureMismatchError(check_target_signature("", expected))
        monkeypatch.setattr("agent.strategies.spec_refinement.run_refinement_loop", refine)

        result = _payload(mcp_server.extract_spec_from_code(
            str(source), generate=True, target_signature="atom identity(x: i64) -> i64",
        ))

        assert refine.call_args.kwargs["target_signature"] == expected
        if mismatch:
            assert result["status"] == "error"
            assert result["error"] == "signature_mismatch"
            assert result["expected"]["name"] == "identity"
            assert "code" not in result
        else:
            assert result["status"] == "ok"
            assert result["code"] == code
            assert result["verified"] is True

    @pytest.mark.parametrize(
        ("generate", "signature", "message"),
        [
            (False, "identity()", "requires generate=true"),
            (True, "identity()", "invalid target signature"),
            (True, "", "invalid target signature"),
        ],
    )
    def test_invalid_target_signature(self, generate, signature, message):
        result = _payload(mcp_server.extract_spec_from_code(
            "unused.py", generate=generate, target_signature=signature,
        ))
        assert result["status"] == "error"
        assert message in result["error"]

    def test_missing_file_returns_error(self) -> None:
        result = _payload(mcp_server.extract_spec_from_code("/no/such/file.rs"))

        assert result["status"] == "error"
        assert "does not exist" in result["error"]

    @pytest.mark.parametrize("sampling", ["disabled", "no-capability", "closed-protocol"])
    def test_single_file_extracts_without_available_llm(self, tmp_path, monkeypatch, sampling):
        from agent.config import AgentConfig

        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("USE_MCP_SAMPLING", "false" if sampling == "disabled" else "true")
        create_client = MagicMock(side_effect=AssertionError("unexpected OpenAI client"))
        monkeypatch.setattr(AgentConfig, "create_client", create_client)
        ctx = None
        if sampling != "disabled":
            ctx = _no_capability_ctx()
            if sampling == "closed-protocol":
                ctx.session._client_params = {"capabilities": {"sampling": {}}}
                ctx.request_context = SimpleNamespace(protocol_version="2026-07-28")
        source = tmp_path / "lib.py"
        source.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")

        result = _payload(mcp_server.extract_spec_from_code(str(source), ctx=ctx))

        assert result["status"] == "ok"
        assert result["spec"]["atoms"][0]["ensures"] == "result == x"
        assert any("LLM extraction skipped" in warning for warning in result["warnings"])
        create_client.assert_not_called()
        if ctx is not None:
            ctx.session.create_message.assert_not_called()

    @pytest.mark.parametrize(
        ("mode", "expected_error"),
        [
            ("empty-path", "code_file must be a non-empty path"),
            ("empty-source", "no function contracts could be extracted"),
            ("empty-dir", "no supported source-code files found"),
            ("merge", "LLM_API_KEY (or OPENAI_API_KEY) is not set"),
            ("generate", "generation requires an LLM"),
        ],
    )
    def test_code_no_key_fail_closed(self, tmp_path, monkeypatch, mode, expected_error):
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("USE_MCP_SAMPLING", "false")
        source = tmp_path / "lib.py"
        if mode in {"empty-source", "merge", "generate"}:
            source.write_text(
                "# no functions\n" if mode == "empty-source" else "def identity(x): return x\n",
                encoding="utf-8",
            )
        code_file = (
            "" if mode == "empty-path" else str(tmp_path) if mode in {"empty-dir", "merge"} else str(source)
        )

        result = _payload(mcp_server.extract_spec_from_code(code_file, generate=mode == "generate"))

        assert result["status"] == "error"
        assert expected_error in result["error"]
        assert "code" not in result
        assert "spec" not in result

    def test_extracts_spec_with_mock_extractor(self, tmp_path: Path) -> None:
        source = tmp_path / "simple_add.rs"
        source.write_text(
            "pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n", encoding="utf-8"
        )

        fake_result = MagicMock()
        fake_result.success = True
        fake_result.natural_language_spec = (
            "simple_add returns a + b without side effects"
        )
        fake_result.forge_task_spec = {"task_id": "code-simple-add", "atoms": []}
        fake_result.detected_language = "rust"
        fake_result.warnings = []

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.return_value = fake_result

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch(
                "agent.code_to_spec.CodeToSpecExtractor", return_value=fake_extractor
            ),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(mcp_server.extract_spec_from_code(str(source)))

        assert result["status"] == "ok"
        assert result["detected_language"] == "rust"
        assert result["spec"]["task_id"] == "code-simple-add"

    def test_domain_hint_appends_domain_completeness_warnings(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "payment.py"
        source.write_text(
            "def withdraw(balance: int, amount: int) -> int:\n"
            "    return balance - amount\n",
            encoding="utf-8",
        )

        fake_result = MagicMock()
        fake_result.success = True
        fake_result.natural_language_spec = "withdraw moves funds."
        fake_result.forge_task_spec = {
            "task_id": "code-payment",
            "atoms": [
                {
                    "name": "withdraw",
                    "inputs": [
                        {"name": "balance", "type": "i64"},
                        {"name": "amount", "type": "i64"},
                    ],
                    "return_type": "i64",
                    "requires": "amount > 0",
                    "ensures": "result == balance - amount",
                }
            ],
        }
        fake_result.detected_language = "python"
        fake_result.warnings = ["existing-warning"]

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.return_value = fake_result

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch(
                "agent.code_to_spec.CodeToSpecExtractor", return_value=fake_extractor
            ),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.extract_spec_from_code(
                    str(source), domain_hint="financial"
                )
            )

        assert result["status"] == "ok"
        assert "existing-warning" in result["warnings"]
        assert any(
            warning.startswith("domain-completeness: financial")
            for warning in result["warnings"]
        )

    def test_extracts_directory_with_merged_spec(self, tmp_path: Path) -> None:
        source_dir = tmp_path / "code"
        source_dir.mkdir()
        (source_dir / "simple_add.rs").write_text(
            "pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n",
            encoding="utf-8",
        )
        directory_payload = {
            "files": [
                {
                    "path": str(source_dir / "simple_add.rs"),
                    "relative_path": "simple_add.rs",
                    "natural_language_spec": "simple_add returns a + b",
                    "detected_language": "rust",
                    "spec": {"task_id": "code-simple-add", "atoms": []},
                    "warnings": [],
                }
            ],
            "merged_spec": {"task_id": "merged-code-spec", "atoms": []},
        }

        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.max_retries = 2

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
            patch(
                "agent.extract_spec.extract_spec_from_code_directory",
                return_value=directory_payload,
            ) as mock_extract_directory,
        ):
            result = _payload(mcp_server.extract_spec_from_code(str(source_dir)))

        assert result["status"] == "ok"
        assert result["files"][0]["relative_path"] == "simple_add.rs"
        assert result["merged_spec"]["task_id"] == "merged-code-spec"
        mock_extract_directory.assert_called_once()


# ---------------------------------------------------------------------------
# send_latent_message
# ---------------------------------------------------------------------------


class TestSendLatentMessage:
    def test_requires_feature_flag(self) -> None:
        result = _payload(mcp_server.send_latent_message('{"action":"generate"}'))
        assert result["status"] == "error"
        assert "ENABLE_LATENT_PROTOCOL" in result["error"]

    def test_invalid_json_returns_error(self, monkeypatch) -> None:
        monkeypatch.setenv("ENABLE_LATENT_PROTOCOL", "true")
        result = _payload(mcp_server.send_latent_message("{not json", verify=False))
        assert result["status"] == "error"
        assert "valid JSON" in result["error"]

    def test_encodes_when_enabled_without_verification(self, monkeypatch) -> None:
        monkeypatch.setenv("ENABLE_LATENT_PROTOCOL", "true")
        result = _payload(
            mcp_server.send_latent_message(
                json.dumps({"action": "generate"}),
                context=json.dumps({"domain": "arithmetic"}),
                verify=False,
            )
        )
        assert result["status"] == "ok"
        assert len(result["latent_vector"]) == 16
        assert result["decoded"]["decoded"] is True
        assert result["verification_result"] is None
        assert result["authentication_verified"] is True

    def test_batch_sends_messages_and_reports_item_errors(self, monkeypatch) -> None:
        monkeypatch.setenv("ENABLE_LATENT_PROTOCOL", "true")
        body = "\n".join(
            f"atom_{index}: requires x >= {index}; ensures result >= {index};"
            for index in range(120)
        )
        batch = [
            {
                "message": {
                    "action": "generate",
                    "target": "proof_block",
                    "body": body,
                },
                "context": {"domain": "stdlib"},
            },
            {
                "message": {
                    "action": "generate",
                    "target": "proof_block",
                    "body": body.replace(
                        "ensures result >= 119",
                        "ensures result >= 120",
                    ),
                },
                "context": {"domain": "stdlib"},
            },
            "bad item",
        ]

        result = _payload(
            mcp_server.send_latent_message_batch(json.dumps(batch), verify=False)
        )

        assert result["status"] == "ok"
        assert result["sent"] == 2
        assert result["failed"] == 1
        assert result["results"][1]["decoded"]["compression_mode"] == "zlib-delta"
        assert result["average_transfer_reduction_ratio"] >= 0.5

    def test_async_send_latent_message(self, monkeypatch) -> None:
        monkeypatch.setenv("ENABLE_LATENT_PROTOCOL", "true")

        result = _payload(
            asyncio.run(
                mcp_server.async_send_latent_message(
                    json.dumps({"action": "generate"}),
                    context=json.dumps({"domain": "arithmetic"}),
                    verify=False,
                )
            )
        )

        assert result["status"] == "ok"
        assert len(result["latent_vector"]) == 16


# ---------------------------------------------------------------------------
# MCP Sampling — ctx-wired tools
# ---------------------------------------------------------------------------


def _fake_config_sampling():
    """Return a fake config with use_mcp_sampling=True and no OpenAI key."""
    fake = MagicMock()
    fake.mumei_bin = "mumei"
    fake.model = "gpt-4o"
    fake.strategy = "single"
    fake.use_mcp_sampling = True
    fake.api_key = None
    fake.enable_code_to_spec = True
    fake.max_retries = 2
    fake.intent_drift_threshold = 0.7
    fake.create_client.side_effect = AssertionError("OpenAI fallback was used")
    return fake


def _sampling_ctx(response_text: str = '{"atoms":[],"contracts":[]}'):
    """Return a fake MCP ctx that responds with *response_text* via sampling."""

    async def create_message(messages, **kwargs):
        return mcp_types.CreateMessageResult(
            role="assistant",
            content=mcp_types.TextContent(type="text", text=response_text),
            model="client-model",
        )

    return SimpleNamespace(
        session=SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
    )


def _fallback_ctx():
    """Return a fake MCP ctx whose sampling always fails."""

    async def create_message(*args, **kwargs):
        raise RuntimeError("sampling unsupported")

    return SimpleNamespace(
        session=SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
    )


def _no_capability_ctx():
    """Return a fake MCP ctx with no sampling capability."""
    return SimpleNamespace(
        session=SimpleNamespace(
            create_message=MagicMock(
                side_effect=AssertionError("sampling was called"),
            ),
            _client_params=SimpleNamespace(
                capabilities=SimpleNamespace(sampling=None),
            ),
        )
    )


def _fallback_openai(response_text: str = '{"atoms":[]}'):
    """Return a fake OpenAI client that responds with *response_text*."""
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=response_text))]
    )
    fake_openai = MagicMock()
    fake_openai.chat.completions.create.return_value = fake_response
    return fake_openai


def _fallback_sampling_config(response_text: str = '{"atoms":[]}'):
    """Return (config, openai_mock) for fallback tests."""
    fake_config = _fake_config_sampling()
    fake_openai = _fallback_openai(response_text)
    fake_config.api_key = "test-key"
    fake_config.create_client.side_effect = None
    fake_config.create_client.return_value = fake_openai
    return fake_config, fake_openai


class TestMcpSamplingValidateNlSpec:
    def test_validate_nl_spec_uses_sampling(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_nl_spec(
                    "requires: x >= 0; ensures: result >= x",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        fake_config.create_client.assert_not_called()

    def test_validate_nl_spec_sampling_fallback(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"atoms":[]}'))]
        )
        fake_openai = MagicMock()
        fake_openai.chat.completions.create.return_value = fake_response

        fake_config = _fake_config_sampling()
        fake_config.api_key = "test-key"
        fake_config.create_client.side_effect = None
        fake_config.create_client.return_value = fake_openai
        ctx = _fallback_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_nl_spec(
                    "requires: x >= 0; ensures: result >= x",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"

    def test_validate_nl_spec_missing_capability(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_nl_spec(
                    "requires: x >= 0; ensures: result >= x",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingValidateNlSpecMulti:
    def test_validate_nl_spec_multi_uses_sampling(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        specs = json.dumps(["requires: x >= 0", "ensures: result > 0"])

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_nl_spec_multi(
                    specs,
                    use_llm=True,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        assert result["spec_count"] == 2
        fake_config.create_client.assert_not_called()

    def test_validate_nl_spec_multi_sampling_fallback(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        specs = json.dumps(["requires: x >= 0", "ensures: result > 0"])

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_nl_spec_multi(
                    specs,
                    use_llm=True,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        assert result["spec_count"] == 2

    def test_validate_nl_spec_multi_missing_capability(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        specs = json.dumps(["requires: x >= 0", "ensures: result > 0"])

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_nl_spec_multi(
                    specs,
                    use_llm=True,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        assert result["spec_count"] == 2
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingValidateForeignCode:
    def test_validate_foreign_code_uses_sampling(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_foreign_code(
                    "def add(a: int, b: int) -> int:\n    return a + b\n",
                    "python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        assert result["language"] == "python"
        fake_config.create_client.assert_not_called()


class TestMcpSamplingValidateSpecToCode:
    def test_validate_spec_to_code_uses_sampling(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        code_path = tmp_path / "calc.py"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_spec_to_code(
                    "requires: a >= 0; ensures: result >= a",
                    str(code_path),
                    language="python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        fake_config.create_client.assert_not_called()


class TestMcpSamplingValidateCodeToSpec:
    def test_validate_code_to_spec_uses_sampling(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        code_path = tmp_path / "calc.py"
        spec_path = tmp_path / "spec.txt"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        spec_path.write_text(
            "requires: a >= 0; ensures: result >= a",
            encoding="utf-8",
        )

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_code_to_spec(
                    str(code_path),
                    str(spec_path),
                    language="python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        fake_config.create_client.assert_not_called()


class TestMcpSamplingVerifyConformance:
    def test_verify_conformance_uses_sampling(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        code_path = tmp_path / "impl.py"
        code_path.write_text(
            "def identity(x: int) -> int:\n    return x\n",
            encoding="utf-8",
        )

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = mcp_server.verify_conformance(
                "requires: true;\nensures: result == x;",
                str(code_path),
                language="python",
                use_llm=True,
                run_mumei=False,
                ctx=ctx,
            )

        assert result["status"] in {"ok", "needs_review"}
        fake_config.create_client.assert_not_called()


class TestMcpSamplingVerifyTraceability:
    def test_verify_code_spec_traceability_uses_sampling(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        code_path = tmp_path / "impl.py"
        code_path.write_text(
            "def identity(x: int) -> int:\n    return x\n",
            encoding="utf-8",
        )

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = mcp_server.verify_code_spec_traceability(
                str(code_path),
                "requires: x >= 0;\nensures: result == x;",
                language="python",
                use_llm=True,
                run_mumei=False,
                ctx=ctx,
            )

        assert result["status"] in {"ok", "needs_review"}
        fake_config.create_client.assert_not_called()


class TestMcpSamplingExtractSpecFromCode:
    def test_generation_gets_sampling_client(self, tmp_path, monkeypatch):
        from agent.config import AgentConfig

        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        create_client = MagicMock(side_effect=AssertionError("unexpected OpenAI client"))
        monkeypatch.setattr(AgentConfig, "create_client", create_client)
        source = tmp_path / "lib.py"
        source.write_text("def identity(x): return x\n", encoding="utf-8")
        ctx = _sampling_ctx("sampled code")
        original_spec = {
            "task_id": "identity",
            "atoms": [{"name": "identity", "return_type": "i64"}],
        }
        extractor = MagicMock()
        extractor.extract_from_file.return_value = SimpleNamespace(
            success=True, forge_task_spec=original_spec, natural_language_spec="identity",
            detected_language="python", warnings=[],
        )
        monkeypatch.setattr("agent.code_to_spec.CodeToSpecExtractor", extractor)

        def refine(client, model, spec, *args, **kwargs):
            response = client.chat.completions.create(
                model=model, messages=[{"role": "user", "content": "Generate identity"}],
            )
            return response.choices[0].message.content, True, spec

        monkeypatch.setattr("agent.strategies.spec_refinement.run_refinement_loop", refine)
        result = _payload(mcp_server.extract_spec_from_code(str(source), generate=True, ctx=ctx))

        assert result["status"] == "ok"
        assert result["code"] == "sampled code"
        create_client.assert_not_called()

    def test_extract_spec_from_code_uses_sampling(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        source = tmp_path / "simple_add.rs"
        source.write_text(
            "pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n",
            encoding="utf-8",
        )

        fake_result = MagicMock()
        fake_result.success = True
        fake_result.natural_language_spec = "simple_add returns a + b"
        fake_result.forge_task_spec = {"task_id": "code-simple-add", "atoms": []}
        fake_result.detected_language = "rust"
        fake_result.warnings = []

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.return_value = fake_result

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch(
                "agent.code_to_spec.CodeToSpecExtractor",
                return_value=fake_extractor,
            ) as extractor_cls,
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.extract_spec_from_code(str(source), ctx=ctx)
            )

        assert result["status"] == "ok"
        assert result["detected_language"] == "rust"
        # Verify CodeToSpecExtractor was called with llm_provider (not client)
        call_args = extractor_cls.call_args
        assert call_args.kwargs.get("llm_provider") is not None
        fake_config.create_client.assert_not_called()


class TestMcpSamplingAuditCode:
    def test_audit_code_uses_sampling(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        from agent.audit import AuditResult

        audit_result = AuditResult(
            success=True,
            source_file="<source>",
            language="python",
            spec_extracted=True,
            report="Audit passed",
        )

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.audit.AuditPipeline") as pipeline_cls,
        ):
            pipeline_cls.return_value.audit_source.return_value = audit_result
            result = mcp_server.audit_code(
                "def add(a: int, b: int) -> int:\n    return a + b\n",
                "python",
                ctx=ctx,
            )

        assert result["success"] is True
        # Verify pipeline was created with a client and llm_provider (from MCP sampling)
        call_kwargs = pipeline_cls.call_args.kwargs
        assert "client" in call_kwargs
        assert "llm_provider" in call_kwargs

    def test_audit_code_sampling_fallback(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        from agent.audit import AuditResult

        audit_result = AuditResult(
            success=True,
            source_file="<source>",
            language="python",
            spec_extracted=True,
            report="Audit passed",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.audit.AuditPipeline") as pipeline_cls,
        ):
            pipeline_cls.return_value.audit_source.return_value = audit_result
            result = mcp_server.audit_code(
                "def add(a: int, b: int) -> int:\n    return a + b\n",
                "python",
                ctx=ctx,
            )

        assert result["success"] is True

    def test_audit_code_missing_capability_fallback(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        from agent.audit import AuditResult

        audit_result = AuditResult(
            success=True,
            source_file="<source>",
            language="python",
            spec_extracted=True,
            report="Audit passed",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.audit.AuditPipeline") as pipeline_cls,
        ):
            pipeline_cls.return_value.audit_source.return_value = audit_result
            result = mcp_server.audit_code(
                "def add(a: int, b: int) -> int:\n    return a + b\n",
                "python",
                ctx=ctx,
            )

        assert result["success"] is True
        ctx.session.create_message.assert_not_called()


# ---------------------------------------------------------------------------
# MCP Sampling — fallback and missing-capability tests
# ---------------------------------------------------------------------------


class TestMcpSamplingValidateForeignCodeFallback:
    def test_validate_foreign_code_sampling_fallback(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_foreign_code(
                    "def add(a: int, b: int) -> int:\n    return a + b\n",
                    "python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"

    def test_validate_foreign_code_missing_capability(self, monkeypatch) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_foreign_code(
                    "def add(a: int, b: int) -> int:\n    return a + b\n",
                    "python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingValidateSpecToCodeFallback:
    def test_validate_spec_to_code_sampling_fallback(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "calc.py"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_spec_to_code(
                    "requires: a >= 0; ensures: result >= a",
                    str(code_path),
                    language="python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"

    def test_validate_spec_to_code_missing_capability(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "calc.py"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_spec_to_code(
                    "requires: a >= 0; ensures: result >= a",
                    str(code_path),
                    language="python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingValidateCodeToSpecFallback:
    def test_validate_code_to_spec_sampling_fallback(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "calc.py"
        spec_path = tmp_path / "spec.txt"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        spec_path.write_text(
            "requires: a >= 0; ensures: result >= a",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_code_to_spec(
                    str(code_path),
                    str(spec_path),
                    language="python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"

    def test_validate_code_to_spec_missing_capability(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "calc.py"
        spec_path = tmp_path / "spec.txt"
        code_path.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        spec_path.write_text(
            "requires: a >= 0; ensures: result >= a",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = _payload(
                mcp_server.validate_code_to_spec(
                    str(code_path),
                    str(spec_path),
                    language="python",
                    use_llm=True,
                    run_mumei=False,
                    ctx=ctx,
                )
            )

        assert result["status"] == "ok"
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingVerifyConformanceFallback:
    def test_verify_conformance_sampling_fallback(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "impl.py"
        code_path.write_text(
            "def identity(x: int) -> int:\n    return x\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = mcp_server.verify_conformance(
                "requires: true;\nensures: result == x;",
                str(code_path),
                language="python",
                use_llm=True,
                run_mumei=False,
                ctx=ctx,
            )

        assert result["status"] in {"ok", "needs_review"}

    def test_verify_conformance_missing_capability(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "impl.py"
        code_path.write_text(
            "def identity(x: int) -> int:\n    return x\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = mcp_server.verify_conformance(
                "requires: true;\nensures: result == x;",
                str(code_path),
                language="python",
                use_llm=True,
                run_mumei=False,
                ctx=ctx,
            )

        assert result["status"] in {"ok", "needs_review"}
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingVerifyTraceabilityFallback:
    def test_verify_traceability_sampling_fallback(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "impl.py"
        code_path.write_text(
            "def identity(x: int) -> int:\n    return x\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = mcp_server.verify_code_spec_traceability(
                str(code_path),
                "requires: x >= 0;\nensures: result == x;",
                language="python",
                use_llm=True,
                run_mumei=False,
                ctx=ctx,
            )

        assert result["status"] in {"ok", "needs_review"}

    def test_verify_traceability_missing_capability(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        code_path = tmp_path / "impl.py"
        code_path.write_text(
            "def identity(x: int) -> int:\n    return x\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with patch("agent.config.AgentConfig", return_value=fake_config):
            result = mcp_server.verify_code_spec_traceability(
                str(code_path),
                "requires: x >= 0;\nensures: result == x;",
                language="python",
                use_llm=True,
                run_mumei=False,
                ctx=ctx,
            )

        assert result["status"] in {"ok", "needs_review"}
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingExtractSpecFromCodeFallback:
    def test_extract_spec_from_code_sampling_fallback(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        source = tmp_path / "simple_add.rs"
        source.write_text(
            "pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n",
            encoding="utf-8",
        )

        fake_result = MagicMock()
        fake_result.success = True
        fake_result.natural_language_spec = "simple_add returns a + b"
        fake_result.forge_task_spec = {"task_id": "code-simple-add", "atoms": []}
        fake_result.detected_language = "rust"
        fake_result.warnings = []

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.return_value = fake_result

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch(
                "agent.code_to_spec.CodeToSpecExtractor",
                return_value=fake_extractor,
            ),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.extract_spec_from_code(str(source), ctx=ctx)
            )

        assert result["status"] == "ok"

    def test_extract_spec_from_code_missing_capability(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        source = tmp_path / "simple_add.rs"
        source.write_text(
            "pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n",
            encoding="utf-8",
        )

        fake_result = MagicMock()
        fake_result.success = True
        fake_result.natural_language_spec = "simple_add returns a + b"
        fake_result.forge_task_spec = {"task_id": "code-simple-add", "atoms": []}
        fake_result.detected_language = "rust"
        fake_result.warnings = []

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.return_value = fake_result

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch(
                "agent.code_to_spec.CodeToSpecExtractor",
                return_value=fake_extractor,
            ),
            patch("agent.mumei_client.create_mumei_client", return_value=MagicMock()),
        ):
            result = _payload(
                mcp_server.extract_spec_from_code(str(source), ctx=ctx)
            )

        assert result["status"] == "ok"
        ctx.session.create_message.assert_not_called()


class TestMcpSamplingScanAndFix:
    def test_scan_and_fix_uses_sampling(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        from agent.audit import AuditResult

        audit_result = AuditResult(
            success=True,
            source_file="<source>",
            language="python",
            spec_extracted=True,
            report="Audit passed",
        )

        code_file = tmp_path / "main.py"
        code_file.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        fake_config = _fake_config_sampling()
        ctx = _sampling_ctx()

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.audit.AuditPipeline") as pipeline_cls,
        ):
            pipeline_cls.return_value.audit_file.return_value = audit_result
            result = mcp_server.scan_and_fix(
                str(code_file),
                "python",
                ctx=ctx,
            )

        assert result["audit"]["success"] is True
        call_kwargs = pipeline_cls.call_args.kwargs
        assert "llm_provider" in call_kwargs

    def test_scan_and_fix_sampling_fallback(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        from agent.audit import AuditResult

        audit_result = AuditResult(
            success=True,
            source_file="<source>",
            language="python",
            spec_extracted=True,
            report="Audit passed",
        )

        code_file = tmp_path / "main.py"
        code_file.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _fallback_ctx()

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.audit.AuditPipeline") as pipeline_cls,
        ):
            pipeline_cls.return_value.audit_file.return_value = audit_result
            result = mcp_server.scan_and_fix(
                str(code_file),
                "python",
                ctx=ctx,
            )

        assert result["audit"]["success"] is True

    def test_scan_and_fix_missing_capability(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("USE_MCP_SAMPLING", "true")

        from agent.audit import AuditResult

        audit_result = AuditResult(
            success=True,
            source_file="<source>",
            language="python",
            spec_extracted=True,
            report="Audit passed",
        )

        code_file = tmp_path / "main.py"
        code_file.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )

        fake_config, fake_openai = _fallback_sampling_config()
        ctx = _no_capability_ctx()

        with (
            patch("agent.config.AgentConfig", return_value=fake_config),
            patch("agent.audit.AuditPipeline") as pipeline_cls,
        ):
            pipeline_cls.return_value.audit_file.return_value = audit_result
            result = mcp_server.scan_and_fix(
                str(code_file),
                "python",
                ctx=ctx,
            )

        assert result["audit"]["success"] is True
        ctx.session.create_message.assert_not_called()


# ---------------------------------------------------------------------------
# P15-4: MCP entry-span wrapping must not change tool payloads / registration
# ---------------------------------------------------------------------------


class TestP15EntrySpans:
    """With OTel disabled (default) the ``mcp.tool.*`` spans are NoOp, so every
    wrapped tool must still return its usual ``_ok`` / ``_err`` JSON payload and
    the registered-tool set must be unchanged."""

    def test_otel_disabled_by_default(self, monkeypatch) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        from agent import telemetry

        assert telemetry.is_enabled() is False
        assert isinstance(
            telemetry.get_tracer("agent.mcp_server"), telemetry._NoOpTracer
        )

    def test_registration_unchanged_by_span_wrapping(self) -> None:
        registered = set(mcp_server.mcp._tool_manager._tools)
        # Span wrapping is inside the tool bodies; it must not register / drop
        # any tools.  These are the 10 tools instrumented in P15-4.
        for name in (
            "forge_task",
            "heal_file",
            "self_correct",
            "run_nlae_pipeline",
            "audit_code",
            "scan_and_fix",
            "extract_spec_from_code",
            "measure_std_health",
            "propose_forge_tasks",
            "list_forge_log",
            "get_agent_status",
        ):
            assert name in registered

    def test_forge_task_dry_run_ok_under_noop_span(self, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(
            mcp_server.forge_task(
                json.dumps({"task_id": "p15-4", "target_file": "std/x.mm"}),
                mumei_repo=str(tmp_path),
                dry_run=True,
            )
        )
        assert result["status"] == "skipped"
        assert result["task_id"] == "p15-4"
        assert result["dry_run"] is True

    def test_forge_task_bad_json_err_under_noop_span(self, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(
            mcp_server.forge_task("not json", mumei_repo=str(tmp_path), dry_run=True)
        )
        assert result["status"] == "error"

    def test_heal_file_err_under_noop_span(self, monkeypatch) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(mcp_server.heal_file(source_code=""))
        assert result["status"] == "error"

    def test_measure_std_health_err_under_noop_span(self, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(mcp_server.measure_std_health(str(tmp_path)))
        assert result["status"] == "error"

    def test_propose_forge_tasks_err_under_noop_span(self, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(mcp_server.propose_forge_tasks(str(tmp_path), max_proposals=0))
        assert result["status"] == "error"

    def test_list_forge_log_missing_ok_under_noop_span(self, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(mcp_server.list_forge_log(str(tmp_path / "missing.json")))
        assert result["status"] == "ok"
        assert result["count"] == 0

    def test_get_agent_status_ok_under_noop_span(self, monkeypatch) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(mcp_server.get_agent_status())
        assert result["status"] == "ok"
        assert set(result["mcp_tools"]) == set(mcp_server.mcp._tool_manager._tools)

    def test_run_nlae_pipeline_err_under_noop_span(self, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(
            mcp_server.run_nlae_pipeline("spec", mumei_lean_repo=str(tmp_path / "nope"))
        )
        assert result["status"] == "error"

    def test_extract_spec_from_code_err_under_noop_span(self, monkeypatch, tmp_path) -> None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
        result = _payload(mcp_server.extract_spec_from_code(str(tmp_path / "nope.py")))
        assert result["status"] == "error"


class TestUnknownTriageTools:
    def test_triage_unknown_returns_machine_readable_action(self) -> None:
        report = {
            "status": "inconclusive",
            "failure_type": "cover_solver_unknown",
            "reason": "Z3 returned unknown",
        }
        result = _payload(
            mcp_server.triage_unknown(
                json.dumps(report),
                "atom mul(x: i64) -> i64 requires: true; ensures: result == x * x; body: x * x;",
            )
        )
        assert result["status"] == "ok"
        triage = result["triage"]
        assert triage["schema"] == "mumei-agent.unknown-triage/v1"
        assert triage["primary_category"] == "nonlinear_arithmetic"
        assert triage["recommended_action"] == "lean_escalation"
        assert triage["evidence_hygiene"]["solver_unknown_is_proof"] is False

    def test_triage_unknown_rejects_no_unknown_evidence(self) -> None:
        result = _payload(mcp_server.triage_unknown(json.dumps({"status": "success"})))
        assert result["status"] == "error"
        assert "solver unknown" in result["error"]

    def test_triage_unknown_does_not_echo_spec_text(self) -> None:
        sentinel = "fake-sentinel-never-print"
        report = {"status": "inconclusive", "z3_result_class": "unknown", "reason": "timeout"}
        result = _payload(mcp_server.triage_unknown(json.dumps(report), sentinel))
        assert result["status"] == "ok"
        assert sentinel not in json.dumps(result)

    def test_canonical_contract_interface_is_descriptive_not_approval(self) -> None:
        result = _payload(mcp_server.get_canonical_contract_input_interface())
        assert result["status"] == "ok"
        interface = result["interface"]
        assert interface["schema"] == "mumei.canonical-contract-report/v1"
        assert "canonical_contract_hash" in interface["atom_fields"]
        assert "inspection input" in interface["trust_boundary"]
        assert "approval" in interface["trust_boundary"]


class TestHealContradictionAndUnknownEnrichment:
    @pytest.fixture(autouse=True)
    def _accept_repair_for_transport_tests(self, monkeypatch):
        monkeypatch.setattr(mcp_server, "_check_heal_edit", lambda *_args: None)

    def _config(self):
        fake_config = MagicMock()
        fake_config.mumei_bin = "mumei"
        fake_config.model = "gpt-4o"
        fake_config.strategy = "single"
        fake_config.create_client.return_value = MagicMock()
        return fake_config

    def test_contradiction_is_returned_before_repair_success_or_llm_fix(self) -> None:
        error_report = json.dumps(
            {
                "status": "failed",
                "failure_type": "requires_unsat",
                "reason": "requires contradiction",
            }
        )
        with (
            patch("agent.config.AgentConfig", return_value=self._config()),
            patch("agent.strategies.fix_strategy.get_fix") as mock_fix,
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom broken() ensures: false; body: 0;",
                    error_report=error_report,
                )
            )
        assert result["success"] is False
        assert result["failure_type"] == "spec_contradiction"
        assert result["spec_failure"]["recommended_action"] == "spec_rewrite"
        mock_fix.assert_not_called()

    def test_unknown_triage_is_attached_to_report_seen_by_fix_strategy(self) -> None:
        error_report = json.dumps(
            {
                "status": "inconclusive",
                "z3_result_class": "unknown",
                "reason": "solver timeout",
            }
        )
        with (
            patch("agent.config.AgentConfig", return_value=self._config()),
            patch(
                "agent.strategies.fix_strategy.get_fix",
                return_value="atom fixed() ensures: true; body: 0;",
            ) as mock_fix,
        ):
            result = _payload(
                mcp_server.heal_file(
                    "atom hard(x: i64) -> i64 requires: true; ensures: result == x * x; body: x * x;",
                    error_report=error_report,
                )
            )
        assert result["success"] is True
        report_data = mock_fix.call_args.kwargs["report_data"]
        assert report_data["unknown_triage"]["schema"] == "mumei-agent.unknown-triage/v1"
        assert report_data["unknown_triage"]["evidence_hygiene"]["timeout_is_proof"] is False

    def test_zero_exit_contradiction_is_not_reported_as_already_verified(self, tmp_path) -> None:
        source = tmp_path / "contradiction.mm"
        source.write_text("atom broken() ensures: false; body: 0;", encoding="utf-8")
        fake_mumei = MagicMock()
        fake_mumei.verify.return_value = {
            "success": True,
            "stdout": "zero exit",
            "stderr": "",
            "report": {
                "status": "success",
                "failure_type": "requires_unsat",
                "reason": "requires contradiction",
            },
        }
        with (
            patch("agent.config.AgentConfig", return_value=self._config()),
            patch("agent.mumei_client.create_mumei_client", return_value=fake_mumei),
            patch("agent.strategies.fix_strategy.get_fix") as mock_fix,
        ):
            result = _payload(mcp_server.heal_file(code_file=str(source)))
        assert result["success"] is False
        assert result["failure_type"] == "spec_contradiction"
        mock_fix.assert_not_called()

"""Tests for MCP tool-enabled sampling (sampling.tools capability + requests)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from mcp import types as mcp_types

from agent.llm_provider import (
    McpSamplingLLMProvider,
    SamplingToolCall,
    _client_supports_sampling_tools,
)

WEATHER_TOOL = {
    "name": "get_weather",
    "description": "Get the current weather for a city.",
    "inputSchema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def _ctx(session) -> SimpleNamespace:
    return SimpleNamespace(session=session)


def _tools_result(*blocks) -> mcp_types.CreateMessageResultWithTools:
    return mcp_types.CreateMessageResultWithTools(
        role="assistant",
        content=list(blocks),
        model="client-model",
        stop_reason="toolUse",
    )


class TestSamplingToolsCapabilityDetection:
    def test_public_api_check_client_capability(self) -> None:
        recorded = {}

        def check(capabilities):
            recorded["capabilities"] = capabilities
            return True

        session = SimpleNamespace(
            client_params=SimpleNamespace(capabilities=SimpleNamespace()),
            check_client_capability=check,
        )
        assert _client_supports_sampling_tools(_ctx(session)) is True
        assert recorded["capabilities"].sampling.tools is not None

    def test_public_api_declares_no_tools(self) -> None:
        session = SimpleNamespace(
            client_params=SimpleNamespace(capabilities=SimpleNamespace()),
            check_client_capability=lambda capabilities: False,
        )
        assert _client_supports_sampling_tools(_ctx(session)) is False

    def test_private_params_with_tools(self) -> None:
        session = SimpleNamespace(
            _client_params={"capabilities": {"sampling": {"tools": {}}}},
        )
        assert _client_supports_sampling_tools(_ctx(session)) is True

    def test_private_params_sampling_without_tools(self) -> None:
        session = SimpleNamespace(
            _client_params={"capabilities": {"sampling": {}}},
        )
        assert _client_supports_sampling_tools(_ctx(session)) is False

    def test_unknown_capabilities_are_not_optimistic(self) -> None:
        """Unlike basic sampling, tools require explicit declaration."""
        assert _client_supports_sampling_tools(SimpleNamespace(session=None)) is False
        assert (
            _client_supports_sampling_tools(_ctx(SimpleNamespace(client_params=None))) is False
        )
        assert (
            _client_supports_sampling_tools(_ctx(SimpleNamespace(_client_params=None))) is False
        )

    def test_public_client_params_direct_inspection(self) -> None:
        """Without check_client_capability, fall back to field inspection."""
        session = SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(
                    sampling=SimpleNamespace(tools=SimpleNamespace())
                )
            ),
        )
        assert _client_supports_sampling_tools(_ctx(session)) is True

        session_no_tools = SimpleNamespace(
            client_params=SimpleNamespace(
                capabilities=SimpleNamespace(sampling=SimpleNamespace(tools=None))
            ),
        )
        assert _client_supports_sampling_tools(_ctx(session_no_tools)) is False


class TestCompleteWithTools:
    def test_sends_scoped_tools_and_parses_tool_use(self) -> None:
        recorded = {}

        async def create_message(messages, **kwargs):
            recorded["messages"] = messages
            recorded["kwargs"] = kwargs
            return _tools_result(
                mcp_types.TextContent(type="text", text="Checking the weather."),
                mcp_types.ToolUseContent(
                    type="tool_use",
                    name="get_weather",
                    id="call_1",
                    input={"city": "Tokyo"},
                ),
            )

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {"tools": {}}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))

        completion = provider.complete_with_tools(
            [{"role": "user", "content": "What's the weather in Tokyo?"}],
            "gpt-4o",
            [WEATHER_TOOL],
            tool_choice="auto",
        )

        # Tool definitions are scoped to the request.
        sent_tools = recorded["kwargs"]["tools"]
        assert len(sent_tools) == 1
        assert isinstance(sent_tools[0], mcp_types.Tool)
        assert sent_tools[0].name == "get_weather"
        assert recorded["kwargs"]["tool_choice"].mode == "auto"
        assert recorded["kwargs"]["metadata"] == {
            "mumei_agent_llm_provider": "mcp_sampling_tools"
        }

        assert completion.text == "Checking the weather."
        assert completion.tool_calls == [
            SamplingToolCall(name="get_weather", id="call_1", input={"city": "Tokyo"})
        ]
        assert completion.stop_reason == "toolUse"

    def test_accepts_tool_instances_and_no_tool_choice(self) -> None:
        recorded = {}

        async def create_message(messages, **kwargs):
            recorded["kwargs"] = kwargs
            return _tools_result(mcp_types.TextContent(type="text", text="done"))

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {"tools": {}}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))
        tool = mcp_types.Tool.model_validate(WEATHER_TOOL)

        completion = provider.complete_with_tools(
            [{"role": "user", "content": "hi"}], "gpt-4o", [tool]
        )

        assert recorded["kwargs"]["tools"] == [tool]
        assert recorded["kwargs"]["tool_choice"] is None
        assert completion.text == "done"
        assert completion.tool_calls == []

    def test_rejects_client_without_tools_capability(self) -> None:
        async def create_message(messages, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("tool-enabled sampling must not be sent")

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))

        with pytest.raises(RuntimeError, match="sampling.tools"):
            provider.complete_with_tools(
                [{"role": "user", "content": "hi"}], "gpt-4o", [WEATHER_TOOL]
            )

    def test_rejects_client_without_basic_sampling(self) -> None:
        session = SimpleNamespace(
            create_message=None,
            _client_params={"capabilities": {"sampling": None}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))

        with pytest.raises(RuntimeError, match="sampling capability"):
            provider.complete_with_tools(
                [{"role": "user", "content": "hi"}], "gpt-4o", [WEATHER_TOOL]
            )

    def test_rejects_invalid_tool_definition(self) -> None:
        session = SimpleNamespace(
            create_message=None,
            _client_params={"capabilities": {"sampling": {"tools": {}}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))

        with pytest.raises(TypeError, match="unsupported sampling tool definition"):
            provider.complete_with_tools(
                [{"role": "user", "content": "hi"}], "gpt-4o", [42]
            )

    def test_result_without_content_raises(self) -> None:
        async def create_message(messages, **kwargs):
            return SimpleNamespace(content=[], stop_reason=None)

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {"tools": {}}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))

        with pytest.raises(RuntimeError, match="did not contain text or tool-use"):
            provider.complete_with_tools(
                [{"role": "user", "content": "hi"}], "gpt-4o", [WEATHER_TOOL]
            )


class _RecordingFallback:
    """Minimal LLMProvider stub that records the OpenAI-compatible fallback call."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, str]] = []

    def complete(self, messages, model: str) -> str:
        self.calls.append((tuple(messages), model))
        return "openai-fallback"


class TestBasicSamplingMonitoringContract:
    """Lock the soft-deprecation / fallback guarantees tracked as MCP monitoring items."""

    def test_basic_sampling_omits_soft_deprecated_include_context(self) -> None:
        """2025-11-25 soft-deprecates includeContext; it must not be sent."""
        recorded = {}

        async def create_message(messages, **kwargs):
            recorded["kwargs"] = kwargs
            return mcp_types.CreateMessageResult(
                role="assistant",
                content=mcp_types.TextContent(type="text", text="ok"),
                model="client-model",
            )

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))

        assert provider.complete([{"role": "user", "content": "hi"}], "gpt-4o") == "ok"
        assert "includeContext" not in recorded["kwargs"]
        assert "include_context" not in recorded["kwargs"]
        # tools are also soft-gated and must not leak into the basic text path.
        assert "tools" not in recorded["kwargs"]

    def test_basic_sampling_falls_back_to_openai_on_failure(self, caplog) -> None:
        """Sampling failure must delegate to the OpenAI-compatible fallback unchanged."""
        async def create_message(messages, **kwargs):
            raise RuntimeError("sampling failed with sentinel-test-only")

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
        fallback = _RecordingFallback()
        provider = McpSamplingLLMProvider(_ctx(session), fallback=fallback)

        messages = [{"role": "user", "content": "hi"}]
        assert provider.complete(messages, "gpt-4o") == "openai-fallback"
        assert "sentinel-test-only" not in caplog.text
        assert len(fallback.calls) == 1
        assert fallback.calls[0][1] == "gpt-4o"

    def test_basic_sampling_without_fallback_reraises(self) -> None:
        async def create_message(messages, **kwargs):
            raise RuntimeError("sampling unsupported")

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session))

        with pytest.raises(RuntimeError, match="sampling unsupported"):
            provider.complete([{"role": "user", "content": "hi"}], "gpt-4o")

    def test_basic_sampling_bounds_max_tokens(self) -> None:
        recorded = {}

        async def create_message(messages, **kwargs):
            recorded["kwargs"] = kwargs
            return mcp_types.CreateMessageResult(
                role="assistant",
                content=mcp_types.TextContent(type="text", text="ok"),
                model="client-model",
            )

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
        provider = McpSamplingLLMProvider(_ctx(session), max_tokens=123)

        provider.complete([{"role": "user", "content": "hi"}], "gpt-4o")
        assert recorded["kwargs"]["max_tokens"] == 123


class TestSamplingEraProactiveSkip:
    """SEP-2577: sampling attempts are refused before sending on 2026-era sessions."""

    def _ctx_with_version(self, session, version):
        return SimpleNamespace(
            session=session,
            request_context=SimpleNamespace(protocol_version=version),
        )

    def _capable_session(self):
        async def create_message(messages, **kwargs):
            raise AssertionError("sampling must not be attempted on a 2026-era session")

        return SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )

    def test_2026_session_skips_sampling_and_engages_fallback(self):
        calls = []

        class Fallback:
            def complete(self, messages, model):
                calls.append(model)
                return "fallback-text"

        ctx = self._ctx_with_version(self._capable_session(), "2026-07-28")
        provider = McpSamplingLLMProvider(ctx, fallback=Fallback())
        assert provider.complete([{"role": "user", "content": "hi"}], "m") == "fallback-text"
        assert calls == ["m"]

    def test_2026_session_without_fallback_raises_era_error(self):
        ctx = self._ctx_with_version(self._capable_session(), "2026-07-28")
        provider = McpSamplingLLMProvider(ctx)
        with pytest.raises(RuntimeError, match="SEP-2577"):
            provider.complete([{"role": "user", "content": "hi"}], "m")

    def test_later_revision_also_closed(self):
        ctx = self._ctx_with_version(self._capable_session(), "2027-01-15")
        provider = McpSamplingLLMProvider(ctx)
        with pytest.raises(RuntimeError, match="SEP-2577"):
            provider.complete([{"role": "user", "content": "hi"}], "m")

    def test_legacy_session_still_samples(self):
        async def create_message(messages, **kwargs):
            return mcp_types.CreateMessageResult(
                role="assistant",
                content=mcp_types.TextContent(type="text", text="legacy-ok"),
                model="m",
            )

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
        ctx = self._ctx_with_version(session, "2025-11-25")
        provider = McpSamplingLLMProvider(ctx)
        assert provider.complete([{"role": "user", "content": "hi"}], "m") == "legacy-ok"

    def test_unknown_version_treated_as_legacy(self):
        async def create_message(messages, **kwargs):
            return mcp_types.CreateMessageResult(
                role="assistant",
                content=mcp_types.TextContent(type="text", text="unknown-ok"),
                model="m",
            )

        session = SimpleNamespace(
            create_message=create_message,
            _client_params={"capabilities": {"sampling": {}}},
        )
        # No request_context at all — test doubles and older shapes stay optimistic.
        provider = McpSamplingLLMProvider(SimpleNamespace(session=session))
        assert provider.complete([{"role": "user", "content": "hi"}], "m") == "unknown-ok"

    def test_tools_path_also_skips_on_2026(self):
        ctx = self._ctx_with_version(self._capable_session(), "2026-07-28")
        provider = McpSamplingLLMProvider(ctx)
        with pytest.raises(RuntimeError, match="SEP-2577"):
            provider.complete_with_tools(
                [{"role": "user", "content": "hi"}], "m", [WEATHER_TOOL]
            )

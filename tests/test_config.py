"""AgentConfig tests for experimental NLA options."""
from __future__ import annotations

import pytest

from agent.config import AgentConfig


def test_nla_options_default_values(monkeypatch) -> None:
    """NLA defaults keep latent debug and dense properties opt-in."""
    monkeypatch.delenv("ENABLE_LATENT_DEBUG", raising=False)
    monkeypatch.delenv("ENABLE_DENSE_PROPERTIES", raising=False)
    monkeypatch.delenv("ENABLE_LATENT_PROTOCOL", raising=False)
    monkeypatch.delenv("ENABLE_CODE_TO_SPEC", raising=False)
    monkeypatch.delenv("ENABLE_GENERATION_HEALTH_CHECK", raising=False)
    monkeypatch.delenv("ENABLE_SPEC_CODE_MAPPING", raising=False)
    monkeypatch.delenv("ENABLE_AMBIGUITY_DETECTION", raising=False)
    monkeypatch.delenv("ENABLE_INTENT_TRACKING", raising=False)
    monkeypatch.delenv("ENABLE_CONTRACT_ISOLATION", raising=False)
    monkeypatch.delenv("CONTRACT_MANIFEST_PATH", raising=False)
    monkeypatch.delenv("INTENT_DRIFT_THRESHOLD", raising=False)
    monkeypatch.delenv("MAX_CONTEXT_TOKENS", raising=False)
    monkeypatch.delenv("PROMPT_REPORT_TRUNCATE_CHARS", raising=False)

    config = AgentConfig()

    assert config.enable_latent_debug is False
    assert config.enable_dense_properties is False
    assert config.enable_latent_protocol is False
    assert config.enable_code_to_spec is True
    assert config.enable_generation_health_check is True
    assert config.enable_spec_code_mapping is True
    assert config.enable_ambiguity_detection is True
    assert config.enable_intent_tracking is True
    assert config.enable_contract_isolation is True
    assert config.contract_manifest_path is None
    assert config.intent_drift_threshold == 0.7
    assert config.max_context_tokens == 16000
    assert config.prompt_report_truncate_chars == 4000


def test_nla_options_from_env(monkeypatch) -> None:
    """NLA options can be enabled by environment variables."""
    monkeypatch.setenv("ENABLE_LATENT_DEBUG", "true")
    monkeypatch.setenv("ENABLE_DENSE_PROPERTIES", "true")
    monkeypatch.setenv("ENABLE_LATENT_PROTOCOL", "true")
    monkeypatch.setenv("ENABLE_CODE_TO_SPEC", "false")
    monkeypatch.setenv("ENABLE_GENERATION_HEALTH_CHECK", "false")
    monkeypatch.setenv("ENABLE_SPEC_CODE_MAPPING", "false")
    monkeypatch.setenv("ENABLE_AMBIGUITY_DETECTION", "false")
    monkeypatch.setenv("ENABLE_INTENT_TRACKING", "false")
    monkeypatch.setenv("ENABLE_CONTRACT_ISOLATION", "false")
    monkeypatch.setenv("CONTRACT_MANIFEST_PATH", "contract-manifest.json")
    monkeypatch.setenv("INTENT_DRIFT_THRESHOLD", "0.9")
    monkeypatch.setenv("MAX_CONTEXT_TOKENS", "32000")
    monkeypatch.setenv("PROMPT_REPORT_TRUNCATE_CHARS", "2048")

    config = AgentConfig()

    assert config.enable_latent_debug is True
    assert config.enable_dense_properties is True
    assert config.enable_latent_protocol is True
    assert config.enable_code_to_spec is False
    assert config.enable_generation_health_check is False
    assert config.enable_spec_code_mapping is False
    assert config.enable_ambiguity_detection is False
    assert config.enable_intent_tracking is False
    assert config.enable_contract_isolation is False
    assert config.contract_manifest_path == "contract-manifest.json"
    assert config.intent_drift_threshold == 0.9
    assert config.max_context_tokens == 32000
    assert config.prompt_report_truncate_chars == 2048


def test_nla_options_case_insensitive(monkeypatch) -> None:
    """Boolean parsing accepts common truthy values."""
    monkeypatch.setenv("ENABLE_LATENT_DEBUG", "True")
    monkeypatch.setenv("ENABLE_DENSE_PROPERTIES", "TRUE")
    monkeypatch.setenv("ENABLE_LATENT_PROTOCOL", "1")

    config = AgentConfig()

    assert config.enable_latent_debug is True
    assert config.enable_dense_properties is True
    assert config.enable_latent_protocol is True


def test_nla_options_false_values(monkeypatch) -> None:
    """Non-truthy values override boolean NLA options."""
    for value in ["false", "False", "FALSE", "0", "no", "No", "NO", "off", "OFF"]:
        monkeypatch.setenv("ENABLE_LATENT_DEBUG", value)
        monkeypatch.setenv("ENABLE_DENSE_PROPERTIES", value)
        config = AgentConfig()
        assert config.enable_latent_debug is False
        assert config.enable_dense_properties is False


def test_max_retries_default_and_env(monkeypatch) -> None:
    """max_retries defaults to 5 and is overridable via LLM_MAX_RETRIES (#285)."""
    monkeypatch.delenv("LLM_MAX_RETRIES", raising=False)
    assert AgentConfig().max_retries == 5
    monkeypatch.setenv("LLM_MAX_RETRIES", "9")
    assert AgentConfig().max_retries == 9


def test_controls_gate_defaults_to_warn_and_reads_environment(monkeypatch) -> None:
    monkeypatch.delenv("CONTROLS_GATE", raising=False)
    assert AgentConfig().controls_gate == "warn"

    monkeypatch.setenv("CONTROLS_GATE", "require")
    assert AgentConfig().controls_gate == "require"


def test_controls_gate_rejects_invalid_environment_value(monkeypatch) -> None:
    monkeypatch.setenv("CONTROLS_GATE", "sometimes")
    with pytest.raises(ValueError, match="CONTROLS_GATE"):
        AgentConfig()


def test_create_client_wires_max_retries(monkeypatch) -> None:
    """The configured retry cap is passed to the OpenAI SDK (#285)."""
    import agent.config as config_module

    captured: dict[str, object] = {}

    def fake_openai(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(config_module, "OpenAI", fake_openai)
    config = AgentConfig(api_key="test", max_retries=7)
    config.create_client()
    assert captured["max_retries"] == 7


class _RecordingCompletions:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return kwargs


class _FakeOpenAI:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.chat = type("Chat", (), {})()
        self.chat.completions = _RecordingCompletions()


def _temperature_client(monkeypatch, value):
    import agent.config as config_module

    if value is None:
        monkeypatch.delenv("LLM_TEMPERATURE", raising=False)
    else:
        monkeypatch.setenv("LLM_TEMPERATURE", value)
    monkeypatch.setattr(config_module, "OpenAI", _FakeOpenAI)
    return config_module.AgentConfig(api_key="sk-test-not-real").create_client()


def test_llm_temperature_unset_sends_no_temperature(monkeypatch):
    client = _temperature_client(monkeypatch, None)
    client.chat.completions.create(model="m", messages=[])
    assert "temperature" not in client.chat.completions.calls[0]


@pytest.mark.parametrize("raw", ["", "   "])
def test_llm_temperature_blank_is_unset(monkeypatch, raw):
    monkeypatch.setenv("LLM_TEMPERATURE", raw)
    from agent.config import AgentConfig

    assert AgentConfig().llm_temperature is None


@pytest.mark.parametrize("raw,expected", [("0", 0.0), ("0.7", 0.7), (" 1 ", 1.0)])
def test_llm_temperature_is_sent_on_every_request(monkeypatch, raw, expected):
    client = _temperature_client(monkeypatch, raw)
    client.chat.completions.create(model="m", messages=[])
    client.chat.completions.create(model="m", messages=[], response_format={"type": "json_object"})
    assert [c["temperature"] for c in client.chat.completions.calls] == [expected, expected]


def test_llm_temperature_call_site_value_wins(monkeypatch):
    client = _temperature_client(monkeypatch, "0")
    client.chat.completions.create(model="m", messages=[], temperature=0.9)
    assert client.chat.completions.calls[0]["temperature"] == 0.9


@pytest.mark.parametrize("raw", ["warm", "-0.1", "nan", "inf"])
def test_llm_temperature_rejects_invalid_values(monkeypatch, raw):
    monkeypatch.setenv("LLM_TEMPERATURE", raw)
    from agent.config import AgentConfig

    with pytest.raises(ValueError, match="LLM_TEMPERATURE"):
        AgentConfig()


def test_llm_temperature_reaches_the_wire(monkeypatch):
    """With the real SDK, temperature 0 is in the JSON request body."""
    import json as json_module

    httpx = pytest.importorskip("httpx")
    openai = pytest.importorskip("openai")

    import agent.config as config_module

    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json_module.loads(request.content))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
        })

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setenv("LLM_TEMPERATURE", "0")
    monkeypatch.setattr(config_module, "OpenAI",
                        lambda **kw: openai.OpenAI(http_client=http_client, **kw))
    client = config_module.AgentConfig(api_key="sk-test-not-real",
                                       base_url="http://llm.invalid/v1").create_client()
    client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    assert bodies[0]["temperature"] == 0

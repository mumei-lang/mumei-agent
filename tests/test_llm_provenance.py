"""Tests for opt-in OpenAI-compatible LLM provenance capture."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import llm_provenance  # noqa: E402
from agent.config import AgentConfig  # noqa: E402


@pytest.fixture(autouse=True)
def reset_provenance():
    llm_provenance.reset_llm_provenance_for_tests()
    yield
    llm_provenance.reset_llm_provenance_for_tests()


def _completion_body(response_id="chatcmpl-test", model="m"):
    return {
        "id": response_id,
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "ok"},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _client_with_transport(monkeypatch, handler, *, capture=True, max_retries=0):
    httpx = pytest.importorskip("httpx2")
    openai = pytest.importorskip("openai")
    import agent.config as config_module

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        config_module,
        "OpenAI",
        lambda **kw: openai.OpenAI(http_client=http_client, **kw),
    )
    return AgentConfig(
        api_key="sk-test-not-real",
        base_url="http://llm.invalid/v1",
        max_retries=max_retries,
        llm_provenance_capture=capture,
    ).create_client()


def _events():
    return llm_provenance.default_recorder().events()




def test_agent_config_positional_construction_compatibility_regression():
    import inspect

    config = AgentConfig("key", "base", "model", "mumei-bin", 1, 2, 3, 0.0)
    assert config.api_key == "key"
    assert config.base_url == "base"
    assert config.model == "model"
    assert config.mumei_bin == "mumei-bin"
    assert config.max_retries == 1
    assert config.max_context_tokens == 2
    assert config.llm_max_tokens == 3
    assert config.llm_temperature == 0.0
    assert config.llm_provenance_capture is False
    init_parameters = [
        name
        for name, parameter in inspect.signature(AgentConfig).parameters.items()
        if parameter.kind in {parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY}
    ]
    assert init_parameters[-1] == "llm_provenance_capture"


def test_capture_disabled_by_default(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(200, json=_completion_body())

    client = _client_with_transport(monkeypatch, handler, capture=False)
    client.chat.completions.create(model="m", messages=[])
    assert _events() == []


def test_success_capture_includes_response_and_request_ids(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body("chatcmpl-live", "m"),
            headers={"x-request-id": "req-live"},
        )

    client = _client_with_transport(monkeypatch, handler)
    client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hello"}])
    events = _events()
    assert len(events) == 1
    event = events[0]
    assert event["status"] == "success"
    assert event["response_id"] == "chatcmpl-live"
    assert event["request_id"] == "req-live"
    assert event["model"] == "m"
    assert event["sequence"] == 1


def test_absent_request_id_is_explicit_null(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(200, json=_completion_body())

    client = _client_with_transport(monkeypatch, handler)
    client.chat.completions.create(model="m", messages=[])
    assert _events()[0]["request_id"] is None


def test_success_capture_includes_plain_request_id_header(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        assert "x-stainless-raw-response" not in request.headers
        return httpx.Response(
            200,
            json=_completion_body("chatcmpl-plain-header", "m"),
            headers={"request-id": "req-plain"},
        )

    client = _client_with_transport(monkeypatch, handler)
    response = client.chat.completions.create(model="m", messages=[])
    assert response.id == "chatcmpl-plain-header"
    assert getattr(response, "_request_id", None) is None
    assert _events()[0]["request_id"] == "req-plain"


def test_success_capture_accepts_matching_request_id_header_names(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body(),
            headers={"x-request-id": "req-same", "request-id": "req-same"},
        )

    client = _client_with_transport(monkeypatch, handler)
    client.chat.completions.create(model="m", messages=[])
    assert _events()[0]["request_id"] == "req-same"


def test_success_capture_does_not_choose_between_conflicting_request_id_headers(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body(),
            headers={"x-request-id": "req-x", "request-id": "req-plain"},
        )

    client = _client_with_transport(monkeypatch, handler)
    client.chat.completions.create(model="m", messages=[])
    assert _events()[0]["request_id"] is None


@pytest.mark.parametrize(
    ("response_headers", "expected_state", "expected_source", "expected_id", "expected_names"),
    [
        ({}, "absent", "none", None, []),
        ({"request-id": "req-v2-hook"}, "unambiguous", "response_header", "req-v2-hook", ["request-id"]),
        (
            {"x-request-id": "req-x-v2-hook", "request-id": "req-plain-v2-hook"},
            "conflict",
            "none",
            None,
            ["x-request-id", "request-id"],
        ),
    ],
)
def test_v2_mock_transport_records_hook_capture_state(
    monkeypatch,
    response_headers,
    expected_state,
    expected_source,
    expected_id,
    expected_names,
):
    import httpx2 as httpx

    llm_provenance.start_llm_provenance_run(schema_version=2)

    def handler(request):
        assert "x-stainless-raw-response" not in request.headers
        return httpx.Response(200, json=_completion_body(), headers=response_headers)

    client = _client_with_transport(monkeypatch, handler)
    client.chat.completions.create(model="m", messages=[])
    event = _events()[0]
    assert event["schema"] == llm_provenance.SCHEMA_V2
    assert event["request_id_capture_state"] == expected_state
    assert event["request_id_source"] == expected_source
    assert event["request_id"] == expected_id
    assert event["request_id_header_names"] == expected_names


@pytest.mark.parametrize(
    ("response_headers", "expected_state", "expected_source", "expected_id", "expected_names"),
    [
        ({}, "absent", "none", None, []),
        ({"request-id": "req-v2-error-hook"}, "unambiguous", "response_header", "req-v2-error-hook", ["request-id"]),
        (
            {"x-request-id": "req-x-v2-error", "request-id": "req-plain-v2-error"},
            "conflict",
            "none",
            None,
            ["x-request-id", "request-id"],
        ),
    ],
)
def test_v2_mock_transport_error_records_capture_state(
    monkeypatch,
    response_headers,
    expected_state,
    expected_source,
    expected_id,
    expected_names,
):
    import httpx2 as httpx

    llm_provenance.start_llm_provenance_run(schema_version=2)

    def handler(request):
        return httpx.Response(403, json={"error": {"message": "provider detail"}}, headers=response_headers)

    client = _client_with_transport(monkeypatch, handler, max_retries=0)
    with pytest.raises(Exception):
        client.chat.completions.create(model="m", messages=[])
    event = _events()[0]
    assert event["schema"] == llm_provenance.SCHEMA_V2
    assert event["status"] == "error"
    assert event["request_id_capture_state"] == expected_state
    assert event["request_id_source"] == expected_source
    assert event["request_id"] == expected_id
    assert event["request_id_header_names"] == expected_names
    assert "provider detail" not in json.dumps(event)


def test_error_capture_includes_plain_request_id_header(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            403,
            json={"error": {"message": "provider detail must not be copied"}},
            headers={"request-id": "req-error-plain"},
        )

    client = _client_with_transport(monkeypatch, handler, max_retries=0)
    with pytest.raises(Exception):
        client.chat.completions.create(model="m", messages=[])
    events = _events()
    assert events[0]["status"] == "error"
    assert events[0]["request_id"] == "req-error-plain"
    assert "provider detail" not in json.dumps(events)


def test_error_capture_does_not_choose_between_conflicting_request_id_headers(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            403,
            json={"error": {"message": "provider detail"}},
            headers={"x-request-id": "req-x-error", "request-id": "req-plain-error"},
        )

    client = _client_with_transport(monkeypatch, handler, max_retries=0)
    with pytest.raises(Exception):
        client.chat.completions.create(model="m", messages=[])
    assert _events()[0]["request_id"] is None


def test_temperature_default_composition_still_reaches_wire(monkeypatch):
    import httpx2 as httpx

    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_completion_body(), headers={"x-request-id": "req-temp"})

    httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    openai = pytest.importorskip("openai")
    import agent.config as config_module

    monkeypatch.setattr(config_module, "OpenAI", lambda **kw: openai.OpenAI(http_client=httpx_client, **kw))
    monkeypatch.setenv("LLM_TEMPERATURE", "0")
    client = AgentConfig(api_key="sk-test-not-real", base_url="http://llm.invalid/v1", llm_provenance_capture=True).create_client()
    client.chat.completions.create(model="m", messages=[])
    assert bodies[0]["temperature"] == 0
    assert _events()[0]["request_id"] == "req-temp"


def test_call_site_temperature_override_still_wins(monkeypatch):
    import httpx2 as httpx

    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_completion_body())

    httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    openai = pytest.importorskip("openai")
    import agent.config as config_module

    monkeypatch.setattr(config_module, "OpenAI", lambda **kw: openai.OpenAI(http_client=httpx_client, **kw))
    monkeypatch.setenv("LLM_TEMPERATURE", "0")
    client = AgentConfig(api_key="sk-test-not-real", base_url="http://llm.invalid/v1", llm_provenance_capture=True).create_client()
    client.chat.completions.create(model="m", messages=[], temperature=0.9)
    assert bodies[0]["temperature"] == 0.9
    assert len(_events()) == 1


@pytest.mark.parametrize("header_name", ["x-request-id", "request-id"])
def test_retry_minimum_capture_is_final_success_only(monkeypatch, header_name):
    import httpx2 as httpx

    attempts = []

    def handler(request):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(500, json={"error": {"message": "retry"}}, headers={header_name: "req-first"})
        return httpx.Response(200, json=_completion_body("chatcmpl-final"), headers={header_name: "req-final"})

    client = _client_with_transport(monkeypatch, handler, max_retries=1)
    client.chat.completions.create(model="m", messages=[])
    events = _events()
    assert len(events) == 1
    assert events[0]["response_id"] == "chatcmpl-final"
    assert events[0]["request_id"] == "req-final"
    assert "req-first" not in json.dumps(events)


def test_final_error_records_status_and_request_id_without_body(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            403,
            json={"error": {"message": "sensitive provider detail must not be copied"}},
            headers={"x-request-id": "req-error"},
        )

    client = _client_with_transport(monkeypatch, handler, max_retries=0)
    with pytest.raises(Exception):
        client.chat.completions.create(model="m", messages=[])
    events = _events()
    assert len(events) == 1
    event = events[0]
    assert event["status"] == "error"
    assert event["status_code"] == 403
    assert event["request_id"] == "req-error"
    assert event["response_id"] is None
    serialized = json.dumps(events)
    assert "sensitive provider detail" not in serialized
    assert "must not be copied" not in serialized


def test_safe_text_rejects_control_and_overlong_values():
    assert llm_provenance._safe_text("plain-id_123") == "plain-id_123"
    assert llm_provenance._safe_text("bad\nid") is None
    assert llm_provenance._safe_text("bad id") is None
    assert llm_provenance._safe_text("x" * 257) is None
    assert llm_provenance._safe_text("") is None
    assert llm_provenance._safe_text(None) is None


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"x-request-id": "req-x"}, ("unambiguous", "req-x")),
        ({"request-id": "req-plain"}, ("unambiguous", "req-plain")),
        ({"x-request-id": "req-same", "request-id": "req-same"}, ("unambiguous", "req-same")),
        ({"x-request-id": "bad id", "request-id": "req-plain"}, ("conflict", None)),
        ({"x-request-id": "bad id"}, ("invalid", None)),
        ({"x-request-id": "x" * 257}, ("invalid", None)),
        ({}, ("absent", None)),
        (None, ("absent", None)),
    ],
)
def test_header_request_id_state_is_allowlisted_bounded_and_conservative(headers, expected):
    assert llm_provenance._request_id_header_state(headers) == expected


def test_conflicting_success_headers_do_not_fall_back_to_sdk_x_request_id():
    response = SimpleNamespace(id="chatcmpl-conflict", _request_id="req-x")
    headers = {"x-request-id": "req-x", "request-id": "req-plain"}
    assert llm_provenance._response_request_id(response, headers) is None


def test_response_hook_retains_only_bounded_allowlisted_values():
    llm_provenance._note_response_headers(
        {
            "request-id": "x" * 10000,
            "x-provider-debug": "provider header sentinel",
        }
    )
    captured = llm_provenance._consume_response_headers()
    assert captured is not None
    assert set(captured) == {"request-id"}
    assert len(captured["request-id"]) == 257
    assert llm_provenance._response_request_id(SimpleNamespace(id="chatcmpl-long"), captured) is None
    assert llm_provenance._consume_response_headers() is None


def test_response_object_without_ids_does_not_crash_or_fabricate():
    llm_provenance.record_openai_response(SimpleNamespace(usage={}), model="m")
    event = _events()[0]
    assert event["response_id"] is None
    assert event["request_id"] is None


def test_jsonl_export_shape_is_valid_and_contiguous(tmp_path):
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-a", _request_id="req-a"), model="m")
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-b", _request_id=None), model="m")
    target = tmp_path / "provenance.jsonl"
    metadata = recorder.export_jsonl(target)
    data = target.read_bytes()
    assert metadata["event_count"] == 2
    assert llm_provenance.validate_jsonl_bytes(data) == []
    rows = [json.loads(line) for line in data.decode().splitlines()]
    assert rows[0]["record_type"] == "run_start"
    assert rows[-1]["record_type"] == "run_end"
    assert rows[-1]["event_count"] == 2
    assert [row["sequence"] for row in rows[1:-1]] == [1, 2]
    assert "limitations" in rows[0]


def test_export_does_not_create_missing_parent_directories(tmp_path):
    target = tmp_path / "missing" / "provenance.jsonl"
    with pytest.raises(FileNotFoundError):
        llm_provenance.default_recorder().export_jsonl(target)
    assert not target.parent.exists()




def test_exported_sidecar_has_owner_only_permissions(tmp_path):
    import stat

    target = tmp_path / "provenance.jsonl"
    llm_provenance.default_recorder().export_jsonl(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600




def test_export_atomically_replaces_existing_sidecar_path(tmp_path):
    target = tmp_path / "provenance.jsonl"
    target.write_text("old artifact\n", encoding="utf-8")
    llm_provenance.default_recorder().export_jsonl(target)
    data = target.read_bytes()
    assert b"old artifact" not in data
    assert llm_provenance.validate_jsonl_bytes(data) == []


def test_jsonl_export_contains_no_prompt_response_or_credential_material(tmp_path):
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-public", _request_id="req-public"), model="m")
    target = tmp_path / "provenance.jsonl"
    recorder.export_jsonl(target)
    data = target.read_bytes()
    for sentinel in (
        b"sk-test-not-real",
        b"Authorization",
        b"user prompt sentinel",
        b"assistant completion sentinel",
        b"cookie",
    ):
        assert sentinel.lower() not in data.lower()


def test_validator_rejects_malformed_json():
    problems = llm_provenance.validate_jsonl_bytes(b"not json\n")
    assert any("malformed JSON" in problem for problem in problems)


def test_validator_rejects_missing_end_row():
    row = {
        "schema": llm_provenance.SCHEMA,
        "record_type": "run_start",
        "run_id": "run",
        "timestamp_utc": "2026-01-01T00:00:00.000Z",
        "capture_scope": "openai_compatible_chat_completions_final_response",
        "capture_coverage": "agent_config_create_client_only",
        "limitations": [],
    }
    problems = llm_provenance.validate_jsonl_bytes((json.dumps(row) + "\n").encode())
    assert any("run_start and run_end" in problem for problem in problems)


def test_validator_rejects_event_key_tampering(tmp_path):
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-a", _request_id="req-a"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[1]["approval"] = True
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("exact key set" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_noncontiguous_sequence():
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-a"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[1]["sequence"] = 2
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("sequence is not contiguous" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_whitespace_in_identifier():
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="bad id"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[1]["response_id"] = "bad id"
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("response_id" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_sdk_response_request_id_stays_out_of_model_dict(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body("chatcmpl-sdk-shape"),
            headers={"x-request-id": "req-sdk-shape"},
        )

    client = _client_with_transport(monkeypatch, handler)
    response = client.chat.completions.create(model="m", messages=[])
    assert response.id == "chatcmpl-sdk-shape"
    assert response._request_id == "req-sdk-shape"
    response_dict = response.to_dict()
    assert response_dict["id"] == "chatcmpl-sdk-shape"
    assert "_request_id" not in response_dict
    assert "_request_id" not in response_dict.get("usage", {})


def test_streaming_calls_do_not_create_null_id_success_rows():
    import agent.config as config_module

    class Completions:
        def create(self, **_kwargs):
            return SimpleNamespace(id=None)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    config_module._capture_llm_provenance(fake_client)
    fake_client.chat.completions.create(model="m", messages=[], stream=True)
    assert _events() == []
    fake_client.chat.completions.create(model="m", messages=[], stream=False)
    assert len(_events()) == 1


def test_direct_raw_accessor_remains_outside_capture_path(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body("chatcmpl-raw-accessor"),
            headers={"request-id": "req-raw-accessor"},
        )

    client = _client_with_transport(monkeypatch, handler)
    raw = client.chat.completions.with_raw_response.create(model="m", messages=[])
    assert raw.parse().id == "chatcmpl-raw-accessor"
    assert _events() == []
    client.chat.completions.create(model="m", messages=[])
    events = _events()
    assert len(events) == 1
    assert events[0]["request_id"] == "req-raw-accessor"




def test_positive_control_wire_content_headers_and_completion_never_enter_sidecar(tmp_path, monkeypatch):
    import httpx2 as httpx

    body = _completion_body("chatcmpl-redaction")
    body["choices"][0]["message"]["content"] = "assistant completion sentinel"

    def handler(request):
        assert request.headers.get("authorization") == "Bearer sk-test-not-real"
        assert request.headers.get("cookie") == "session=cookie-sentinel"
        return httpx.Response(
            200,
            json=body,
            headers={
                "x-request-id": "req-redaction",
                "request-id": "req-redaction",
                "x-provider-debug": "provider header sentinel",
            },
        )

    client = _client_with_transport(monkeypatch, handler)
    client.chat.completions.create(
        model="m",
        messages=[{"role": "user", "content": "user prompt sentinel"}],
        extra_headers={"cookie": "session=cookie-sentinel"},
    )
    target = tmp_path / "provenance.jsonl"
    llm_provenance.default_recorder().export_jsonl(target)
    data = target.read_bytes()
    assert b"req-redaction" in data
    for sentinel in (
        b"sk-test-not-real",
        b"authorization",
        b"cookie-sentinel",
        b"provider header sentinel",
        b"user prompt sentinel",
        b"assistant completion sentinel",
    ):
        assert sentinel.lower() not in data.lower()


def test_parallel_client_calls_keep_response_header_capture_thread_isolated(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import httpx2 as httpx

    barrier = threading.Barrier(2)

    def handler(request):
        body = json.loads(request.content)
        model = body["model"]
        barrier.wait(timeout=5)
        return httpx.Response(
            200,
            json=_completion_body(f"chatcmpl-{model}", model),
            headers={"request-id": f"req-{model}"},
        )

    client = _client_with_transport(monkeypatch, handler)

    def call(model):
        return client.chat.completions.create(model=model, messages=[]).id

    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = list(executor.map(call, ["m-a", "m-b"]))

    assert ids == ["chatcmpl-m-a", "chatcmpl-m-b"]
    events = _events()
    assert len(events) == 2
    assert {(event["model"], event["request_id"]) for event in events} == {
        ("m-a", "req-m-a"),
        ("m-b", "req-m-b"),
    }
    assert sorted(event["sequence"] for event in events) == [1, 2]


def test_parallel_recording_has_unique_lossless_sequences():
    import threading

    recorder = llm_provenance.default_recorder()

    def worker(worker_index):
        for event_index in range(25):
            recorder.record_openai_response(
                SimpleNamespace(id=f"chatcmpl-{worker_index}-{event_index}", _request_id=f"req-{worker_index}-{event_index}"),
                model="m",
            )

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    events = recorder.events()
    assert len(events) == 200
    assert sorted(event["sequence"] for event in events) == list(range(1, 201))
    assert len({event["response_id"] for event in events}) == 200
    assert len({event["request_id"] for event in events}) == 200


def test_start_new_run_discards_prior_sequential_events_and_run_id():
    first = llm_provenance.default_recorder()
    first.record_openai_response(SimpleNamespace(id="chatcmpl-first"), model="m")
    first_run_id = first.run_id
    llm_provenance.start_llm_provenance_run()
    second = llm_provenance.default_recorder()
    assert second.run_id != first_run_id
    assert second.events() == []
    assert first.events()[0]["response_id"] == "chatcmpl-first"


def test_spec_cache_hit_does_not_create_client_or_fake_identifier_event(tmp_path, monkeypatch):
    from agent.code_to_spec import CodeToSpecExtractor, _spec_cache_key, _spec_cache_path

    code = "def add(a, b):\n    return a + b\n"
    source = tmp_path / "add.py"
    source.write_text(code, encoding="utf-8")
    cache_dir = tmp_path / "spec-cache"
    cache_dir.mkdir()
    config = AgentConfig(
        api_key="sk-test-not-real",
        spec_cache_dir=str(cache_dir),
        llm_provenance_capture=True,
    )
    key = _spec_cache_key(code, "python", config.model, "", config.llm_temperature)
    _spec_cache_path(str(cache_dir), key).write_text(
        json.dumps({"natural_language_spec": "cached spec", "forge_task_spec": None}),
        encoding="utf-8",
    )

    def fail_create_client(self):
        raise AssertionError("cache hit must not create an LLM client")

    monkeypatch.setattr(AgentConfig, "create_client", fail_create_client)
    result = CodeToSpecExtractor(config).extract_from_file(source, "python")
    assert result.success is True
    assert result.natural_language_spec == "cached spec"
    assert _events() == []
    rows = [json.loads(line) for line in llm_provenance.default_recorder().jsonl_lines()]
    assert rows[-1]["event_count"] == 0
    assert rows[1:-1] == []


def test_validator_rejects_whitespace_in_run_id():
    recorder = llm_provenance.default_recorder()
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[0]["run_id"] = "bad run"
    rows[-1]["run_id"] = "bad run"
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("run_id" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_boolean_numeric_type_confusion():
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-a"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[1]["sequence"] = True
    rows[-1]["event_count"] = True
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    problems = llm_provenance.validate_jsonl_bytes(data)
    assert any("sequence" in problem for problem in problems)
    assert any("event_count" in problem for problem in problems)


def test_validator_rejects_bad_timestamp_shape():
    recorder = llm_provenance.default_recorder()
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[0]["timestamp_utc"] = "2026-01-01 00:00:00"
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("timestamp_utc" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_impossible_calendar_timestamp():
    recorder = llm_provenance.default_recorder()
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[0]["timestamp_utc"] = "2026-99-99T99:99:99.999Z"
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("timestamp_utc" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_contradictory_success_error_metadata():
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-a"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[1]["error_type"] = "APIStatusError"
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("contradictory error metadata" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_nonnull_v1_attribution():
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-a"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[1]["attribution"]["source_file"] = "example.py"
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("attribution values" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_duplicate_json_object_keys():
    recorder = llm_provenance.default_recorder()
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    duplicate_start = json.dumps(rows[0])[:-1] + ',"run_id":"duplicate"}'
    data = (duplicate_start + "\n" + json.dumps(rows[-1]) + "\n").encode()
    assert any("malformed JSON" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_validator_rejects_nonfinite_json_constants():
    recorder = llm_provenance.default_recorder()
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[-1]["event_count"] = "NaN"
    start = json.dumps(rows[0])
    end = json.dumps(rows[-1]).replace('"NaN"', 'NaN')
    data = (start + "\n" + end + "\n").encode()
    assert any("malformed JSON" in problem for problem in llm_provenance.validate_jsonl_bytes(data))






def test_schema_limitations_exactly_match_python_canonical_v1_set():
    schema = json.loads((Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row.schema.json").read_text(encoding="utf-8"))
    limitation_schema = schema["oneOf"][0]["properties"]["limitations"]
    assert limitation_schema == {"enum": [list(llm_provenance.CAPTURE_LIMITATIONS)]}


def test_validator_rejects_limitations_tampering_and_freeform_payload():
    recorder = llm_provenance.default_recorder()
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[0]["limitations"] = ["secret prompt payload can live here", "x" * 10000]
    data = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    assert any("limitations" in problem for problem in llm_provenance.validate_jsonl_bytes(data))


def test_json_schema_rejects_limitations_tampering():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row.schema.json").read_text(encoding="utf-8"))
    row = json.loads(llm_provenance.default_recorder().jsonl_lines()[0])
    jsonschema.validate(row, schema)
    row["limitations"] = ["arbitrary payload"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(row, schema)


def test_json_schema_accepts_every_generated_row_and_rejects_tampering():
    jsonschema = pytest.importorskip("jsonschema")
    schema_path = Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    recorder = llm_provenance.default_recorder()
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-schema", _request_id="req-schema"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    for row in rows:
        jsonschema.validate(row, schema)
    tampered = dict(rows[1])
    tampered["unexpected"] = True
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(tampered, schema)


def test_json_schema_file_is_closed_world_for_all_row_types():
    schema = json.loads((Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row.schema.json").read_text(encoding="utf-8"))
    assert len(schema["oneOf"]) == 3
    for row_schema in schema["oneOf"]:
        assert row_schema["additionalProperties"] is False
        assert set(row_schema["required"]) == set(row_schema["properties"])




def _conflict_args(source: Path, **overrides):
    values = {
        "output": None,
        "code_file": str(source),
        "sarif_output": None,
        "baseline": None,
        "write_baseline": None,
        "migration_readiness_output": None,
        "migration_execution_output": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.parametrize(
    "field",
    [
        "output",
        "sarif_output",
        "baseline",
        "write_baseline",
        "migration_readiness_output",
        "migration_execution_output",
    ],
)
def test_provenance_output_conflict_matrix_covers_all_audit_outputs(tmp_path, field):
    import agent.audit as audit_module

    source = tmp_path / "source.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    target = tmp_path / "artifact.json"
    target.write_text("existing\n", encoding="utf-8")
    args = _conflict_args(source, **{field: str(target)})
    assert audit_module._llm_provenance_output_conflicts(str(target), args, ()) is True


def test_provenance_output_conflict_matrix_covers_code_file_and_declared_inputs(tmp_path):
    import agent.audit as audit_module

    source = tmp_path / "source.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    declared = tmp_path / "schedule.json"
    declared.write_text("{}\n", encoding="utf-8")
    args = _conflict_args(source)
    assert audit_module._llm_provenance_output_conflicts(str(source), args, ()) is True
    assert audit_module._llm_provenance_output_conflicts(str(declared), args, (str(declared),)) is True
    distinct = tmp_path / "provenance.jsonl"
    assert audit_module._llm_provenance_output_conflicts(str(distinct), args, (str(declared),)) is False


def test_provenance_output_conflict_detects_source_inside_directory_input(tmp_path):
    import agent.audit as audit_module

    source_dir = tmp_path / "src"
    source_dir.mkdir()
    nested = source_dir / "nested.py"
    nested.write_text("def noop():\n    return None\n", encoding="utf-8")
    args = _conflict_args(source_dir)
    assert audit_module._llm_provenance_output_conflicts(str(nested), args, ()) is True


def test_audit_sidecar_zero_llm_calls_is_valid_and_audit_json_unchanged(tmp_path, monkeypatch):
    source = tmp_path / "empty.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    sidecar = tmp_path / "llm-provenance.jsonl"
    output = tmp_path / "audit.json"
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    import agent.audit as audit_module
    from agent.audit_models import AuditResult

    configs = []

    class FakePipeline:
        def __init__(self, config=None, **_kwargs):
            configs.append(config)

        def audit_file(self, source_file, language=None, **_kwargs):
            from agent.audit_reporting import _finalize_audit_result

            return _finalize_audit_result(
                AuditResult(
                    success=True,
                    source_file=str(source_file),
                    language=language or "python",
                    spec_extracted=True,
                )
            )

    monkeypatch.setattr(audit_module, "AuditPipeline", FakePipeline)

    args = audit_module.build_parser().parse_args(
        [
            "--code-file",
            str(source),
            "--format",
            "json",
            "--output",
            str(output),
            "--llm-provenance-output",
            str(sidecar),
        ]
    )
    result = audit_module.main(args)
    assert result is not None
    assert sidecar.is_file()
    assert llm_provenance.validate_jsonl_bytes(sidecar.read_bytes()) == []
    rows = [json.loads(line) for line in sidecar.read_text().splitlines()]
    assert rows[-1]["event_count"] == 0
    audit_payload = json.loads(output.read_text())
    assert "llm_provenance" not in audit_payload
    assert "llm_provenance_output" not in audit_payload
    assert configs and configs[0].llm_provenance_capture is False
    assert llm_provenance.llm_provenance_capture_active() is False


def test_audit_sidecar_captures_create_client_llm_call_end_to_end(tmp_path, monkeypatch):
    import httpx2 as httpx

    source = tmp_path / "empty.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    sidecar = tmp_path / "llm-provenance.jsonl"
    output = tmp_path / "audit.json"

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body("chatcmpl-audit-e2e"),
            headers={"x-request-id": "req-audit-e2e"},
        )

    httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    openai = pytest.importorskip("openai")
    import agent.config as config_module
    import agent.audit as audit_module
    from agent.audit_models import AuditResult
    from agent.audit_reporting import _finalize_audit_result

    monkeypatch.setattr(config_module, "OpenAI", lambda **kw: openai.OpenAI(http_client=httpx_client, **kw))
    monkeypatch.setenv("LLM_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.invalid/v1")

    class FakePipeline:
        def __init__(self, config=None, **_kwargs):
            self.config = config

        def audit_file(self, source_file, language=None, **_kwargs):
            self.config.create_client().chat.completions.create(
                model="m",
                messages=[{"role": "user", "content": "user prompt sentinel"}],
            )
            return _finalize_audit_result(
                AuditResult(
                    success=True,
                    source_file=str(source_file),
                    language=language or "python",
                    spec_extracted=True,
                )
            )

    monkeypatch.setattr(audit_module, "AuditPipeline", FakePipeline)
    args = audit_module.build_parser().parse_args(
        [
            "--code-file",
            str(source),
            "--format",
            "json",
            "--output",
            str(output),
            "--llm-provenance-output",
            str(sidecar),
        ]
    )
    audit_module.main(args)
    data = sidecar.read_bytes()
    assert llm_provenance.validate_jsonl_bytes(data) == []
    rows = [json.loads(line) for line in data.decode().splitlines()]
    assert rows[-1]["event_count"] == 1
    event = rows[1]
    assert event["response_id"] == "chatcmpl-audit-e2e"
    assert event["request_id"] == "req-audit-e2e"
    assert b"user prompt sentinel" not in data
    assert b"sk-test-not-real" not in data
    audit_payload = json.loads(output.read_text())
    assert "llm_provenance" not in audit_payload




def test_active_provenance_run_covers_fresh_capture_disabled_agent_config(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(200, json=_completion_body(), headers={"x-request-id": "req-active"})

    llm_provenance.start_llm_provenance_run()
    try:
        client = _client_with_transport(monkeypatch, handler, capture=False)
        client.chat.completions.create(model="m", messages=[])
        assert len(_events()) == 1
    finally:
        llm_provenance.stop_llm_provenance_capture()
    client = _client_with_transport(monkeypatch, handler, capture=False)
    client.chat.completions.create(model="m", messages=[])
    assert len(_events()) == 1








def test_preexisting_capture_disabled_client_is_not_retroactively_wrapped(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(200, json=_completion_body(), headers={"x-request-id": "req-preexisting"})

    client = _client_with_transport(monkeypatch, handler, capture=False)
    llm_provenance.start_llm_provenance_run()
    try:
        client.chat.completions.create(model="m", messages=[])
        assert _events() == []
    finally:
        llm_provenance.stop_llm_provenance_capture()




def test_preexisting_explicit_opt_in_client_records_into_active_run(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(200, json=_completion_body("chatcmpl-preexisting-explicit"), headers={"x-request-id": "req-preexisting-explicit"})

    client = _client_with_transport(monkeypatch, handler, capture=True)
    llm_provenance.start_llm_provenance_run()
    try:
        client.chat.completions.create(model="m", messages=[])
    finally:
        llm_provenance.stop_llm_provenance_capture()
    events = _events()
    assert len(events) == 1
    assert events[0]["response_id"] == "chatcmpl-preexisting-explicit"
    assert events[0]["request_id"] == "req-preexisting-explicit"


def test_automatic_capture_client_does_not_record_after_window_or_into_new_run(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(200, json=_completion_body(), headers={"x-request-id": "req-sticky"})

    llm_provenance.start_llm_provenance_run()
    client = _client_with_transport(monkeypatch, handler, capture=False)
    llm_provenance.stop_llm_provenance_capture()
    client.chat.completions.create(model="m", messages=[])
    assert _events() == []

    llm_provenance.start_llm_provenance_run()
    try:
        client.chat.completions.create(model="m", messages=[])
        assert _events() == []
    finally:
        llm_provenance.stop_llm_provenance_capture()


def test_explicit_opt_in_client_still_records_after_audit_window(monkeypatch):
    import httpx2 as httpx

    def handler(request):
        return httpx.Response(200, json=_completion_body(), headers={"x-request-id": "req-explicit"})

    llm_provenance.start_llm_provenance_run()
    client = _client_with_transport(monkeypatch, handler, capture=True)
    llm_provenance.stop_llm_provenance_capture()
    client.chat.completions.create(model="m", messages=[])
    assert len(_events()) == 1


def test_audit_constructor_failure_still_stops_automatic_capture(tmp_path, monkeypatch):
    import agent.audit as audit_module

    source = tmp_path / "empty.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    sidecar = tmp_path / "llm-provenance.jsonl"
    output = tmp_path / "audit.json"
    monkeypatch.setenv("CONTROLS_GATE", "invalid-mode-for-probe")
    args = audit_module.build_parser().parse_args(
        [
            "--code-file",
            str(source),
            "--format",
            "json",
            "--output",
            str(output),
            "--llm-provenance-output",
            str(sidecar),
        ]
    )
    with pytest.raises(ValueError, match="invalid CONTROLS_GATE"):
        audit_module.main(args)
    assert llm_provenance.llm_provenance_capture_active() is False


def test_self_healing_lazy_client_fresh_config_is_captured_during_active_run(monkeypatch):
    import httpx2 as httpx
    from agent.self_healing import _LazyLLMClient

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body("chatcmpl-self-healing"),
            headers={"x-request-id": "req-self-healing"},
        )

    httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    openai = pytest.importorskip("openai")
    import agent.config as config_module

    monkeypatch.setattr(config_module, "OpenAI", lambda **kw: openai.OpenAI(http_client=httpx_client, **kw))
    monkeypatch.setenv("LLM_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.invalid/v1")
    llm_provenance.start_llm_provenance_run()
    try:
        client = _LazyLLMClient(AgentConfig())
        client.chat.completions.create(model="m", messages=[])
    finally:
        llm_provenance.stop_llm_provenance_capture()
    events = _events()
    assert len(events) == 1
    assert events[0]["response_id"] == "chatcmpl-self-healing"
    assert events[0]["request_id"] == "req-self-healing"


def test_audit_capture_window_covers_fresh_agent_config_like_self_healing(tmp_path, monkeypatch):
    import httpx2 as httpx

    source = tmp_path / "empty.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    sidecar = tmp_path / "llm-provenance.jsonl"
    output = tmp_path / "audit.json"

    def handler(request):
        return httpx.Response(
            200,
            json=_completion_body("chatcmpl-fresh-config"),
            headers={"x-request-id": "req-fresh-config"},
        )

    httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    openai = pytest.importorskip("openai")
    import agent.config as config_module
    import agent.audit as audit_module
    from agent.audit_models import AuditResult
    from agent.audit_reporting import _finalize_audit_result

    monkeypatch.setattr(config_module, "OpenAI", lambda **kw: openai.OpenAI(http_client=httpx_client, **kw))
    monkeypatch.setenv("LLM_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.invalid/v1")

    class FakePipeline:
        def __init__(self, config=None, **_kwargs):
            self.config = config

        def audit_file(self, source_file, language=None, **_kwargs):
            # Model the audit-internal self-healing path: it constructs a fresh
            # capture-disabled AgentConfig inside the active audit window.
            fresh_config = AgentConfig()
            assert fresh_config.llm_provenance_capture is False
            fresh_config.create_client().chat.completions.create(model="m", messages=[])
            return _finalize_audit_result(
                AuditResult(
                    success=True,
                    source_file=str(source_file),
                    language=language or "python",
                    spec_extracted=True,
                )
            )

    monkeypatch.setattr(audit_module, "AuditPipeline", FakePipeline)
    args = audit_module.build_parser().parse_args(
        [
            "--code-file",
            str(source),
            "--format",
            "json",
            "--output",
            str(output),
            "--llm-provenance-output",
            str(sidecar),
        ]
    )
    audit_module.main(args)
    rows = [json.loads(line) for line in sidecar.read_text().splitlines()]
    assert rows[-1]["event_count"] == 1
    assert rows[1]["response_id"] == "chatcmpl-fresh-config"
    assert rows[1]["request_id"] == "req-fresh-config"
    assert llm_provenance.llm_provenance_capture_active() is False


def test_audit_sidecar_rejects_conflicting_output_path(tmp_path):
    source = tmp_path / "empty.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    import agent.audit as audit_module

    args = audit_module.build_parser().parse_args(
        [
            "--code-file",
            str(source),
            "--output",
            str(tmp_path / "audit.json"),
            "--llm-provenance-output",
            str(tmp_path / "audit.json"),
        ]
    )
    with pytest.raises(SystemExit) as excinfo:
        audit_module.main(args)
    assert excinfo.value.code == 2


@pytest.mark.parametrize(
    ("headers", "fallback", "expected"),
    [
        (None, "req-sdk", ("req-sdk", "unobserved", "sdk_fallback", [])),
        (None, None, (None, "unobserved", "none", [])),
        ({}, "req-sdk", (None, "absent", "none", [])),
        ({"x-request-id": "req-x"}, None, ("req-x", "unambiguous", "response_header", ["x-request-id"])),
        ({"request-id": "req-plain"}, None, ("req-plain", "unambiguous", "response_header", ["request-id"])),
        (
            {"x-request-id": "req-same", "request-id": "req-same"},
            "req-sdk",
            ("req-same", "unambiguous", "response_header", ["x-request-id", "request-id"]),
        ),
        (
            {"x-request-id": "req-x", "request-id": "req-plain"},
            "req-sdk",
            (None, "conflict", "none", ["x-request-id", "request-id"]),
        ),
        ({"x-request-id": "bad id"}, "req-sdk", (None, "invalid", "none", ["x-request-id"])),
        ({"request-id": "x" * 257}, "req-sdk", (None, "invalid", "none", ["request-id"])),
    ],
)
def test_v2_request_id_metadata_matrix(headers, fallback, expected):
    assert llm_provenance._request_id_metadata(fallback, headers) == expected


def test_v2_incomparable_header_values_fail_closed_without_crashing():
    class ExplodingEquality:
        def __eq__(self, other):
            raise RuntimeError("malformed header equality")

    state, value, names = llm_provenance._request_id_header_details(
        {"x-request-id": ExplodingEquality(), "request-id": "req-plain"}
    )
    assert (state, value, names) == ("invalid", None, ["x-request-id", "request-id"])


def test_v2_success_event_records_capture_state_source_and_header_names():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    response = SimpleNamespace(id="chatcmpl-v2", _request_id=None)
    recorder.record_openai_response(
        response,
        model="m",
        response_headers={"x-request-id": "req-v2", "request-id": "req-v2"},
    )
    event = recorder.events()[0]
    assert event["schema"] == llm_provenance.SCHEMA_V2
    assert event["request_id"] == "req-v2"
    assert event["request_id_capture_state"] == "unambiguous"
    assert event["request_id_source"] == "response_header"
    assert event["request_id_header_names"] == ["x-request-id", "request-id"]
    assert llm_provenance.validate_jsonl_bytes(("\n".join(recorder.jsonl_lines()) + "\n").encode()) == []


def test_v2_unobserved_sdk_fallback_is_explicitly_attributed():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-v2-sdk", _request_id="req-sdk"), model="m")
    event = recorder.events()[0]
    assert event["request_id"] == "req-sdk"
    assert event["request_id_capture_state"] == "unobserved"
    assert event["request_id_source"] == "sdk_fallback"
    assert event["request_id_header_names"] == []


def test_v1_absent_observed_headers_do_not_use_sdk_fallback_or_add_v2_keys():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=1)
    recorder.record_openai_response(
        SimpleNamespace(id="chatcmpl-v1-absent", _request_id="req-sdk"),
        model="m",
        response_headers={},
    )
    event = recorder.events()[0]
    assert event["schema"] == llm_provenance.SCHEMA_V1
    assert event["request_id"] is None
    assert "request_id_capture_state" not in event
    assert "request_id_source" not in event
    assert "request_id_header_names" not in event


def test_v2_absent_observed_headers_do_not_use_sdk_fallback():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    recorder.record_openai_response(
        SimpleNamespace(id="chatcmpl-v2-absent", _request_id="req-sdk"),
        model="m",
        response_headers={},
    )
    event = recorder.events()[0]
    assert event["request_id"] is None
    assert event["request_id_capture_state"] == "absent"
    assert event["request_id_source"] == "none"
    assert event["request_id_header_names"] == []


def test_v2_error_event_records_capture_metadata_without_error_body():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    exc = Exception("sensitive provider detail")
    exc.status_code = 429
    exc.request_id = None
    exc.response = SimpleNamespace(headers={"request-id": "req-error-v2"})
    recorder.record_openai_error(exc, model="m")
    event = recorder.events()[0]
    assert event["status"] == "error"
    assert event["request_id"] == "req-error-v2"
    assert event["request_id_capture_state"] == "unambiguous"
    assert event["request_id_source"] == "response_header"
    assert event["request_id_header_names"] == ["request-id"]
    assert "sensitive provider detail" not in json.dumps(recorder.events())


def test_v2_error_unobserved_sdk_fallback_is_attributed():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    exc = Exception("error")
    exc.status_code = 500
    exc.request_id = "req-sdk-error"
    exc.response = None
    recorder.record_openai_error(exc, model="m")
    event = recorder.events()[0]
    assert event["request_id"] == "req-sdk-error"
    assert event["request_id_capture_state"] == "unobserved"
    assert event["request_id_source"] == "sdk_fallback"


def test_v2_error_with_throwing_status_property_degrades_status_code_to_null():
    class ThrowingStatusError(Exception):
        @property
        def status_code(self):
            raise RuntimeError("status unavailable")

    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    exc = ThrowingStatusError("error")
    exc.request_id = "req-sdk-error"
    exc.response = None
    recorder.record_openai_error(exc, model="m")
    event = recorder.events()[0]
    assert event["status_code"] is None
    assert event["request_id"] == "req-sdk-error"


def test_v2_error_with_throwing_header_property_is_unobserved_not_a_crash():
    class ThrowingHeaders:
        @property
        def headers(self):
            raise RuntimeError("headers unavailable")

    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    exc = Exception("error")
    exc.status_code = 500
    exc.request_id = "req-sdk-error"
    exc.response = ThrowingHeaders()
    recorder.record_openai_error(exc, model="m")
    event = recorder.events()[0]
    assert event["request_id"] == "req-sdk-error"
    assert event["request_id_capture_state"] == "unobserved"
    assert event["request_id_source"] == "sdk_fallback"


def test_v2_success_with_throwing_id_properties_degrades_to_null_ids():
    class ThrowingResponse:
        @property
        def id(self):
            raise RuntimeError("id unavailable")

        @property
        def _request_id(self):
            raise RuntimeError("request id unavailable")

    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2)
    recorder.record_openai_response(ThrowingResponse(), model="m", response_headers={})
    event = recorder.events()[0]
    assert event["response_id"] is None
    assert event["request_id"] is None
    assert event["request_id_capture_state"] == "absent"
    assert event["request_id_source"] == "none"


@pytest.mark.parametrize("version", [3, 0, True, 1.0, "2", None])
def test_schema_version_rejects_unknown_or_non_plain_int_value(version):
    with pytest.raises(ValueError, match="unsupported LLM provenance schema version"):
        llm_provenance.LLMProvenanceRecorder(schema_version=version)


def _valid_v2_rows():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=2, run_id="run-v2")
    recorder.record_openai_response(
        SimpleNamespace(id="chatcmpl-v2-valid", _request_id=None),
        model="m",
        response_headers={"request-id": "req-v2-valid"},
    )
    return [json.loads(line) for line in recorder.jsonl_lines()]


def _v2_bytes(rows):
    return ("\n".join(json.dumps(row) for row in rows) + "\n").encode()


def test_v2_validator_accepts_valid_sidecar_and_schema_v2_file_is_closed_world():
    rows = _valid_v2_rows()
    assert llm_provenance.validate_jsonl_bytes(_v2_bytes(rows)) == []
    schema = json.loads((Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row-v2.schema.json").read_text(encoding="utf-8"))
    jsonschema_module = pytest.importorskip("jsonschema")
    jsonschema_module.Draft202012Validator.check_schema(schema)
    assert len(schema["oneOf"]) == 3
    for row_schema in schema["oneOf"]:
        assert row_schema["additionalProperties"] is False
        assert set(row_schema["required"]) == set(row_schema["properties"])
    event_schema = next(row for row in schema["oneOf"] if row["properties"]["record_type"]["const"] == "event")
    assert event_schema["properties"]["schema"]["const"] == llm_provenance.SCHEMA_V2
    for key in ("request_id_capture_state", "request_id_source", "request_id_header_names"):
        assert key in event_schema["required"]


def test_v2_json_schema_accepts_every_generated_row_and_rejects_tampering():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row-v2.schema.json").read_text(encoding="utf-8")
    )
    rows = _valid_v2_rows()
    for row in rows:
        jsonschema.validate(row, schema)
    tampered = dict(rows[1])
    tampered["unexpected"] = True
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(tampered, schema)


@pytest.mark.parametrize(
    ("state", "source", "request_id", "names"),
    [
        ("absent", "none", None, ["request-id"]),
        ("conflict", "none", None, ["request-id"]),
        ("unambiguous", "sdk_fallback", "req-v2-valid", ["request-id"]),
        ("unambiguous", "response_header", None, ["request-id"]),
        ("invalid", "none", "req-v2-valid", ["request-id"]),
        ("unobserved", "sdk_fallback", None, []),
        ("unobserved", "none", "req-v2-valid", []),
    ],
)
def test_v2_json_schema_rejects_capture_state_source_inconsistencies(state, source, request_id, names):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row-v2.schema.json").read_text(encoding="utf-8")
    )
    row = dict(_valid_v2_rows()[1])
    row["request_id_capture_state"] = state
    row["request_id_source"] = source
    row["request_id"] = request_id
    row["request_id_header_names"] = names
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(row, schema)


def test_v2_capture_metadata_consistency_is_exhaustively_aligned_with_json_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "schema" / "llm-provenance-row-v2.schema.json").read_text(encoding="utf-8")
    )
    base_rows = _valid_v2_rows()
    name_variants = [[], ["x-request-id"], ["request-id"], ["x-request-id", "request-id"]]
    valid_combinations = {
        ("unobserved", "sdk_fallback", "req-v2-valid", ()),
        ("unobserved", "none", None, ()),
        ("absent", "none", None, ()),
        ("unambiguous", "response_header", "req-v2-valid", ("x-request-id",)),
        ("unambiguous", "response_header", "req-v2-valid", ("request-id",)),
        ("unambiguous", "response_header", "req-v2-valid", ("x-request-id", "request-id")),
        ("conflict", "none", None, ("x-request-id", "request-id")),
        ("invalid", "none", None, ("x-request-id",)),
        ("invalid", "none", None, ("request-id",)),
        ("invalid", "none", None, ("x-request-id", "request-id")),
    }
    checked = 0
    for state in llm_provenance.REQUEST_ID_CAPTURE_STATES:
        for source in llm_provenance.REQUEST_ID_SOURCES:
            for request_id in (None, "req-v2-valid"):
                for names in name_variants:
                    rows = json.loads(json.dumps(base_rows))
                    event = rows[1]
                    event["request_id_capture_state"] = state
                    event["request_id_source"] = source
                    event["request_id"] = request_id
                    event["request_id_header_names"] = names
                    expected = (state, source, request_id, tuple(names)) in valid_combinations
                    try:
                        jsonschema.validate(event, schema)
                        schema_valid = True
                    except jsonschema.ValidationError:
                        schema_valid = False
                    validator_valid = not llm_provenance.validate_jsonl_bytes(_v2_bytes(rows))
                    assert schema_valid is expected, (state, source, request_id, names)
                    assert validator_valid is expected, (state, source, request_id, names)
                    checked += 1
    assert checked == 120


@pytest.mark.parametrize(
    "mutation",
    [
        "drop_state",
        "drop_source",
        "drop_names",
        "extra_key",
        "bad_state",
        "bad_source",
        "names_not_list",
        "names_duplicate",
        "names_outside",
        "names_wrong_order",
        "absent_with_names",
        "conflict_missing_name",
        "unambiguous_without_name",
        "unambiguous_wrong_source",
        "conflict_with_id",
        "invalid_with_id",
        "absent_sdk_fallback",
        "unobserved_sdk_without_id",
        "none_source_with_id",
    ],
)
def test_v2_validator_rejects_capture_metadata_inconsistencies(mutation):
    rows = _valid_v2_rows()
    event = rows[1]
    if mutation == "drop_state":
        del event["request_id_capture_state"]
    elif mutation == "drop_source":
        del event["request_id_source"]
    elif mutation == "drop_names":
        del event["request_id_header_names"]
    elif mutation == "extra_key":
        event["raw_headers"] = {}
    elif mutation == "bad_state":
        event["request_id_capture_state"] = "provider_absent"
    elif mutation == "bad_source":
        event["request_id_source"] = "wire"
    elif mutation == "names_not_list":
        event["request_id_header_names"] = "request-id"
    elif mutation == "names_duplicate":
        event["request_id_header_names"] = ["request-id", "request-id"]
    elif mutation == "names_outside":
        event["request_id_header_names"] = ["x-provider-debug"]
    elif mutation == "names_wrong_order":
        event["request_id_header_names"] = ["request-id", "x-request-id"]
    elif mutation == "absent_with_names":
        event["request_id_capture_state"] = "absent"
    elif mutation == "conflict_missing_name":
        event["request_id_capture_state"] = "conflict"
        event["request_id"] = None
        event["request_id_source"] = "none"
    elif mutation == "unambiguous_without_name":
        event["request_id_header_names"] = []
    elif mutation == "unambiguous_wrong_source":
        event["request_id_source"] = "sdk_fallback"
    elif mutation == "conflict_with_id":
        event["request_id_capture_state"] = "conflict"
        event["request_id_header_names"] = ["x-request-id", "request-id"]
    elif mutation == "invalid_with_id":
        event["request_id_capture_state"] = "invalid"
    elif mutation == "absent_sdk_fallback":
        event["request_id_capture_state"] = "absent"
        event["request_id_header_names"] = []
        event["request_id_source"] = "sdk_fallback"
    elif mutation == "unobserved_sdk_without_id":
        event["request_id_capture_state"] = "unobserved"
        event["request_id_header_names"] = []
        event["request_id_source"] = "sdk_fallback"
        event["request_id"] = None
    elif mutation == "none_source_with_id":
        event["request_id_source"] = "none"
    problems = llm_provenance.validate_jsonl_bytes(_v2_bytes(rows))
    assert problems, mutation


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("request_id_capture_state", []),
        ("request_id_capture_state", {"state": "absent"}),
        ("request_id_capture_state", None),
        ("request_id_source", []),
        ("request_id_source", {"source": "none"}),
        ("request_id_header_names", {"name": "request-id"}),
    ],
)
def test_v2_validator_rejects_malformed_capture_metadata_types_without_crashing(key, value):
    rows = _valid_v2_rows()
    rows[1][key] = value
    assert llm_provenance.validate_jsonl_bytes(_v2_bytes(rows))


@pytest.mark.parametrize("row_index", [0, 1, 2])
def test_v2_validator_rejects_mixed_schema_versions(row_index):
    rows = _valid_v2_rows()
    rows[row_index]["schema"] = llm_provenance.SCHEMA_V1
    assert llm_provenance.validate_jsonl_bytes(_v2_bytes(rows))


def test_v1_validator_rejects_v2_only_event_keys():
    recorder = llm_provenance.LLMProvenanceRecorder(schema_version=1)
    recorder.record_openai_response(SimpleNamespace(id="chatcmpl-v1", _request_id="req-v1"), model="m")
    rows = [json.loads(line) for line in recorder.jsonl_lines()]
    rows[1]["request_id_capture_state"] = "unobserved"
    rows[1]["request_id_source"] = "sdk_fallback"
    rows[1]["request_id_header_names"] = []
    assert any("exact key set" in problem for problem in llm_provenance.validate_jsonl_bytes(_v2_bytes(rows)))


def test_note_response_headers_exception_or_none_is_unobserved_not_absent():
    llm_provenance._note_response_headers(None)
    assert llm_provenance._consume_response_headers() is None
    state, value, names = llm_provenance._request_id_header_details(None)
    assert (state, value, names) == ("unobserved", None, [])


def test_audit_sidecar_schema_v2_zero_call_end_to_end(tmp_path, monkeypatch):
    source = tmp_path / "empty.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    sidecar = tmp_path / "llm-provenance.jsonl"
    output = tmp_path / "audit.json"
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    import agent.audit as audit_module
    from agent.audit_models import AuditResult
    from agent.audit_reporting import _finalize_audit_result

    class FakePipeline:
        def __init__(self, config=None, **_kwargs):
            self.config = config

        def audit_file(self, source_file, language=None, **_kwargs):
            return _finalize_audit_result(
                AuditResult(
                    success=True,
                    source_file=str(source_file),
                    language=language or "python",
                    spec_extracted=True,
                )
            )

    monkeypatch.setattr(audit_module, "AuditPipeline", FakePipeline)
    args = audit_module.build_parser().parse_args(
        [
            "--code-file",
            str(source),
            "--format",
            "json",
            "--output",
            str(output),
            "--llm-provenance-output",
            str(sidecar),
            "--llm-provenance-schema-version",
            "2",
        ]
    )
    audit_module.main(args)
    data = sidecar.read_bytes()
    assert llm_provenance.validate_jsonl_bytes(data) == []
    rows = [json.loads(line) for line in data.decode().splitlines()]
    assert rows[0]["schema"] == llm_provenance.SCHEMA_V2
    assert rows[-1]["schema"] == llm_provenance.SCHEMA_V2
    assert rows[-1]["event_count"] == 0


@pytest.mark.parametrize("version", ["1", "2"])
def test_audit_schema_version_requires_provenance_output(tmp_path, version):
    source = tmp_path / "empty.py"
    source.write_text("def noop():\n    return None\n", encoding="utf-8")
    import agent.audit as audit_module

    args = audit_module.build_parser().parse_args(
        [
            "--code-file",
            str(source),
            "--llm-provenance-schema-version",
            version,
        ]
    )
    with pytest.raises(SystemExit) as excinfo:
        audit_module.main(args)
    assert excinfo.value.code == 2

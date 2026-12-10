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


def test_retry_minimum_capture_is_final_success_only(monkeypatch):
    import httpx2 as httpx

    attempts = []

    def handler(request):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(500, json={"error": {"message": "retry"}}, headers={"x-request-id": "req-first"})
        return httpx.Response(200, json=_completion_body("chatcmpl-final"), headers={"x-request-id": "req-final"})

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
    assert configs and configs[0].llm_provenance_capture is True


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

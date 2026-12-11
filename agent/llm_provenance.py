"""Opt-in OpenAI-compatible LLM provenance capture.

This module records provider response/request identifiers only. It never
records prompts, completions, wholesale headers, cookies, authorization
material, or provider error bodies. The minimum capture boundary is
intentionally narrow: responses created through
:meth:`agent.config.AgentConfig.create_client` are
recorded after the logical SDK call finishes. SDK-internal retries are
collapsed into the final success or final error and are not represented as
separate HTTP-attempt events.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_V1 = "mumei-agent.llm-provenance/v1"
SCHEMA_V2 = "mumei-agent.llm-provenance/v2"
SCHEMA = SCHEMA_V1
SCHEMA_BY_VERSION = {1: SCHEMA_V1, 2: SCHEMA_V2}
PROVIDER_OPENAI_COMPATIBLE = "openai-compatible"
OPERATION_CHAT_COMPLETIONS_CREATE = "chat.completions.create"
REQUEST_ID_CAPTURE_STATES = ("unobserved", "absent", "unambiguous", "conflict", "invalid")
REQUEST_ID_SOURCES = ("response_header", "sdk_fallback", "none")
CAPTURE_LIMITATIONS = (
    "sdk-internal retry attempts are collapsed into the final success or error event",
    "injected clients, direct OpenAI construction outside AgentConfig.create_client, MCP sampling, successful streaming completions, alternate SDK accessors, and subprocesses are outside this capture path",
    "concurrent independent audit invocations in one Python process are outside this capture path",
    "programmatic capture in long-running processes uses an unbounded in-memory buffer unless the caller manages the recorder lifecycle",
    "unrelated non-audit factory clients in the same Python process during an active audit window cannot be distinguished from audit calls",
    "capture-disabled factory clients constructed before the active audit window and reused during it are outside this capture path",
    "source-file, callsite, cache-hit, logical-call, transport-attempt, commit/config-digest, process, and thread attribution are not captured by this minimum slice",
)
_MAX_TEXT_CHARS = 256
_SAFE_TEXT_RE = re.compile(r"^[!-~]+$")
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_REQUEST_ID_HEADER_NAMES = ("x-request-id", "request-id")
_CAPTURED_RESPONSE_HEADERS = threading.local()


def _note_response_headers(headers: object) -> None:
    """Retain only the two allowlisted request-ID header values for this thread."""
    selected: dict[str, object] | None = {}
    try:
        for name in _REQUEST_ID_HEADER_NAMES:
            value = headers.get(name)
            if isinstance(value, str):
                selected[name] = value[: _MAX_TEXT_CHARS + 1]
            elif value is not None:
                selected[name] = object()
    except Exception:
        selected = None
    _CAPTURED_RESPONSE_HEADERS.value = selected


def _clear_response_headers() -> None:
    _CAPTURED_RESPONSE_HEADERS.value = None


def _consume_response_headers() -> dict[str, object] | None:
    value = getattr(_CAPTURED_RESPONSE_HEADERS, "value", None)
    _CAPTURED_RESPONSE_HEADERS.value = None
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _object_without_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate object key {key!r}")
        result[key] = value
    return result


def _reject_nonfinite_json_constant(_value: str) -> object:
    raise ValueError("non-finite JSON constants are not valid evidence rows")


def _strict_json_loads(line: str) -> object:
    return json.loads(
        line,
        object_pairs_hook=_object_without_duplicate_keys,
        parse_constant=_reject_nonfinite_json_constant,
    )


def _is_plain_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not _TIMESTAMP_RE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return False
    return True


def _safe_text(value: Any, *, max_chars: int = _MAX_TEXT_CHARS) -> str | None:
    """Return a bounded printable ASCII identifier, or ``None``.

    Provider identifiers are opaque correlation strings, not secrets. Control
    characters, whitespace and overlong values are rejected rather than
    normalized so malformed provider metadata cannot smuggle log-control bytes
    into the sidecar.
    """
    if not isinstance(value, str) or not value or len(value) > max_chars:
        return None
    if not _SAFE_TEXT_RE.fullmatch(value):
        return None
    return value


def _safe_getattr(value: object, name: str) -> object:
    try:
        return getattr(value, name)
    except Exception:
        return None


def _status_code(exc: BaseException) -> int | None:
    value = _safe_getattr(exc, "status_code")
    if _is_plain_int(value) and 100 <= value <= 599:
        return value
    return None


def _request_id_header_details(headers: object) -> tuple[str, str | None, list[str]]:
    """Classify the two allowlisted request-ID response-header values.

    ``unobserved`` means no final response-header mapping reached the recorder.
    ``absent`` means a mapping was observed and neither allowlisted name was
    present. Neither state is proof about the wire or about provider behavior.
    """
    if headers is None:
        return "unobserved", None, []
    try:
        values = []
        names = []
        for name in _REQUEST_ID_HEADER_NAMES:
            value = headers.get(name)
            if value is not None:
                names.append(name)
                values.append(value)
    except Exception:
        return "unobserved", None, []
    if not values:
        return "absent", None, []
    first = values[0]
    try:
        values_conflict = any(value != first for value in values[1:])
    except Exception:
        return "invalid", None, names
    if values_conflict:
        return "conflict", None, names
    safe = _safe_text(first)
    if safe is None:
        return "invalid", None, names
    return "unambiguous", safe, names


def _request_id_header_state(headers: object) -> tuple[str, str | None]:
    state, value, _names = _request_id_header_details(headers)
    if state == "unobserved":
        return "absent", None
    return state, value


def _request_id_metadata(
    fallback_value: object,
    headers: object,
) -> tuple[str | None, str, str, list[str]]:
    state, header_value, names = _request_id_header_details(headers)
    if state in {"conflict", "invalid"}:
        return None, state, "none", names
    if state == "unambiguous":
        return header_value, state, "response_header", names
    fallback = _safe_text(fallback_value)
    if state == "unobserved" and fallback is not None:
        return fallback, state, "sdk_fallback", names
    return None, state, "none", names


def _exception_request_id_metadata(exc: BaseException) -> tuple[str | None, str, str, list[str]]:
    response = _safe_getattr(exc, "response")
    return _request_id_metadata(_safe_getattr(exc, "request_id"), _safe_getattr(response, "headers"))


def _response_request_id_metadata(response: object, headers: object = None) -> tuple[str | None, str, str, list[str]]:
    return _request_id_metadata(_safe_getattr(response, "_request_id"), headers)


def _exception_request_id(exc: BaseException) -> str | None:
    request_id, _state, _source, _names = _exception_request_id_metadata(exc)
    return request_id


def _response_request_id(response: object, headers: object = None) -> str | None:
    request_id, _state, _source, _names = _response_request_id_metadata(response, headers)
    return request_id


class LLMProvenanceRecorder:
    """Thread-safe in-process recorder for OpenAI-compatible response IDs."""

    def __init__(self, *, run_id: str | None = None, schema_version: int = 1) -> None:
        if type(schema_version) is not int or schema_version not in SCHEMA_BY_VERSION:
            raise ValueError(f"unsupported LLM provenance schema version: {schema_version!r}")
        self.schema_version = schema_version
        self.schema = SCHEMA_BY_VERSION[schema_version]
        self.run_id = run_id or uuid.uuid4().hex
        self.started_at_utc = _utc_now()
        self._lock = threading.Lock()
        self._sequence = 0
        self._events: list[dict[str, object]] = []

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def _append_event(self, event: dict[str, object]) -> None:
        with self._lock:
            event["sequence"] = self._next_sequence()
            self._events.append(event)

    def record_openai_response(self, response: object, *, model: object = None, response_headers: object = None) -> None:
        """Record the final successful response object from one SDK call."""
        request_id, capture_state, source, header_names = _response_request_id_metadata(response, response_headers)
        event = {
            "schema": self.schema,
            "record_type": "event",
            "run_id": self.run_id,
            "sequence": 0,
            "timestamp_utc": _utc_now(),
            "provider": PROVIDER_OPENAI_COMPATIBLE,
            "operation": OPERATION_CHAT_COMPLETIONS_CREATE,
            "model": _safe_text(model),
            "status": "success",
            "status_code": None,
            "error_type": None,
            "response_id": _safe_text(_safe_getattr(response, "id")),
            "request_id": request_id,
            "attribution": {"source_file": None, "callsite": None},
        }
        if self.schema_version == 2:
            event.update(
                {
                    "request_id_capture_state": capture_state,
                    "request_id_source": source,
                    "request_id_header_names": header_names,
                }
            )
        self._append_event(event)

    def record_openai_error(self, exc: BaseException, *, model: object = None) -> None:
        """Record final error metadata without copying the error body/message."""
        request_id, capture_state, source, header_names = _exception_request_id_metadata(exc)
        event = {
            "schema": self.schema,
            "record_type": "event",
            "run_id": self.run_id,
            "sequence": 0,
            "timestamp_utc": _utc_now(),
            "provider": PROVIDER_OPENAI_COMPATIBLE,
            "operation": OPERATION_CHAT_COMPLETIONS_CREATE,
            "model": _safe_text(model),
            "status": "error",
            "status_code": _status_code(exc),
            "error_type": _safe_text(type(exc).__name__),
            "response_id": None,
            "request_id": request_id,
            "attribution": {"source_file": None, "callsite": None},
        }
        if self.schema_version == 2:
            event.update(
                {
                    "request_id_capture_state": capture_state,
                    "request_id_source": source,
                    "request_id_header_names": header_names,
                }
            )
        self._append_event(event)

    def events(self) -> list[dict[str, object]]:
        with self._lock:
            return copy.deepcopy(self._events)

    def jsonl_lines(self) -> list[str]:
        """Return the complete sidecar as canonical JSON-lines strings."""
        events = self.events()
        start = {
            "schema": self.schema,
            "record_type": "run_start",
            "run_id": self.run_id,
            "timestamp_utc": self.started_at_utc,
            "capture_scope": "openai_compatible_chat_completions_final_response",
            "capture_coverage": "agent_config_create_client_only",
            "limitations": list(CAPTURE_LIMITATIONS),
        }
        end = {
            "schema": self.schema,
            "record_type": "run_end",
            "run_id": self.run_id,
            "timestamp_utc": _utc_now(),
            "event_count": len(events),
        }
        return [
            json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            for row in [start, *events, end]
        ]

    def export_jsonl(self, path: str | Path) -> dict[str, object]:
        """Atomically write the sidecar and return its export metadata."""
        target = Path(path).expanduser()
        lines = self.jsonl_lines()
        candidate_bytes = ("\n".join(lines) + "\n").encode("utf-8")
        problems = validate_jsonl_bytes(candidate_bytes)
        if problems:
            raise ValueError("internal LLM provenance artifact validation failed: " + "; ".join(problems[:5]))
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                for line in lines:
                    handle.write(line + "\n")
            os.replace(temp_name, target)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return {
            "path": str(target),
            "run_id": self.run_id,
            "event_count": len(lines) - 2,
        }


_RECORDER_LOCK = threading.Lock()
_RECORDER = LLMProvenanceRecorder()
_CAPTURE_ACTIVE = False


def default_recorder() -> LLMProvenanceRecorder:
    with _RECORDER_LOCK:
        return _RECORDER


def start_llm_provenance_run(schema_version: int = 1) -> None:
    """Start a fresh process-wide provenance run and activate factory capture.

    The minimum slice has no logical-call context propagation, so concurrent
    independent audit invocations in one Python process are outside its
    coverage boundary. Sequential CLI/API invocations use this reset to avoid
    cumulative cross-run attribution.
    """
    global _RECORDER, _CAPTURE_ACTIVE
    recorder = LLMProvenanceRecorder(schema_version=schema_version)
    with _RECORDER_LOCK:
        _RECORDER = recorder
        _CAPTURE_ACTIVE = True


def stop_llm_provenance_capture() -> None:
    """Stop automatic factory capture without discarding recorded events."""
    global _CAPTURE_ACTIVE
    with _RECORDER_LOCK:
        _CAPTURE_ACTIVE = False


def llm_provenance_capture_active() -> bool:
    with _RECORDER_LOCK:
        return _CAPTURE_ACTIVE


def reset_llm_provenance_for_tests() -> None:
    """Reset process-wide provenance state (test isolation helper)."""
    global _RECORDER, _CAPTURE_ACTIVE
    _CAPTURED_RESPONSE_HEADERS.value = None
    with _RECORDER_LOCK:
        _RECORDER = LLMProvenanceRecorder()
        _CAPTURE_ACTIVE = False


def record_openai_response(response: object, *, model: object = None, response_headers: object = None) -> None:
    default_recorder().record_openai_response(response, model=model, response_headers=response_headers)


def record_openai_error(exc: BaseException, *, model: object = None) -> None:
    default_recorder().record_openai_error(exc, model=model)


def validate_jsonl_bytes(data: bytes) -> list[str]:
    """Validate the minimal closed-world sidecar shape.

    This is a structural validator for consumers/tests. It does not treat
    provenance metadata as correctness, adequacy, approval, or production
    acceptance evidence.
    """
    problems: list[str] = []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["sidecar is not valid UTF-8"]
    lines = text.splitlines()
    if not lines:
        return ["sidecar is empty"]
    rows: list[dict[str, object]] = []
    for index, line in enumerate(lines, 1):
        try:
            row = _strict_json_loads(line)
        except (json.JSONDecodeError, ValueError):
            problems.append(f"line {index}: malformed JSON")
            continue
        if not isinstance(row, dict):
            problems.append(f"line {index}: row is not an object")
            continue
        rows.append(row)
    if len(rows) != len(lines):
        return problems
    if len(rows) < 2:
        problems.append("sidecar must contain run_start and run_end rows")
        return problems
    start = rows[0]
    end = rows[-1]
    events = rows[1:-1]
    schema = start.get("schema")
    schema_version = 2 if schema == SCHEMA_V2 else 1
    expected_schema = schema if schema in SCHEMA_BY_VERSION.values() else None
    start_keys = {
        "schema",
        "record_type",
        "run_id",
        "timestamp_utc",
        "capture_scope",
        "capture_coverage",
        "limitations",
    }
    event_keys = {
        "schema",
        "record_type",
        "run_id",
        "sequence",
        "timestamp_utc",
        "provider",
        "operation",
        "model",
        "status",
        "status_code",
        "error_type",
        "response_id",
        "request_id",
        "attribution",
    }
    if schema_version == 2:
        event_keys |= {"request_id_capture_state", "request_id_source", "request_id_header_names"}
    end_keys = {"schema", "record_type", "run_id", "timestamp_utc", "event_count"}
    if set(start) != start_keys or expected_schema is None or start.get("record_type") != "run_start":
        problems.append("run_start row has invalid schema, type, or exact key set")
    if set(end) != end_keys or end.get("schema") != schema or end.get("record_type") != "run_end":
        problems.append("run_end row has invalid schema, type, or exact key set")
    run_id = start.get("run_id")
    if (
        not isinstance(run_id, str)
        or not run_id
        or len(run_id) > _MAX_TEXT_CHARS
        or not _SAFE_TEXT_RE.fullmatch(run_id)
    ):
        problems.append("run_start run_id must be a bounded printable ASCII non-empty string")
    for label, row in (("run_start", start), ("run_end", end)):
        timestamp = row.get("timestamp_utc")
        if not _valid_timestamp(timestamp):
            problems.append(f"{label}: timestamp_utc is not pinned millisecond UTC ISO format")
    if end.get("run_id") != run_id:
        problems.append("run_end run_id does not match run_start")
    if start.get("capture_scope") != "openai_compatible_chat_completions_final_response":
        problems.append("run_start capture_scope outside the pinned vocabulary")
    if start.get("capture_coverage") != "agent_config_create_client_only":
        problems.append("run_start capture_coverage outside the pinned vocabulary")
    limitations = start.get("limitations")
    if limitations != list(CAPTURE_LIMITATIONS):
        problems.append("run_start limitations differ from the pinned limitation set")
    if not _is_plain_int(end.get("event_count")) or end.get("event_count") != len(events):
        problems.append("run_end event_count does not equal the number of event rows")
    for index, event in enumerate(events, 1):
        if set(event) != event_keys or event.get("schema") != schema or event.get("record_type") != "event":
            problems.append(f"event {index}: invalid schema, type, or exact key set")
            continue
        if event.get("run_id") != run_id:
            problems.append(f"event {index}: run_id mismatch")
        if not _is_plain_int(event.get("sequence")) or event.get("sequence") != index:
            problems.append(f"event {index}: sequence is not contiguous")
        if event.get("provider") != PROVIDER_OPENAI_COMPATIBLE:
            problems.append(f"event {index}: unsupported provider")
        if event.get("operation") != OPERATION_CHAT_COMPLETIONS_CREATE:
            problems.append(f"event {index}: unsupported operation")
        timestamp = event.get("timestamp_utc")
        if not _valid_timestamp(timestamp):
            problems.append(f"event {index}: timestamp_utc is not pinned millisecond UTC ISO format")
        if event.get("status") not in {"success", "error"}:
            problems.append(f"event {index}: unsupported status")
        status = event.get("status")
        if status == "success" and (event.get("status_code") is not None or event.get("error_type") is not None):
            problems.append(f"event {index}: success event carries contradictory error metadata")
        if status == "error" and event.get("response_id") is not None:
            problems.append(f"event {index}: error event carries contradictory response_id")
        attribution = event.get("attribution")
        if not isinstance(attribution, dict) or set(attribution) != {"source_file", "callsite"}:
            problems.append(f"event {index}: attribution exact key set violation")
        elif attribution.get("source_file") is not None or attribution.get("callsite") is not None:
            problems.append(f"event {index}: attribution values must be explicit null")
        for key in ("model", "error_type", "response_id", "request_id"):
            value = event.get(key)
            if value is not None and not _safe_text(value):
                problems.append(f"event {index}: {key} is not a bounded printable ASCII string")
        status_code = event.get("status_code")
        if status_code is not None and not (_is_plain_int(status_code) and 100 <= status_code <= 599):
            problems.append(f"event {index}: invalid status_code")
        if schema_version == 2:
            capture_state = event.get("request_id_capture_state")
            source = event.get("request_id_source")
            header_names = event.get("request_id_header_names")
            if capture_state not in REQUEST_ID_CAPTURE_STATES:
                problems.append(f"event {index}: unsupported request_id_capture_state")
            if source not in REQUEST_ID_SOURCES:
                problems.append(f"event {index}: unsupported request_id_source")
            names_valid = isinstance(header_names, list) and all(isinstance(name, str) for name in header_names)
            if not names_valid:
                problems.append(f"event {index}: request_id_header_names is not a string list")
                header_names = []
            else:
                if len(set(header_names)) != len(header_names) or any(name not in _REQUEST_ID_HEADER_NAMES for name in header_names):
                    problems.append(f"event {index}: request_id_header_names outside the pinned allowlist")
                canonical_names = [name for name in _REQUEST_ID_HEADER_NAMES if name in header_names]
                if header_names != canonical_names:
                    problems.append(f"event {index}: request_id_header_names is not in pinned allowlist order")
            if capture_state in ("unobserved", "absent") and header_names:
                problems.append(f"event {index}: absent or unobserved capture state carries header names")
            if capture_state == "conflict" and header_names != list(_REQUEST_ID_HEADER_NAMES):
                problems.append(f"event {index}: conflict capture state must carry both header names")
            if capture_state in ("unambiguous", "invalid") and not header_names:
                problems.append(f"event {index}: capture state requires at least one header name")
            if capture_state == "unambiguous":
                if source != "response_header" or event.get("request_id") is None:
                    problems.append(f"event {index}: unambiguous capture state contradicts request_id source/value")
            elif source == "response_header":
                problems.append(f"event {index}: response_header source requires unambiguous capture state")
            if capture_state in ("conflict", "invalid"):
                if source != "none" or event.get("request_id") is not None:
                    problems.append(f"event {index}: conflict or invalid capture state must fail closed to null")
            if capture_state == "absent" and source == "sdk_fallback":
                problems.append(f"event {index}: sdk_fallback source requires unobserved capture state")
            if capture_state == "unobserved" and source == "sdk_fallback" and event.get("request_id") is None:
                problems.append(f"event {index}: sdk_fallback source without request_id")
            if source == "none" and event.get("request_id") is not None:
                problems.append(f"event {index}: request_id present despite none source")
    return problems

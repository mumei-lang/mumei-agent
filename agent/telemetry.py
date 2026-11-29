"""OpenTelemetry helpers with a zero-dependency NoOp fallback (P15 Phase 1).

Observability is opt-in.  Unless ``OTEL_ENABLED`` is truthy *and* the
``opentelemetry`` packages are importable, every helper here returns a NoOp
tracer/meter whose spans and instruments do nothing.  This guarantees that the
agent's existing heal / generate / forge / proliferate flows behave identically
whether or not the ``otel`` extra is installed.

Install the optional dependencies with ``pip install mumei-agent[otel]`` (or
``uv sync --extra otel``) and set ``OTEL_ENABLED=true`` plus
``OTEL_EXPORTER_OTLP_ENDPOINT`` to export traces/metrics to an OTLP backend
(Jaeger, Grafana Tempo, etc.).
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator

logger = logging.getLogger(__name__)

_SERVICE_NAME = "mumei-agent"

# Resolved lazily on first use so that importing this module never touches the
# opentelemetry packages or configures any global provider.
_INITIALISED = False
_TRACER: Any = None
_METER: Any = None
_TOKEN_COUNTER: Any = None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"true", "1", "yes", "on"}


def is_enabled() -> bool:
    """Return whether OTel instrumentation is active.

    Requires both ``OTEL_ENABLED`` to be truthy (default ``false``) and the
    ``opentelemetry`` packages to be importable.
    """
    if not _env_bool("OTEL_ENABLED", False):
        return False
    try:
        import opentelemetry.trace  # noqa: F401
    except Exception:  # pragma: no cover - exercised only without the extra
        return False
    return True


# --------------------------------------------------------------------------- #
# NoOp fallbacks
# --------------------------------------------------------------------------- #
class _NoOpSpan:
    """Span stand-in that swallows every OTel span operation."""

    def set_attribute(self, key: str, value: Any) -> None:  # noqa: D401
        return None

    def set_attributes(self, attributes: Any) -> None:
        return None

    def add_event(self, name: str, attributes: Any = None) -> None:
        return None

    def record_exception(self, exception: BaseException, *args: Any, **kwargs: Any) -> None:
        return None

    def set_status(self, *args: Any, **kwargs: Any) -> None:
        return None

    def get_span_context(self) -> None:
        return None

    def end(self, *args: Any, **kwargs: Any) -> None:
        return None


class _NoOpTracer:
    @contextmanager
    def start_as_current_span(self, name: str, **kwargs: Any) -> Iterator[_NoOpSpan]:
        yield _NoOpSpan()


class _NoOpInstrument:
    def add(self, amount: Any, attributes: Any = None) -> None:
        return None

    def record(self, amount: Any, attributes: Any = None) -> None:
        return None


class _NoOpMeter:
    def create_counter(self, *args: Any, **kwargs: Any) -> _NoOpInstrument:
        return _NoOpInstrument()

    def create_histogram(self, *args: Any, **kwargs: Any) -> _NoOpInstrument:
        return _NoOpInstrument()

    def create_up_down_counter(self, *args: Any, **kwargs: Any) -> _NoOpInstrument:
        return _NoOpInstrument()


_NOOP_TRACER = _NoOpTracer()
_NOOP_METER = _NoOpMeter()
_NOOP_INSTRUMENT = _NoOpInstrument()


# --------------------------------------------------------------------------- #
# Exporter selection (gRPC vs HTTP)
# --------------------------------------------------------------------------- #
def _otlp_protocol() -> str:
    """Resolve the OTLP wire protocol from the standard OTel env var.

    Honors ``OTEL_EXPORTER_OTLP_PROTOCOL`` (values ``grpc``, ``http/protobuf``,
    ``http/json``), defaulting to ``grpc``.  Any ``http*`` value selects the
    HTTP/protobuf exporter.
    """
    return (os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc") or "grpc").strip().lower()


def _build_span_exporter() -> Any:
    """Construct an OTLP span exporter, or ``None`` if unavailable."""
    try:
        if _otlp_protocol().startswith("http"):
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
        else:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter,
            )
        return OTLPSpanExporter()
    except Exception:  # pragma: no cover - exporter optional / offline
        logger.debug("OTLP span exporter unavailable; spans not exported")
        return None


def _build_metric_exporter() -> Any:
    """Construct an OTLP metric exporter, or ``None`` if unavailable."""
    try:
        if _otlp_protocol().startswith("http"):
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                OTLPMetricExporter,
            )
        else:
            from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
                OTLPMetricExporter,
            )
        return OTLPMetricExporter()
    except Exception:  # pragma: no cover - exporter optional / offline
        logger.debug("OTLP metric exporter unavailable; metrics not exported")
        return None


# --------------------------------------------------------------------------- #
# Lazy provider setup
# --------------------------------------------------------------------------- #
def _initialise() -> None:
    """Configure the global tracer/meter providers once (best effort)."""
    global _INITIALISED, _TRACER, _METER
    if _INITIALISED:
        return
    _INITIALISED = True

    if not is_enabled():
        return

    try:
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        resource = Resource.create({"service.name": _SERVICE_NAME})

        # Only install our own providers if the application has not already
        # configured one (respects an externally-supplied SDK setup).
        if not isinstance(trace.get_tracer_provider(), TracerProvider):
            tracer_provider = TracerProvider(resource=resource)
            span_exporter = _build_span_exporter()
            if span_exporter is not None:
                tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
            trace.set_tracer_provider(tracer_provider)

        # Mirror the tracer guard: only install our MeterProvider when the
        # application has not already configured one.
        if not isinstance(metrics.get_meter_provider(), MeterProvider):
            metric_exporter = _build_metric_exporter()
            if metric_exporter is not None:
                reader = PeriodicExportingMetricReader(metric_exporter)
                meter_provider = MeterProvider(
                    resource=resource, metric_readers=[reader]
                )
                metrics.set_meter_provider(meter_provider)

        _TRACER = trace.get_tracer(_SERVICE_NAME)
        _METER = metrics.get_meter(_SERVICE_NAME)
    except Exception:  # pragma: no cover - defensive; never break the agent
        logger.warning("OpenTelemetry setup failed; falling back to NoOp", exc_info=True)
        _TRACER = None
        _METER = None


def get_tracer(name: str | None = None) -> Any:
    """Return an OTel tracer, or a NoOp tracer when disabled/unavailable."""
    _initialise()
    if _TRACER is None:
        return _NOOP_TRACER
    try:
        from opentelemetry import trace

        return trace.get_tracer(name or _SERVICE_NAME)
    except Exception:  # pragma: no cover - defensive
        return _NOOP_TRACER


def get_meter(name: str | None = None) -> Any:
    """Return an OTel meter, or a NoOp meter when disabled/unavailable."""
    _initialise()
    if _METER is None:
        return _NOOP_METER
    try:
        from opentelemetry import metrics

        return metrics.get_meter(name or _SERVICE_NAME)
    except Exception:  # pragma: no cover - defensive
        return _NOOP_METER


def _token_counter() -> Any:
    global _TOKEN_COUNTER
    if _TOKEN_COUNTER is not None:
        return _TOKEN_COUNTER
    meter = get_meter(__name__)
    _TOKEN_COUNTER = meter.create_counter(
        "gen_ai.usage.total_tokens",
        unit="{token}",
        description="Total LLM tokens consumed (prompt + completion).",
    )
    return _TOKEN_COUNTER


def record_llm_tokens(count: int, *, model: str | None = None) -> None:
    """Record LLM token usage on the ``gen_ai.usage.total_tokens`` counter.

    This is a parallel channel to :meth:`agent.metrics.Metrics.record_tokens`
    and never affects the JSON metrics output.  It is a no-op unless OTel is
    enabled and available.
    """
    if count <= 0 or not is_enabled():
        return
    attributes = {"gen_ai.request.model": model} if model else None
    try:
        _token_counter().add(count, attributes)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_llm_tokens failed", exc_info=True)



_LLM_USAGE_LOCK = threading.Lock()
_LLM_USAGE: dict[str, int] = {
    "calls": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
}


def _response_usage_field(response: Any, name: str) -> int:
    """Best-effort integer extraction of one ``usage`` field from a response."""
    from collections.abc import Mapping

    usage = getattr(response, "usage", None)
    if usage is None:
        return 0
    value = (
        usage.get(name)
        if isinstance(usage, Mapping)
        else getattr(usage, name, None)
    )
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def record_response_usage(response: Any) -> None:
    """Accumulate process-wide prompt/completion/total token usage.

    Recorded once per LLM response object at the shared call-site choke
    points, so audit output can report honest token consumption without
    depending on OTel being enabled. Responses carrying no ``usage`` data
    (for example MCP sampling results) are skipped — the counters only ever
    reflect usage the provider actually reported.
    """
    prompt = _response_usage_field(response, "prompt_tokens")
    completion = _response_usage_field(response, "completion_tokens")
    total = _response_usage_field(response, "total_tokens")
    if not (prompt or completion or total):
        return
    with _LLM_USAGE_LOCK:
        _LLM_USAGE["calls"] += 1
        _LLM_USAGE["prompt_tokens"] += prompt
        _LLM_USAGE["completion_tokens"] += completion
        _LLM_USAGE["total_tokens"] += total or (prompt + completion)



def _reset_llm_usage() -> None:
    """Reset the accumulator — test isolation helper."""
    with _LLM_USAGE_LOCK:
        for key in _LLM_USAGE:
            _LLM_USAGE[key] = 0


def llm_usage_snapshot() -> dict[str, int] | None:
    """Cumulative process-wide LLM token usage, or ``None`` when unused.

    Token counts only — pricing is deliberately out of scope because model
    prices change; consumers multiply these counts by their provider's
    current rates.
    """
    with _LLM_USAGE_LOCK:
        if _LLM_USAGE["calls"] == 0:
            return None
        return dict(_LLM_USAGE)


def _response_total_tokens(response: Any) -> int:
    """Best-effort ``usage.total_tokens`` extraction from an LLM response."""
    from collections.abc import Mapping

    usage = getattr(response, "usage", None)
    if usage is None:
        return 0
    total = (
        usage.get("total_tokens")
        if isinstance(usage, Mapping)
        else getattr(usage, "total_tokens", None)
    )
    try:
        return int(total or 0)
    except (TypeError, ValueError):
        return 0


def record_response_tokens(response: Any, *, model: str | None = None) -> int:
    """Record ``gen_ai.usage.total_tokens`` for any LLM response.

    Shared by every LLM call site (spec extraction, cross-validation, fix/heal,
    diagnostics) so token/cost/TPM usage is observable across all pipeline
    phases, not just the fix path. Returns the extracted token count.
    """
    total = _response_total_tokens(response)
    record_llm_tokens(total, model=model)
    record_response_usage(response)
    return total


_VERIFY_DURATION_HISTOGRAM: Any = None


def _verify_duration_histogram() -> Any:
    global _VERIFY_DURATION_HISTOGRAM
    if _VERIFY_DURATION_HISTOGRAM is not None:
        return _VERIFY_DURATION_HISTOGRAM
    meter = get_meter(__name__)
    _VERIFY_DURATION_HISTOGRAM = meter.create_histogram(
        "mumei.verify.duration",
        unit="s",
        description="Wall-clock duration of mumei verify subprocess calls.",
    )
    return _VERIFY_DURATION_HISTOGRAM


def record_verify_duration(seconds: float) -> None:
    """Record verify subprocess duration on the ``mumei.verify.duration`` histogram.

    Parallel channel to :attr:`agent.metrics.Metrics.verification_times_seconds`;
    never affects the JSON metrics output.  No-op unless OTel is enabled.
    """
    if seconds <= 0 or not is_enabled():
        return
    try:
        _verify_duration_histogram().record(seconds)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_verify_duration failed", exc_info=True)


# --------------------------------------------------------------------------- #
# P15-5: OTel Metrics instrument helpers (lazy-initialized, NoOp-safe)
# --------------------------------------------------------------------------- #

_FIRST_PASS_GAUGE: Any = None
_Z3_UNKNOWN_COUNTER: Any = None
_DECIDABLE_FRAGMENT_COUNTER: Any = None
_FIX_ATTEMPTS_COUNTER: Any = None
_FIX_SUCCESSES_COUNTER: Any = None
_HARNESS_TOKENS_HIST: Any = None
_HARNESS_SOLVER_HIST: Any = None
_HARNESS_DRIFT_HIST: Any = None
_LEAN_BRIDGE_DURATION_HIST: Any = None
_LEAN_VERIFIED_COUNTER: Any = None
_LEAN_BRIDGE_ERROR_COUNTER: Any = None


def _first_pass_gauge() -> Any:
    global _FIRST_PASS_GAUGE
    if _FIRST_PASS_GAUGE is not None:
        return _FIRST_PASS_GAUGE
    meter = get_meter(__name__)
    _FIRST_PASS_GAUGE = meter.create_histogram(
        "mumei.first_pass.success_rate",
        unit="1",
        description="First-pass verification success rate snapshot.",
    )
    return _FIRST_PASS_GAUGE


def _z3_unknown_counter() -> Any:
    global _Z3_UNKNOWN_COUNTER
    if _Z3_UNKNOWN_COUNTER is not None:
        return _Z3_UNKNOWN_COUNTER
    meter = get_meter(__name__)
    _Z3_UNKNOWN_COUNTER = meter.create_counter(
        "mumei.z3.unknowns",
        unit="{occurrence}",
        description="Count of Z3 unknown outcomes.",
    )
    return _Z3_UNKNOWN_COUNTER


def _decidable_fragment_counter() -> Any:
    global _DECIDABLE_FRAGMENT_COUNTER
    if _DECIDABLE_FRAGMENT_COUNTER is not None:
        return _DECIDABLE_FRAGMENT_COUNTER
    meter = get_meter(__name__)
    _DECIDABLE_FRAGMENT_COUNTER = meter.create_counter(
        "mumei.decidable_fragment.warnings",
        unit="{warning}",
        description="Count of outside-decidable-fragment warnings.",
    )
    return _DECIDABLE_FRAGMENT_COUNTER


def _fix_attempts_counter() -> Any:
    global _FIX_ATTEMPTS_COUNTER
    if _FIX_ATTEMPTS_COUNTER is not None:
        return _FIX_ATTEMPTS_COUNTER
    meter = get_meter(__name__)
    _FIX_ATTEMPTS_COUNTER = meter.create_counter(
        "mumei.fix.attempts",
        unit="{attempt}",
        description="Count of fix/generation attempts.",
    )
    return _FIX_ATTEMPTS_COUNTER


def _fix_successes_counter() -> Any:
    global _FIX_SUCCESSES_COUNTER
    if _FIX_SUCCESSES_COUNTER is not None:
        return _FIX_SUCCESSES_COUNTER
    meter = get_meter(__name__)
    _FIX_SUCCESSES_COUNTER = meter.create_counter(
        "mumei.fix.successes",
        unit="{success}",
        description="Count of successful fixes/generations.",
    )
    return _FIX_SUCCESSES_COUNTER


def _harness_tokens_histogram() -> Any:
    global _HARNESS_TOKENS_HIST
    if _HARNESS_TOKENS_HIST is not None:
        return _HARNESS_TOKENS_HIST
    meter = get_meter(__name__)
    _HARNESS_TOKENS_HIST = meter.create_histogram(
        "mumei.harness.tokens_to_success",
        unit="{token}",
        description="Tokens consumed to reach success in a harness stage.",
    )
    return _HARNESS_TOKENS_HIST


def _harness_solver_histogram() -> Any:
    global _HARNESS_SOLVER_HIST
    if _HARNESS_SOLVER_HIST is not None:
        return _HARNESS_SOLVER_HIST
    meter = get_meter(__name__)
    _HARNESS_SOLVER_HIST = meter.create_histogram(
        "mumei.harness.solver_seconds_to_success",
        unit="s",
        description="Solver wall-clock seconds to success in a harness stage.",
    )
    return _HARNESS_SOLVER_HIST


def _harness_drift_histogram() -> Any:
    global _HARNESS_DRIFT_HIST
    if _HARNESS_DRIFT_HIST is not None:
        return _HARNESS_DRIFT_HIST
    meter = get_meter(__name__)
    _HARNESS_DRIFT_HIST = meter.create_histogram(
        "mumei.harness.spec_drift_score",
        unit="1",
        description="Spec drift score observed in a harness stage.",
    )
    return _HARNESS_DRIFT_HIST


def _lean_bridge_duration_histogram() -> Any:
    global _LEAN_BRIDGE_DURATION_HIST
    if _LEAN_BRIDGE_DURATION_HIST is not None:
        return _LEAN_BRIDGE_DURATION_HIST
    meter = get_meter(__name__)
    _LEAN_BRIDGE_DURATION_HIST = meter.create_histogram(
        "mumei.lean.bridge.duration",
        unit="s",
        description="Wall-clock duration of Lean bridge subprocess calls.",
    )
    return _LEAN_BRIDGE_DURATION_HIST


def _lean_verified_counter() -> Any:
    global _LEAN_VERIFIED_COUNTER
    if _LEAN_VERIFIED_COUNTER is not None:
        return _LEAN_VERIFIED_COUNTER
    meter = get_meter(__name__)
    _LEAN_VERIFIED_COUNTER = meter.create_counter(
        "mumei.lean.verified_count",
        unit="{atom}",
        description="Count of atoms verified by Lean bridge.",
    )
    return _LEAN_VERIFIED_COUNTER


def _lean_bridge_error_counter() -> Any:
    global _LEAN_BRIDGE_ERROR_COUNTER
    if _LEAN_BRIDGE_ERROR_COUNTER is not None:
        return _LEAN_BRIDGE_ERROR_COUNTER
    meter = get_meter(__name__)
    _LEAN_BRIDGE_ERROR_COUNTER = meter.create_counter(
        "mumei.lean.bridge.error_code",
        unit="{error}",
        description="Count of Lean bridge errors by error_code.",
    )
    return _LEAN_BRIDGE_ERROR_COUNTER


def record_first_pass_success_rate(rate: float) -> None:
    """Record a first-pass verification success rate snapshot."""
    if not is_enabled():
        return
    try:
        _first_pass_gauge().record(rate)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_first_pass_success_rate failed", exc_info=True)


def record_z3_unknown(count: int = 1) -> None:
    """Record Z3 unknown outcome(s) on the ``mumei.z3.unknowns`` counter."""
    if count <= 0 or not is_enabled():
        return
    try:
        _z3_unknown_counter().add(count)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_z3_unknown failed", exc_info=True)


def record_decidable_fragment_warning(count: int = 1, tags: list[str] | None = None) -> None:
    """Record outside-decidable-fragment warning(s)."""
    if count <= 0 or not is_enabled():
        return
    try:
        attributes = {"mumei.logic_fragment.tags": ",".join(tags)} if tags else None
        _decidable_fragment_counter().add(count, attributes)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_decidable_fragment_warning failed", exc_info=True)


def record_fix_attempt(violation_type: str | None = None) -> None:
    """Record a fix attempt on the ``mumei.fix.attempts`` counter."""
    if not is_enabled():
        return
    try:
        attributes = {"mumei.violation_type": violation_type} if violation_type else None
        _fix_attempts_counter().add(1, attributes)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_fix_attempt failed", exc_info=True)


def record_fix_success(violation_type: str | None = None) -> None:
    """Record a fix success on the ``mumei.fix.successes`` counter."""
    if not is_enabled():
        return
    try:
        attributes = {"mumei.violation_type": violation_type} if violation_type else None
        _fix_successes_counter().add(1, attributes)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_fix_success failed", exc_info=True)


def record_harness_result(
    tokens_to_success: int,
    solver_seconds_to_success: float,
    spec_drift_score: float,
    attributes: dict[str, str] | None = None,
) -> None:
    """Record harness stage results on the ``mumei.harness.*`` histograms."""
    if not is_enabled():
        return
    try:
        _harness_tokens_histogram().record(tokens_to_success, attributes)
        _harness_solver_histogram().record(solver_seconds_to_success, attributes)
        _harness_drift_histogram().record(spec_drift_score, attributes)
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_harness_result failed", exc_info=True)


def record_lean_bridge_result(
    duration_seconds: float,
    verified_count: int = 0,
    error_code: str | None = None,
) -> None:
    """Record Lean bridge results on ``mumei.lean.*`` instruments."""
    if not is_enabled():
        return
    try:
        if duration_seconds > 0:
            _lean_bridge_duration_histogram().record(duration_seconds)
        if verified_count > 0:
            _lean_verified_counter().add(verified_count)
        if error_code:
            _lean_bridge_error_counter().add(1, {"mumei.lean.error_code": error_code})
    except Exception:  # pragma: no cover - defensive
        logger.debug("record_lean_bridge_result failed", exc_info=True)


@contextmanager
def start_span(
    name: str,
    *,
    context: Any = None,
    **attrs: Any,
) -> Iterator[Any]:
    """Open a generic OTel span named *name* as a child of the current context.

    A thin, NoOp-safe wrapper over ``tracer.start_as_current_span`` used by the
    P15-6 proliferate / NLAE / audit instrumentation.  Keyword *attrs* whose
    value is not ``None`` are attached as span attributes.  When *context* is
    supplied it is used as the parent context (e.g. a context captured with
    :func:`capture_context` and re-attached in a worker thread); otherwise the
    span parents on the current context.

    When OTel is disabled the yielded object is a :class:`_NoOpSpan` and every
    call is swallowed.  Exceptions are recorded on the span but not suppressed.
    """
    tracer = get_tracer(__name__)
    span_attrs = {key: value for key, value in attrs.items() if value is not None}
    try:
        with tracer.start_as_current_span(
            name, context=context, attributes=span_attrs,
        ) as span:
            yield span
    except Exception as exc:
        try:
            span.record_exception(exc)  # type: ignore[possibly-undefined]
        except Exception:
            pass
        raise


def set_span_attributes(span: Any, attributes: dict[str, Any]) -> None:
    """Set several attributes on *span*, dropping ``None`` values.

    Safe to call unconditionally: works on the real OTel span and on
    :class:`_NoOpSpan`, and never raises.
    """
    if span is None:
        return
    try:
        clean = {key: value for key, value in attributes.items() if value is not None}
        if clean:
            span.set_attributes(clean)
    except Exception:  # pragma: no cover - defensive
        logger.debug("set_span_attributes failed", exc_info=True)


def span_trace_id(span: Any) -> str | None:
    """Return the 32-hex-char W3C trace ID of *span*, or ``None``.

    Used by the NLAE pipeline to surface the distributed-trace root ID on
    ``NLAEResult.trace_id`` so a caller can follow the trace back through the
    ``mcp.tool.run_nlae_pipeline`` entry span.  Returns ``None`` when OTel is
    disabled, when *span* is a NoOp, or when no valid context is available.
    """
    if span is None or not is_enabled():
        return None
    try:
        ctx = span.get_span_context()
        trace_id = getattr(ctx, "trace_id", 0) if ctx is not None else 0
        if not trace_id:
            return None
        return format(trace_id, "032x")
    except Exception:  # pragma: no cover - defensive
        logger.debug("span_trace_id failed", exc_info=True)
        return None


def capture_context() -> Any:
    """Capture the current OTel context for hand-off to a worker thread.

    Returns ``None`` when OTel is disabled/unavailable.  The result is meant to
    be passed to :func:`use_context` inside a ``ThreadPoolExecutor`` worker so
    spans opened there parent onto the submitting thread's span.
    """
    if not is_enabled():
        return None
    try:
        from opentelemetry import context as _otel_context

        return _otel_context.get_current()
    except Exception:  # pragma: no cover - defensive
        logger.debug("capture_context failed", exc_info=True)
        return None


@contextmanager
def use_context(context: Any) -> Iterator[None]:
    """Attach a *context* captured by :func:`capture_context` for the block.

    A NoOp when *context* is ``None`` or OTel is disabled.  Detaches the context
    on exit.  Intended for worker threads so their spans connect to the parent
    trace captured on the submitting thread.
    """
    if context is None or not is_enabled():
        yield
        return
    try:
        from opentelemetry import context as _otel_context

        token = _otel_context.attach(context)
    except Exception:  # pragma: no cover - defensive
        logger.debug("use_context attach failed", exc_info=True)
        yield
        return
    try:
        yield
    finally:
        try:
            _otel_context.detach(token)
        except Exception:  # pragma: no cover - defensive
            logger.debug("use_context detach failed", exc_info=True)


@contextmanager
def start_loop_span(
    loop_type: str,
    *,
    max_retries: int | None = None,
    strategy: str | None = None,
    **extra_attrs: Any,
) -> Iterator[Any]:
    """Context manager that opens a ``mumei.loop.<loop_type>`` root span.

    Yields the span so callers can set finalisation attributes
    (``mumei.loop.final_success``, ``mumei.loop.stop_reason``, etc.)
    at loop exit.  When OTel is disabled the yielded object is a
    :class:`_NoOpSpan` — all attribute / event calls are silently
    swallowed.

    Exceptions are recorded on the span but **not** suppressed.
    """
    tracer = get_tracer(__name__)
    attrs: dict[str, Any] = {"mumei.loop.type": loop_type}
    if max_retries is not None:
        attrs["mumei.loop.max_retries"] = max_retries
    if strategy is not None:
        attrs["mumei.strategy"] = strategy
    attrs.update(extra_attrs)
    try:
        with tracer.start_as_current_span(
            f"mumei.loop.{loop_type}", attributes=attrs,
        ) as span:
            yield span
    except Exception as exc:
        # The real OTel SDK records the exception automatically when
        # ``record_exception=True`` (the default), but we want to be
        # safe in NoOp mode too.
        try:
            span.record_exception(exc)  # type: ignore[possibly-undefined]
        except Exception:
            pass
        raise


def add_thought_event(action: str, attributes: dict[str, Any] | None = None) -> None:
    """Emit an OTel span event on the current span for a ThoughtProcess step.

    Safe to call unconditionally — returns immediately when OTel is disabled
    or unavailable and never raises.
    """
    if not is_enabled():
        return
    try:
        from opentelemetry import trace as _trace

        span = _trace.get_current_span()
        if span is not None and span.is_recording():
            safe_attrs: dict[str, Any] | None = None
            if attributes:
                safe_attrs = {
                    k: v for k, v in attributes.items() if v is not None
                }
            span.add_event(action, attributes=safe_attrs)
    except Exception:  # pragma: no cover - defensive
        logger.debug("add_thought_event failed", exc_info=True)


def inject_trace_context(carrier: dict[str, Any]) -> dict[str, Any]:
    """Inject W3C trace context (``traceparent``/``tracestate``) into *carrier*.

    Returns *carrier* unchanged when OTel is disabled/unavailable so callers can
    always use the result directly.
    """
    if not is_enabled():
        return carrier
    try:
        from opentelemetry.propagate import inject

        inject(carrier)
    except Exception:  # pragma: no cover - defensive
        logger.debug("trace context injection failed", exc_info=True)
    return carrier


def current_traceparent() -> str | None:
    """Return the current W3C ``traceparent`` header value, or ``None``.

    Intended for subprocess env-var injection: the caller passes the result as
    ``TRACEPARENT`` in the child process's environment so the Rust ``mumei``
    binary can continue the same distributed trace.

    Returns ``None`` when OTel is disabled, unavailable, or when no active span
    context exists.
    """
    if not is_enabled():
        return None
    try:
        carrier: dict[str, Any] = {}
        inject_trace_context(carrier)
        return carrier.get("traceparent")  # type: ignore[return-value]
    except Exception:  # pragma: no cover - defensive
        logger.debug("current_traceparent failed", exc_info=True)
        return None


def extract_trace_context(carrier: dict[str, Any] | None) -> Any:
    """Extract a W3C trace context from *carrier* and return an OTel Context.

    The inverse of :func:`inject_trace_context`: given a mapping that may hold a
    W3C ``traceparent`` / ``tracestate`` (e.g. an incoming MCP request's
    ``_meta``), return the OTel :class:`~opentelemetry.context.Context` extracted
    from it so a span can be started as a child of the caller's trace.

    Returns ``None`` (no parent context) when OTel is disabled/unavailable, when
    *carrier* is empty, or when extraction fails.  Callers pass the result
    straight through to ``start_as_current_span(context=...)`` — a ``None``
    context makes the span behave as a fresh root, preserving backward
    compatibility.
    """
    if not carrier or not is_enabled():
        return None
    try:
        from opentelemetry.propagate import extract

        return extract(carrier)
    except Exception:  # pragma: no cover - defensive
        logger.debug("trace context extraction failed", exc_info=True)
        return None


@contextmanager
def start_tool_span(
    tool_name: str,
    *,
    carrier: dict[str, Any] | None = None,
    **attrs: Any,
) -> Iterator[Any]:
    """Open an ``mcp.tool.<tool_name>`` entry span for an MCP tool handler.

    Extracts any W3C trace context from *carrier* (typically an incoming MCP
    request's ``_meta``) and starts the span as a child of that context so an
    external MCP client's trace connects through this tool into the inner
    generate / heal / verify spans.  When no context can be extracted the span
    behaves as a fresh root (backward compatible).

    ``mcp.tool.name`` is always set; any keyword *attrs* whose value is not
    ``None`` are attached as additional span attributes.  When OTel is disabled
    the yielded object is a :class:`_NoOpSpan` and every call is swallowed.

    Exceptions are recorded on the span but **not** suppressed.
    """
    tracer = get_tracer(__name__)
    span_attrs: dict[str, Any] = {"mcp.tool.name": tool_name}
    for key, value in attrs.items():
        if value is not None:
            span_attrs[key] = value
    parent = extract_trace_context(carrier)
    try:
        with tracer.start_as_current_span(
            f"mcp.tool.{tool_name}", context=parent, attributes=span_attrs,
        ) as span:
            yield span
    except Exception as exc:
        try:
            span.record_exception(exc)  # type: ignore[possibly-undefined]
        except Exception:
            pass
        raise

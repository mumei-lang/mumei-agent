"""LLM and Mumei CLI configuration."""
import functools
import math
import os
from dataclasses import dataclass, field
from typing import ClassVar
from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()


_AGENT_PRESETS: dict[str, dict[str, str]] = {
    "ci-strict": {
        "CONTROLS_GATE": "require",
        "ENABLE_CHARTER_GUARD": "true",
        "ENABLE_EROSION_GUARD": "true",
        "ENABLE_LEAN_AI_PROOF": "false",
        "ENABLE_SELF_CORRECTION": "false",
        "ENABLE_NLAE_MULTI_AGENT": "false",
        "ENABLE_LATENT_DEBUG": "false",
        "ENABLE_DENSE_PROPERTIES": "false",
        "ENABLE_LATENT_PROTOCOL": "false",
    },
    "experimental": {
        "ENABLE_LATENT_DEBUG": "true",
        "ENABLE_DENSE_PROPERTIES": "true",
        "ENABLE_LATENT_PROTOCOL": "true",
        "ENABLE_NLAE_MULTI_AGENT": "true",
        "ENABLE_SELF_CORRECTION": "true",
        "ENABLE_LEAN_AI_PROOF": "true",
    },
}


def _preset_value(name: str) -> str | None:
    preset = os.getenv("MUMEI_AGENT_PRESET")
    if not preset:
        return None
    return _AGENT_PRESETS.get(preset, {}).get(name)


def _env_bool(name: str, default: bool = False) -> bool:
    """Parse common environment boolean values."""
    raw = os.getenv(name)
    if raw is None:
        raw = _preset_value(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"true", "1", "yes", "on"}


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is not None:
        return raw
    preset = _preset_value(name)
    return preset if preset is not None else default


def _env_temperature() -> float | None:
    raw = os.getenv("LLM_TEMPERATURE")
    if raw is None or not raw.strip():
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"invalid LLM_TEMPERATURE {raw!r}; expected a number such as 0") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid LLM_TEMPERATURE {raw!r}; expected a finite number >= 0")
    return value


def _default_request_param(client: OpenAI, name: str, value: object) -> None:
    """Send ``name=value`` on every chat completion from ``client`` unless the
    call site passes its own value."""
    completions = client.chat.completions
    create = completions.create

    @functools.wraps(create)
    def create_with_default(*args, **kwargs):
        kwargs.setdefault(name, value)
        return create(*args, **kwargs)

    completions.create = create_with_default


def _capture_llm_provenance(
    client: OpenAI,
    *,
    automatic_recorder: object | None = None,
) -> None:
    """Capture final response/error provenance for every chat completion.

    This wrapper reads only the request ``model`` kwarg, provider metadata on
    the returned object or exception, and the two allowlisted request-ID
    response-header names. It never inspects messages, response content,
    headers as a whole, authorization material, or error bodies.
    """
    from agent.llm_provenance import (
        _clear_response_headers,
        _consume_response_headers,
        _note_response_headers,
        default_recorder,
        llm_provenance_capture_active,
        record_openai_error,
        record_openai_response,
    )

    def should_record() -> bool:
        if automatic_recorder is None:
            return True
        return (
            llm_provenance_capture_active()
            and default_recorder() is automatic_recorder
        )

    http_client = getattr(client, "_client", None)
    event_hooks = getattr(http_client, "event_hooks", None)
    response_hooks = event_hooks.get("response") if isinstance(event_hooks, dict) else None
    if isinstance(response_hooks, list) and not any(
        getattr(hook, "_mumei_llm_provenance_hook", False) for hook in response_hooks
    ):
        def response_hook(response):
            try:
                headers = getattr(response, "headers", None)
            except Exception:
                headers = None
            _note_response_headers(headers)

        response_hook._mumei_llm_provenance_hook = True
        response_hooks.append(response_hook)

    completions = client.chat.completions
    create = completions.create

    def uses_raw_response_control_header(kwargs) -> bool:
        extra_headers = kwargs.get("extra_headers")
        if extra_headers is None:
            return False
        try:
            return any(str(key).lower() == "x-stainless-raw-response" for key in extra_headers)
        except Exception:
            return False

    @functools.wraps(create)
    def create_with_provenance(*args, **kwargs):
        model = kwargs.get("model")
        in_capture_path = not uses_raw_response_control_header(kwargs)
        _clear_response_headers()
        try:
            response = create(*args, **kwargs)
        except Exception as exc:
            _consume_response_headers()
            if in_capture_path and should_record():
                record_openai_error(exc, model=model)
            raise
        response_headers = _consume_response_headers()
        # Streaming responses are chunked objects rather than one final chat
        # completion response. This minimum slice does not manufacture null-ID
        # success rows for them; current agent call sites are non-streaming.
        if in_capture_path and kwargs.get("stream") is not True and should_record():
            record_openai_response(response, model=model, response_headers=response_headers)
        return response

    completions.create = create_with_provenance


_CONTROLS_GATE_MODES = {"off", "warn", "require"}


def _default_core_axiom_path() -> str:
    """Default search path for ``std/core.mm`` (Phase 2-B).

    Honors the ``CORE_AXIOM_PATH`` env var first, then falls back to a
    sibling ``../mumei/std/core.mm`` (the typical layout when the
    mumei-agent and mumei repos are cloned side-by-side).  If neither
    is available, returns the logical path ``std/core.mm`` so callers
    that probe existence will silently skip injection.
    """
    env = os.getenv("CORE_AXIOM_PATH", "").strip()
    if env:
        return env
    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except OSError:
        return "std/core.mm"
    # agent/config.py -> <repo_root>/agent/config.py
    repo_root = os.path.abspath(os.path.join(here, os.pardir))
    candidate = os.path.abspath(
        os.path.join(repo_root, os.pardir, "mumei", "std", "core.mm"),
    )
    if os.path.exists(candidate):
        return candidate
    return "std/core.mm"


@dataclass
class AgentConfig:
    """Configuration for the Mumei agent."""
    api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", os.getenv("OPENAI_API_KEY", "")))
    base_url: str | None = field(default_factory=lambda: os.getenv("LLM_BASE_URL", None))
    model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "gpt-4o"))
    mumei_bin: str = field(default_factory=lambda: os.getenv("MUMEI_BIN", "mumei"))
    max_retries: int = field(default_factory=lambda: int(os.getenv("LLM_MAX_RETRIES", "5")))
    max_context_tokens: int = field(
        default_factory=lambda: int(os.getenv("MAX_CONTEXT_TOKENS", "16000"))
    )
    llm_max_tokens: int | None = field(
        default_factory=lambda: int(os.getenv("LLM_MAX_TOKENS", "0")) or None
    )
    # Unset keeps the provider's default sampling; reproducible measurement
    # rounds pin it (e.g. LLM_TEMPERATURE=0).
    llm_temperature: float | None = field(default_factory=_env_temperature)
    prompt_report_truncate_chars: int = field(
        default_factory=lambda: int(os.getenv("PROMPT_REPORT_TRUNCATE_CHARS", "4000"))
    )
    strategy: str = field(default_factory=lambda: os.getenv("AGENT_STRATEGY", "single"))
    visualizer_sync: bool = field(default_factory=lambda: _env_bool("ENABLE_VISUALIZER_SYNC"))
    use_mcp_sampling: bool = field(default_factory=lambda: _env_bool("USE_MCP_SAMPLING"))
    enable_charter_guard: bool = field(
        default_factory=lambda: _env_bool("ENABLE_CHARTER_GUARD", True)
    )
    enable_erosion_guard: bool = field(
        default_factory=lambda: _env_bool("ENABLE_EROSION_GUARD", True)
    )
    charter_lock_path: str | None = field(
        default_factory=lambda: os.getenv("CHARTER_LOCK_PATH") or None
    )

    # Phase 12 — NLAE-inspired features.  Latent debugging and dense
    # property generation are opt-in because they add extra agent work.
    enable_latent_debug: bool = field(default_factory=lambda: _env_bool("ENABLE_LATENT_DEBUG"))
    enable_dense_properties: bool = field(default_factory=lambda: _env_bool("ENABLE_DENSE_PROPERTIES"))
    enable_latent_protocol: bool = field(default_factory=lambda: _env_bool("ENABLE_LATENT_PROTOCOL"))
    enable_nlae_multi_agent: bool = field(
        default_factory=lambda: _env_bool("ENABLE_NLAE_MULTI_AGENT")
    )
    nlae_multi_agent_max_rounds: int = field(
        default_factory=lambda: int(os.getenv("NLAE_MULTI_AGENT_MAX_ROUNDS", "2"))
    )
    enable_code_to_spec: bool = field(default_factory=lambda: _env_bool("ENABLE_CODE_TO_SPEC", True))
    enable_nullable_dereference_detection: bool = field(
        default_factory=lambda: _env_bool("ENABLE_NULLABLE_DEREFERENCE_DETECTION")
    )
    enable_generation_health_check: bool = field(
        default_factory=lambda: _env_bool("ENABLE_GENERATION_HEALTH_CHECK", True)
    )
    enable_spec_code_mapping: bool = field(default_factory=lambda: _env_bool("ENABLE_SPEC_CODE_MAPPING", True))
    enable_ambiguity_detection: bool = field(
        default_factory=lambda: _env_bool("ENABLE_AMBIGUITY_DETECTION", True)
    )
    enable_intent_tracking: bool = field(
        default_factory=lambda: _env_bool("ENABLE_INTENT_TRACKING", True)
    )
    enable_contract_isolation: bool = field(
        default_factory=lambda: _env_bool("ENABLE_CONTRACT_ISOLATION", True)
    )
    enable_cegis_loop: bool = field(default_factory=lambda: _env_bool("ENABLE_CEGIS_LOOP", True))
    cegis_max_iterations: int = field(
        default_factory=lambda: int(os.getenv("CEGIS_MAX_ITERATIONS", "10"))
    )
    cegis_escalate_to_lean: bool = field(
        default_factory=lambda: _env_bool("CEGIS_ESCALATE_TO_LEAN", True)
    )
    contract_manifest_path: str | None = field(
        default_factory=lambda: os.getenv("CONTRACT_MANIFEST_PATH") or None
    )
    intent_drift_threshold: float = field(
        default_factory=lambda: float(os.getenv("INTENT_DRIFT_THRESHOLD", "0.7"))
    )
    enable_self_correction: bool = field(default_factory=lambda: _env_bool("ENABLE_SELF_CORRECTION"))
    self_correction_max_attempts: int = field(
        default_factory=lambda: int(os.getenv("SELF_CORRECTION_MAX_ATTEMPTS", "10"))
    )
    self_correction_convergence_threshold: int = field(
        default_factory=lambda: int(os.getenv("SELF_CORRECTION_CONVERGENCE_THRESHOLD", "2"))
    )
    self_correction_max_tokens: int = field(
        default_factory=lambda: int(os.getenv("SELF_CORRECTION_MAX_TOKENS", "10000"))
    )

    # Phase 2-B — std/core.mm core axiom injection for std/ module generation.
    core_axiom_path: str = field(default_factory=_default_core_axiom_path)
    inject_core_axioms: bool = field(
        default_factory=lambda: os.getenv("INJECT_CORE_AXIOMS", "true").lower()
        not in {"false", "0", "no", "off"}
    )

    # Task 2-C — optional path to a ``mumei-lang/mumei-lean`` checkout
    # that ``agent.lean_bridge`` can shell out to when proliferate is
    # invoked with ``--enable-lean-fallback``.  ``None`` (the default)
    # disables the fallback so existing pipelines stay byte-identical.
    mumei_lean_repo: str | None = field(
        default_factory=lambda: os.getenv("MUMEI_LEAN_REPO") or None
    )

    # Task 2-D — opt-in AI (LLM) Lean proof generation for residual
    # ``unknown`` atoms.  Off by default; also forced off when no LLM key
    # is configured or ``CI_FIXTURE_MODE`` is set so fixture runs stay
    # deterministic (known-witness-only behaviour).
    enable_lean_ai_proof: bool = field(
        default_factory=lambda: _env_bool("ENABLE_LEAN_AI_PROOF")
    )
    lean_ai_proof_max_attempts: int = field(
        default_factory=lambda: int(os.getenv("LEAN_AI_PROOF_MAX_ATTEMPTS", "3"))
    )
    lean_ai_proof_evidence_dir: str | None = field(
        default_factory=lambda: os.getenv("LEAN_AI_PROOF_EVIDENCE_DIR") or None
    )
    ci_fixture_mode: bool = field(default_factory=lambda: _env_bool("CI_FIXTURE_MODE"))

    # Dogfood follow-up — spec extraction is the dominant audit cost on
    # CPU-only LLM runs, so a content-addressed result cache lets re-runs and
    # partial resumes skip unchanged files.  Off unless a directory is set.
    spec_cache_dir: str | None = field(
        default_factory=lambda: os.getenv("MUMEI_SPEC_CACHE_DIR") or None
    )

    # Named LLM deployment presets so dogfood/audit runs can switch between a
    # small CPU model and a stronger GPU-hosted model without editing .env.
    # LLM_MODEL/LLM_BASE_URL/LLM_MAX_TOKENS always win over the profile.
    llm_profile: str | None = field(
        default_factory=lambda: os.getenv("MUMEI_LLM_PROFILE") or None
    )
    agent_preset: str | None = field(
        init=False,
        default_factory=lambda: os.getenv("MUMEI_AGENT_PRESET") or None
    )
    spec_split_chars: int = field(
        default_factory=lambda: int(os.getenv("MUMEI_SPEC_SPLIT_CHARS", "0"))
    )
    controls_gate: str = field(default_factory=lambda: _env_str("CONTROLS_GATE", "warn"))

    # Opt-in in-process capture of final OpenAI-compatible response/request
    # identifiers. Appended at the end so existing positional construction is
    # unchanged. Disabled by default because the identifiers are
    # provider-correlatable operational metadata and long-running MCP servers
    # do not need an unbounded in-memory event buffer.
    llm_provenance_capture: bool = False

    def lean_ai_proof_active(self) -> bool:
        """True only when AI Lean proof generation may actually run."""
        return bool(
            self.enable_lean_ai_proof
            and self.api_key
            and not self.ci_fixture_mode
        )

    _LLM_PROFILES: ClassVar[dict[str, dict[str, str | int]]] = {
        # CPU-only Ollama tier used by the dogfooding audits.
        "local-small": {"model": "qwen2.5-coder:1.5b-2k", "llm_max_tokens": 2048},
        # GPU tier: stronger extraction quality for files the small model
        # reduces to trivial specs.
        "local-large": {"model": "qwen2.5-coder:7b", "llm_max_tokens": 4096},
    }

    def __post_init__(self):
        # API key validation is deferred to create_client() so that
        # subcommands that never use the LLM (e.g. ``python -m agent
        # health``) can construct AgentConfig without requiring a key.
        if self.agent_preset is not None and self.agent_preset not in _AGENT_PRESETS:
            raise ValueError(
                f"unknown MUMEI_AGENT_PRESET {self.agent_preset!r}; "
                f"choose from {sorted(_AGENT_PRESETS)}"
            )
        if self.controls_gate not in _CONTROLS_GATE_MODES:
            raise ValueError(
                f"invalid CONTROLS_GATE {self.controls_gate!r}; "
                "choose from off, warn, require"
            )
        if self.llm_profile:
            preset = self._LLM_PROFILES.get(self.llm_profile)
            if preset is None:
                raise ValueError(
                    f"unknown MUMEI_LLM_PROFILE {self.llm_profile!r}; "
                    f"choose from {sorted(self._LLM_PROFILES)}"
                )
            if "LLM_MODEL" not in os.environ:
                self.model = str(preset["model"])
            if "LLM_MAX_TOKENS" not in os.environ:
                self.llm_max_tokens = int(preset["llm_max_tokens"])

    def create_client(self) -> OpenAI:
        """Create an OpenAI-compatible client.

        Raises
        ------
        ValueError
            If ``api_key`` is empty (LLM_API_KEY / OPENAI_API_KEY not set).
        """
        if not self.api_key:
            raise ValueError(
                "LLM_API_KEY (or OPENAI_API_KEY) is not set. "
                "Please check your .env file or environment variables."
            )
        # Wire the configured retry cap into the SDK so 429 (rate limit) and
        # transient 5xx responses are retried with the SDK's native
        # exponential backoff that honors the ``Retry-After`` header, instead
        # of the SDK default (2) and instead of a single 429 silently dropping
        # a file's verification.
        kwargs: dict = {"api_key": self.api_key, "max_retries": self.max_retries}
        if self.base_url:
            kwargs["base_url"] = self.base_url
        client = OpenAI(**kwargs)
        if self.llm_temperature is not None:
            _default_request_param(client, "temperature", self.llm_temperature)
        from agent.llm_provenance import default_recorder, llm_provenance_capture_active

        if self.llm_provenance_capture:
            _capture_llm_provenance(client)
        elif llm_provenance_capture_active():
            _capture_llm_provenance(client, automatic_recorder=default_recorder())
        return client

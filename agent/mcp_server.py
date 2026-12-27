"""mumei-agent MCP server (P10).

Exposes mumei-agent's autonomous capabilities (forge / heal / health /
propose / log / status) as `Model Context Protocol`_ tools so external
AI agents (Claude Code, Devin, Codex, etc.) can drive the same forge
loop that ``python -m agent ...`` exposes on the CLI.

The server is a thin wrapper around the existing modules:

- :mod:`agent.forge` — :class:`agent.forge.MumeiForge` for ``forge_task``.
- :mod:`agent.self_healing` / :mod:`agent.strategies.fix_strategy` for
  ``heal_file``.
- :mod:`agent.std_health` for ``measure_std_health``.
- :mod:`agent.proliferate` (which re-exports :mod:`agent.gap_rules` /
  optionally delegates to mumei's MCP server) for
  ``propose_forge_tasks``.
- :class:`agent.mumei_client.MumeiClient` for any subprocess work.

Running the server::

    python -m agent mcp-server

.. _Model Context Protocol: https://modelcontextprotocol.io/
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from pydantic import StrictInt

from agent import telemetry
from agent.cross_spec_artifacts import (
    SESSION_VIOLATION_CONTRADICTION_TYPE,
    artifact_mapping_divergences,
    session_analysis_skips,
    session_protocol_missing_constraints,
    session_protocol_violations,
)
from agent.failure_triage import triage_stop_reason, triage_summary
from agent.llm_provider import (
    _client_supports_basic_sampling,
    _client_supports_sampling_tools,
    _field_value,
    _sampling_era_closed,
    llm_provider_error_detail,
    openai_client_adapter,
)
from agent.nlae_pipeline import NLAEPipeline
from agent.prompts.spec_guide import SPEC_GUIDE_DECIDABLE_FRAGMENT
from agent.target_signature import SignatureMismatchError, parse_target_signature
from agent.unknown_triage import (
    attach_unknown_triage,
    contradiction_override,
    enrich_verification_result,
)

logger = logging.getLogger(__name__)

mcp = MCPServer("Mumei-Agent")
_active_human_review_tracker = None

from agent.mcp_server_helpers import (
    _carrier_from_ctx,
    _err,
    _existing_path_arg,
    _env_bool,
    _json_object_arg,
    _llm_client_for_context,
    _llm_provider_for_context,
    _ok,
    _ok_dataclass,
    _parse_error_report,
    _parse_spec_files,
    _resolve_repo,
    _sampling_enabled,
)


def _check_heal_edit(path: Path, healed: str, config: Any, mumei: Any) -> str | None:
    from agent.erosion_guard import apply_checked_edit

    return apply_checked_edit(path, healed, mumei, erosion_enabled=config.enable_erosion_guard)


def _heal_single_file(
    code_file: Path,
    *,
    error_report: str = "",
    config: Any | None = None,
    client: Any | None = None,
    mumei: Any | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Heal one on-disk ``.mm`` file and overwrite it with the candidate fix."""
    try:
        from agent.config import AgentConfig
        from agent.mumei_client import create_mumei_client
        from agent.strategies import fix_strategy
    except Exception as exc:  # pragma: no cover - defensive
        return {"file": str(code_file), "success": False, "attempts": 0, "error": str(exc)}

    try:
        config = config or AgentConfig()
        client = client or _llm_client_for_context(config, ctx)
        mumei = mumei or create_mumei_client(config.mumei_bin)
    except Exception as exc:
        return {
            "file": str(code_file),
            "success": False,
            "attempts": 0,
            "error": f"AgentConfig is unavailable: {exc}",
            "hint": "set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        }

    try:
        source_code = code_file.read_text(encoding="utf-8")
    except OSError as exc:
        return {"file": str(code_file), "success": False, "attempts": 0, "error": str(exc)}

    report_data, error_log = _parse_error_report(error_report)
    if not error_report:
        try:
            verify = mumei.verify(str(code_file))
        except Exception as exc:
            verify = {"success": False, "stdout": "", "stderr": str(exc), "report": {}}
        verify = enrich_verification_result(verify, source_code)
        report_data = verify.get("report") or {}
        error_log = verify.get("stderr") or verify.get("stdout") or ""
        if verify.get("success"):
            return {
                "file": str(code_file),
                "success": True,
                "attempts": 0,
                "note": "source already verifies; no heal needed",
            }

    report_data = attach_unknown_triage(report_data, source_code)
    summary = triage_summary(report_data)
    if triage_stop_reason(summary):
        return {"file": str(code_file), "success": False, "attempts": 0, **summary}
    contradiction = contradiction_override(report_data)
    if contradiction is not None:
        return {
            "file": str(code_file),
            "success": False,
            "attempts": 0,
            "error": contradiction["reason"],
            "failure_type": "spec_contradiction",
            "spec_failure": contradiction["spec_failure"],
            "manual_review_required": contradiction["manual_review_required"],
        }

    try:
        healed = fix_strategy.get_fix(
            client=client,
            model=config.model,
            source_code=source_code,
            error_log=error_log or "",
            report_data=report_data,
            strategy=getattr(config, "strategy", "single"),
            mumei_client=mumei,
            source_path=str(code_file),
        )
    except Exception as exc:
        return {"file": str(code_file), "success": False, "attempts": 1, "error": str(exc)}

    if not healed:
        return {
            "file": str(code_file),
            "success": False,
            "attempts": 1,
            "error": "fix strategy returned an empty candidate",
            "manual_review_required": report_data.get("manual_review_required"),
            **summary,
        }

    try:
        error = _check_heal_edit(code_file, healed, config, mumei)
    except OSError:
        error = "unable to check or write repair"
    if error:
        return {"file": str(code_file), "success": False, "attempts": 1, "error": error}

    return {
        "file": str(code_file),
        "success": True,
        "attempts": 1,
        "healed_code": healed,
        **summary,
    }

def _heal_directory(
    code_dir: Path,
    error_report: str = "",
    ctx: Context | None = None,
) -> str:
    try:
        from agent.config import AgentConfig
        from agent.mumei_client import create_mumei_client
        from agent.strategies.fix_strategy import (
            _aggregate_heal_results,
            build_dependency_graph,
            topological_sort_files,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    mm_files = sorted(code_dir.rglob("*.mm"))
    if not mm_files:
        return _err(f"no .mm files found under {code_dir}")

    import warnings

    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        graph = build_dependency_graph(mm_files)
        ordered_files = topological_sort_files(graph)

    if captured:
        warnings_payload = [str(item.message) for item in captured]
        results = [
            {
                "file": str(path),
                "success": False,
                "attempts": 0,
                "error": "cyclic dependency requires manual review",
                "manual_review_required": {
                    "reason": "cyclic_dependency",
                    "warnings": warnings_payload,
                },
            }
            for path in ordered_files
        ]
        payload = _aggregate_heal_results(results)
        payload["ordered_files"] = [str(path) for path in ordered_files]
        payload["warnings"] = warnings_payload
        payload["manual_review_required"] = {
            "reason": "cyclic_dependency",
            "warnings": warnings_payload,
        }
        return _ok(payload)

    try:
        config = AgentConfig()
        client = _llm_client_for_context(config, ctx)
        mumei = create_mumei_client(config.mumei_bin)
    except Exception as exc:
        return _err(
            f"AgentConfig is unavailable: {exc}",
            hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        )

    tracer = telemetry.get_tracer(__name__)
    results = []
    for path in ordered_files:
        with tracer.start_as_current_span(
            "mcp.tool.heal_file.file",
            attributes={"mcp.tool.name": "heal_file", "mumei.heal.file": str(path)},
        ):
            results.append(
                _heal_single_file(
                    path,
                    error_report=error_report,
                    config=config,
                    client=client,
                    mumei=mumei,
                    ctx=ctx,
                )
            )
    payload = _aggregate_heal_results(results)
    payload["ordered_files"] = [str(path) for path in ordered_files]
    return _ok(payload)

_SPEC_GUIDELINES: dict[str, Any] = {
    "summary": "Prefer the Z3-stable decidable fragment before escalating to Lean.",
    "fragment_catalog": [
        {
            "name": "linear_arithmetic",
            "recommended": [
                "i64/Nat refinements with addition, subtraction, comparisons, and constant multiplication",
                "explicit finite bounds for overflow-prone arithmetic",
            ],
            "lean_escalation_candidates": [
                "variable * variable",
                "symbolic division or modulo",
                "exponentiation or recursive arithmetic invariants",
            ],
        },
        {
            "name": "array_and_sequence_access",
            "recommended": [
                "require 0 <= i and i < len(a) before a[i]",
                "single-index reads/writes and length-preserving updates",
            ],
            "lean_escalation_candidates": [
                "multi-index relational updates",
                "unbounded quantified array triggers",
            ],
        },
        {
            "name": "quantifiers",
            "recommended": [
                "forall over bounded ranges or finite collections",
                "exists with a constructible witness exposed in the spec",
            ],
            "lean_escalation_candidates": [
                "forall/exists alternation",
                "nested quantifiers or array-trigger-heavy bodies",
            ],
        },
        {
            "name": "effects_and_temporal_state",
            "recommended": [
                "finite state machines with explicit transitions",
                "explicit pre/post effect states for temporal protocols",
            ],
            "lean_escalation_candidates": [
                "recursive or unbounded temporal invariants",
                "large protocol products without decomposition",
            ],
        },
    ],
    "warning": {
        "code": "outside_decidable_fragment",
        "response": "simplify the spec, add explicit bounds/witnesses, or route the obligation to Lean",
    },
    "metric_refresh": {
        "source": "P8-C metrics",
        "fields": [
            "new_spec_attempts",
            "outside_decidable_fragment_warnings",
            "z3_unknowns",
            "first_pass_verification_success_rate",
            "by_logic_fragment",
        ],
        "cadence": "quarterly",
    },
}

@mcp.tool()
def get_spec_guide_summary() -> str:
    """Return the agent-facing decidable-fragment guideline summary."""
    return _ok({"summary": SPEC_GUIDE_DECIDABLE_FRAGMENT})

@mcp.tool()
def get_spec_guidelines() -> str:
    """Return agent-facing guidance for proof-friendly Mumei specifications."""
    return _ok({"guidelines": _SPEC_GUIDELINES})


@mcp.tool()
def triage_unknown(report_json: str, spec_text: str = "") -> str:
    """Classify solver ``unknown`` evidence into semantic triage vocabulary.

    Args:
        report_json: JSON object string containing a ``mumei verify`` report.
        spec_text: Optional Mumei source/specification text used only as
            classifier input. The output contains stable category labels and
            never echoes this text.

    Returns:
        JSON with ``triage`` (``mumei-agent.unknown-triage/v1``) when solver
        unknown evidence exists. The artifact is routing evidence only and is
        never proof, approval, or a finite-execution/exit-code promotion.
    """
    try:
        from agent.unknown_triage import classify_unknown, validate_triage_artifact
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import unknown triage module: {exc}")
    report, error = _json_object_arg(report_json, "report_json")
    if error:
        return _err(error)
    triage = classify_unknown(report, spec_text)
    if triage is None:
        return _err("report_json does not contain solver unknown/timeout/resource-limit evidence")
    problems = validate_triage_artifact(triage)
    if problems:
        return _err("internal triage artifact validation failed", problems=problems)
    return _ok({"triage": triage})


@mcp.tool()
def get_canonical_contract_input_interface() -> str:
    """Return the future canonical-contract consumer interface description.

    The interface is documentation/schema for the mumei core inspection
    output mumei-agent will consume in a later semantic-review slice. It is
    not an approval channel and does not make the agent a proof approver.
    """
    try:
        from agent.unknown_triage import canonical_contract_input_interface as interface
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import canonical contract interface: {exc}")
    return _ok({"interface": interface()})


@mcp.tool()
def forge_task(
    task_json: str,
    mumei_repo: str,
    dry_run: bool = True,
    ctx: Context | None = None,
) -> str:
    """Run a single forge task spec via :class:`agent.forge.MumeiForge`.

    Args:
        task_json: JSON string containing a forge task spec
            (see ``forge_tasks/README.md`` and ``vstd_*.json`` examples).
        mumei_repo: Filesystem path to the mumei repo checkout.
        dry_run: When true (default), do not call the LLM or commit
            anything; just return a planned outcome.

    Returns:
        JSON string with ``task_id``, ``status``, ``target_file``,
        ``error`` and ``code_length`` fields.
    """
    with telemetry.start_tool_span(
        "forge_task", carrier=_carrier_from_ctx(ctx),
        **{"mcp.tool.dry_run": dry_run},
    ) as span:
        try:
            task = json.loads(task_json)
        except json.JSONDecodeError as exc:
            return _err(f"task_json is not valid JSON: {exc}")
        if not isinstance(task, dict):
            return _err("task_json must decode to a JSON object")

        span.set_attribute("mcp.tool.task_id", task.get("task_id", "unknown"))

        repo = _resolve_repo(mumei_repo)
        if not repo.exists():
            return _err(f"mumei_repo does not exist: {repo}")

        # Lazy imports keep the module importable in environments without the
        # OpenAI client (e.g. the tools-only CI used by the unit tests).
        try:
            from agent.config import AgentConfig
            from agent.forge import MumeiForge
            from agent.mumei_client import create_mumei_client
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"failed to import agent modules: {exc}")

        config: AgentConfig | None = None
        llm_provider = None
        if not dry_run:
            try:
                config = AgentConfig()
                llm_provider = _llm_provider_for_context(config, ctx)
                if llm_provider is None:
                    config.create_client()
            except Exception as exc:
                return _err(
                    f"AgentConfig is unavailable: {exc}",
                    hint="set LLM_API_KEY, enable USE_MCP_SAMPLING from an MCP client, or run with dry_run=true",
                )

        mumei_bin = (config.mumei_bin if config else None) or os.environ.get(
            "MUMEI_BIN", "mumei"
        )
        # Honor ``USE_MCP_CLIENT`` for forge_task so MCP-backed verification
        # is available from both the CLI and the MCP entrypoint.
        mumei_client = create_mumei_client(mumei_bin)
        forge_tasks_dir = repo.parent / "mumei-agent" / "forge_tasks"
        if not forge_tasks_dir.exists():
            forge_tasks_dir = repo / "forge_tasks"

        forge = MumeiForge(
            config=config,
            mumei_client=mumei_client,
            mumei_repo_dir=repo,
            forge_tasks_dir=forge_tasks_dir,
            llm_provider=llm_provider,
        )

        if dry_run:
            return _ok(
                {
                    "task_id": task.get("task_id", "unknown"),
                    "status": "skipped",
                    "target_file": task.get("target_file"),
                    "error": "dry-run",
                    "code_length": 0,
                    "dry_run": True,
                }
            )

        try:
            result = forge.forge_one(task)
        except Exception as exc:
            return _err(
                f"forge_one raised: {exc}",
                task_id=task.get("task_id", "unknown"),
                target_file=task.get("target_file"),
            )

        span.set_attribute("mcp.tool.status", result.status)

        # Mirror ``MumeiForge.run()`` (agent/forge.py:151-152) so MCP-driven
        # tasks land in ``forge_log.json`` and ``filter_completed_tasks``
        # deduplicates them on subsequent CLI / MCP runs.  Logging failures
        # must not fail the tool call — the task itself already succeeded.
        try:
            forge.log_result(task, result)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("forge_task: log_result failed: %s", exc)

        code_length = 0
        target = result.target_file
        if target:
            target_path = (repo / target).resolve()
            try:
                target_path.relative_to(repo)
                if target_path.exists():
                    code_length = len(target_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                code_length = 0

        return _ok(
            {
                "task_id": result.task_id,
                "status": result.status,
                "target_file": result.target_file,
                "error": result.error,
                "code_length": code_length,
                "attempts": result.attempts,
                "atoms_added": result.atoms_added,
                "commit_sha": result.commit_sha,
            }
        )

@mcp.tool()
def heal_file(
    source_code: str = "",
    error_report: str = "",
    code_file: str = "",
    ctx: Context | None = None,
) -> str:
    """Self-heal mumei source code or an on-disk file/directory.

    Args:
        source_code: The current ``.mm`` source code to repair. For backward
            compatibility, this may also be an existing file or directory path.
        error_report: Optional verification error report to seed the
            prompt.  When omitted, the agent runs ``mumei verify`` first
            and uses the resulting report.
        code_file: Optional path to a ``.mm`` file or directory. Directories
            are searched recursively and healed in dependency-first order.

    Returns:
        JSON string with ``healed_code``, ``attempts``, ``success``,
        and ``error`` fields.  Requires :class:`agent.config.AgentConfig`
        to be configured (LLM_API_KEY etc.); errors out cleanly with a
        descriptive ``hint`` field otherwise.
    """
    with telemetry.start_tool_span(
        "heal_file", carrier=_carrier_from_ctx(ctx),
    ) as span:
        target_arg = (code_file or "").strip()
        if target_arg:
            target_path = _existing_path_arg(target_arg)
            if target_path is None:
                return _err(f"code_file not found: {target_arg}")
        else:
            target_path = _existing_path_arg((source_code or "").strip())

        if target_path is not None:
            if target_path.is_dir():
                span.set_attribute("mumei.heal.kind", "directory")
                return _heal_directory(target_path, error_report=error_report, ctx=ctx)
            if target_path.is_file():
                span.set_attribute("mumei.heal.kind", "file")
                result = _heal_single_file(target_path, error_report=error_report, ctx=ctx)
                from agent.strategies.fix_strategy import _aggregate_heal_results

                payload = _aggregate_heal_results([result])
                payload["file"] = str(target_path)
                if result.get("healed_code"):
                    payload["healed_code"] = result["healed_code"]
                return _ok(payload)
            return _err(f"code_file must be a file or directory: {target_path}")

        span.set_attribute("mumei.heal.kind", "inline")

        if not source_code or not source_code.strip():
            return _err("source_code must be non-empty")

        try:
            from agent.config import AgentConfig
            from agent.mumei_client import create_mumei_client
            from agent.strategies.fix_strategy import get_fix
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"failed to import agent modules: {exc}")

        try:
            config = AgentConfig()
            client = _llm_client_for_context(config, ctx)
        except Exception as exc:
            return _err(
                f"AgentConfig is unavailable: {exc}",
                hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
            )

        report_data: dict[str, Any] = {}
        error_log = error_report
        if error_report:
            try:
                report_data = json.loads(error_report)
                if not isinstance(report_data, dict):
                    report_data = {"raw": report_data}
            except json.JSONDecodeError:
                report_data = {"raw": error_report}
        else:
            # Best-effort initial verification so the prompt has something
            # concrete to fix.  Failures are non-fatal — the LLM will simply
            # see an empty report.
            import tempfile

            # Honor ``USE_MCP_CLIENT`` for heal_file's initial verification so
            # the prompt seed benefits from the same richer semantic feedback
            # the CLI ``heal`` subcommand sees.
            mumei = create_mumei_client(config.mumei_bin)
            # Initialize to None before the try block so the ``finally``
            # clause never hits ``UnboundLocalError`` when NamedTemporaryFile
            # or tmp.write raises — matching the pattern in
            # ``agent/strategies/fix_strategy.py``.
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    "w", suffix=".mm", delete=False, encoding="utf-8"
                ) as tmp:
                    tmp_path = tmp.name
                    tmp.write(source_code)
                verify = enrich_verification_result(
                    mumei.verify(tmp_path), source_code
                )
                report_data = verify.get("report") or {}
                error_log = verify.get("stderr") or verify.get("stdout") or ""
                if verify.get("success"):
                    return _ok(
                        {
                            "healed_code": source_code,
                            "attempts": 0,
                            "success": True,
                            "note": "source already verifies; no heal needed",
                        }
                    )
            finally:
                if tmp_path is not None:
                    try:
                        Path(tmp_path).unlink()
                    except Exception:
                        pass

        report_data = attach_unknown_triage(report_data, source_code)
        summary = triage_summary(report_data)
        if triage_stop_reason(summary):
            return _ok({"healed_code": source_code, "attempts": 0, "success": False, **summary})
        contradiction = contradiction_override(report_data)
        if contradiction is not None:
            return _ok(
                {
                    "healed_code": source_code,
                    "attempts": 0,
                    "success": False,
                    "error": contradiction["reason"],
                    "failure_type": "spec_contradiction",
                    "spec_failure": contradiction["spec_failure"],
                    "manual_review_required": contradiction["manual_review_required"],
                }
            )

        try:
            mumei = create_mumei_client(config.mumei_bin)
            healed = get_fix(
                client=client,
                model=config.model,
                source_code=source_code,
                error_log=error_log or "",
                report_data=report_data,
                strategy=getattr(config, "strategy", "single"),
                mumei_client=mumei,
            )
        except Exception as exc:
            return _err(f"fix_strategy.get_fix raised: {exc}")

        if healed:
            import tempfile

            try:
                with tempfile.TemporaryDirectory(prefix="mumei-inline-heal-") as directory:
                    path = Path(directory) / "inline.mm"
                    path.write_text(source_code, encoding="utf-8")
                    error = _check_heal_edit(path, healed, config, mumei)
            except OSError:
                error = "unable to check repair"
            if error:
                return _ok({"healed_code": source_code, "attempts": 1, "success": False, "error": error})

        return _ok(
            {
                "healed_code": healed or source_code,
                "attempts": 1,
                "success": bool(healed),
                **summary,
            }
        )

@mcp.tool()
def self_correct(
    code_file: str,
    max_iterations: int = 10,
    ctx: Context | None = None,
) -> str:
    """P9-F: Self-Correction Protocol - 自己修復ループを実行する."""
    with telemetry.start_tool_span(
        "self_correct",
        carrier=_carrier_from_ctx(ctx),
        **{"mcp.tool.max_iterations": max_iterations},
    ):
        path = _existing_path_arg(code_file)
        if path is None or not path.is_file():
            return _err(f"code_file not found: {code_file}")

        try:
            from agent.config import AgentConfig
            from agent.erosion_guard import ErosionGuard
            from agent.mumei_client import create_mumei_client
            from agent.strategies.fix_strategy import (
                ConfiguredLossVectorFixClient,
                SelfCorrectionLoop,
            )
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"failed to import self-correction modules: {exc}")

        try:
            config = AgentConfig()
            mumei = create_mumei_client(config.mumei_bin)
            llm_provider = _llm_provider_for_context(config, ctx)
            if llm_provider is None:
                config.create_client()
        except Exception as exc:
            return _err(
                f"AgentConfig is unavailable: {exc}",
                hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
            )

        loop = SelfCorrectionLoop(max_iterations=max_iterations)
        llm = ConfiguredLossVectorFixClient(config, mumei, llm_provider=llm_provider)
        try:
            guard = ErosionGuard.create(path, client=mumei, erosion_enabled=config.enable_erosion_guard)
            try:
                result = loop.run(path, mumei, llm, erosion_guard=guard)
            finally:
                guard.close()
        except Exception as exc:
            return _err(f"self-correction failed: {exc}")
        payload = result.to_dict()
        payload["file"] = str(path)
        return _ok(payload)

@mcp.tool()
def run_nlae_pipeline(
    spec: str,
    mumei_lean_repo: str = "",
    work_dir: str = "",
    no_build: bool = False,
    multi_agent: bool = False,
) -> str:
    """P9-G: run the four-repository NLAE integration pipeline.

    Args:
        spec: Natural-language specification to forge and verify.
        mumei_lean_repo: Path to a ``mumei-lang/mumei-lean`` checkout.
        work_dir: Directory for generated code, certificates, and Lean output.
        no_build: Skip the Lean ``lake build`` step.
        multi_agent: Opt in to the P12-D multi-agent verification workflow for
            this call even when ``ENABLE_NLAE_MULTI_AGENT`` is unset.  The
            workflow falls back to the single pipeline on failure.
    """
    with telemetry.start_tool_span(
        "run_nlae_pipeline",
        **{"mcp.tool.no_build": no_build, "mcp.tool.multi_agent": multi_agent},
    ):
        lean_repo = Path(
            mumei_lean_repo
            or os.environ.get("MUMEI_LEAN_REPO", "../mumei-lean")
        ).expanduser().resolve()
        if not lean_repo.exists():
            return _err(
                f"mumei_lean_repo not found: {lean_repo}",
                hint="pass a mumei-lang/mumei-lean checkout or set MUMEI_LEAN_REPO",
            )
        pipeline_work_dir = (
            Path(work_dir).expanduser().resolve()
            if work_dir
            else Path(tempfile.mkdtemp(prefix="mumei-nlae-mcp-"))
        )
        try:
            result = NLAEPipeline(
                work_dir=pipeline_work_dir,
                lean_no_build=no_build,
                multi_agent=True if multi_agent else None,
            ).run_full_pipeline(spec, lean_repo)
        except Exception as exc:
            return _err(f"run_nlae_pipeline failed: {exc}")
        return _ok(result.to_dict())

@mcp.tool()
def measure_std_health(mumei_repo: str) -> str:
    """Measure proof-health metrics for the mumei std/ library.

    Delegates to :func:`agent.std_health.measure_health`.

    Returns:
        JSON string with ``total_files``, ``verified_files``,
        ``failed_files``, ``total_atoms``, ``verified_atoms``,
        ``trusted_atoms``, ``health_score``, ``todo_count``, and
        ``details``.
    """
    with telemetry.start_tool_span("measure_std_health"):
        repo = _resolve_repo(mumei_repo)
        std_dir = repo / "std"
        if not std_dir.exists():
            return _err(f"std directory not found under {repo}")

        try:
            from agent.config import AgentConfig
            from agent.mumei_client import create_mumei_client
            from agent.std_health import measure_health
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"failed to import agent modules: {exc}")

        try:
            config = AgentConfig()
            mumei_bin = config.mumei_bin
        except Exception:
            mumei_bin = os.environ.get("MUMEI_BIN", "mumei")

        mumei_client = create_mumei_client(mumei_bin)
        try:
            report = measure_health(mumei_client, std_dir)
        except Exception as exc:
            return _err(f"measure_health raised: {exc}")

        payload = dict(report)
        return _ok(payload)

@mcp.tool()
def cross_validate(spec_file: str, impl_file: str, language: str = "") -> str:
    """Cross-validate a Mumei spec (.mm) against its implementation code.

    Detects semantic gaps where the specification is stronger, weaker, or
    contradicts the implementation.  Also computes coverage of spec atoms
    against implementation functions.

    Args:
        spec_file: Path to the .mm specification file.
        impl_file: Path to the implementation source file.
        language: Language of the implementation (python/rust/typescript/go/solidity).
            Inferred from file extension if omitted.

    Returns:
        JSON string with ``spec_stronger_than_impl``,
        ``impl_stronger_than_spec``, ``uncovered_atoms``,
        ``coverage_ratio``, and ``details`` fields.
    """
    spec_path = Path(spec_file).expanduser().resolve()
    impl_path = Path(impl_file).expanduser().resolve()

    if not spec_path.exists():
        return _err(f"spec_file does not exist: {spec_path}")
    if not impl_path.exists():
        return _err(f"impl_file does not exist: {impl_path}")

    if not language:
        ext = impl_path.suffix.lower()
        lang_map = {
            ".py": "python",
            ".rs": "rust",
            ".ts": "typescript",
            ".tsx": "typescript",
            ".js": "javascript",
            ".jsx": "javascript",
            ".go": "go",
        }
        language = lang_map.get(ext, "")
        if not language:
            return _err(
                f"cannot infer language from extension '{ext}'; please specify explicitly",
                supported=["python", "rust", "typescript", "go"],
            )

    try:
        from agent.strategies.cross_validation_strategy import CrossValidator
    except Exception as exc:  # pragma: no cover
        return _err(f"failed to import CrossValidator: {exc}")

    validator = CrossValidator()
    report = validator.validate_spec_vs_impl(
        spec_path=str(spec_path),
        impl_path=str(impl_path),
        language=language,
    )
    return _ok(report.to_dict())

@mcp.tool()
def propose_forge_tasks(mumei_repo: str, max_proposals: int = 3) -> str:
    """Propose new forge task specs from a gap analysis of *mumei_repo*.

    This is the MCP-accessible counterpart of
    ``python -m agent propose --auto``.  It runs
    :func:`agent.proliferate.analyze_gaps` (which honors
    ``PREFER_MCP_GAPS``) and converts the proposals into forge task
    specs via :func:`agent.proliferate.generate_specs_from_gaps`.

    Args:
        mumei_repo: Path to the mumei checkout.
        max_proposals: Maximum number of proposals to materialize as
            specs (default 3, matching the ``analyze_std_gaps`` cap).

    Returns:
        JSON string with ``proposals`` and ``specs`` lists.
    """
    with telemetry.start_tool_span("propose_forge_tasks"):
        if max_proposals <= 0:
            return _err("max_proposals must be positive")

        repo = _resolve_repo(mumei_repo)
        std_dir = repo / "std"
        if not std_dir.exists():
            return _err(f"std directory not found under {repo}")

        try:
            from agent.proliferate import analyze_gaps, generate_specs_from_gaps
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"failed to import agent.proliferate: {exc}")

        try:
            gaps = analyze_gaps(std_dir)
        except Exception as exc:
            return _err(f"analyze_gaps raised: {exc}")

        try:
            specs = generate_specs_from_gaps(gaps, max_count=max_proposals)
        except Exception as exc:
            return _err(f"generate_specs_from_gaps raised: {exc}")

        return _ok(
            {
                "proposals": gaps.get("proposals") or [],
                "specs": specs,
                "trusted_atoms": gaps.get("trusted_atoms") or [],
                "todo_comments": gaps.get("todo_comments") or [],
            }
        )

@mcp.tool()
def list_forge_log(log_path: str = "forge_log.json") -> str:
    """Return the contents of a forge log JSON file.

    The forge log records every completed task (success / failure /
    skipped) and is the source of truth for ``filter_completed_tasks``
    when the orchestrator decides what to do on the next run.

    Args:
        log_path: Path to ``forge_log.json``.  Relative paths are
            resolved against the current working directory.

    Returns:
        JSON string with ``entries`` (the parsed log) and ``count``.
    """
    with telemetry.start_tool_span("list_forge_log"):
        path = Path(log_path).expanduser()
        if not path.is_absolute():
            path = path.resolve()
        if not path.exists():
            return _ok(
                {
                    "entries": [],
                    "count": 0,
                    "path": str(path),
                    "note": "forge log does not exist yet",
                }
            )
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return _err(f"failed to read {path}: {exc}")
        if not text.strip():
            return _ok({"entries": [], "count": 0, "path": str(path)})
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            return _err(f"forge log is not valid JSON: {exc}", path=str(path))
        if isinstance(data, list):
            entries = data
        elif isinstance(data, dict) and isinstance(data.get("entries"), list):
            entries = data["entries"]
        else:
            return _err(
                "unexpected forge log structure (expected list or {entries: [...]})",
                path=str(path),
            )
        return _ok({"entries": entries, "count": len(entries), "path": str(path)})

@mcp.tool()
def get_review_queue(mumei_repo: str) -> str:
    """Return the human review queue emitted by ``mumei verify``.

    ``mumei_repo`` must be an existing directory and contain a
    ``human_review_queue.json`` file produced by ``mumei verify``.
    This guard prevents ``get_review_queue`` from creating stray
    directories or files when given a non-existent path and from
    operating on a repository that has not generated a review queue.

    Sets the active tracker for subsequent ``approve_review`` /
    ``reject_review`` / ``escalate_to_lean`` calls.  Calling again
    with a different *mumei_repo* replaces the active tracker.
    """
    global _active_human_review_tracker
    repo = Path(mumei_repo).expanduser()
    if not repo.is_dir():
        return _err(f"mumei_repo is not an existing directory: {mumei_repo}")
    try:
        from agent.human_review import HumanReviewTracker

        tracker = HumanReviewTracker.from_repo(mumei_repo)
        if not tracker.queue_path.exists():
            return _err(
                f"human review queue not found at {tracker.queue_path}; "
                f"run `mumei verify` first",
                mumei_repo=mumei_repo,
            )
        queue = tracker.load()
    except Exception as exc:
        return _err(f"failed to load human review queue: {exc}", mumei_repo=mumei_repo)

    _active_human_review_tracker = tracker
    atoms = queue.get("atoms", [])
    return _ok(
        {
            "queue": queue,
            "path": str(tracker.queue_path),
            "count": len(atoms) if isinstance(atoms, list) else 0,
        }
    )

@mcp.tool()
def approve_review(atom_name: str, reviewer: str, notes: str) -> str:
    """Record human approval for one atom in the active review queue.

    Requires ``get_review_queue`` to have been called first to set the active
    review tracker. Fails if the atom is already ``REJECTED`` or
    ``ESCALATED_TO_LEAN``; repair and re-audit the atom before approving.
    """
    try:
        tracker = _require_active_human_review_tracker()
        entry = tracker.approve_review(atom_name, reviewer, notes)
    except Exception as exc:
        return _err(f"failed to approve review: {exc}", atom_name=atom_name)
    return _ok({"atom": entry, "path": str(tracker.queue_path)})

@mcp.tool()
def escalate_to_lean(atom_name: str) -> str:
    """Run ``mumei verify --escalate-lean`` and mark an atom as escalated.

    This is the final (human / handwritten witness) fallback: use it only for
    obligations that the generated-module bridge, known witness modules and
    the opt-in AI Lean proof generation (``--enable-lean-ai-proof``) left
    ``unknown``.  The recorded ``lean_escalation.prior_stages`` summarises
    those automated attempts.

    Requires ``get_review_queue`` to have been called first to set the active
    review tracker. Fails if the atom is already ``APPROVED`` or ``REJECTED``.
    """
    try:
        tracker = _require_active_human_review_tracker()
        entry = tracker.escalate_to_lean(atom_name)
    except Exception as exc:
        return _err(f"failed to escalate atom to Lean: {exc}", atom_name=atom_name)
    return _ok({"atom": entry, "path": str(tracker.queue_path)})


@mcp.tool()
def reject_review(atom_name: str, reviewer: str, notes: str) -> str:
    """Record human rejection for one atom in the active review queue.

    Requires ``get_review_queue`` to have been called first to set the active
    review tracker. Fails if the atom is `ESCALATED_TO_LEAN`; once an atom is
    escalated to Lean, the result must come back from the Lean bridge before
    human review can finalize it.
    """
    try:
        tracker = _require_active_human_review_tracker()
        entry = tracker.reject_review(atom_name, reviewer, notes)
    except Exception as exc:
        return _err(f"failed to reject review: {exc}", atom_name=atom_name)
    return _ok({"atom": entry, "path": str(tracker.queue_path)})


def _require_active_human_review_tracker():
    """Return the active human review tracker, or raise if unset.

    ``approve_review``, ``reject_review``, and ``escalate_to_lean`` must only
    operate on the queue loaded by ``get_review_queue``.
    """
    if _active_human_review_tracker is None:
        raise RuntimeError("no active human review queue; call get_review_queue first")
    return _active_human_review_tracker


def _mcp_client_info(ctx: Context | None) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": None,
        "version": None,
        "protocol_version": None,
        "supports_sampling": False,
        "supports_sampling_tools": False,
    }
    if ctx is None:
        return info

    try:
        session = _field_value(ctx, "session")
        client_params = _field_value(session, "client_params")
        if client_params is None:
            client_params = _field_value(session, "_client_params")
        client_info = _field_value(client_params, "clientInfo")
        info.update(
            {
                "name": _field_value(client_info, "name") or None,
                "version": _field_value(client_info, "version") or None,
                "protocol_version": _field_value(client_params, "protocolVersion") or None,
                "supports_sampling": bool(_client_supports_basic_sampling(ctx)),
                "supports_sampling_tools": bool(_client_supports_sampling_tools(ctx)),
            }
        )
    except Exception as exc:
        info["error"] = str(exc)
    return info


@mcp.tool()
def get_agent_status(ctx: Context | None = None) -> str:
    """Return information about the running mumei-agent installation.

    Useful for external agents (Claude Code, Devin, ...) that want to
    introspect what they can do before issuing tool calls.

    Returns:
        JSON string with the LLM provider/model, mumei binary path,
        available CLI subcommands, registered MCP tools, and the
        relevant feature-flag environment variables, plus connected MCP
        client information.
    """
    with telemetry.start_tool_span("get_agent_status"):
        try:
            from agent.config import AgentConfig
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"failed to import agent.config: {exc}")

        try:
            config = AgentConfig()
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"AgentConfig() failed: {exc}")

        try:
            from agent.__main__ import _SUBCOMMANDS

            subcommands = sorted(_SUBCOMMANDS)
        except Exception:  # pragma: no cover - defensive
            subcommands = [
                "heal",
                "generate",
                "publish",
                "forge",
                "propose",
                "analyze-std-gaps",
                "proliferate",
                "health",
                "extract-spec",
                "validate-spec",
                "validate-code",
                "validate-spec-to-code",
                "validate-code-to-spec",
                "verify-conformance",
                "verify-traceability",
                "self-correct",
                "mcp-server",
                "check-spec-health",
                "migrate-suggest",
                "cross-validate",
            ]

        return _ok(
            {
                "llm_provider": "mcp-sampling" if _sampling_enabled(config) else "openai-compatible",
                "model": config.model,
                "base_url": config.base_url,
                "mumei_bin": config.mumei_bin,
                "strategy": config.strategy,
                "agent_preset": config.agent_preset,
                "subcommands": subcommands,
                "mcp_tools": sorted(mcp._tool_manager._tools),
                "mcp_client": _mcp_client_info(ctx),
                "feature_flags": {
                    "PREFER_MCP_GAPS": os.environ.get("PREFER_MCP_GAPS", ""),
                    "USE_MCP_CLIENT": os.environ.get("USE_MCP_CLIENT", ""),
                    "USE_MCP_SAMPLING": os.environ.get("USE_MCP_SAMPLING", ""),
                    "INJECT_CORE_AXIOMS": os.environ.get("INJECT_CORE_AXIOMS", ""),
                    "ENABLE_LATENT_DEBUG": os.environ.get("ENABLE_LATENT_DEBUG", ""),
                    "ENABLE_DENSE_PROPERTIES": os.environ.get(
                        "ENABLE_DENSE_PROPERTIES", ""
                    ),
                    "ENABLE_LATENT_PROTOCOL": os.environ.get("ENABLE_LATENT_PROTOCOL", ""),
                    "ENABLE_NLAE_MULTI_AGENT": os.environ.get(
                        "ENABLE_NLAE_MULTI_AGENT", ""
                    ),
                    "ENABLE_CODE_TO_SPEC": os.environ.get("ENABLE_CODE_TO_SPEC", ""),
                },
                "python": sys.version,
            }
        )

@mcp.tool()
def send_latent_message(
    message: str,
    context: str = "{}",
    verify: bool = True,
) -> str:
    """Send a message using the experimental latent protocol.

    Args:
        message: JSON object string representing the message.
        context: Optional JSON object string for surrounding context.
        verify: When true, verify a Mumei representation of the latent vector.
    """
    message_dict, message_error = _json_object_arg(message, "message")
    if message_error is not None:
        return _err(message_error)

    context_dict, context_error = _json_object_arg(context, "context")
    if context_error is not None:
        return _err(context_error)

    runtime, runtime_error = _latent_runtime()
    if runtime_error is not None:
        return _err(runtime_error, hint="set ENABLE_LATENT_PROTOCOL=true in .env")

    try:
        return _ok(
            _encode_latent_payload(
                runtime,
                message_dict,
                context_dict,
                verify=verify,
            )
        )
    except Exception as exc:
        logger.exception("send_latent_message failed")
        return _err(f"latent send failed: {exc}", error_type=type(exc).__name__)

@mcp.tool()
def send_latent_message_batch(messages: str, verify: bool = False) -> str:
    """Send multiple latent messages through one protocol instance."""
    try:
        batch = json.loads(messages)
    except json.JSONDecodeError as exc:
        return _err(f"messages is not valid JSON: {exc}")
    if not isinstance(batch, list):
        return _err("messages must decode to a JSON array")

    runtime, runtime_error = _latent_runtime()
    if runtime_error is not None:
        return _err(runtime_error, hint="set ENABLE_LATENT_PROTOCOL=true in .env")

    results: list[dict[str, Any]] = []
    previous_message: dict[str, Any] | None = None
    previous_context: dict[str, Any] | None = None
    total_transfer_bytes = 0
    total_reduction = 0.0
    sent = 0

    for index, item in enumerate(batch):
        if not isinstance(item, dict):
            results.append(
                {
                    "index": index,
                    "status": "error",
                    "error": "batch item must be a JSON object",
                }
            )
            continue

        raw_message = item.get("message", item)
        raw_context = item.get("context", {})
        message_dict, message_error = _json_object_arg(raw_message, "message")
        context_dict, context_error = _json_object_arg(raw_context, "context")
        if message_error is not None or context_error is not None:
            results.append(
                {
                    "index": index,
                    "status": "error",
                    "error": message_error or context_error,
                }
            )
            continue

        item_verify = bool(item.get("verify", verify))
        try:
            payload = _encode_latent_payload(
                runtime,
                message_dict,
                context_dict,
                verify=item_verify,
                previous_message=previous_message,
                previous_context=previous_context,
            )
        except Exception as exc:
            logger.exception("send_latent_message_batch item failed")
            results.append(
                {
                    "index": index,
                    "status": "error",
                    "error": f"latent send failed: {exc}",
                    "error_type": type(exc).__name__,
                }
            )
            continue

        payload["index"] = index
        results.append(payload)
        previous_message = message_dict
        previous_context = context_dict
        sent += 1
        decoded = payload["decoded"]
        total_transfer_bytes += int(decoded["transfer_bytes"])
        total_reduction += float(decoded["transfer_reduction_ratio"])

    failed = len(batch) - sent
    average_reduction = total_reduction / sent if sent else 0.0
    return _ok(
        {
            "batch_size": len(batch),
            "failed": failed,
            "results": results,
            "sent": sent,
            "total_transfer_bytes": total_transfer_bytes,
            "average_transfer_reduction_ratio": average_reduction,
        }
    )

@mcp.tool()
async def async_send_latent_message(
    message: str,
    context: str = "{}",
    verify: bool = True,
) -> str:
    """Asynchronously send a latent message without blocking MCP transport."""
    return await asyncio.to_thread(send_latent_message, message, context, verify)

def _latent_runtime() -> tuple[dict[str, Any], str | None]:
    try:
        from agent.config import AgentConfig
        from agent.latent_protocol import LatentProtocol
        from agent.mumei_client import create_mumei_client
    except Exception as exc:
        return {}, f"failed to import agent modules: {exc}"

    try:
        config = AgentConfig()
    except Exception as exc:
        return {}, f"AgentConfig() failed: {exc}"
    if not config.enable_latent_protocol:
        return {}, "ENABLE_LATENT_PROTOCOL is not enabled"

    protocol = LatentProtocol(
        encryption_key=os.environ.get("LATENT_PROTOCOL_KEY") or None,
        audit_log_path=os.environ.get("LATENT_PROTOCOL_AUDIT_LOG") or None,
    )
    return {
        "config": config,
        "create_mumei_client": create_mumei_client,
        "protocol": protocol,
    }, None

def _encode_latent_payload(
    runtime: dict[str, Any],
    message_dict: dict[str, Any],
    context_dict: dict[str, Any],
    *,
    verify: bool,
    previous_message: dict[str, Any] | None = None,
    previous_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    protocol = runtime["protocol"]
    config = runtime["config"]
    latent_vector = protocol.encode_message(
        message_dict,
        context_dict,
        previous_message=previous_message,
        previous_context=previous_context,
    )

    verification_result = None
    if verify:
        create_mumei_client = runtime["create_mumei_client"]
        mumei_client = create_mumei_client(config.mumei_bin)
        verification_result = protocol.verify_message(
            latent_vector,
            mumei_client,
        )

    return {
        "status": "ok",
        "latent_vector": latent_vector.tolist(),
        "decoded": protocol.decode_message(latent_vector),
        "verification_result": verification_result,
        "authentication_verified": protocol.verify_authentication_tag(latent_vector),
        "audit_events": len(protocol.audit_log),
    }

@mcp.tool()
def extract_spec(
    natural_language: str,
    domain_hint: str = "",
    generate: bool = False,
    mumei_repo: str = "",
    check_contradiction_only: bool = False,
    ctx: Context | None = None,
) -> str:
    """Extract a Mumei forge task spec from natural language requirements.

    This is the "Step 0" that converts human-readable requirements into
    structured forge task specs compatible with forge_task() and the
    existing generate pipeline.

    Args:
        natural_language: The requirement text in any language.
        domain_hint: Optional domain (e.g., "financial", "security").
        generate: When true, also generate and verify the code via the
            configured ``mumei`` binary (``AgentConfig.mumei_bin``).
        mumei_repo: Path to mumei repo (used by generate=true or
            check_contradiction_only=true to prefer a repo-local
            target/debug or target/release mumei binary).
        check_contradiction_only: When true, extract the spec and run only
            direct contradiction detection without code generation.

    Returns:
        JSON string with ``spec`` (the extracted forge task spec),
        and optionally ``code``, ``verified`` when generate=true.
    """
    if not natural_language.strip():
        return _err("natural_language must be non-empty")
    if generate and check_contradiction_only:
        return _err("generate and check_contradiction_only cannot both be true")

    try:
        from agent.config import AgentConfig
        from agent.metrics import Metrics
        from agent.mumei_client import create_mumei_client
        from agent.spec_extractor import (
            extract_and_generate as extract_and_generate_impl,
            extract_spec as extract_spec_impl,
        )
        from agent.extract_spec import check_spec_contradiction_from_spec
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    try:
        config = AgentConfig()
    except Exception as exc:
        return _err(f"AgentConfig is unavailable: {exc}")

    mumei_bin = config.mumei_bin
    if (generate or check_contradiction_only) and mumei_repo:
        repo = _resolve_repo(mumei_repo)
        if not repo.exists():
            return _err(f"mumei_repo does not exist: {repo}")
        release_bin = repo / "target" / "release" / "mumei"
        debug_bin = repo / "target" / "debug" / "mumei"
        if release_bin.exists():
            mumei_bin = str(release_bin)
        elif debug_bin.exists():
            mumei_bin = str(debug_bin)

    mumei = create_mumei_client(mumei_bin)
    try:
        client = _llm_client_for_context(config, ctx)
        if generate:
            code, verified, spec = extract_and_generate_impl(
                client,
                config.model,
                natural_language,
                domain_hint=domain_hint,
                mumei_client=mumei,
                max_generation_retries=config.max_retries,
            )
            return _ok({"spec": spec, "code": code, "verified": verified})
        metrics = Metrics()
        spec = extract_spec_impl(
            client,
            config.model,
            natural_language,
            domain_hint=domain_hint,
            mumei_client=mumei,
            metrics=metrics,
        )
        if check_contradiction_only:
            contradiction = check_spec_contradiction_from_spec(spec, mumei)
            return _ok(
                {
                    "spec": spec,
                    **contradiction,
                    "extraction_attempts": metrics.extraction_attempts,
                    "extraction_successes": metrics.extraction_successes,
                }
            )
        return _ok(
            {
                "spec": spec,
                "extraction_attempts": metrics.extraction_attempts,
                "extraction_successes": metrics.extraction_successes,
            }
        )
    except Exception as exc:
        return _err(
            f"extract_spec failed: {llm_provider_error_detail(exc) or exc}",
            hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        )

@mcp.tool()
def check_spec_contradiction(
    natural_language: str,
    domain_hint: str = "",
    ctx: Context | None = None,
) -> str:
    """Extract specs and return contradiction_found plus contradiction_type=spec_internal."""
    kwargs: dict[str, Any] = {
        "domain_hint": domain_hint,
        "check_contradiction_only": True,
    }
    if ctx is not None:
        kwargs["ctx"] = ctx
    return extract_spec(
        natural_language,
        **kwargs,
    )

@mcp.tool()
def check_cross_spec_consistency(spec_files: str) -> str:
    """Run mumei cross-spec verification and return cross_validation_gaps evidence.

    `session_protocol_violations[]` from the report is surfaced as
    `missing_constraints[]`, following the report's `agent_artifact_mapping[]`.
    `artifact_mapping_divergences[]` reports when that declaration no longer
    matches the mapping the agent applies.

    Args:
        spec_files: JSON array string or comma-separated list of .mm files.
    """
    files = _parse_spec_files(spec_files)
    if not files:
        return _err("spec_files must contain at least one .mm file")

    try:
        from agent.config import AgentConfig
        from agent.mumei_client import create_mumei_client
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    try:
        config = AgentConfig()
        mumei = create_mumei_client(config.mumei_bin)
    except Exception as exc:
        return _err(f"AgentConfig is unavailable: {exc}")

    for file in files:
        if not Path(file).expanduser().exists():
            return _err(f"spec file does not exist: {file}")

    primary, *extra = files
    with tempfile.TemporaryDirectory(prefix="mumei-cross-spec-") as tmp:
        report_dir = Path(tmp) / "report"
        extra_args = ["--cross-spec-verify"]
        if extra:
            extra_args.extend(["--cross-spec-files", ",".join(extra)])
        result = mumei.verify(primary, report_dir=str(report_dir), extra_args=extra_args)
        report_path = report_dir / "cross_spec.json"
        cross_spec_report: dict[str, Any] = {}
        if report_path.exists():
            try:
                cross_spec_report = json.loads(report_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                return _err(f"failed to parse cross_spec.json: {exc}")

    violations = session_protocol_violations(cross_spec_report)
    skips = session_analysis_skips(cross_spec_report)
    return _ok(
        {
            "spec_files": files,
            "consistent": result.get("success", False)
            and not cross_spec_report.get("summary", {}).get("inconsistent_calls", 0)
            and not cross_spec_report.get("summary", {}).get(
                "global_invariant_conflict_count", 0
            )
            and not violations
            and not skips,
            "verification": result,
            "cross_spec": cross_spec_report,
            "session_protocol_violations": violations,
            "missing_constraints": session_protocol_missing_constraints(violations),
            "contradiction_type": (
                SESSION_VIOLATION_CONTRADICTION_TYPE if violations else ""
            ),
            "session_analysis_skips": skips,
            "artifact_mapping_divergences": artifact_mapping_divergences(
                cross_spec_report
            ),
        }
    )

@mcp.tool()
def check_spec_health(source_code: str, mumei_repo: str = "") -> str:
    """Check a Mumei specification for contradictions, over-constraints, and vacuity.

    Writes *source_code* to a temporary ``.mm`` file, runs
    ``mumei verify --json --enable-vacuity-check --proof-cert`` and
    analyses the proof certificate with
    :class:`agent.strategies.spec_health_strategy.SpecHealthChecker`.

    Args:
        source_code: Mumei source code (``.mm`` content) to check.
        mumei_repo: Optional path to the mumei repo.  Used to locate a
            repo-local ``mumei`` binary when ``MUMEI_BIN`` is not set.

    Returns:
        JSON string with ``contradictions``, ``over_constrained``,
        ``vacuous``, and ``health_score`` fields.
    """
    try:
        from agent.mumei_client import create_mumei_client
        from agent.strategies.spec_health_strategy import SpecHealthChecker
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    mumei_bin = os.environ.get("MUMEI_BIN", "")
    if not mumei_bin and mumei_repo:
        repo = _resolve_repo(mumei_repo)
        for profile in ("release", "debug"):
            candidate = repo / "target" / profile / "mumei"
            if candidate.exists():
                mumei_bin = str(candidate)
                break
    mumei_bin = mumei_bin or "mumei"

    mumei_client = create_mumei_client(mumei_bin)
    checker = SpecHealthChecker()

    with tempfile.TemporaryDirectory(prefix="mumei-spec-health-") as tmp:
        mm_path = Path(tmp) / "spec_health_input.mm"
        mm_path.write_text(source_code, encoding="utf-8")
        cert_path = str(Path(tmp) / "health.proof.json")
        verify_result = mumei_client.verify(
            str(mm_path),
            report_dir=tmp,
            extra_args=[
                "--enable-vacuity-check",
                "--proof-cert",
                "--output",
                cert_path,
            ],
        )
        cert_file = Path(cert_path)
        proof_cert = None
        if cert_file.exists():
            try:
                proof_cert = json.loads(cert_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass

    from agent.proofcert import EvidenceGenerationError

    try:
        report = checker.check_all(verify_result, proof_cert)
    except EvidenceGenerationError as exc:
        return _err(
            str(exc),
            evidence_generation=exc.blocker,
            hint="regenerate the proof certificate with exact mumei.evidence-generation/v1 metadata",
        )
    return _ok(report.to_dict())

@mcp.tool()
def validate_nl_spec(
    spec_text: str,
    use_llm: bool = True,
    run_mumei: bool = True,
    domain_hint: str = "",
    ctx: Context | None = None,
) -> str:
    """Validate a natural-language specification for logical health."""
    try:
        from agent import cross_validation
        from agent.config import AgentConfig
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import cross-validation modules: {exc}")

    try:
        config = AgentConfig()
        llm_provider = _llm_provider_for_context(config, ctx)
    except Exception as exc:
        return _err(
            f"AgentConfig is unavailable: {exc}",
            hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        )

    try:
        result = cross_validation.validate_nl_spec(
            spec_text,
            config=config,
            use_llm=use_llm,
            run_mumei=run_mumei,
            domain_hint=domain_hint,
            llm_provider=llm_provider,
        )
    except Exception as exc:
        return _err(f"validate_nl_spec failed: {exc}")
    payload = asdict(result)
    issues = [
        *result.contradictions,
        *result.ambiguities,
        *result.overconstraints,
    ]
    payload["fix_suggestions"] = cross_validation._fix_suggestions(issues)
    return _ok(payload)

@mcp.tool()
def validate_nl_spec_multi(
    spec_texts_json: str,
    domain_hint: str = "",
    use_llm: bool = True,
    ctx: Context | None = None,
) -> str:
    """Validate multiple NL spec documents for cross-document consistency.

    Args:
        spec_texts_json: JSON array of spec text strings.
        domain_hint: Optional domain hint.
        use_llm: Whether to use LLM extraction before cross-document checks.
    """
    try:
        from agent import cross_validation
        from agent.config import AgentConfig
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import cross-validation modules: {exc}")

    try:
        raw = json.loads(spec_texts_json)
    except json.JSONDecodeError as exc:
        return _err(f"failed to parse spec_texts_json: {exc}")
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        return _err("spec_texts_json must be a JSON array of strings")

    try:
        config = AgentConfig()
        llm_provider = _llm_provider_for_context(config, ctx)
    except Exception as exc:
        return _err(
            f"AgentConfig is unavailable: {exc}",
            hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        )

    try:
        result = cross_validation.validate_nl_spec_multi(
            raw,
            config=config,
            use_llm=use_llm,
            domain_hint=domain_hint,
            llm_provider=llm_provider,
        )
    except Exception as exc:
        return _err(f"validate_nl_spec_multi failed: {exc}")
    return _ok(result)

def _validate_existing_code_payload(
    code: str,
    language: str,
    *,
    use_llm: bool = True,
    run_mumei: bool = True,
    tool_name: str,
    ctx: Context | None = None,
) -> str:
    try:
        from agent import cross_validation
        from agent.config import AgentConfig
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import cross-validation modules: {exc}")

    try:
        config = AgentConfig()
        llm_provider = _llm_provider_for_context(config, ctx)
    except Exception as exc:
        return _err(
            f"AgentConfig is unavailable: {exc}",
            hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        )

    try:
        result = cross_validation.validate_foreign_code(
            code,
            language,
            config=config,
            use_llm=use_llm,
            run_mumei=run_mumei,
            llm_provider=llm_provider,
        )
    except Exception as exc:
        return _err(f"{tool_name} failed: {exc}")
    return _ok_dataclass(result)

@mcp.tool()
def validate_code(
    code: str,
    language: str,
    use_llm: bool = True,
    run_mumei: bool = True,
    ctx: Context | None = None,
) -> str:
    """Infer and verify contracts from existing code (Python, Rust, TypeScript, Go, Solidity)."""
    return _validate_existing_code_payload(
        code,
        language,
        use_llm=use_llm,
        run_mumei=run_mumei,
        tool_name="validate_code",
        ctx=ctx,
    )

@mcp.tool()
def validate_foreign_code(
    code: str,
    language: str,
    use_llm: bool = True,
    run_mumei: bool = True,
    ctx: Context | None = None,
) -> str:
    """Infer and verify contracts from existing code (Python, Rust, TypeScript, Go, Solidity)."""
    return _validate_existing_code_payload(
        code,
        language,
        use_llm=use_llm,
        run_mumei=run_mumei,
        tool_name="validate_foreign_code",
        ctx=ctx,
    )

@mcp.tool()
def validate_spec_to_code(
    spec: str,
    code_path: str,
    language: str | None = None,
    use_llm: bool = True,
    run_mumei: bool = True,
    ctx: Context | None = None,
) -> str:
    """Validate that a natural-language specification aligns with source code."""
    try:
        from agent import cross_validation
        from agent.config import AgentConfig
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import cross-validation modules: {exc}")

    try:
        config = AgentConfig()
        llm_provider = _llm_provider_for_context(config, ctx)
    except Exception as exc:
        return _err(
            f"AgentConfig is unavailable: {exc}",
            hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        )

    try:
        result = cross_validation.validate_spec_to_code(
            spec,
            code_path,
            config=config,
            language=language,
            use_llm=use_llm,
            run_mumei=run_mumei,
            llm_provider=llm_provider,
        )
    except Exception as exc:
        return _err(f"validate_spec_to_code failed: {exc}")
    return _ok_dataclass(result)

@mcp.tool()
def validate_code_to_spec(
    code_path: str,
    spec_path: str,
    language: str | None = None,
    use_llm: bool = True,
    run_mumei: bool = True,
    ctx: Context | None = None,
) -> str:
    """Detect drift between source code and a natural-language specification."""
    try:
        from agent import cross_validation
        from agent.config import AgentConfig
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import cross-validation modules: {exc}")

    try:
        config = AgentConfig()
        llm_provider = _llm_provider_for_context(config, ctx)
    except Exception as exc:
        return _err(
            f"AgentConfig is unavailable: {exc}",
            hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        )

    try:
        result = cross_validation.validate_code_to_spec(
            code_path,
            spec_path,
            config=config,
            language=language,
            use_llm=use_llm,
            run_mumei=run_mumei,
            llm_provider=llm_provider,
        )
    except Exception as exc:
        return _err(f"validate_code_to_spec failed: {exc}")
    return _ok_dataclass(result)

@mcp.tool()
def verify_conformance(
    spec: str,
    code_path: str,
    language: str | None = None,
    use_llm: bool = True,
    run_mumei: bool = True,
    ctx: Context | None = None,
) -> dict:
    """Return structured spec-to-code conformance JSON with next_steps handoff."""
    try:
        from agent.config import AgentConfig
        from agent.conformance_verifier import verify_conformance as run_verification
    except Exception as exc:  # pragma: no cover - defensive
        return {"status": "error", "error": f"failed to import conformance modules: {exc}"}

    try:
        config = AgentConfig()
        llm_provider = _llm_provider_for_context(config, ctx)
    except Exception as exc:
        return {
            "status": "error",
            "error": f"AgentConfig is unavailable: {exc}",
            "hint": "set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        }

    try:
        result = run_verification(
            spec,
            code_path,
            config=config,
            language=language,
            use_llm=use_llm,
            run_mumei=run_mumei,
            llm_provider=llm_provider,
        )
    except Exception as exc:
        return {"status": "error", "error": f"verify_conformance failed: {exc}"}
    payload = asdict(result)
    payload["status"] = "ok" if result.success else "needs_review"
    return payload

@mcp.tool()
def verify_code_spec_traceability(
    code_file: str,
    spec_text: str,
    language: str | None = None,
    use_llm: bool = True,
    run_mumei: bool = True,
    ctx: Context | None = None,
) -> dict:
    """Return bidirectional spec/code traceability JSON with next_steps handoff."""
    try:
        from agent.config import AgentConfig
        from agent.traceability_verifier import verify_traceability as run_verification
    except Exception as exc:  # pragma: no cover - defensive
        return {"status": "error", "error": f"failed to import traceability modules: {exc}"}

    try:
        config = AgentConfig()
        llm_provider = _llm_provider_for_context(config, ctx)
    except Exception as exc:
        return {
            "status": "error",
            "error": f"AgentConfig is unavailable: {exc}",
            "hint": "set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
        }

    try:
        result = run_verification(
            spec_text,
            code_file,
            config=config,
            language=language,
            use_llm=use_llm,
            run_mumei=run_mumei,
            llm_provider=llm_provider,
        )
    except Exception as exc:
        return {"status": "error", "error": f"verify_code_spec_traceability failed: {exc}"}
    payload = asdict(result)
    payload["status"] = "ok" if result.success else "needs_review"
    return payload

@mcp.tool()
def verify_foreign_code(
    source_code: str,
    language: str,
    use_llm: bool = True,
    run_mumei: bool = True,
    ctx: Context | None = None,
) -> str:
    """Infer and verify contracts from existing code (Python, Rust, TypeScript, Go, Solidity)."""
    return _validate_existing_code_payload(
        source_code,
        language,
        use_llm=use_llm,
        run_mumei=run_mumei,
        tool_name="verify_foreign_code",
        ctx=ctx,
    )

@mcp.tool()
def audit_code(
    source_code: str,
    language: str,
    domain_hint: str = "",
    ctx: Context | None = None,
) -> dict:
    """Audit existing code for bugs by extracting specs and verifying them."""
    with telemetry.start_tool_span(
        "audit_code", carrier=_carrier_from_ctx(ctx), **{"mumei.language": language},
    ):
        try:
            from agent.audit import AuditPipeline
            from agent.config import AgentConfig
        except Exception as exc:  # pragma: no cover - defensive
            return {"success": False, "errors": [f"failed to import audit pipeline: {exc}"]}

        try:
            config = AgentConfig()
            llm_provider = _llm_provider_for_context(config, ctx)
            client = None if llm_provider is not None else _llm_client_for_context(config, ctx)
        except Exception:
            config = None
            llm_provider = None
            client = None

        try:
            result = AuditPipeline(
                config=config, client=client, llm_provider=llm_provider,
            ).audit_source(
                source_code,
                language,
                domain_hint=domain_hint,
            )
        except Exception as exc:
            return {"success": False, "errors": [f"audit_code failed: {exc}"]}
        return asdict(result)

def _go_summaries_declared_args(
    source_files: str, imports_json: str, max_imports: int
) -> tuple[list[str], list[str]]:
    """Parse the declared source/import arguments shared by the
    ``go_summaries`` and ``go_summaries_attempt`` tools.

    Returns ``(paths, specs)`` — the declared source paths and the
    ``import_path=file`` spec strings — or raises ``ValueError``
    with the same messages the tools emitted inline.
    """
    try:
        paths = json.loads(source_files)
    except json.JSONDecodeError as exc:
        raise ValueError(f"failed to parse source_files: {exc}")
    if (
        not isinstance(paths, list)
        or not paths
        or any(not isinstance(p, str) or not p for p in paths)
    ):
        raise ValueError(
            "source_files must be a nonempty JSON array of paths"
        )

    try:
        imports_doc = json.loads(imports_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"failed to parse imports_json: {exc}")
    if not isinstance(imports_doc, dict):
        raise ValueError("imports_json must be a JSON object")
    specs: list[str] = []
    for import_path, files in imports_doc.items():
        if not isinstance(import_path, str) or not import_path:
            raise ValueError(
                "imports_json keys must be nonempty import paths"
            )
        files_list = files if isinstance(files, list) else [files]
        for f in files_list:
            if not isinstance(f, str) or not f:
                raise ValueError(
                    "imports_json values must be paths or arrays of paths"
                )
            specs.append(f"{import_path}={f}")
    if len(imports_doc) > max_imports:
        raise ValueError(
            f"imports_json declares more than {max_imports} units"
        )
    return paths, specs


@mcp.tool()
def go_summaries(
    source_files: str,
    go_types: str,
    target_arch: str = "amd64",
    imports_json: str = "{}",
    timeout_s: int = 30,
) -> str:
    """Emit a declared Go parameter-dependency summary manifest.

    Args:
        source_files: JSON array of Go source file paths (one file
            selects the single-file profile; several select the
            package profile). Every file is declared — nothing is
            resolved from disk, a project or the toolchain.
        go_types: Path to the provisioned go-types helper binary.
        target_arch: `gc` target the report is validated against
            (amd64, 386 or arm64).
        imports_json: JSON object mapping an import path to a file or
            an array of files of that importable unit.
        timeout_s: Bound on the helper spawn, in seconds.

    Returns:
        JSON with `manifest` — the mumei.go-scalar-parameter-deps/v1
        document — on success, or `error` on a declared failure. A
        summary is a conservative report, not a proof or verdict.
    """
    try:
        from agent.go_summaries import (
            MAX_IMPORTS,
            _read_imports,
            _read_sources,
            summarize_declared,
        )
        from agent.go_type_snapshot import SnapshotError
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    try:
        paths, specs = _go_summaries_declared_args(
            source_files, imports_json, MAX_IMPORTS
        )
    except ValueError as exc:
        return _err(str(exc))

    def _redact_paths(text: str) -> str:
        # Failure text goes to a model: declared checkout-local
        # paths stay out of it — basenames only.
        declared = [go_types, *paths]
        declared.extend(s.split("=", 1)[1] for s in specs)
        for p in declared:
            if not p:
                continue
            base = os.path.basename(p) or "<path>"
            try:
                text = text.replace(str(Path(p).resolve()), base)
            except (OSError, RuntimeError):
                # RuntimeError: a circular symlink still resolves
                # lazily — the raw form below still redacts.
                pass
            text = text.replace(p, base)
        return text

    try:
        sources = _read_sources(paths)
        imports = _read_imports(specs)
        summary, _report = summarize_declared(
            sources,
            go_types,
            target_arch,
            imports=imports or None,
            timeout=timeout_s,
        )
    except (SnapshotError, OSError, UnicodeDecodeError) as exc:
        return _err(_redact_paths(str(exc)))
    return _ok({"manifest": summary.to_dict()})


@mcp.tool()
def go_summaries_attempt(
    source_files: str,
    go_types: str,
    attempt_timeout_ms: int,
    target_arch: str = "amd64",
    imports_json: str = "{}",
    timeout_s: int = 30,
    memory_bound_mb: int = 0,
) -> str:
    """Run the go-summaries produce route as one declared attempt.

    The same wiring as `go-summaries-attempt`: the produce route
    spawns through the C11 dispatch lifecycle — an `exited` run's
    captured stdout becomes the selected result only when every
    declared input byte (helper binary plus every source/import
    file) is unchanged after the observed run. The returned report
    is the canonical lineage — not an accepted manifest.

    Args:
        source_files: JSON array of Go source file paths — same
            declared shape as `go_summaries`.
        go_types: Path to the provisioned go-types helper binary.
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        target_arch: `gc` target the report is validated against
            (amd64, 386 or arm64).
        imports_json: JSON object mapping an import path to a file or
            an array of files of that importable unit.
        timeout_s: Bound on the inner helper spawn, in seconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.go-summaries-attempt-report/v1` document — or `error`
        on a declared failure.
    """
    try:
        from argparse import Namespace

        from agent.go_summaries import MAX_IMPORTS, run_attempt
        from agent.go_type_snapshot import SnapshotError
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    declared_paths = [go_types]
    if not _valid_declared_path(go_types):
        return _err("go_types must be a nonempty single-line path")
    try:
        paths, specs = _go_summaries_declared_args(
            source_files, imports_json, MAX_IMPORTS
        )
    except ValueError as exc:
        return _err(str(exc))
    declared_paths.extend(paths)
    declared_paths.extend(s.split("=", 1)[1] for s in specs)
    if (
        not isinstance(attempt_timeout_ms, int)
        or isinstance(attempt_timeout_ms, bool)
        or attempt_timeout_ms <= 0
    ):
        return _err("attempt_timeout_ms must be a positive integer")
    if (
        not isinstance(timeout_s, int)
        or isinstance(timeout_s, bool)
        or timeout_s <= 0
    ):
        return _err("timeout_s must be a positive integer")
    mb = memory_bound_mb or None
    if mb is not None and (
        not isinstance(mb, int) or isinstance(mb, bool) or mb <= 0
    ):
        return _err(
            "memory_bound_mb must be a positive integer when set"
        )
    args = Namespace(
        source=paths,
        go_types=go_types,
        target_arch=target_arch,
        timeout=timeout_s,
        imports=specs,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=mb,
    )
    try:
        report = run_attempt(args)
    except (SnapshotError, OSError, UnicodeDecodeError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"report": report})


@mcp.tool()
def go_summaries_reuse_attempt(
    source_files: str,
    go_types: str,
    manifest_path: str,
    attempt_timeout_ms: int,
    target_arch: str = "amd64",
    imports_json: str = "{}",
    timeout_s: int = 30,
    memory_bound_mb: int = 0,
) -> str:
    """Run the go-summaries-reuse route as one declared attempt.

    The same wiring as `go-summaries-reuse-attempt`: manifest replay
    through the C11 dispatch lifecycle — the request fingerprint
    binds the declared manifest's bytes with every other declared
    input, and an `exited` run's captured stdout (the merged
    manifest) is selected only when the drift gate passes. The
    returned report is the canonical lineage — not an accepted
    manifest.

    Args:
        source_files: JSON array of Go source file paths — same
            declared shape as `go_summaries`.
        go_types: Path to the provisioned go-types helper binary.
        manifest_path: Declared `mumei.go-scalar-parameter-deps/v1`
            manifest to replay.
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        target_arch: `gc` target the report is validated against —
            must match the manifest's derivation arch.
        imports_json: JSON object mapping an import path to a file or
            an array of files of that importable unit.
        timeout_s: Bound on the inner helper spawn, in seconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.go-summaries-reuse-attempt-report/v1` document — or
        `error` on a declared failure.
    """
    args, declared_paths, error = _go_summaries_consume_args(
        source_files, go_types, manifest_path, imports_json, timeout_s,
        {},
    )
    if error is not None:
        return _err(error)
    args.target_arch = target_arch
    if (
        not isinstance(attempt_timeout_ms, int)
        or isinstance(attempt_timeout_ms, bool)
        or attempt_timeout_ms <= 0
    ):
        return _err("attempt_timeout_ms must be a positive integer")
    mb = memory_bound_mb or None
    if mb is not None and (
        not isinstance(mb, int) or isinstance(mb, bool) or mb <= 0
    ):
        return _err(
            "memory_bound_mb must be a positive integer when set"
        )
    args.attempt_timeout = attempt_timeout_ms
    args.memory_bound_mb = mb
    try:
        from agent.go_summaries import run_reuse_attempt
        from agent.go_type_snapshot import SnapshotError
        report = run_reuse_attempt(args)
    except ImportError as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    except (SnapshotError, OSError, UnicodeDecodeError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"report": report})


def _go_summaries_consume_args(
    source_files: str,
    go_types: str,
    manifest_path: str,
    imports_json: str,
    timeout_s,
    extra_fields: dict,
) -> tuple:
    """Shared declared-input handling for the go check/reuse/accept
    MCP tools.

    Returns ``(args, declared_paths, error)``: the parsed argparse
    namespace the shared route functions consume, the declared path
    list for error redaction, and a model-facing error string when
    validation fails.
    """
    from argparse import Namespace

    from agent.go_summaries import MAX_IMPORTS

    declared_paths = [go_types, manifest_path]
    if not _valid_declared_path(go_types):
        return None, declared_paths, (
            "go_types must be a nonempty single-line path"
        )
    if not _valid_declared_path(manifest_path):
        return None, declared_paths, (
            "manifest_path must be a nonempty single-line path"
        )
    try:
        paths, specs = _go_summaries_declared_args(
            source_files, imports_json, MAX_IMPORTS
        )
    except ValueError as exc:
        return None, declared_paths, str(exc)
    declared_paths.extend(paths)
    declared_paths.extend(s.split("=", 1)[1] for s in specs)
    if (
        not isinstance(timeout_s, int)
        or isinstance(timeout_s, bool)
        or timeout_s <= 0
    ):
        return None, declared_paths, (
            "timeout_s must be a positive integer"
        )
    args = Namespace(
        source=paths,
        go_types=go_types,
        timeout=timeout_s,
        imports=specs,
        manifest=manifest_path,
        output=None,
        **extra_fields,
    )
    return args, declared_paths, None


@mcp.tool()
def go_summaries_check(
    source_files: str,
    go_types: str,
    manifest_path: str,
    target_arch: str = "amd64",
    imports_json: str = "{}",
    timeout_s: int = 30,
) -> str:
    """Run the manifest reuse check for declared Go summaries.

    The same wiring as `go-summaries-check`: the declared manifest is
    restored through the strict `from_dict` boundary, a fresh helper
    report re-derives every binding, and the partition lands as
    `context_match` plus `reusable`/`stale`/`missing`. Detection only.

    Args:
        source_files: JSON array of Go source file paths — same
            declared shape as `go_summaries`.
        go_types: Path to the provisioned go-types helper binary.
        manifest_path: Declared `mumei.go-scalar-parameter-deps/v1`
            manifest to check.
        target_arch: `gc` target the report is validated against.
        imports_json: JSON object mapping an import path to a file or
            an array of files of that importable unit.
        timeout_s: Bound on the helper spawn, in seconds.

    Returns:
        JSON with `check` — the `mumei.go-summary-check/v1`
        document — or `error` on a declared failure.
    """
    args, declared_paths, error = _go_summaries_consume_args(
        source_files, go_types, manifest_path, imports_json, timeout_s,
        {},
    )
    if error is not None:
        return _err(error)
    args.target_arch = target_arch
    try:
        from agent.go_summaries import summary_check_document
        from agent.go_type_snapshot import SnapshotError
        check = summary_check_document(args)
    except ImportError as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    except (SnapshotError, OSError, UnicodeDecodeError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"check": check})


@mcp.tool()
def go_summaries_reuse(
    source_files: str,
    go_types: str,
    manifest_path: str,
    target_arch: str = "amd64",
    imports_json: str = "{}",
    timeout_s: int = 30,
) -> str:
    """Emit a merged manifest reusing a declared manifest's
    unchanged Go summaries.

    The same wiring as `go-summaries-reuse`: a manifest function
    whose identity survives in the fresh report and that
    `stale_dependents` does not flag is reused verbatim only when the
    declared record is available. An unavailable record and every other
    live function is freshly derived, and a `missing` entry is
    dropped — keyed to the fresh context, the weaker per-function
    freshness merge, never the strict gate.

    Args:
        source_files: JSON array of Go source file paths — same
            declared shape as `go_summaries`.
        go_types: Path to the provisioned go-types helper binary.
        manifest_path: Declared `mumei.go-scalar-parameter-deps/v1`
            manifest to merge.
        target_arch: `gc` target the report is validated against —
            must match the manifest's derivation arch.
        imports_json: JSON object mapping an import path to a file or
            an array of files of that importable unit.
        timeout_s: Bound on the helper spawn, in seconds.

    Returns:
        JSON with `manifest` — the merged
        `mumei.go-scalar-parameter-deps/v1` document — or `error` on
        a declared failure.
    """
    args, declared_paths, error = _go_summaries_consume_args(
        source_files, go_types, manifest_path, imports_json, timeout_s,
        {},
    )
    if error is not None:
        return _err(error)
    args.target_arch = target_arch
    try:
        from agent.go_summaries import summary_reuse_set
        from agent.go_type_snapshot import SnapshotError
        merged = summary_reuse_set(args)
    except ImportError as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    except (SnapshotError, OSError, UnicodeDecodeError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"manifest": merged.to_dict()})


@mcp.tool()
def go_summaries_accept(
    source_files: str,
    go_types: str,
    manifest_path: str,
    binding: str,
    target_arch: str = "amd64",
    imports_json: str = "{}",
    timeout_s: int = 30,
) -> str:
    """Accept one declared Go summary under the strict whole-set
    gate.

    The same wiring as `go-summaries-accept`: `accepted` is true
    only when the manifest's declared context key matches the fresh
    derivation and the named `binding` survives in the fresh
    report — and the emitted summary is the freshly derived record,
    never the declared one.

    Args:
        source_files: JSON array of Go source file paths — same
            declared shape as `go_summaries`.
        go_types: Path to the provisioned go-types helper binary.
        manifest_path: Declared `mumei.go-scalar-parameter-deps/v1`
            manifest to accept from.
        binding: Binding identity (`sha256:<digest>:<start>:<line>:<len>`)
            of the function whose summary is accepted.
        target_arch: `gc` target the report is validated against.
        imports_json: JSON object mapping an import path to a file or
            an array of files of that importable unit.
        timeout_s: Bound on the helper spawn, in seconds.

    Returns:
        JSON with `accept` — the `mumei.go-summary-accept/v1`
        document — or `error` on a declared failure.
    """
    if (
        not isinstance(binding, str)
        or not binding
        or "\n" in binding
        or "\r" in binding
    ):
        return _err("binding must be a nonempty single-line identity")
    args, declared_paths, error = _go_summaries_consume_args(
        source_files, go_types, manifest_path, imports_json, timeout_s,
        {"binding": binding},
    )
    if error is not None:
        return _err(error)
    args.target_arch = target_arch
    try:
        from agent.go_summaries import summary_accept_document
        from agent.go_type_snapshot import SnapshotError
        accept = summary_accept_document(args)
    except ImportError as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    except (SnapshotError, OSError, UnicodeDecodeError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"accept": accept})


@mcp.tool()
def evidence_identity_check(evidence_path: str, source_path: str) -> str:
    """Compare a stored Evidence record's bound source digest to a file.

    Reads the declared `mumei.verification-evidence/v1` record and the
    declared source file under the same 64 KiB bounded read as the CLI
    route, then emits the `mumei.evidence-file-identity/v1` descriptor —
    `identity` is `"match"` when the record's `subject.sha256` equals the
    current source bytes' digest, `"mismatch"` otherwise.

    Args:
        evidence_path: Path to the declared evidence record JSON.
        source_path: Path to the source file the record is checked
            against.

    Returns:
        JSON with `identity` — the descriptor — on success, or `error`
        on a declared failure. This is a representation-level byte
        comparison only: a match discharges file_identity, never claim
        truth, freshness, authenticity or correspondence (each stays
        named in the descriptor's `checks_not_performed`).
    """
    try:
        from agent.evidence_identity import compute_identity_descriptor
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (("evidence_path", evidence_path), ("source_path", source_path)):
        if not isinstance(path, str) or not path or "\n" in path:
            return _err(f"{name} must be a nonempty single-line path")

    def _redact_paths(text: str) -> str:
        # Failure text goes to a model: declared checkout-local
        # paths stay out of it — basenames only.
        for p in (evidence_path, source_path):
            if not p:
                continue
            base = os.path.basename(p) or "<path>"
            try:
                text = text.replace(str(Path(p).resolve()), base)
            except (OSError, RuntimeError):
                pass
            text = text.replace(p, base)
        return text

    try:
        descriptor = compute_identity_descriptor(evidence_path, source_path)
    except (OSError, ValueError) as exc:
        return _err(_redact_paths(str(exc)))
    return _ok({"identity": descriptor})


@mcp.tool()
def evidence_producer_check(
    evidence_path: str,
    tool: str,
    adapter_id: str,
    tool_version: str = "",
    adapter_version: str = "",
) -> str:
    """Compare a stored Evidence record's provenance to declared
    producer expectations.

    Reads the declared `mumei.verification-evidence/v1` record's
    `provenance` block under the same 64 KiB bounded read and strict
    v1 shape as the CLI `evidence-producer-check` route, then emits
    the `mumei.evidence-producer-identity/v1` descriptor —
    `identity` is `"match"` when every declared expectation equals
    the record's field, `"mismatch"` otherwise, with `mismatched`
    naming the compared fields that differed.

    Args:
        evidence_path: Path to the declared evidence record JSON.
        tool: Expected `provenance.tool.name`.
        adapter_id: Expected `provenance.adapter.id`.
        tool_version: Expected `provenance.tool.version` — empty
            means not compared.
        adapter_version: Expected `provenance.adapter.version` —
            empty means not compared.

    Returns:
        JSON with `identity` — the descriptor — on success, or
        `error` on a declared failure. This is a
        representation-level producer pinning only: a match
        discharges producer_authenticity, never claim truth, file
        identity, freshness or correspondence (each stays named in
        the descriptor's `checks_not_performed`).
    """
    try:
        from agent.evidence_producer import compute_producer_descriptor
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    if (
        not isinstance(evidence_path, str)
        or not evidence_path
        or "\n" in evidence_path
    ):
        return _err("evidence_path must be a nonempty single-line path")
    for name, value in (("tool", tool), ("adapter_id", adapter_id)):
        if not isinstance(value, str) or not value or "\n" in value:
            return _err(f"{name} must be a nonempty single-line value")
    for name, value in (
        ("tool_version", tool_version),
        ("adapter_version", adapter_version),
    ):
        if not isinstance(value, str) or "\n" in value:
            return _err(f"{name} must be a single-line value")

    def _redact_paths(text: str) -> str:
        # Failure text goes to a model: declared checkout-local
        # paths stay out of it — basenames only.
        if evidence_path:
            base = os.path.basename(evidence_path) or "<path>"
            try:
                text = text.replace(
                    str(Path(evidence_path).resolve()), base
                )
            except (OSError, RuntimeError):
                pass
            text = text.replace(evidence_path, base)
        return text

    expectations = {
        "tool.name": tool,
        "tool.version": tool_version or None,
        "adapter.id": adapter_id,
        "adapter.version": adapter_version or None,
    }
    try:
        descriptor = compute_producer_descriptor(
            evidence_path, expectations
        )
    except (OSError, ValueError) as exc:
        return _err(_redact_paths(str(exc)))
    return _ok({"identity": descriptor})


@mcp.tool()
def evidence_compare(
    evidence_a_path: str,
    evidence_b_path: str,
    dual_checker_report_path: str | None = None,
) -> str:
    """Compare two declared Evidence records' claim surfaces.

    Reads two declared `mumei.verification-evidence/v1` records under
    the same 64 KiB bounded read and strict shape checks as the CLI
    `evidence-compare` route, then emits the
    `mumei.evidence-comparison/v1` descriptor — `subject_match`,
    `specification_match` and `claims_match` (both must hold).
    An optional Core Claim Book supplies a declared dual-checker release
    section, independent of the record comparison.

    Args:
        evidence_a_path: Path to the first declared evidence record JSON.
        evidence_b_path: Path to the second declared evidence record JSON.
        dual_checker_report_path: Path to a Core Claim Book JSON, if available.

    Returns:
        JSON with `comparison` — the descriptor — on success, or
        `error` on a declared failure. Representation-level only: a
        match means the records carry the same claims, never that the
        claims are true, fresh or authentic (the full
        `checks_not_performed` vocabulary stays named in the
        descriptor).
    """
    try:
        from agent.evidence_compare import compute_comparison_descriptor
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("evidence_a_path", evidence_a_path),
        ("evidence_b_path", evidence_b_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")

    try:
        descriptor = compute_comparison_descriptor(
            evidence_a_path,
            evidence_b_path,
            dual_checker_report_path=(
                dual_checker_report_path
                if _valid_declared_path(dual_checker_report_path)
                else None
            ),
        )
    except (OSError, ValueError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [evidence_a_path, evidence_b_path]
            )
        )
    return _ok({"comparison": descriptor})


@mcp.tool()
def evidence_check_accept(sequence_json: str, check_json: str) -> str:
    """Evaluate a stored evidence-check record against a sequence.

    Restores the declared `mumei.verifier-attempt-sequence/v1` snapshot
    and `mumei.verifier-evidence-check/v1` record from inline JSON, then
    emits `mumei.evidence-check-acceptance/v1` — `accepted` holds only
    when the record binds the sequence's CURRENT evidence candidate AND
    its outcome is `"valid"`. Reads no files, spawns nothing and runs no
    Core check.

    Args:
        sequence_json: The attempt-sequence snapshot document as a JSON
            string (at most 1 MiB).
        check_json: The evidence-check record document as a JSON string
            (at most 1 MiB).

    Returns:
        JSON with `acceptance` — the descriptor — on success, or `error`
        on a declared failure. Representation-level acceptance only: a
        stale or foreign record always yields `accepted: false` and the
        six semantic checks stay named in `checks_not_performed`.
    """
    try:
        from agent.core_evidence import evaluate_evidence_check
        from agent.evidence_check import MAX_SNAPSHOT_BYTES
        from agent.verification_attempt import (
            AttemptEvidenceCheck,
            AttemptSequence,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    documents: dict[str, dict] = {}
    for name, text in (("sequence_json", sequence_json), ("check_json", check_json)):
        if not isinstance(text, str) or not text:
            return _err(f"{name} must be a nonempty JSON string")
        if len(text.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            return _err(f"{name} exceeds the bounded document limit")
        try:
            value = json.loads(text)
        except (ValueError, RecursionError) as exc:
            # ValueError covers malformed JSON and the integer-digit
            # limit; RecursionError covers pathological nesting — both
            # stay tool errors, never propagated tracebacks.
            return _err(f"{name} is not valid JSON: {exc}")
        if type(value) is not dict:
            return _err(f"{name} must decode to a JSON object")
        documents[name] = value

    try:
        sequence = AttemptSequence.from_dict(documents["sequence_json"])
        check = AttemptEvidenceCheck.from_dict(documents["check_json"])
        acceptance = evaluate_evidence_check(sequence, check)
    except ValueError as exc:
        return _err(str(exc))
    return _ok({"acceptance": acceptance})


@mcp.tool()
def evidence_acceptance_eval(
    descriptor_path: str,
    expected_fingerprint: str | None = None,
) -> str:
    """Fold a declared Core acceptance descriptor.

    Reads the descriptor through the same bounded reader as
    `evidence-acceptance-eval` and returns its representation-level
    evaluation. This does not run Core; `checks_not_performed` is returned
    verbatim. It is not Evidence acceptance, a verdict, or grade promotion.

    Args:
        descriptor_path: Path to a declared Core acceptance descriptor.
        expected_fingerprint: Optional declared record fingerprint used
            only for the representation-level `attempt_bound` comparison.

    Returns:
        JSON with `evaluation` on success or a redacted `error` on failure.
    """
    if not _valid_declared_path(descriptor_path):
        return _err("descriptor_path must be a nonempty single-line path")
    if expected_fingerprint is not None and not isinstance(
        expected_fingerprint, str
    ):
        return _err("expected_fingerprint must be a string or null")

    from agent.evidence_acceptance_eval import run_eval

    try:
        evaluation = run_eval(
            argparse.Namespace(
                descriptor=descriptor_path,
                expected_fingerprint=expected_fingerprint,
                output=None,
            )
        )
    except (OSError, ValueError) as exc:
        return _err(
            _redact_declared_paths(str(exc), [descriptor_path])
        )
    return _ok({"evaluation": evaluation})


@mcp.tool()
def freshness_eval(
    record_path: str,
    reference_time: str,
    max_age_seconds: StrictInt,
) -> str:
    """Fold a declared record's freshness claim against a declared clock.

    Reads the record through the same bounded reader as `freshness-eval`
    and returns its representation-level evaluation. This does not run
    Core; `checks_not_performed` is returned verbatim. It is not Evidence
    acceptance, a verdict, or grade promotion.

    Args:
        record_path: Path to the declared producer record.
        reference_time: Caller-declared RFC 3339 reference time.
        max_age_seconds: Caller-declared freshness window in seconds.

    Returns:
        JSON with `evaluation` on success or a redacted `error` on failure.
    """
    if not _valid_declared_path(record_path):
        return _err("record_path must be a nonempty single-line path")
    if not isinstance(max_age_seconds, int) or isinstance(
        max_age_seconds, bool
    ):
        return _err("max_age_seconds must be an int")

    from agent.freshness_eval import run_eval

    try:
        evaluation = run_eval(
            argparse.Namespace(
                record=record_path,
                reference_time=reference_time,
                max_age_seconds=max_age_seconds,
                output=None,
            )
        )
    except (OSError, ValueError) as exc:
        return _err(
            _redact_declared_paths(str(exc), [record_path])
        )
    return _ok({"evaluation": evaluation})


@mcp.tool()
def binding_eval(record_path: str, evidence_path: str) -> str:
    """Fold a declared evidence document's binding to record bytes.

    Reads both paths through the same bounded readers as `binding-eval`
    and returns its representation-level binding. This does not run Core;
    `checks_not_performed` is returned verbatim. It is not Evidence
    acceptance, a verdict, or grade promotion.

    Args:
        record_path: Path to the record whose raw bytes are hashed.
        evidence_path: Path to the declared evidence JSON document.

    Returns:
        JSON with `binding` on success or a redacted `error` on failure.
    """
    declared_paths = [record_path, evidence_path]
    for name, path in (
        ("record_path", record_path),
        ("evidence_path", evidence_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")

    from agent.binding_eval import run_eval

    try:
        binding = run_eval(
            argparse.Namespace(
                record=record_path,
                evidence=evidence_path,
                output=None,
            )
        )
    except (OSError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"binding": binding})


@mcp.tool()
def recovery_eval(record_path: str, evidence_paths: list[str]) -> str:
    """Fold declared evaluation documents over a record's open checks.

    Reads all paths through the same bounded readers as `recovery-eval`;
    this MCP request is capped at 64 evidence documents. The result is
    representation-level only and returns `checks_not_performed` verbatim.
    This does not run Core or verify evidence. It is not Evidence
    acceptance, a verdict, or grade promotion.

    Args:
        record_path: Path to the declared record.
        evidence_paths: Nonempty paths to declared evaluation documents
            (at most 64).

    Returns:
        JSON with `recovery` on success or redacted `error` on failure.
    """
    if not _valid_declared_path(record_path):
        return _err("record_path must be a nonempty single-line path")
    if not isinstance(evidence_paths, list) or not evidence_paths:
        return _err("evidence_paths must be a nonempty list")

    from agent.recovery_eval import MAX_RECOVERY_EVIDENCE_DOCUMENTS, run_eval

    if len(evidence_paths) > MAX_RECOVERY_EVIDENCE_DOCUMENTS:
        return _err(
            "evidence_paths exceeds the maximum of "
            f"{MAX_RECOVERY_EVIDENCE_DOCUMENTS} documents"
        )
    for index, path in enumerate(evidence_paths):
        if not _valid_declared_path(path):
            return _err(
                f"evidence_paths[{index}] must be a nonempty single-line path"
            )
    declared_paths = [record_path, *evidence_paths]

    try:
        recovery = run_eval(
            argparse.Namespace(
                record=record_path,
                evidence=evidence_paths,
                output=None,
            )
        )
    except (OSError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"recovery": recovery})


@mcp.tool()
def signature_eval(
    envelope_path: str,
    expected_subject: str | None = None,
    expected_producer_key: str | None = None,
    revocation_list_path: str | None = None,
    key_registry_path: str | None = None,
    registry_signature_path: str | None = None,
    revocation_signature_path: str | None = None,
    reference_time: str | None = None,
    max_age_seconds: StrictInt | None = None,
    min_revocation_version: StrictInt | None = None,
) -> str:
    """Fold a declared producer-signature envelope and caller-declared pins.

    This is representation-level evaluation only: it does not verify the
    envelope signature, run Core or spawn a subprocess. It returns the
    route's `checks_not_performed` verbatim and adds no authority. This is not
    Evidence acceptance, a verdict, or grade promotion.

    Args:
        envelope_path: Path to the declared producer-signature envelope.
        expected_subject: Optional caller-declared subject digest.
        expected_producer_key: Optional caller-declared producer key id.
        revocation_list_path: Optional declared revocation-list path.
        key_registry_path: Optional declared producer-key registry path.
        registry_signature_path: Optional signature wrapper for the registry.
        revocation_signature_path: Optional signature wrapper for the list.
        reference_time: Optional caller-declared RFC3339 time.
        max_age_seconds: Optional declared envelope freshness window.
        min_revocation_version: Optional minimum `list_version` the
            declared `mumei.key-revocation-list/v2` must reach. Needs
            a revocation_signature_path (and revocation_key on
            signature_verify) — currency only counts on a signed list.

    Returns:
        JSON with `evaluation` on success or a path-redacted `error`.
    """
    path_arguments = (
        ("envelope_path", envelope_path, False),
        ("revocation_list_path", revocation_list_path, True),
        ("key_registry_path", key_registry_path, True),
        ("registry_signature_path", registry_signature_path, True),
        ("revocation_signature_path", revocation_signature_path, True),
    )
    declared_paths = []
    for name, path, optional in path_arguments:
        if path is None and optional:
            continue
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
        declared_paths.append(path)
    for name, value in (
        ("expected_subject", expected_subject),
        ("expected_producer_key", expected_producer_key),
        ("reference_time", reference_time),
    ):
        if value is not None and not isinstance(value, str):
            return _err(f"{name} must be a string")
    for name, value in (
        ("max_age_seconds", max_age_seconds),
        ("min_revocation_version", min_revocation_version),
    ):
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            return _err(f"{name} must be an integer")

    from agent.signature_eval import run_eval

    try:
        evaluation = run_eval(
            argparse.Namespace(
                envelope=envelope_path,
                expected_subject=expected_subject,
                expected_producer_key=expected_producer_key,
                revocation_list=revocation_list_path,
                key_registry=key_registry_path,
                registry_signature=registry_signature_path,
                revocation_signature=revocation_signature_path,
                reference_time=reference_time,
                max_age_seconds=max_age_seconds,
                min_revocation_version=min_revocation_version,
                output=None,
            )
        )
    except (OSError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"evaluation": evaluation})


@mcp.tool()
def signature_verify(
    envelope_path: str,
    producer_key: str,
    expected_subject: str | None = None,
    expected_producer_key: str | None = None,
    revocation_list_path: str | None = None,
    key_registry_path: str | None = None,
    registry_signature_path: str | None = None,
    revocation_signature_path: str | None = None,
    reference_time: str | None = None,
    max_age_seconds: StrictInt | None = None,
    min_revocation_version: StrictInt | None = None,
    registry_key: str | None = None,
    revocation_key: str | None = None,
) -> str:
    """Verify a declared envelope under caller-declared Ed25519 keys.

    This performs Ed25519 verification under the supplied public keys
    without running Core or spawning a subprocess. It returns the route's
    `checks_not_performed` verbatim and adds no authority. This is not
    Evidence acceptance, a verdict, or grade promotion.

    Args:
        envelope_path: Path to the declared producer-signature envelope.
        producer_key: Caller-declared raw Ed25519 public key in hex.
        expected_subject: Optional caller-declared subject digest.
        expected_producer_key: Optional caller-declared producer key id.
        revocation_list_path: Optional declared revocation-list path.
        key_registry_path: Optional declared producer-key registry path.
        registry_signature_path: Optional signature wrapper for the registry.
        revocation_signature_path: Optional signature wrapper for the list.
        reference_time: Optional caller-declared RFC3339 time.
        max_age_seconds: Optional declared envelope freshness window.
        min_revocation_version: Optional minimum `list_version` the
            declared `mumei.key-revocation-list/v2` must reach. Needs
            a revocation_signature_path (and revocation_key on
            signature_verify) — currency only counts on a signed list.
        registry_key: Optional caller-declared registry signer public key.
        revocation_key: Optional caller-declared revocation signer public key.

    Returns:
        JSON with `verification` on success or a path-redacted `error`.
    """
    path_arguments = (
        ("envelope_path", envelope_path, False),
        ("revocation_list_path", revocation_list_path, True),
        ("key_registry_path", key_registry_path, True),
        ("registry_signature_path", registry_signature_path, True),
        ("revocation_signature_path", revocation_signature_path, True),
    )
    declared_paths = []
    for name, path, optional in path_arguments:
        if path is None and optional:
            continue
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
        declared_paths.append(path)
    if not isinstance(producer_key, str):
        return _err("producer_key must be a string")
    for name, value in (
        ("expected_subject", expected_subject),
        ("expected_producer_key", expected_producer_key),
        ("reference_time", reference_time),
        ("registry_key", registry_key),
        ("revocation_key", revocation_key),
    ):
        if value is not None and not isinstance(value, str):
            return _err(f"{name} must be a string")
    for name, value in (
        ("max_age_seconds", max_age_seconds),
        ("min_revocation_version", min_revocation_version),
    ):
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            return _err(f"{name} must be an integer")

    from agent.signature_verify import run_verify

    try:
        verification = run_verify(
            argparse.Namespace(
                envelope=envelope_path,
                producer_key=producer_key,
                expected_subject=expected_subject,
                expected_producer_key=expected_producer_key,
                revocation_list=revocation_list_path,
                key_registry=key_registry_path,
                registry_signature=registry_signature_path,
                revocation_signature=revocation_signature_path,
                reference_time=reference_time,
                max_age_seconds=max_age_seconds,
                min_revocation_version=min_revocation_version,
                registry_key=registry_key,
                revocation_key=revocation_key,
                output=None,
            )
        )
    except (OSError, ValueError) as exc:
        return _err(_redact_declared_paths(str(exc), declared_paths))
    return _ok({"verification": verification})


def _redact_declared_paths(text: str, declared: list[str]) -> str:
    # Failure text goes to a model: declared checkout-local paths
    # stay out of it — basenames only.
    replacements = []
    for p in declared:
        if not p:
            continue
        base = os.path.basename(p) or "<path>"
        candidates = [p]
        try:
            candidates.append(str(Path(p).resolve()))
        except (OSError, RuntimeError, ValueError):
            pass
        for candidate in candidates:
            replacements.append((candidate, base))
            escaped = repr(candidate)[1:-1]
            if escaped != candidate:
                replacements.append((escaped, base))
    for candidate, base in sorted(
        replacements, key=lambda replacement: len(replacement[0]), reverse=True
    ):
        text = text.replace(candidate, base)
    return text


def _valid_declared_path(path: Any) -> bool:
    return (
        isinstance(path, str)
        and bool(path)
        and "\n" not in path
        and "\x00" not in path
    )


@mcp.tool()
def verify_attempt(
    core_path: str,
    source_path: str,
    solver_timeout_ms: int = 5000,
    solver_resource_limit: int = 1000000,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Run `evidence verify-source` as one declared attempt (produce+consume).

    Executes the same declared attempt the `verify-attempt` CLI route
    runs — the request fingerprint binds the Core executable's bytes,
    the source bytes and the solver budgets — then, only on a selected
    (`exited`, `exit_code == 0`) result, runs the live representation
    check and evaluates acceptance. A selected run reports
    `discharged_checks` — `claim_truth`, `file_identity`,
    `freshness`, `producer_authenticity` and
    `semantic_correspondence` — with `artifact_semantics` in
    `checks_not_performed`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        source_path: Absolute path to the declared .mm source file.
        solver_timeout_ms: Bounded solver budget in milliseconds.
        solver_resource_limit: Bounded solver resource limit.
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the `mumei.verify-attempt-report/v1`
        document — on success, or `error` on a declared failure. When a
        result is selected the report carries `candidate`,
        `evidence_check` and `acceptance` (`accepted: true` only when
        the check binds the current candidate and is `"valid"`).
        Acceptance stays representation-level.
    """
    try:
        from agent.verify_attempt import run_attempt
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (("core_path", core_path), ("source_path", source_path)):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    for name, value in (
        ("solver_timeout_ms", solver_timeout_ms),
        ("solver_resource_limit", solver_resource_limit),
        ("attempt_timeout_ms", attempt_timeout_ms),
    ):
        if type(value) is not int or value < 1:
            return _err(f"{name} must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        source=source_path,
        solver_timeout=str(solver_timeout_ms),
        solver_resource_limit=str(solver_resource_limit),
        attempt_timeout=attempt_timeout_ms,
        check_timeout=None,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_attempt(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(str(exc), [core_path, source_path])
        )
    return _ok({"report": report})


@mcp.tool()
def verify_recheck(
    core_path: str,
    evidence_path: str,
    source_path: str,
    solver_timeout_ms: int = 5000,
    solver_resource_limit: int = 1000000,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Recheck a saved Evidence record against a declared source.

    Runs `evidence recheck-source` as one declared attempt — the same
    wiring as the `verify-recheck` CLI route. The declared budget must
    match the producer's explicit budget, and `recheck` is claimed only
    for uniquely-mapped exit codes (0 `consistent`, 3 `inconclusive`);
    mid-run drift reports `inputs_changed` with no claimed outcome. A
    `consistent` recheck reports `discharged_checks` —
    `claim_truth`, `freshness` and `semantic_correspondence` — with
    the remaining checks in `checks_not_performed`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        evidence_path: Absolute path to the declared saved
            `mumei.verification-evidence/v1` record (at most 64 KiB).
        source_path: Absolute path to the declared .mm source file; the
            record's own labels/paths are never read.
        solver_timeout_ms: Solver budget in milliseconds — must equal
            the producer's explicit budget.
        solver_resource_limit: Solver resource limit — same rule.
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the `mumei.verify-recheck-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.verify_recheck import run_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("evidence_path", evidence_path),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    for name, value in (
        ("solver_timeout_ms", solver_timeout_ms),
        ("solver_resource_limit", solver_resource_limit),
        ("attempt_timeout_ms", attempt_timeout_ms),
    ):
        if type(value) is not int or value < 1:
            return _err(f"{name} must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        evidence=evidence_path,
        source=source_path,
        solver_timeout=str(solver_timeout_ms),
        solver_resource_limit=str(solver_resource_limit),
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, evidence_path, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def verify_accept(
    core_path: str,
    evidence_path: str,
    source_path: str,
    solver_timeout_ms: int = 5000,
    solver_resource_limit: int = 1000000,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Evaluate a saved Evidence record's source-side acceptance.

    Runs `evidence accept-source` as one declared attempt — the same
    wiring as the `verify-accept` CLI route: the record must parse AND
    still match a fresh same-profile verification. The declared budget
    must match the producer's explicit budget, and `acceptance` is
    claimed only for uniquely-mapped exit codes (0 `accepted`,
    3 `inconclusive`); mid-run drift reports `inputs_changed` with no
    claimed outcome. An `accepted` run reports `discharged_checks` —
    `claim_truth`, `freshness` and `semantic_correspondence` — with
    the remaining checks in `checks_not_performed`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        evidence_path: Absolute path to the declared saved
            `mumei.verification-evidence/v1` record (at most 64 KiB).
        source_path: Absolute path to the declared .mm source file; the
            record's own labels/paths are never read.
        solver_timeout_ms: Solver budget in milliseconds — must equal
            the producer's explicit budget.
        solver_resource_limit: Solver resource limit — same rule.
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the `mumei.verify-accept-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.verify_accept import run_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("evidence_path", evidence_path),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    for name, value in (
        ("solver_timeout_ms", solver_timeout_ms),
        ("solver_resource_limit", solver_resource_limit),
        ("attempt_timeout_ms", attempt_timeout_ms),
    ):
        if type(value) is not int or value < 1:
            return _err(f"{name} must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        evidence=evidence_path,
        source=source_path,
        solver_timeout=str(solver_timeout_ms),
        solver_resource_limit=str(solver_resource_limit),
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, evidence_path, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def verify_schedule(
    request_path: str,
    adapters_path: str,
    argv_map_path: str,
    policy_path: str,
    source_path: str,
    observations_path: str | None = None,
    max_attempts: int = 8,
    memory_bound_mb: int | None = None,
    core_path: str | None = None,
    core_requirement_path: str | None = None,
    core_requirement_list_path: str | None = None,
) -> str:
    """Run the declared plan/dispatch/observe/fallback schedule.

    The same wiring as the `verify-schedule` CLI route: declared
    route requirements, adapter manifests, planner policy, optional
    stamped runtime observations, the source and the host's argv map
    (adapter_id → argv) feed `run_attempt_schedule`, and the
    `mumei.attempt-schedule/v1` descriptor is returned. The schedule
    is a dispatch record only — a `selected` outcome names which
    adapter produced a declared-success exit without a declared
    `failed`/`inconclusive` self-report marker, never an Evidence
    acceptance.

    Args:
        request_path: Absolute path to the declared
            RouteRequirements/ResultContract JSON.
        adapters_path: Absolute path to the declared JSON array of
            adapter manifests.
        argv_map_path: Absolute path to the declared JSON object
            mapping adapter_id to its argv array.
        policy_path: Absolute path to the declared PlannerPolicy JSON.
        source_path: Absolute path to the declared .mm source file.
        observations_path: Optional absolute path to a declared JSON
            array of stamped runtime observations.
        max_attempts: Bounded schedule attempts across all adapters
            (at most 8).
        memory_bound_mb: Optional declared RLIMIT_AS ceiling per
            attempt child.
        core_path: Optional absolute path to a declared Core
            executable; when the schedule selects an attempt, its
            captured output runs through the Core representation check
            and the record carries ``evidence_check`` /
            ``evidence_acceptance`` — a representation check only,
            never an Evidence acceptance.
        core_requirement_path: Optional absolute path to a declared
            ``mumei.evidence-requirement/v1`` document; requires
            ``core_path``. With it the selected attempt's captured
            output runs through ``core evidence accept --stdin --json
            --requirement PATH`` and ``evidence_check`` records Core's
            declared verdict — still a dispatch observation on
            ``mumei.attempt-schedule/v1``, never a grade or claim
            verdict.
        core_requirement_list_path: Optional absolute path to a
            declared ``mumei.evidence-requirement-list/v1`` document;
            requires ``core_path`` and conflicts with
            ``core_requirement_path``. With it the selected attempt's
            captured output runs through ``core evidence accept --stdin
            --json --requirement-list PATH`` — the conjunctive
            requirement-set check — and ``evidence_check`` records
            Core's declared verdict the same way.

    Returns:
        JSON with `report` — the `mumei.attempt-schedule/v1`
        descriptor — on success, or `error` on a declared failure.
    """
    try:
        from agent.attempt_schedule import MAX_SCHEDULE_ATTEMPTS
        from agent.verify_schedule import run_schedule
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    paths = {
        "request_path": request_path,
        "adapters_path": adapters_path,
        "argv_map_path": argv_map_path,
        "policy_path": policy_path,
        "source_path": source_path,
    }
    if observations_path is not None:
        paths["observations_path"] = observations_path
    if core_path is not None:
        paths["core_path"] = core_path
    if core_requirement_path is not None:
        paths["core_requirement_path"] = core_requirement_path
    if core_requirement_list_path is not None:
        paths["core_requirement_list_path"] = core_requirement_list_path
    for name, path in paths.items():
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if core_requirement_path is not None and core_path is None:
        return _err("core_requirement_path requires core_path")
    if core_requirement_list_path is not None and core_path is None:
        return _err("core_requirement_list_path requires core_path")
    if (
        core_requirement_path is not None
        and core_requirement_list_path is not None
    ):
        return _err(
            "core_requirement_list_path conflicts with core_requirement_path"
        )
    if (
        type(max_attempts) is not int
        or max_attempts < 1
        or max_attempts > MAX_SCHEDULE_ATTEMPTS
    ):
        return _err("max_attempts must be an integer in [1, 8]")
    if memory_bound_mb is not None and (
        type(memory_bound_mb) is not int or memory_bound_mb < 1
    ):
        return _err("memory_bound_mb must be a positive integer")

    args = argparse.Namespace(
        request=request_path,
        adapters=adapters_path,
        argv_map=argv_map_path,
        policy=policy_path,
        observations=observations_path,
        source=source_path,
        max_attempts=max_attempts,
        success_exit_code=None,
        memory_bound_mb=memory_bound_mb,
        core=core_path,
        core_requirement=core_requirement_path,
        core_requirement_list=core_requirement_list_path,
        output=None,
    )
    try:
        report = run_schedule(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(str(exc), list(paths.values()))
        )
    return _ok({"report": report})


@mcp.tool()
def verify_plan(
    request_path: str,
    adapters_path: str,
    policy_path: str,
    observations_path: str | None = None,
) -> str:
    """Plan one declared route through the adapter registry.

    The same wiring as the `verify-plan` CLI route: declared route
    requirements, adapter manifests, planner policy and optional
    stamped runtime observations feed `registry.plan`, and the
    `mumei.verification-plan/v1` descriptor is returned — the
    selected adapter, its effective non-secret settings,
    per-candidate selection/exclusion reasons and the fallback
    origin. Planning only: nothing is spawned, dispatched or
    accepted.

    Args:
        request_path: Absolute path to the declared
            RouteRequirements/ResultContract JSON.
        adapters_path: Absolute path to the declared JSON array of
            adapter manifests.
        policy_path: Absolute path to the declared PlannerPolicy JSON.
        observations_path: Optional absolute path to a declared JSON
            array of stamped runtime observations.

    Returns:
        JSON with `report` — the `mumei.verification-plan/v1`
        descriptor — on success, or `error` on a declared failure.
    """
    try:
        from agent.verify_schedule import run_plan
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    paths = {
        "request_path": request_path,
        "adapters_path": adapters_path,
        "policy_path": policy_path,
    }
    if observations_path is not None:
        paths["observations_path"] = observations_path
    for name, path in paths.items():
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")

    args = argparse.Namespace(
        request=request_path,
        adapters=adapters_path,
        policy=policy_path,
        observations=observations_path,
        output=None,
    )
    try:
        report = run_plan(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(str(exc), list(paths.values()))
        )
    return _ok({"report": report})


@mcp.tool()
def evidence_check_adapter(
    core_path: str,
    manifest_path: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Check a saved adapter manifest's static Core representation.

    Feeds the declared manifest bytes to `evidence check-adapter
    --stdin --json` as one declared attempt — the same wiring as the
    `evidence-check-adapter` CLI route. Selection requires Core's exact
    representation diagnostic and agreement with the local
    `AdapterDescriptor.from_manifest` view of attempt argv, stdin and
    verdict-marker count. Declared argv/stdin remain inert; markers are
    self-report vocabulary and `max_memory_mb` is a declared ceiling.
    The report does not echo adapter ids, argv, stdin, markers or manifest
    content. The route does not execute an adapter, assess command safety
    or host policy, enforce resources, claim producer authenticity, accept
    Evidence or promote a grade. Selection is only a manifest-declared-
    success exit; input drift suppresses selection.

    Args:
        core_path: Absolute path to the mumei Core executable.
        manifest_path: Absolute path to the saved
            `mumei.verifier-adapter/v1` manifest (at most 64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds
            (at most 60000).

    Returns:
        JSON with `report` — the
        `mumei.evidence-check-adapter-report/v1` document — on success,
        or `error` on a declared failure.
    """
    try:
        from agent.evidence_check_adapter import run_check_adapter
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("manifest_path", manifest_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        manifest=manifest_path,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_check_adapter(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(_redact_declared_paths(str(exc), [core_path, manifest_path]))
    return _ok({"report": report})


@mcp.tool()
def evidence_check_schedule(
    core_path: str,
    schedule_path: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Check a saved attempt schedule's static Core representation.

    Feeds the declared schedule bytes to `evidence check-schedule
    --stdin --json` as one declared attempt — the same wiring as the
    `evidence-check-schedule` CLI route. Selection requires Core's exact
    representation and consistency diagnostic; a `selected` schedule
    outcome names only a manifest-declared-success exit, never Evidence
    acceptance or grade promotion. Mid-run drift reports `inputs_changed`
    with no claimed outcome.

    Args:
        core_path: Absolute path to the mumei Core executable.
        schedule_path: Absolute path to the saved
            `mumei.attempt-schedule/v1` document (at most 64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds
            (at most 60000).

    Returns:
        JSON with `report` — the
        `mumei.evidence-check-schedule-report/v1` document — on success,
        or `error` on a declared failure.
    """
    try:
        from agent.evidence_check_schedule import run_check_schedule
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("schedule_path", schedule_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        schedule=schedule_path,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_check_schedule(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, schedule_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def evidence_check(
    core_path: str,
    evidence_path: str,
    attempt_timeout_ms: int = 30000,
    expected_adapter: str | None = None,
) -> str:
    """Run the Core representation check on a saved Evidence record.

    Feeds the declared record's bytes to `evidence check --stdin --json`
    as one declared attempt — the same wiring as the `evidence-check`
    CLI route. `representation` is claimed only when the child exits 0
    with the recognised v1 diagnostic; mid-run drift reports
    `inputs_changed` with no claimed outcome.

    Args:
        core_path: Absolute path to the mumei Core executable.
        evidence_path: Absolute path to the declared saved
            `mumei.verification-evidence/v1` record (at most 64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds
            (at most 60000).
        expected_adapter: Optional declared producer adapter id the
            record must name; declared identity only, not producer
            authenticity.

    Returns:
        JSON with `report` — the `mumei.evidence-check-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.evidence_check_route import run_check
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("evidence_path", evidence_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        evidence=evidence_path,
        attempt_timeout=attempt_timeout_ms,
        expected_adapter=expected_adapter,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_check(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(str(exc), [core_path, evidence_path])
        )
    return _ok({"report": report})


@mcp.tool()
def evidence_check_attempt_acceptance(
    core_path: str,
    acceptance_path: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Check a saved evidence-check acceptance's static representation.

    Feeds the declared acceptance bytes to
    `evidence check-attempt-acceptance --stdin --json` as one declared
    attempt — the same wiring as the CLI route. Core checks representation
    and producer consistency only; the producer's `accepted` binding is not
    Core Evidence acceptance, and `candidate_match` is not rechecked. There
    is no Core check rerun, claim-truth, producer-authenticity, freshness, or
    grade-promotion claim. Selection means only valid representation and
    producer consistency with unchanged inputs.

    Args:
        core_path: Absolute path to the mumei Core executable.
        acceptance_path: Absolute path to the saved
            `mumei.evidence-check-acceptance/v1` document (at most 64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds
            (at most 60000).

    Returns:
        JSON with `report` — the
        `mumei.evidence-check-attempt-acceptance-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.evidence_check_attempt_acceptance import (
            run_check_attempt_acceptance,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("acceptance_path", acceptance_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        acceptance=acceptance_path,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_check_attempt_acceptance(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, acceptance_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def evidence_check_list(
    core_path: str,
    evidence_path: str,
    attempt_timeout_ms: int = 30000,
    expected_adapter: str | None = None,
) -> str:
    """Run the Core representation check on a saved Evidence list envelope.

    Feeds the declared envelope's bytes to
    `evidence check-list --stdin --json` as one declared attempt — the
    same wiring as the `evidence-check-list` CLI route. `representation`
    is claimed only when the child exits 0 with the recognised
    list-family diagnostic; mid-run drift reports `inputs_changed` with
    no claimed outcome. Representation admission is not consistency:
    `cross_record_consistency` stays in `checks_not_performed`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        evidence_path: Absolute path to the declared saved
            `mumei.verification-evidence-list/v1` envelope (at most
            64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds
            (at most 60000).
        expected_adapter: Optional declared producer adapter id every
            record must name; declared identity only, not producer
            authenticity.

    Returns:
        JSON with `report` — the `mumei.evidence-check-list-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.evidence_check_list import run_check_list
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("evidence_path", evidence_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        evidence=evidence_path,
        attempt_timeout=attempt_timeout_ms,
        expected_adapter=expected_adapter,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_check_list(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(str(exc), [core_path, evidence_path])
        )
    return _ok({"report": report})


@mcp.tool()
def evidence_accept_list(
    core_path: str,
    list_path: str,
    requirement_path: str = "",
    requirement_list_path: str = "",
    attempt_timeout_ms: int = 30000,
) -> str:
    """Run Core's declared-requirement acceptance over a saved Evidence list.

    The list bytes are fed to `evidence accept-list --stdin --json` as
    one declared attempt. Supply exactly one of a single requirement
    or a conjunctive requirement list. A validated aggregate verdict
    is Core's declared-requirement normalization over representation
    plus cross-record pin agreement; it does not establish claim truth,
    producer authenticity, freshness, tool execution or grade promotion.
    Selection is a declared-success exit, not a grade promotion.

    Args:
        core_path: Absolute path to the mumei Core executable.
        list_path: Absolute path to the saved
            `mumei.verification-evidence-list/v1` envelope (at most
            64 KiB).
        requirement_path: Optional absolute path to one
            `mumei.evidence-requirement/v1` document. Mutually exclusive
            with `requirement_list_path`.
        requirement_list_path: Optional absolute path to one conjunctive
            `mumei.evidence-requirement-list/v1` document. Mutually exclusive
            with `requirement_path`.
        attempt_timeout_ms: Declared attempt bound in milliseconds
            (at most 60000).

    Returns:
        JSON with `report` — the `mumei.evidence-accept-list-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.evidence_accept_list import run_accept_list
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    if not _valid_declared_path(core_path):
        return _err("core_path must be a nonempty single-line path")
    if not _valid_declared_path(list_path):
        return _err("list_path must be a nonempty single-line path")
    if bool(requirement_path) == bool(requirement_list_path):
        return _err(
            "exactly one of requirement_path or requirement_list_path is required"
        )
    declared_requirement = requirement_path or requirement_list_path
    if not _valid_declared_path(declared_requirement):
        return _err("requirement path must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        list_path=list_path,
        requirement=requirement_path or None,
        requirement_list=requirement_list_path or None,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_accept_list(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc),
                [core_path, list_path, declared_requirement],
            )
        )
    return _ok({"report": report})


@mcp.tool()
def evidence_check_consistency(
    core_path: str,
    evidence_path: str,
    attempt_timeout_ms: int = 30000,
    expected_adapter: str | None = None,
) -> str:
    """Run the Core cross-record consistency check on a saved envelope.

    Feeds the declared envelope's bytes to
    `evidence check-consistency --stdin --json` as one declared
    attempt — the same wiring as the `evidence-check-consistency`
    CLI route. Both `consistent` outcomes select: the completed check
    is the contract. Mid-run drift reports `inputs_changed` with no
    claimed outcome. Pin agreement is not correctness:
    `pin_correctness` stays in `checks_not_performed`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        evidence_path: Absolute path to the declared saved
            `mumei.verification-evidence-list/v1` envelope (at most
            64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds
            (at most 60000).
        expected_adapter: Optional declared producer adapter id every
            record must name; declared identity only, not producer
            authenticity.

    Returns:
        JSON with `report` — the
        `mumei.evidence-check-consistency-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.evidence_check_consistency import run_check_consistency
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("evidence_path", evidence_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        evidence=evidence_path,
        attempt_timeout=attempt_timeout_ms,
        expected_adapter=expected_adapter,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_check_consistency(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(str(exc), [core_path, evidence_path])
        )
    return _ok({"report": report})


@mcp.tool()
def native_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Recheck a native bundle against a declared source (C02/C10).

    Runs `native-bundle recheck-llvm` as one declared attempt — the
    same wiring as the `native-recheck` CLI route. `recheck` is
    claimed only for uniquely-mapped exit codes (0 `equivalent`,
    3 `inconclusive`); mid-run drift reports `inputs_changed` with no
    claimed outcome. An `equivalent` recheck reports `discharged_checks`
    — `artifact_semantics` and `claim_truth` — with the remaining
    checks in `checks_not_performed`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the `mumei.native-recheck-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.native_recheck import run_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_accept(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Evaluate native artifact acceptance on a declared bundle (C02/C10).

    Runs `native-bundle accept-artifact` as one declared attempt — the
    same wiring as the `native-accept` CLI route. `acceptance` is
    claimed only for uniquely-mapped exit codes (0 `accepted`,
    3 `inconclusive`); mid-run drift reports `inputs_changed` with no
    claimed outcome. An `accepted` run reports `discharged_checks` —
    `artifact_semantics` and `claim_truth` — with the remaining checks
    in `checks_not_performed`. The produced acceptance descriptor is
    anonymous, so no evidence candidate is emitted.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the `mumei.native-accept-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.native_accept import run_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_object_accept(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Accept bounded object-stage machine-code correspondence (C10).

    Runs `native-bundle accept-object --expected-build-id <id> --json` as
    one declared attempt —
    the same wiring as the `native-object-accept` CLI route. Acceptance
    is claimed only for a validated
    `mumei.native-evidence-acceptance/v1` or
    `mumei.native-evidence-acceptance/v2` descriptor on exit 0 with
    unchanged inputs; exit 3 is inconclusive and exit 1 claims no outcome.
    The agent-owned
    `object_translation_correspondence` check is discharged only through
    Core's `object_source_machine_code_correspondence`.

    This is bounded object-stage machine-code acceptance under an assumed,
    not validated, register convention and the stated input domain. It emits
    no evidence candidate, is not reusable Evidence or a certificate, does not
    promote a grade, and is not a recovery performer. Here
    `object_translation_correspondence`
    means only profile-bounded source-to-object machine-code correspondence,
    not universal object TV. Core's `machine_code_entry_wrapper_tv` is
    consumed only when the validated descriptor lists it in
    `checks_performed`. When applicable, it checks one unconditional call
    from `main` to `__mumei_user_main`, returning the low 32 bits of its
    result; applicability requires both object symbols and a supported
    `__mumei_user_main` source signature. This makes no CRT, loader, OS
    exit-status, ABI, or runtime claim; `os_exit_status_observation` remains
    a separate runtime-observation check and is not discharged. Broader C
    entry-wrapper behavior, CRT, loader/libc, ABI/runtime semantics, optimizer
    semantics, producer authenticity and historical execution remain outside
    the claim.
    Core #1233's scalar-f64 function check is consumed only when listed in
    `checks_performed`; it is limited to Core's f64 profile with XMM
    argument/result registers assumed, not validated. MXCSR RNE, masked
    exceptions, FTZ/DAZ-off assumptions and NaN payload bits remain
    unestablished and not performed; the agent never discharges the
    external-callee, MXCSR, or NaN-payload assumption markers even if a
    descriptor lists them as performed. Direct-call f64 arguments are
    admitted only under Core's exact-bits obligation (NaN-aware match, then
    an exact-bit proof against the XMM argument); computed f64 arguments
    without provably identical bits and f64 tail calls fail closed. This is
    not an IEEE-754 conformance, ABI, runtime, or full object-TV claim.
    Core's `machine_code_composite_register_aggregate_tv` is consumed only
    when listed in `checks_performed`. It covers one- through sixteen-leaf
    struct parameters and direct-call struct arguments, and struct results
    of at most four leaves (at most three integer leaves in rax/rdx/rcx and
    at most two f64 leaves in xmm0/xmm1), with integer and/or f64 leaves; an
    i128/u128 leaf occupies two consecutive integer slots, low half first.
    Integer leaves take the next register in rdi–r9 and f64 leaves the next
    in xmm0–xmm7; leaves without a free register in their class are passed on
    the argument stack in declaration order, as LLVM lowers scalar stack
    arguments. Four-integer-leaf results (hidden sret) and three-f64-leaf
    results (x87) fail closed. One- and two-leaf values use Core's existing
    assumed SysV eightbyte convention; aggregates wider than two leaves
    assume LLVM first-class aggregate lowering, not SysV C-ABI classification,
    and `machine_code_tv_sysv_memory_class_aggregate_abi` stays not performed.
    This makes no ABI, runtime or full object-TV claim.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared native-bundle directory
            and its declared members.
        source_path: Absolute path to the declared .mm source file.
        expected_build_id: SHA-256 of native-bundle.json obtained through
            a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-object-accept-report/v1` document — on success, or
        `error` on a declared failure.
    """
    try:
        from agent.native_object_accept import run_object_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_object_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_object_acceptance_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    descriptor_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Replay a saved native accept-object descriptor (C10).

    Runs `native-bundle recheck-object-acceptance` as one declared attempt —
    the same wiring as the `native-object-acceptance-recheck` CLI route. The
    saved descriptor must pass the `native_object_accept` descriptor
    validation under an object-translation scope before dispatch. Core reruns
    `accept-object`, recomputes `evidence_fingerprint` and exits 0 only when
    the saved descriptor equals the fresh one: `object_acceptance_recheck` is
    then `consistent` and the descriptor's checks are discharged as
    `native_object_accept` does. Exit 3 is `inconclusive`; exit 1 (stale,
    tampered or foreign descriptor, or any static failure) and mid-run drift
    claim nothing. Consistency does not authenticate the descriptor or its
    producer.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory.
        source_path: Absolute path to the declared .mm source file (at most
            64 KiB); the bundle's own labels/paths are never read.
        descriptor_path: Absolute path to the saved `accept-object --json`
            descriptor: a regular file, not a symlink, at most 1 MiB.
        expected_build_id: SHA-256 of native-bundle.json obtained through a
            separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-object-acceptance-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_object_acceptance_recheck import (
            run_object_acceptance_recheck,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    declared = [core_path, bundle_dir, source_path, descriptor_path]
    for name, path in zip(
        ("core_path", "bundle_dir", "source_path", "descriptor_path"), declared
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        descriptor=descriptor_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_object_acceptance_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(_redact_declared_paths(str(exc), declared))
    return _ok({"report": report})


@mcp.tool()
def native_artifact_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Replay the native artifact recheck on a declared bundle (C02/C10).

    Runs `native-bundle recheck-artifact` as one declared attempt — the
    same wiring as the `native-artifact-recheck` CLI route.
    `artifact_recheck` is claimed only for uniquely-mapped exit codes
    (0 `reproduced`, 3 `inconclusive`); mid-run drift reports
    `inputs_changed` with no claimed outcome. A `reproduced` run reports
    `discharged_checks` — `artifact_semantics` and `claim_truth` — with
    the remaining checks in `checks_not_performed`. The produced stdout
    is a fixed diagnostic line, so no evidence candidate is emitted.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-artifact-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_artifact_recheck import run_artifact_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_artifact_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_exit_status_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Replay the native exit-status recheck on a declared bundle (C02/C10).

    Runs `native-bundle recheck-exit-status` as one declared attempt —
    the same wiring as the `native-exit-status-recheck` CLI route. The
    Core runs the whole artifact-reproduction chain, then executes the
    byte-identical reproduced program once and compares its OS exit
    status against the record pin. `exit_status_recheck` is claimed
    only for uniquely-mapped exit codes (0 `reproduced`, 3
    `inconclusive`); mid-run drift reports `inputs_changed` with no
    claimed outcome. A `reproduced` run reports `discharged_checks` —
    `artifact_semantics`, `claim_truth` and
    `os_exit_status_observation` — with the remaining C02 and runtime
    checks in `checks_not_performed`. The fixed diagnostic stdout has
    no bound carrier and is not a recovery performer. Every outcome
    echoes `expected_build_id`, so the report can serve as the record
    for accepted sibling evidence with the same Core-authenticated ID.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-exit-status-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_exit_status_recheck import run_exit_status_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_exit_status_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_exit_status_accept(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Evaluate native exit-status acceptance on a declared bundle (C02/C10).

    Runs `native-bundle accept-exit-status` as one declared attempt —
    the same wiring as the `native-exit-status-accept` CLI route. The
    Core runs the whole artifact-reproduction chain, then executes the
    byte-identical reproduced program once under a 30-second bound and
    compares its OS exit status against the record pin.
    `acceptance` is claimed only for uniquely-mapped exit codes
    (0 `accepted`, 3 `inconclusive`); mid-run drift reports
    `inputs_changed` with no claimed outcome. An `accepted` run reports
    `discharged_checks` — `artifact_semantics`, `claim_truth` and
    `os_exit_status_observation` — with the remaining C02 and runtime
    checks in `checks_not_performed`. Its bound acceptance descriptor
    can recover that observation through `recovery-eval`. Every outcome
    echoes `expected_build_id`; accepted sibling reports sharing that
    Core-authenticated ID can recover one another's channel checks.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-exit-status-accept-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_exit_status_accept import run_exit_status_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_exit_status_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_stdout_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Replay the native stdout recheck on a declared bundle (C02/C10).

    Runs `native-bundle recheck-stdout` as one declared attempt —
    the same wiring as the `native-stdout-recheck` CLI route. The
    Core runs the whole artifact-reproduction chain, then executes the
    byte-identical reproduced program once and compares the SHA-256 of
    its captured stdout against the record pin. `stdout_recheck` is
    claimed only for uniquely-mapped exit codes (0 `reproduced`, 3
    `inconclusive`); mid-run drift reports `inputs_changed` with no
    claimed outcome. A `reproduced` run reports `discharged_checks` —
    `artifact_semantics`, `claim_truth` and `os_stdout_observation` —
    with the remaining C02 and runtime checks in
    `checks_not_performed`. The fixed diagnostic stdout has no bound
    carrier and is not a recovery performer. Every outcome echoes
    `expected_build_id`, so the report can serve as the record for
    accepted sibling evidence with the same Core-authenticated ID.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-stdout-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_stdout_recheck import run_stdout_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_stdout_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_stdout_accept(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Evaluate native stdout acceptance on a declared bundle (C02/C10).

    Runs `native-bundle accept-stdout` as one declared attempt —
    the same wiring as the `native-stdout-accept` CLI route. The
    Core runs the whole artifact-reproduction chain, then executes the
    byte-identical reproduced program once under a 30-second bound and
    compares the SHA-256 of its captured stdout against the record pin.
    `acceptance` is claimed only for uniquely-mapped exit codes
    (0 `accepted`, 3 `inconclusive`); mid-run drift reports
    `inputs_changed` with no claimed outcome. An `accepted` run reports
    `discharged_checks` — `artifact_semantics`, `claim_truth` and
    `os_stdout_observation` — with the remaining C02 and runtime
    checks in `checks_not_performed`. Its bound acceptance descriptor
    can recover that observation through `recovery-eval`. Every outcome
    echoes `expected_build_id`; accepted sibling reports sharing that
    Core-authenticated ID can recover one another's channel checks.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-stdout-accept-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_stdout_accept import run_stdout_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_stdout_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_observations_accept(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Accept all pinned native observations from one invocation (C02/C10).

    Runs `native-bundle accept-observations` as one declared attempt —
    the same wiring as the `native-observations-accept` CLI route. Core
    rebuilds and checks the pinned artifact, then executes the reproduced
    program once and matches exit status, stdout and stderr against the
    runtime pins. An accepted run discharges `runtime_observation_semantics`
    and the three channel observation checks for that bounded invocation;
    this does not claim ABI or general runtime/process semantics.
    `acceptance` is claimed only for uniquely-mapped exit codes
    (0 `accepted`, 3 `inconclusive`); mid-run drift reports
    `inputs_changed` with no claimed outcome. Every outcome echoes
    `expected_build_id`, which accepted sibling reports can share through
    `recovery-eval`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares.
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-observations-accept-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_observations_accept import run_observations_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_observations_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_object_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Check bounded object symbol, call-edge and linked-placement
    correspondence (C10).

    Runs `native-bundle recheck-object --json` as one declared attempt —
    the same wiring as the `native-object-recheck` CLI route. Core
    reproduces the pinned artifacts, compares object symbols with
    externally visible IR function definitions, checks direct call edges,
    and compares object function bytes and resolved PC-relative calls with
    the linked executable. Object checks are discharged only when listed
    in a matching `mumei.object-symbol-correspondence/v1` descriptor;
    older Core versions may not list `object_link_correspondence`, which
    cannot be inferred from exit code 0. This is not full object translation
    validation: no instruction-selection, register-allocation,
    general linker-semantics, ABI or runtime claim is made, and
    `object_translation_correspondence` stays unperformed. The report is
    not a recovery performer. `object_recheck` is claimed only for
    uniquely-mapped exit codes (0 `corresponds`, 3 `inconclusive`);
    mid-run drift reports `inputs_changed` with no claimed outcome.
    Every outcome echoes `expected_build_id`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares.
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-object-recheck-report/v1` document — on success,
        or `error` on a declared failure.
    """
    try:
        from agent.native_object_recheck import run_object_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_object_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_machine_tv_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Check bounded leaf, branch, and conditional-call machine-code TV.

    Runs `native-bundle recheck-machine-tv --json` as one declared attempt —
    the same wiring as the `native-machine-tv-recheck` CLI route. Core runs
    the object reproduction and correspondence pipeline, then checks
    leaf straight-line, forward-branch, acyclic backward-branch, conditional-
    call, and LOOP_BOUND=4 bounded-loop functions against pure-i64 source
    models under an assumed, not validated, register convention.
    Direct calls, including calls inside branching functions, are compared as
    uninterpreted sites; conditional-call functions use per-path guarded call
    matching. Only object checks listed in a matching
    `mumei.machine-code-tv/v1` descriptor are discharged. Bounded loops use
    the `_and_loops_exiting_within_bound_4` input-domain suffix. Callee-saved
    preservation is proved only for Equivalent functions within the profile.
    Direct callees and the cancellation poll are assumed to preserve
    callee-saved registers; external callees remain an assumption, and Core's
    `machine_code_callee_saved_preservation_assumed_for_external_callees`
    marker remains not performed. The
    argument/result register convention is assumed, not validated. Core's
    `machine_code_entry_wrapper_tv` is consumed only when listed in
    `checks_performed`; when applicable, it checks one unconditional call
    from `main` to `__mumei_user_main`, returning the low 32 bits of its
    result. Applicability requires both object symbols and a supported
    `__mumei_user_main` source signature. This makes no CRT, loader, OS
    exit-status, ABI, or runtime claim; `os_exit_status_observation` remains
    a separate runtime-observation check and is not discharged.
    Executions beyond the bound, cancellation/runtime semantics and other
    cyclic control flow stay outside the profile. The report counts function
    outcomes and callee-saved preservation without exposing function names,
    and echoes convention and input-domain fields only when they are strings
    of at most 256 characters. No broader C entry-wrapper, CRT, loader or
    libc behavior is covered; this is not an ABI-correctness, runtime or full
    object-TV claim, and `object_translation_correspondence` stays
    unperformed. The report is not a recovery performer.
    Core's `machine_code_f64_scalar_function_tv` is consumed only when listed
    in `checks_performed` and is limited to Core's f64 profile with XMM
    argument/result registers assumed, not validated. MXCSR RNE, masked
    exceptions, FTZ/DAZ-off assumptions and NaN payload bits remain
    unestablished and not performed; the agent never discharges the MXCSR or
    NaN-payload markers even if a descriptor lists them as performed.
    Direct-call f64 arguments are admitted only under Core's exact-bits
    obligation (NaN-aware match, then an exact-bit proof against the XMM
    argument); computed f64 arguments without provably identical bits and
    f64 tail calls fail closed. This makes no IEEE-754 conformance, ABI,
    runtime or full object-TV claim.
    Core's `machine_code_composite_register_aggregate_tv` is consumed only
    when listed in `checks_performed`. It covers one- through sixteen-leaf
    struct parameters and direct-call struct arguments, and struct results
    of at most four leaves (at most three integer leaves in rax/rdx/rcx and
    at most two f64 leaves in xmm0/xmm1), with integer and/or f64 leaves; an
    i128/u128 leaf occupies two consecutive integer slots, low half first.
    Integer leaves take the next register in rdi–r9 and f64 leaves the next
    in xmm0–xmm7; leaves without a free register in their class are passed on
    the argument stack in declaration order, as LLVM lowers scalar stack
    arguments. Four-integer-leaf results (hidden sret) and three-f64-leaf
    results (x87) fail closed. One- and two-leaf values use Core's existing
    assumed SysV eightbyte convention; aggregates wider than two leaves
    assume LLVM first-class aggregate lowering, not SysV C-ABI classification,
    and `machine_code_tv_sysv_memory_class_aggregate_abi` stays not performed.
    This makes no ABI, runtime or full object-TV claim.
    `machine_tv_recheck` is claimed only for uniquely-mapped exit codes
    (0 `checked`, 3 `inconclusive`); mid-run drift reports `inputs_changed`
    with no claimed outcome. Every outcome echoes `expected_build_id`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares.
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-machine-tv-recheck-report/v1` document — on success,
        or `error` on a declared failure.
    """
    try:
        from agent.native_machine_tv_recheck import run_machine_tv_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_machine_tv_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_observations_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Recheck all pinned native observations from one invocation (C02/C10).

    Runs `native-bundle recheck-observations --json` as one declared
    attempt — the same wiring as the `native-observations-recheck` CLI
    route. Core rebuilds and checks the pinned artifact, then executes
    the reproduced program once and matches exit status, stdout and
    stderr against the runtime pins. A reproduced run discharges the
    bounded observations for that invocation; it makes no ABI or general
    runtime/process-semantics claim. `runtime_observation_schema` is
    exposed only when parsed stdout names `mumei.runtime-observation/v1`.
    The raw descriptor and this recheck report are not performers in
    `recovery-eval`. `observations_recheck` is claimed only for
    uniquely-mapped exit codes (0 `reproduced`, 3 `inconclusive`);
    mid-run drift reports `inputs_changed` with no claimed outcome.
    Every outcome echoes `expected_build_id`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares.
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-observations-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_observations_recheck import run_observations_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_observations_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_stderr_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Replay the native stderr recheck on a declared bundle (C02/C10).

    Runs `native-bundle recheck-stderr` as one declared attempt —
    the same wiring as the `native-stderr-recheck` CLI route. The
    Core runs the whole artifact-reproduction chain, then executes the
    byte-identical reproduced program once and compares the SHA-256 of
    its captured stderr against the record pin. `stderr_recheck` is
    claimed only for uniquely-mapped exit codes (0 `reproduced`, 3
    `inconclusive`); mid-run drift reports `inputs_changed` with no
    claimed outcome. A `reproduced` run reports `discharged_checks` —
    `artifact_semantics`, `claim_truth` and `os_stderr_observation` —
    with the remaining C02 and runtime checks in
    `checks_not_performed`. The fixed diagnostic stdout has no bound
    carrier and is not a recovery performer. Every outcome echoes
    `expected_build_id`, so the report can serve as the record for
    accepted sibling evidence with the same Core-authenticated ID.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-stderr-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_stderr_recheck import run_stderr_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_stderr_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_stderr_accept(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Evaluate native stderr acceptance on a declared bundle (C02/C10).

    Runs `native-bundle accept-stderr` as one declared attempt —
    the same wiring as the `native-stderr-accept` CLI route. The
    Core runs the whole artifact-reproduction chain, then executes the
    byte-identical reproduced program once under a 30-second bound and
    compares the SHA-256 of its captured stderr against the record pin.
    `acceptance` is claimed only for uniquely-mapped exit codes
    (0 `accepted`, 3 `inconclusive`); mid-run drift reports
    `inputs_changed` with no claimed outcome. An `accepted` run reports
    `discharged_checks` — `artifact_semantics`, `claim_truth` and
    `os_stderr_observation` — with the remaining C02 and runtime
    checks in `checks_not_performed`. Its bound acceptance descriptor
    can recover that observation through `recovery-eval`. Every outcome
    echoes `expected_build_id`; accepted sibling reports sharing that
    Core-authenticated ID can recover one another's channel checks.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-stderr-accept-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_stderr_accept import run_stderr_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_stderr_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_check(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Run the native bundle identity check on a declared bundle (C02/C10).

    Runs `native-bundle check` as one declared attempt — the same
    wiring as the `native-check` CLI route. `bundle_check` is claimed
    only for uniquely-mapped exit codes (0 `consistent`); mid-run drift
    reports `inputs_changed` with no claimed outcome. A `consistent`
    run reports `discharged_checks` — `file_identity` — with the
    remaining checks in `checks_not_performed`. The produced stdout is
    a fixed diagnostic line, so no evidence candidate is emitted.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the `mumei.native-check-report/v1`
        document — on success, or `error` on a declared failure.
    """
    try:
        from agent.native_check import run_check
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_check(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_source_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Run the native bundle source recheck on a declared bundle (C02/C10).

    Runs `native-bundle recheck-source` as one declared attempt — the
    same wiring as the `native-source-recheck` CLI route.
    `source_recheck` is claimed only for uniquely-mapped exit codes
    (0 `rechecked`, 3 `inconclusive`); mid-run drift reports
    `inputs_changed` with no claimed outcome. A `rechecked` run
    reports `discharged_checks` — `file_identity` and `claim_truth` —
    with the remaining checks in `checks_not_performed`. The produced
    stdout is a fixed diagnostic line, so no evidence candidate is
    emitted.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-source-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_source_recheck import run_source_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_source_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, bundle_dir, source_path]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_evidence_recheck(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    evidence_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Replay a saved native consumer Evidence envelope (C02/C10).

    Runs `native-bundle recheck-evidence` as one declared attempt —
    the same wiring as the `native-evidence-recheck` CLI route: the
    saved envelope is decoded and compared record-for-record against a
    fresh pinned source/LLVM recheck. `evidence_recheck` is claimed
    only for uniquely-mapped exit codes (0 `consistent`,
    3 `inconclusive`); a saved-vs-fresh mismatch shares exit 1 with
    every static failure and claims nothing, and mid-run drift reports
    `inputs_changed` with no claimed outcome. A `consistent` run
    reports `discharged_checks` — `artifact_semantics` and
    `claim_truth` — with the remaining checks in
    `checks_not_performed`. Consistency is not acceptance: the
    envelope's own `acceptance` stays `not_evaluated`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        evidence_path: Absolute path to the saved consumer-Evidence
            envelope to replay (at most 1 MiB).
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-evidence-recheck-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_evidence_recheck import run_evidence_recheck
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
        ("evidence_path", evidence_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        evidence=evidence_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_evidence_recheck(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc),
                [core_path, bundle_dir, source_path, evidence_path],
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_evidence_accept(
    core_path: str,
    bundle_dir: str,
    source_path: str,
    evidence_path: str,
    expected_build_id: str,
    attempt_timeout_ms: int = 30000,
) -> str:
    """Evaluate a saved native consumer Evidence envelope (C02/C10).

    Runs `native-bundle accept-evidence --json` as one declared
    attempt — the same wiring as the `native-evidence-accept` CLI
    route: the saved envelope is replayed against a fresh pinned
    source/LLVM recheck and, on acceptance, the produced
    `mumei.native-evidence-acceptance/v1` or
    `mumei.native-evidence-acceptance/v2` descriptor is bound into the
    attempt lineage. `acceptance` is claimed only for uniquely-mapped
    exit codes (0 `accepted`, 3 `inconclusive`); a rejected envelope
    shares exit 1 with every static failure and claims nothing, and
    mid-run drift reports `inputs_changed` with no claimed outcome. An
    `accepted` run reports `discharged_checks` — `artifact_semantics`
    and `claim_truth` — with the remaining checks in
    `checks_not_performed`. The descriptor is anonymous (no subject,
    digest or provenance binding), so no evidence candidate is
    emitted. Acceptance is representation-level only: authenticity,
    freshness and runtime semantics stay outside the profile.

    Args:
        core_path: Absolute path to the mumei Core executable.
        bundle_dir: Absolute path to the declared bundle directory —
            native-bundle.json plus every member it declares (the
            component files and, for a multifile record, each
            `sources/` member the merge is re-derived from).
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB); the bundle's own labels/paths are never read.
        evidence_path: Absolute path to the saved consumer-Evidence
            envelope to evaluate (at most 1 MiB).
        expected_build_id: SHA-256 of native-bundle.json obtained
            through a separately trusted channel (64 lowercase hex).
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the
        `mumei.native-evidence-accept-report/v1` document — on
        success, or `error` on a declared failure.
    """
    try:
        from agent.native_evidence_accept import run_evidence_accept
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("bundle_dir", bundle_dir),
        ("source_path", source_path),
        ("evidence_path", evidence_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        bundle=bundle_dir,
        source=source_path,
        evidence=evidence_path,
        expected_build_id=expected_build_id,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_evidence_accept(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc),
                [core_path, bundle_dir, source_path, evidence_path],
            )
        )
    return _ok({"report": report})


@mcp.tool()
def native_attempt(
    core_path: str,
    source_path: str,
    bundle_dir: str,
    attempt_timeout_ms: int = 60000,
) -> str:
    """Produce a native bundle as one declared attempt (C02/C10).

    Runs `native-bundle build` as one declared attempt — the same
    wiring as the `native-attempt` CLI route. Selection requires an
    `exited` run with exit 0, a parseable `Build ID` line and the full
    declared member set written under `bundle_dir`; mid-run drift
    reports `inputs_changed` with no claimed `build_id`.

    Args:
        core_path: Absolute path to the mumei Core executable.
        source_path: Absolute path to the declared .mm source file (at
            most 64 KiB).
        bundle_dir: Absolute path of the declared bundle output
            directory the Core writes with `mumei.native-bundle/v1` or
            `mumei.native-bundle/v2`
            members into.
        attempt_timeout_ms: Declared attempt bound in milliseconds.

    Returns:
        JSON with `report` — the `mumei.native-attempt-report/v1`
        document (including `build_id` and `candidate` when selected)
        — on success, or `error` on a declared failure.
    """
    try:
        from agent.native_attempt import run_attempt
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    for name, path in (
        ("core_path", core_path),
        ("source_path", source_path),
        ("bundle_dir", bundle_dir),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    if type(attempt_timeout_ms) is not int or attempt_timeout_ms < 1:
        return _err("attempt_timeout_ms must be a positive integer")

    args = argparse.Namespace(
        core=core_path,
        source=source_path,
        bundle=bundle_dir,
        attempt_timeout=attempt_timeout_ms,
        memory_bound_mb=None,
        output=None,
    )
    try:
        report = run_attempt(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [core_path, source_path, bundle_dir]
            )
        )
    return _ok({"report": report})


@mcp.tool()
def summaries_plan(
    profile: str,
    stamp: int,
    tool_version: str = "",
    histories_path: str = "",
    rounds: int = 1,
    max_parallel: int = 1,
) -> str:
    """Plan a summary route through the C11 probe boundary (C06/C11).

    The same wiring as the `summaries-plan` CLI route: declared
    adapters excluded on unknown availability or tool version get
    their `probe_argv` run through `AttemptRunner`, and the plan is
    re-derived with the fresh observations. A selected adapter is a
    routing decision, not an accepted manifest.

    Args:
        profile: Summary-derivation profile to plan for (for example
            `mumei.go-scalar-parameter-deps/v1`).
        stamp: Host-assigned monotonically increasing base stamp for
            the probe observations this pass records.
        tool_version: Optional declared tool version the planner pins
            against (empty means no pin — nothing selects).
        histories_path: Optional path to a JSON array of persisted
            `mumei.adapter-probe-history` records this pass resumes
            (v1 records restore with undeclared outcome stamps; v2
            records carry them — empty means a fresh pass).
        rounds: Maximum observe-and-replan rounds.
        max_parallel: Maximum probes run concurrently per round.

    Returns:
        JSON with `status: ok` carrying the `mumei.summaries-plan/v1`
        document (`plan`, `observations`, `histories`, `evaluations`),
        or `error` on a declared failure.
    """
    try:
        from agent.summaries_adapters import run_plan
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    if type(profile) is not str or not profile.strip() or "\n" in profile:
        return _err("profile must be a nonempty single-line identifier")
    if type(stamp) is not int or stamp < 1:
        return _err("stamp must be a positive integer")
    if type(tool_version) is not str or "\n" in tool_version:
        return _err("tool_version must be a single-line version string")
    if type(rounds) is not int or rounds < 1:
        return _err("rounds must be a positive integer")
    if type(max_parallel) is not int or max_parallel < 1:
        return _err("max_parallel must be a positive integer")
    if histories_path and not _valid_declared_path(histories_path):
        return _err("histories_path must be a nonempty single-line path")

    args = argparse.Namespace(
        profile=profile,
        stamp=stamp,
        tool_version=tool_version or None,
        histories=histories_path or None,
        rounds=rounds,
        max_parallel=max_parallel,
    )
    try:
        document = run_plan(args)
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _err(
            _redact_declared_paths(
                str(exc), [histories_path] if histories_path else []
            )
        )
    return _ok(document)


@mcp.tool()
def ts_summaries(source_path: str, resolve_modules: bool = False) -> str:
    """Emit a declared TypeScript dependency summary manifest (C06/C07).

    The same wiring as the `ts-summaries` CLI route: one declared
    source file is read under the 64 KiB bound and summarized
    in-process — no helper binary, nothing resolved unless the caller
    opts in. A summary is a conservative report, not a proof or
    verdict.

    Args:
        source_path: Absolute path to the declared
            TypeScript/JavaScript source file (at most 64 KiB).
        resolve_modules: Opt-in filesystem resolution of relative
            `./`/`../` import specifiers under the source file's
            directory (each resolved file under the same bound;
            unresolvable names stay external).

    Returns:
        JSON with `manifest` — the
        `mumei.ts-scalar-parameter-deps/v1` document — on success, or
        `error` on a declared failure.
    """
    try:
        from agent.ts_interprocedural import (
            MAX_SOURCE_BYTES,
            _fs_resolver,
            summarize_typescript,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    if not _valid_declared_path(source_path):
        return _err("source_path must be a nonempty single-line path")
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read(MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        return _err(
            _redact_declared_paths(str(exc), [source_path])
        )
    if len(raw) > MAX_SOURCE_BYTES:
        return _err(
            f"source_path exceeds the {MAX_SOURCE_BYTES}-byte "
            "declared bound"
        )
    try:
        live = summarize_typescript(
            raw,
            resolver=(
                _fs_resolver(source_path) if resolve_modules else None
            ),
            source_path=source_path,
        )
    except Exception as exc:
        return _err(
            _redact_declared_paths(str(exc), [source_path])
        )
    return _ok({"manifest": live.to_dict()})


@mcp.tool()
def rust_summaries(source_path: str, resolve_modules: bool = False) -> str:
    """Emit a declared Rust dependency summary manifest (C06/C07).

    The same wiring as the `rust-summaries` CLI route: one declared
    source file is read under the 64 KiB bound and summarized
    in-process. A summary is a conservative report, not a proof or
    verdict.

    Args:
        source_path: Absolute path to the declared Rust source file
            (at most 64 KiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `manifest` — the
        `mumei.rust-scalar-parameter-deps/v1` document — on success,
        or `error` on a declared failure.
    """
    try:
        from agent.rust_interprocedural import (
            MAX_SOURCE_BYTES,
            _Unsupported,
            summarize_rust,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    if not _valid_declared_path(source_path):
        return _err("source_path must be a nonempty single-line path")
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read(MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        return _err(
            _redact_declared_paths(str(exc), [source_path])
        )
    if len(raw) > MAX_SOURCE_BYTES:
        return _err(
            f"source_path exceeds the {MAX_SOURCE_BYTES}-byte "
            "declared bound"
        )
    try:
        from agent.rust_interprocedural import _fs_resolver
        live = summarize_rust(
            raw,
            resolver=_fs_resolver if resolve_modules else None,
            source_path=source_path,
        )
    except _Unsupported as exc:
        return _err(f"analysis limit: {exc.reason}")
    return _ok({"manifest": live.to_dict()})


@mcp.tool()
def sol_summaries(source_path: str, resolve_modules: bool = False) -> str:
    """Emit a declared Solidity dependency summary manifest (C06/C07).

    The same wiring as the `sol-summaries` CLI route: one declared
    source file is read under the 256 KiB bound and summarized
    in-process. A summary is a conservative report, not a proof or
    verdict.

    Args:
        source_path: Absolute path to the declared Solidity source
            file (at most 256 KiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `manifest` — the
        `mumei.sol-scalar-parameter-deps/v1` document — on success,
        or `error` on a declared failure.
    """
    try:
        from agent.sol_interprocedural import (
            MAX_SOURCE_BYTES,
            summarize_solidity,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")

    if not _valid_declared_path(source_path):
        return _err("source_path must be a nonempty single-line path")
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read(MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        return _err(
            _redact_declared_paths(str(exc), [source_path])
        )
    if len(raw) > MAX_SOURCE_BYTES:
        return _err(
            f"source_path exceeds the {MAX_SOURCE_BYTES}-byte "
            "declared bound"
        )
    try:
        from agent.sol_interprocedural import _fs_resolver
        live = summarize_solidity(
            raw,
            resolver=_fs_resolver if resolve_modules else None,
            source_path=source_path,
        )
    except Exception as exc:
        return _err(
            _redact_declared_paths(str(exc), [source_path])
        )
    return _ok({"manifest": live.to_dict()})


def _summaries_declared_tool(
    source_path: str,
    manifest_path: str,
    module,
    summary_set_cls,
    summarize_kwargs,
    emit,
) -> str:
    """Shared body for the `*_summaries_{check,reuse}` MCP tools.

    Bounded reads identical to the CLI routes (the module's
    `MAX_SOURCE_BYTES` / `MAX_MANIFEST_BYTES`), a strict `from_dict`
    manifest restore and a fresh derivation; `emit(declared, live)`
    builds the payload — the shared `summary_check_document` for the
    check tools or `summary_reuse_set` for the reuse tools, so both
    sides emit the identical document. Detection/merge only; nothing
    is accepted.
    """
    declared_paths = [source_path, manifest_path]
    for name, path in (
        ("source_path", source_path),
        ("manifest_path", manifest_path),
    ):
        if not _valid_declared_path(path):
            return _err(f"{name} must be a nonempty single-line path")
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read(module.MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    if len(raw) > module.MAX_SOURCE_BYTES:
        return _err(
            f"source_path exceeds the {module.MAX_SOURCE_BYTES}-byte "
            "declared bound"
        )
    try:
        with open(manifest_path, "rb") as handle:
            blob = handle.read(module.MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    if len(blob) > module.MAX_MANIFEST_BYTES:
        return _err(
            f"manifest_path exceeds the {module.MAX_MANIFEST_BYTES}"
            "-byte declared bound"
        )
    try:
        declared = summary_set_cls.from_dict(json.loads(blob))
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    try:
        live = summarize_kwargs(raw)
    except Exception as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    return _ok(emit(declared, live))


@mcp.tool()
def ts_summaries_check(
    source_path: str,
    manifest_path: str,
    resolve_modules: bool = False,
) -> str:
    """Check a declared TS manifest against a fresh derivation (C06/C07).

    The same wiring as `ts-summaries-check`: both declared inputs are
    read under the route's byte bounds, the manifest is restored
    through the strict `from_dict` gate, and the fresh summary set is
    compared by `summary_check_document` — `context_match` plus the
    `reusable`/`stale`/`missing` partition. Detection only.

    Args:
        source_path: Declared TypeScript/JavaScript source (64 KiB).
        manifest_path: Declared
            `mumei.ts-scalar-parameter-deps/v1` manifest (8 MiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `check` — the `mumei.ts-summary-check/v1`
        document — or `error` on a declared failure.
    """
    try:
        import agent.ts_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.TsSummarySet,
        lambda raw: mod.summarize_typescript(
            raw,
            resolver=(
                mod._fs_resolver(source_path)
                if resolve_modules
                else None
            ),
            source_path=source_path,
        ),
        lambda declared, live: {
            "check": mod.summary_check_document(declared, live)
        },
    )


@mcp.tool()
def rust_summaries_check(
    source_path: str,
    manifest_path: str,
    resolve_modules: bool = False,
) -> str:
    """Check a declared Rust manifest against a fresh derivation.

    The same wiring as `rust-summaries-check`: both declared inputs
    are read under the route's byte bounds, the manifest is restored
    through the strict `from_dict` gate, and the fresh summary set is
    compared by `summary_check_document` — `context_match` plus the
    `reusable`/`stale`/`missing` partition. Detection only.

    Args:
        source_path: Declared Rust source (64 KiB).
        manifest_path: Declared
            `mumei.rust-scalar-parameter-deps/v1` manifest (8 MiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `check` — the `mumei.rust-summary-check/v1`
        document — or `error` on a declared failure.
    """
    try:
        import agent.rust_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.RustSummarySet,
        lambda raw: mod.summarize_rust(
            raw,
            resolver=mod._fs_resolver if resolve_modules else None,
            source_path=source_path,
        ),
        lambda declared, live: {
            "check": mod.summary_check_document(declared, live)
        },
    )


@mcp.tool()
def sol_summaries_check(
    source_path: str,
    manifest_path: str,
    resolve_modules: bool = False,
) -> str:
    """Check a declared Solidity manifest against a fresh derivation.

    The same wiring as `sol-summaries-check`: both declared inputs
    are read under the route's byte bounds, the manifest is restored
    through the strict `from_dict` gate, and the fresh summary set is
    compared by `summary_check_document` — `context_match` plus the
    `reusable`/`stale`/`missing` partition. Detection only.

    Args:
        source_path: Declared Solidity source (256 KiB).
        manifest_path: Declared
            `mumei.sol-scalar-parameter-deps/v1` manifest (8 MiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `check` — the `mumei.sol-summary-check/v1`
        document — or `error` on a declared failure.
    """
    try:
        import agent.sol_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.SolSummarySet,
        lambda raw: mod.summarize_solidity(
            raw,
            resolver=mod._fs_resolver if resolve_modules else None,
            source_path=source_path,
        ),
        lambda declared, live: {
            "check": mod.summary_check_document(declared, live)
        },
    )


@mcp.tool()
def ts_summaries_reuse(
    source_path: str,
    manifest_path: str,
    resolve_modules: bool = False,
) -> str:
    """Emit a manifest reusing a declared TS manifest's unchanged
    summaries (C06/C07).

    The same wiring as `ts-summaries-reuse`: a declared function
    whose record is identical under the fresh derivation is reused
    verbatim, every other live function is freshly derived and a
    `missing` entry is dropped. The emitted set is keyed to the
    fresh context — the host's weaker freshness choice, never the
    strict whole-context gate.

    Args:
        source_path: Declared TypeScript/JavaScript source (64 KiB).
        manifest_path: Declared
            `mumei.ts-scalar-parameter-deps/v1` manifest (8 MiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `manifest` — the merged
        `mumei.ts-scalar-parameter-deps/v1` document — or `error` on
        a declared failure.
    """
    try:
        import agent.ts_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.TsSummarySet,
        lambda raw: mod.summarize_typescript(
            raw,
            resolver=(
                mod._fs_resolver(source_path)
                if resolve_modules
                else None
            ),
            source_path=source_path,
        ),
        lambda declared, live: {
            "manifest": mod.summary_reuse_set(declared, live).to_dict()
        },
    )


@mcp.tool()
def rust_summaries_reuse(
    source_path: str,
    manifest_path: str,
    resolve_modules: bool = False,
) -> str:
    """Emit a manifest reusing a declared Rust manifest's unchanged
    summaries.

    The same wiring as `rust-summaries-reuse`: a declared function
    whose record is identical under the fresh derivation is reused
    verbatim, every other live function is freshly derived and a
    `missing` entry is dropped. The emitted set is keyed to the
    fresh context — the host's weaker freshness choice, never the
    strict whole-context gate.

    Args:
        source_path: Declared Rust source (64 KiB).
        manifest_path: Declared
            `mumei.rust-scalar-parameter-deps/v1` manifest (8 MiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `manifest` — the merged
        `mumei.rust-scalar-parameter-deps/v1` document — or `error`
        on a declared failure.
    """
    try:
        import agent.rust_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.RustSummarySet,
        lambda raw: mod.summarize_rust(
            raw,
            resolver=mod._fs_resolver if resolve_modules else None,
            source_path=source_path,
        ),
        lambda declared, live: {
            "manifest": mod.summary_reuse_set(declared, live).to_dict()
        },
    )


@mcp.tool()
def sol_summaries_reuse(
    source_path: str,
    manifest_path: str,
    resolve_modules: bool = False,
) -> str:
    """Emit a manifest reusing a declared Solidity manifest's
    unchanged summaries.

    The same wiring as `sol-summaries-reuse`: a declared function
    whose record is identical under the fresh derivation is reused
    verbatim, every other live function is freshly derived and a
    `missing` entry is dropped. The emitted set is keyed to the
    fresh context — the host's weaker freshness choice, never the
    strict whole-context gate.

    Args:
        source_path: Declared Solidity source (256 KiB).
        manifest_path: Declared
            `mumei.sol-scalar-parameter-deps/v1` manifest (8 MiB).
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `manifest` — the merged
        `mumei.sol-scalar-parameter-deps/v1` document — or `error`
        on a declared failure.
    """
    try:
        import agent.sol_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.SolSummarySet,
        lambda raw: mod.summarize_solidity(
            raw,
            resolver=mod._fs_resolver if resolve_modules else None,
            source_path=source_path,
        ),
        lambda declared, live: {
            "manifest": mod.summary_reuse_set(declared, live).to_dict()
        },
    )


def _summaries_attempt_tool(
    source_path: str,
    attempt_timeout_ms,
    memory_bound_mb,
    module,
) -> str:
    """Shared body for the `*_summaries_attempt` MCP tools.

    The same declared inputs as the CLI route: a validated
    `source_path` read under the module's `MAX_SOURCE_BYTES` bound,
    a required positive `attempt_timeout_ms` and an optional
    positive `memory_bound_mb`. The report comes from the module's
    `run_attempt` — the identical C11 lifecycle the CLI route runs.
    Declared failures surface as `error` with the declared path
    basename-redacted.
    """
    declared_paths = [source_path]
    if not _valid_declared_path(source_path):
        return _err("source_path must be a nonempty single-line path")
    if (
        not isinstance(attempt_timeout_ms, int)
        or isinstance(attempt_timeout_ms, bool)
        or attempt_timeout_ms <= 0
    ):
        return _err("attempt_timeout_ms must be a positive integer")
    if memory_bound_mb is not None and (
        not isinstance(memory_bound_mb, int)
        or isinstance(memory_bound_mb, bool)
        or memory_bound_mb <= 0
    ):
        return _err(
            "memory_bound_mb must be a positive integer when set"
        )
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read(module.MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    if len(raw) > module.MAX_SOURCE_BYTES:
        return _err(
            f"source_path exceeds the {module.MAX_SOURCE_BYTES}-byte "
            "declared bound"
        )
    try:
        report = module.run_attempt(
            source_path,
            raw,
            attempt_timeout_ms,
            memory_bound_mb=memory_bound_mb,
        )
    except Exception as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    return _ok({"report": report})


def _summaries_reuse_attempt_tool(
    source_path: str,
    manifest_path: str,
    attempt_timeout_ms,
    memory_bound_mb,
    module,
) -> str:
    """Shared body for the `*_summaries_reuse_attempt` MCP tools.

    The same declared inputs as the CLI route: a validated
    `source_path` read under the module's `MAX_SOURCE_BYTES` bound,
    a declared `manifest_path`, a required positive
    `attempt_timeout_ms` and an optional positive `memory_bound_mb`.
    The report comes from the module's `run_reuse_attempt` — the
    identical C11 lifecycle the CLI route runs. Declared failures
    surface as `error` with the declared paths basename-redacted.
    """
    declared_paths = [source_path, manifest_path]
    if not _valid_declared_path(source_path):
        return _err("source_path must be a nonempty single-line path")
    if not _valid_declared_path(manifest_path):
        return _err("manifest_path must be a nonempty single-line path")
    if (
        not isinstance(attempt_timeout_ms, int)
        or isinstance(attempt_timeout_ms, bool)
        or attempt_timeout_ms <= 0
    ):
        return _err("attempt_timeout_ms must be a positive integer")
    if memory_bound_mb is not None and (
        not isinstance(memory_bound_mb, int)
        or isinstance(memory_bound_mb, bool)
        or memory_bound_mb <= 0
    ):
        return _err(
            "memory_bound_mb must be a positive integer when set"
        )
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read(module.MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    if len(raw) > module.MAX_SOURCE_BYTES:
        return _err(
            f"source_path exceeds the {module.MAX_SOURCE_BYTES}-byte "
            "declared bound"
        )
    try:
        report = module.run_reuse_attempt(
            source_path,
            raw,
            manifest_path,
            attempt_timeout_ms,
            memory_bound_mb=memory_bound_mb,
        )
    except Exception as exc:
        return _err(
            _redact_declared_paths(str(exc), declared_paths)
        )
    return _ok({"report": report})


@mcp.tool()
def ts_summaries_reuse_attempt(
    source_path: str,
    manifest_path: str,
    attempt_timeout_ms: int,
    memory_bound_mb: int = 0,
) -> str:
    """Run the ts-summaries-reuse route as one declared attempt.

    The same wiring as `ts-summaries-reuse-attempt`: manifest replay
    through the C11 dispatch lifecycle — the request fingerprint
    binds the declared manifest's bytes with every other declared
    input, and an `exited` run's captured stdout (the merged
    manifest) is selected only when the drift gate passes. The
    returned report is the canonical lineage — not an accepted
    manifest.

    Args:
        source_path: Declared TypeScript/JavaScript source (64 KiB).
        manifest_path: Declared `mumei.ts-scalar-parameter-deps/v1`
            manifest to replay (8 MiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.ts-summaries-reuse-attempt-report/v1` document — or
        `error` on a declared failure.
    """
    try:
        import agent.ts_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_reuse_attempt_tool(
        source_path,
        manifest_path,
        attempt_timeout_ms,
        memory_bound_mb or None,
        mod,
    )


@mcp.tool()
def rust_summaries_reuse_attempt(
    source_path: str,
    manifest_path: str,
    attempt_timeout_ms: int,
    memory_bound_mb: int = 0,
) -> str:
    """Run the rust-summaries-reuse route as one declared attempt.

    The same wiring as `rust-summaries-reuse-attempt`: manifest
    replay through the C11 dispatch lifecycle — the request
    fingerprint binds the declared manifest's bytes with every
    other declared input, and an `exited` run's captured stdout
    (the merged manifest) is selected only when the drift gate
    passes. The returned report is the canonical lineage — not an
    accepted manifest.

    Args:
        source_path: Declared Rust source (64 KiB).
        manifest_path: Declared `mumei.rust-scalar-parameter-deps/v1`
            manifest to replay (8 MiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.rust-summaries-reuse-attempt-report/v1` document — or
        `error` on a declared failure.
    """
    try:
        import agent.rust_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_reuse_attempt_tool(
        source_path,
        manifest_path,
        attempt_timeout_ms,
        memory_bound_mb or None,
        mod,
    )


@mcp.tool()
def sol_summaries_reuse_attempt(
    source_path: str,
    manifest_path: str,
    attempt_timeout_ms: int,
    memory_bound_mb: int = 0,
) -> str:
    """Run the sol-summaries-reuse route as one declared attempt.

    The same wiring as `sol-summaries-reuse-attempt`: manifest
    replay through the C11 dispatch lifecycle — the request
    fingerprint binds the declared manifest's bytes with every
    other declared input, and an `exited` run's captured stdout
    (the merged manifest) is selected only when the drift gate
    passes. The returned report is the canonical lineage — not an
    accepted manifest.

    Args:
        source_path: Declared Solidity source (256 KiB).
        manifest_path: Declared `mumei.sol-scalar-parameter-deps/v1`
            manifest to replay (8 MiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.sol-summaries-reuse-attempt-report/v1` document — or
        `error` on a declared failure.
    """
    try:
        import agent.sol_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_reuse_attempt_tool(
        source_path,
        manifest_path,
        attempt_timeout_ms,
        memory_bound_mb or None,
        mod,
    )


@mcp.tool()
def ts_summaries_attempt(
    source_path: str,
    attempt_timeout_ms: int,
    memory_bound_mb: int = 0,
) -> str:
    """Run the ts-summaries produce route as one declared attempt.

    The same wiring as `ts-summaries-attempt`: the declared source
    is read under the 64 KiB bound and the produce route runs
    through the C11 dispatch lifecycle — an `exited` run's captured
    stdout becomes the selected result only when every declared
    input byte is unchanged after the observed run. The returned
    report is the canonical lineage — not an accepted manifest.

    Args:
        source_path: Declared TypeScript/JavaScript source (64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.ts-summaries-attempt-report/v1` document — or `error`
        on a declared failure.
    """
    try:
        import agent.ts_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_attempt_tool(
        source_path,
        attempt_timeout_ms,
        memory_bound_mb or None,
        mod,
    )


@mcp.tool()
def rust_summaries_attempt(
    source_path: str,
    attempt_timeout_ms: int,
    memory_bound_mb: int = 0,
) -> str:
    """Run the rust-summaries produce route as one declared attempt.

    The same wiring as `rust-summaries-attempt`: the declared source
    is read under the 64 KiB bound and the produce route runs
    through the C11 dispatch lifecycle — an `exited` run's captured
    stdout becomes the selected result only when every declared
    input byte is unchanged after the observed run. The returned
    report is the canonical lineage — not an accepted manifest.

    Args:
        source_path: Declared Rust source (64 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.rust-summaries-attempt-report/v1` document — or
        `error` on a declared failure.
    """
    try:
        import agent.rust_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_attempt_tool(
        source_path,
        attempt_timeout_ms,
        memory_bound_mb or None,
        mod,
    )


@mcp.tool()
def sol_summaries_attempt(
    source_path: str,
    attempt_timeout_ms: int,
    memory_bound_mb: int = 0,
) -> str:
    """Run the sol-summaries produce route as one declared attempt.

    The same wiring as `sol-summaries-attempt`: the declared source
    is read under the 256 KiB bound and the produce route runs
    through the C11 dispatch lifecycle — an `exited` run's captured
    stdout becomes the selected result only when every declared
    input byte is unchanged after the observed run. The returned
    report is the canonical lineage — not an accepted manifest.

    Args:
        source_path: Declared Solidity source (256 KiB).
        attempt_timeout_ms: Declared attempt bound in milliseconds.
        memory_bound_mb: Optional declared RLIMIT_AS ceiling; 0
            means unset.

    Returns:
        JSON with `report` — the
        `mumei.sol-summaries-attempt-report/v1` document — or
        `error` on a declared failure.
    """
    try:
        import agent.sol_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    return _summaries_attempt_tool(
        source_path,
        attempt_timeout_ms,
        memory_bound_mb or None,
        mod,
    )


@mcp.tool()
def ts_summaries_accept(
    source_path: str,
    manifest_path: str,
    function: str,
    resolve_modules: bool = False,
) -> str:
    """Run the strict whole-context accept gate for one declared TS
    function (C06/C07).

    The same wiring as `ts-summaries-accept`: `context_match` first —
    the strict whole-context gate — then a declared-only function
    resolution that emits the freshly derived record, never the
    declared one. The returned document is the acceptance decision;
    the summary inside is a conservative report, not a proof.

    Args:
        source_path: Declared TypeScript/JavaScript source (64 KiB).
        manifest_path: Declared
            `mumei.ts-scalar-parameter-deps/v1` manifest (8 MiB).
        function: Declared function name to accept.
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `accept` — the `mumei.ts-summary-accept/v1`
        document — or `error` on a declared failure.
    """
    try:
        import agent.ts_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    if not function or "\n" in function or "\r" in function:
        return _err("function must be a nonempty single-line name")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.TsSummarySet,
        lambda raw: mod.summarize_typescript(
            raw,
            resolver=(
                mod._fs_resolver(source_path)
                if resolve_modules
                else None
            ),
            source_path=source_path,
        ),
        lambda declared, live: {
            "accept": mod.summary_accept_document(
                declared, live, function
            )
        },
    )


@mcp.tool()
def rust_summaries_accept(
    source_path: str,
    manifest_path: str,
    function: str,
    resolve_modules: bool = False,
) -> str:
    """Run the strict whole-context accept gate for one declared
    Rust function.

    The same wiring as `rust-summaries-accept`: `context_match`
    first — the strict whole-context gate — then a declared-only
    function resolution that emits the freshly derived record,
    never the declared one. The returned document is the
    acceptance decision; the summary inside is a conservative
    report, not a proof.

    Args:
        source_path: Declared Rust source (64 KiB).
        manifest_path: Declared
            `mumei.rust-scalar-parameter-deps/v1` manifest (8 MiB).
        function: Declared function name to accept — an exact
            emitted name (`f`, `P.f`) or a bare member name.
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `accept` — the `mumei.rust-summary-accept/v1`
        document — or `error` on a declared failure.
    """
    try:
        import agent.rust_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    if not function or "\n" in function or "\r" in function:
        return _err("function must be a nonempty single-line name")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.RustSummarySet,
        lambda raw: mod.summarize_rust(
            raw,
            resolver=mod._fs_resolver if resolve_modules else None,
            source_path=source_path,
        ),
        lambda declared, live: {
            "accept": mod.summary_accept_document(
                declared, live, function
            )
        },
    )


@mcp.tool()
def sol_summaries_accept(
    source_path: str,
    manifest_path: str,
    function: str,
    resolve_modules: bool = False,
) -> str:
    """Run the strict whole-context accept gate for one declared
    Solidity function.

    The same wiring as `sol-summaries-accept`: `context_match`
    first — the strict whole-context gate — then a declared-only
    function resolution that emits the freshly derived record,
    never the declared one. The returned document is the
    acceptance decision; the summary inside is a conservative
    report, not a proof.

    Args:
        source_path: Declared Solidity source (256 KiB).
        manifest_path: Declared
            `mumei.sol-scalar-parameter-deps/v1` manifest (8 MiB).
        function: Declared function name to accept — an exact
            emitted name (`f`, `C.f`, `C.f#2`) or a bare member
            name.
        resolve_modules: Opt-in relative-import resolution, same as
            the CLI flag.

    Returns:
        JSON with `accept` — the `mumei.sol-summary-accept/v1`
        document — or `error` on a declared failure.
    """
    try:
        import agent.sol_interprocedural as mod
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import agent modules: {exc}")
    if not function or "\n" in function or "\r" in function:
        return _err("function must be a nonempty single-line name")
    return _summaries_declared_tool(
        source_path,
        manifest_path,
        mod,
        mod.SolSummarySet,
        lambda raw: mod.summarize_solidity(
            raw,
            resolver=mod._fs_resolver if resolve_modules else None,
            source_path=source_path,
        ),
        lambda declared, live: {
            "accept": mod.summary_accept_document(
                declared, live, function
            )
        },
    )


@mcp.tool()
def suggest_mm_migration(code_file: str, language: str, issues_json: str = "[]") -> str:
    """Generate .mm migration skeletons for functions with verification issues.

    Args:
        code_file: Path to source code file.
        language: Source language (python/rust/typescript/go/solidity).
        issues_json: JSON array of issues from validate_foreign_code or verify_foreign_code.

    Returns:
        JSON with migration_hints[] containing function_name, priority, reason,
        skeleton, next_step.
    """
    try:
        from agent.mm_migration_advisor import suggest_migration_for_file
    except Exception as exc:  # pragma: no cover - defensive
        return _err(f"failed to import migration advisor: {exc}")

    source_path = Path(code_file).expanduser().resolve()
    if not source_path.is_file():
        return _err(f"code_file does not exist: {source_path}")

    try:
        issues = json.loads(issues_json)
    except json.JSONDecodeError as exc:
        return _err(f"failed to parse issues_json: {exc}")
    if not isinstance(issues, list):
        return _err("issues_json must be a JSON array")

    try:
        hints = suggest_migration_for_file(
            str(source_path),
            language,
            {"issues": issues},
        )
    except ValueError as exc:
        return _err(str(exc))
    except OSError as exc:
        return _err(f"failed to read code_file: {exc}")
    return _ok({"migration_hints": [asdict(hint) for hint in hints]})

@mcp.tool()
def scan_and_fix(
    code_file: str,
    language: str,
    spec: str = "",
    auto_heal: bool = False,
    heal_output_dir: str = "",
    domain_hint: str = "",
    output_format: str = "json",
    ctx: Context | None = None,
) -> dict:
    """
    Same contract as `mumei-agent audit --code-file ... --auto-migrate --auto-heal`.

    Steps:
    1. audit: extract spec, check health, verify contracts, emit spec_health_issues,
       verification_violations, verification_status, cross_validation_gaps, next_steps,
       and trusted_atoms advisories for `trusted atom` declarations in .mm sources
    2. migrate-suggest: generate migration_hints and .mm skeletons for functions with issues
    3. (optional) heal: run self-healing loop on each skeleton, recording healed_files
       and heal_errors

    Args:
        code_file: Path to the source code file or directory.
        language: Source language (python/rust/typescript/go/solidity).
        spec: Optional path to a natural-language spec file for validate-spec-to-code.
        auto_heal: If True, run the self-healing loop on generated .mm skeletons.
        heal_output_dir: Directory to write healed .mm files.
        domain_hint: Optional domain hint for spec extraction.
        output_format: json, human, or markdown formatted_report sidecar.
    """
    with telemetry.start_tool_span(
        "scan_and_fix",
        carrier=_carrier_from_ctx(ctx),
        **{"mumei.language": language, "mumei.auto_heal": auto_heal},
    ):
        from agent.audit import (
            AUDIT_CONTRACT_TERMS,
            AUDIT_SCHEMA_KEYS,
            AuditPipeline,
        )
        from agent.config import AgentConfig

        try:
            config = AgentConfig()
            llm_provider = _llm_provider_for_context(config, ctx)
            client = None if llm_provider is not None else _llm_client_for_context(config, ctx)
        except Exception:
            config = None
            llm_provider = None
            client = None

        pipeline = AuditPipeline(
            config=config, heal_output_dir=heal_output_dir or None, client=client,
            llm_provider=llm_provider,
        )
        code_path = Path(code_file).expanduser().resolve()
        if code_path.is_dir():
            result = pipeline.audit_directory(
                code_file,
                language,
                domain_hint=domain_hint,
                auto_migrate=True,
                auto_heal=auto_heal,
            )
        else:
            result = pipeline.audit_file(
                code_file,
                language,
                domain_hint=domain_hint,
                auto_migrate=True,
                auto_heal=auto_heal,
            )

        spec_alignment = None
        conformance_verification = None
        if spec and not code_path.is_dir():
            from agent.cross_validation import validate_spec_to_code as cv_validate_spec_to_code
            from agent.conformance_verifier import verify_conformance as cv_verify_conformance

            spec_text = Path(spec).read_text(encoding="utf-8")
            alignment = cv_validate_spec_to_code(
                spec_text, code_file, language=language,
                config=config, llm_provider=llm_provider,
            )
            spec_alignment = asdict(alignment)
            conformance = cv_verify_conformance(
                spec_text,
                code_file,
                language=language,
                alignment=alignment,
                config=config,
                llm_provider=llm_provider,
            )
            conformance_verification = asdict(conformance)
            if not conformance_verification.get("report"):
                from agent.report_formatter import format_result_report

                conformance_verification["report"] = format_result_report(conformance, "human")

        from agent.audit_reporting import _omit_absent_mutation_evidence

        payload = {
            "audit": _omit_absent_mutation_evidence(asdict(result)),
            "next_steps": result.next_steps,
            "spec_alignment": spec_alignment,
            "conformance_verification": conformance_verification,
            "audit_schema": AUDIT_SCHEMA_KEYS,
            "contract_terms": AUDIT_CONTRACT_TERMS,
        }
        for key in AUDIT_SCHEMA_KEYS:
            default: object = None if key == "verification_status" else []
            payload[key] = getattr(result, key, default)
        if output_format in {"human", "markdown"}:
            from agent.report_formatter import format_scan_and_fix_report

            payload["formatted_report"] = format_scan_and_fix_report(payload)
        return payload

@mcp.tool()
def extract_spec_from_code(
    code_file: str,
    language: str = "",
    domain_hint: str = "",
    generate: bool = False,
    mumei_repo: str = "",
    ctx: Context | None = None,
    target_signature: str | None = None,
) -> str:
    """Extract a Mumei forge task spec from an existing source-code path.

    Args:
        code_file: Path to a source-code file or directory.
        language: Optional language override. If omitted, extension and
            source-content heuristics are used.
        domain_hint: Optional domain hint for forge task extraction.
        generate: When true, also generate and verify Mumei code.
        mumei_repo: Path to mumei repo, used to prefer repo-local mumei
            binaries when generate=true.
        target_signature: Optional exact atom signature, e.g.
            "foo(a: i64) -> i64". Requires generate=true.

    Returns:
        JSON string with the extracted natural-language spec, detected
        language, forge task spec, warnings, and optional generation result.
    """
    with telemetry.start_tool_span(
        "extract_spec_from_code", carrier=_carrier_from_ctx(ctx),
        **{"mcp.tool.generate": generate},
    ):
        signature = None
        if target_signature is not None:
            if not generate:
                return _err("target_signature requires generate=true")
            try:
                signature = parse_target_signature(target_signature)
            except ValueError as exc:
                return _err(f"invalid target signature: {exc}")
        if not code_file:
            return _err("code_file must be a non-empty path")
        source_path = Path(code_file).expanduser().resolve()
        if not source_path.exists():
            return _err(f"code_file does not exist: {source_path}")

        try:
            from agent.code_to_spec import CodeToSpecExtractor, Language
            from agent.config import AgentConfig
            from agent.extract_spec import extract_spec_from_code_directory
            from agent.mumei_client import create_mumei_client
        except Exception as exc:  # pragma: no cover - defensive
            return _err(f"failed to import agent modules: {exc}")

        if not source_path.is_file() and not source_path.is_dir():
            return _err(f"code_file is not a file or directory: {source_path}")

        selected_language: Language | None
        if language:
            allowed = set(CodeToSpecExtractor.EXTENSION_MAP.values()) | {"unknown"}
            if language not in allowed:
                return _err(
                    f"unsupported language: {language}",
                    supported_languages=sorted(allowed),
                )
            selected_language = language  # type: ignore[assignment]
        else:
            selected_language = None

        try:
            config = AgentConfig()
            llm_provider = None
            if config.api_key or (
                ctx is not None
                and _sampling_enabled(config)
                and not _sampling_era_closed(ctx)
                and _client_supports_basic_sampling(ctx)
            ):
                llm_provider = _llm_provider_for_context(config, ctx)
            llm_client = (
                config.create_client() if llm_provider is None and config.api_key else None
            )
            deterministic_only = llm_provider is None and llm_client is None
            mumei_bin = config.mumei_bin
            if generate and mumei_repo:
                repo = _resolve_repo(mumei_repo)
                if not repo.exists():
                    return _err(f"mumei_repo does not exist: {repo}")
                release_bin = repo / "target" / "release" / "mumei"
                debug_bin = repo / "target" / "debug" / "mumei"
                if release_bin.exists():
                    mumei_bin = str(release_bin)
                elif debug_bin.exists():
                    mumei_bin = str(debug_bin)
            mumei = create_mumei_client(mumei_bin)
            if source_path.is_dir():
                payload = extract_spec_from_code_directory(
                    config,
                    source_path,
                    language=selected_language,
                    domain_hint=domain_hint,
                    mumei_client=mumei,
                    max_retries=config.max_retries,
                    client=llm_client, llm_provider=llm_provider,
                )
                forge_task_spec = payload["merged_spec"]
                result = None
            else:
                result = CodeToSpecExtractor(
                    config, client=llm_client, llm_provider=llm_provider,
                ).extract_from_file(
                    source_path,
                    language=selected_language,
                    domain_hint=domain_hint,
                    mumei_client=mumei,
                )
                payload = {
                    "natural_language_spec": result.natural_language_spec,
                    "detected_language": result.detected_language,
                    "spec": result.forge_task_spec,
                    "warnings": result.warnings,
                }
                forge_task_spec = result.forge_task_spec
                # V1-A-2: domain checklist findings ride the existing
                # `warnings` list — no new payload keys.
                if domain_hint and forge_task_spec:
                    from agent.spec_completeness_checker import (
                        check_forge_spec_domain_completeness,
                    )
                    domain_warnings = check_forge_spec_domain_completeness(
                        forge_task_spec,
                        domain_hint,
                        spec_text=result.natural_language_spec or "",
                    )
                    if domain_warnings:
                        payload["warnings"] = [
                            *(result.warnings or []),
                            *domain_warnings,
                        ]
        except Exception as exc:
            return _err(
                f"extract_spec_from_code failed: {llm_provider_error_detail(exc) or exc}",
                hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
            )

        if result is not None and (not result.success or result.forge_task_spec is None):
            return _err(
                "code-to-spec extraction failed",
                natural_language_spec=result.natural_language_spec,
                detected_language=result.detected_language,
                warnings=result.warnings,
                errors=result.errors,
            )

        if deterministic_only and not forge_task_spec.get("atoms"):
            return _err("no function contracts could be extracted without an LLM")

        if generate:
            if deterministic_only:
                return _err(
                    "generation requires an LLM",
                    hint="set LLM_API_KEY / OPENAI_API_KEY or enable USE_MCP_SAMPLING from an MCP client",
                )
            try:
                from agent.generate import _normalize_forge_task_spec
                from agent.metrics import Metrics
                from agent.strategies.generate_strategy import generate_code
                from agent.strategies.spec_refinement import run_refinement_loop

                refinement_metrics = Metrics()
                code, verified, final_spec = run_refinement_loop(
                    openai_client_adapter(llm_provider) if llm_provider is not None else llm_client,
                    config.model,
                    _normalize_forge_task_spec(forge_task_spec),
                    generate_code,
                    max_refinements=3,
                    config_max_retries=config.max_retries,
                    mumei_client=mumei,
                    metrics=refinement_metrics,
                    **({"target_signature": signature} if signature is not None else {}),
                )
                payload.update(
                    {"code": code, "verified": verified, "final_spec": final_spec}
                )
                payload.update(refinement_metrics.repair_triage_summary())
            except SignatureMismatchError as exc:
                return _err(str(exc), **exc.report)
            except Exception as exc:
                return _err(
                    f"generation failed after code-to-spec extraction: "
                    f"{llm_provider_error_detail(exc) or exc}",
                    **payload,
                )

        return _ok(payload)

def main() -> None:
    """Run the MCP server over stdio.

    Used by ``python -m agent mcp-server`` and by MCP client configs
    that spawn the agent as a subprocess.
    """
    logging.basicConfig(level=logging.INFO)
    mcp.run()

if __name__ == "__main__":
    main()

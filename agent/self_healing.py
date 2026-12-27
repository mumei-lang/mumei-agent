"""Mumei Self-Healing Loop: AI-driven autonomous fix loop.

Reads source code, runs mumei verify --json, and
uses LLM to fix verification failures iteratively.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import datetime
import fcntl
import warnings
from pathlib import Path

from agent import telemetry
from agent.budget_policy import (
    BudgetPolicy,
    classify_action_class,
    compute_policy_fingerprint,
    evaluate_budget,
    load_budget_policy,
)
from agent.budget_metrics import aggregate_metrics
from agent.charter_guard import discover_guard_or_exit
from agent.config import AgentConfig
from agent.controls_gate import ControlsGate, ControlsOutcome
from agent.erosion_guard import apply_checked_edit, create_guard, structured_feedback as erosion_feedback
from agent.failure_triage import triage_stop_reason, triage_summary
from agent.meta_architect import MetaArchitect
from agent.metrics import Metrics
from agent.mumei_client import create_mumei_client


class _LazyLLMClient:
    """Defer ``config.create_client()`` until the first actual LLM use.

    The heal loop only needs the LLM when a repair attempt is necessary;
    a skeleton that verifies on the first pass never touches the client.
    Eager construction used to make ``LLM_API_KEY`` mandatory even for
    no-op heals. Attribute access triggers creation, so the original
    ``ValueError`` surfaces unchanged the first time a repair really does
    need the key.
    """

    def __init__(self, config) -> None:
        self._config = config
        self._client = None

    def _materialize(self):
        if self._client is None:
            self._client = self._config.create_client()
        return self._client

    def __getattr__(self, name):
        return getattr(self._materialize(), name)

from agent.pattern_library import PatternLibrary
from agent.strategies.fix_strategy import (
    _aggregate_heal_results,
    build_dependency_graph,
    get_fix,
    topological_sort_files,
)
from agent.strategies.generate_strategy import generate_code
from agent.strategies.cegis_loop import (
    CEGISLoop,
    apply_invariant,
    escalate_to_lean,
    normalize_loop_line,
)
from agent.strategies.retry_history import RetryAttempt, RetryHistory
from agent.strategies.refactor_strategy import (
    apply_refactoring_proposal,
    should_trigger_meta_architect,
)
from agent.thought_log import (
    ThoughtProcess,
    VerificationStep,
    describe_fix,
    infer_fix_strategy,
    summarize_code_diff,
    summarize_z3_result,
)
from agent.self_healing_repair import (
    _try_cegis_repair,
    _try_meta_architect_refactor,
)
from agent.self_correction import (
    repair_certificate_metadata,
    write_repair_certificate,
)
from agent.self_healing_report import (
    _retry_history_to_dict,
    _solver_seconds_from_report,
    _spec_drift_from_report,
)
from agent.unknown_triage import contradiction_evidence, enrich_verification_result

ROOT_DIR = Path(__file__).parent.parent.absolute()
HISTORY_FILE = ROOT_DIR / "visualizer" / "report_history.json"
_ATOM_DECLARATION_RE = re.compile(
    r"^[ \t]*(?:(?:async|trusted|unverified)[ \t]+)*atom[ \t]+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)


def _atom_names(source: str) -> list[str]:
    return _ATOM_DECLARATION_RE.findall(source)


def _controls_counts(outcome: ControlsOutcome) -> tuple[int, int]:
    weak_atoms = sum(
        atom.get("status") in {"weak", "inconclusive"}
        for atom in outcome.atoms.values()
    )
    survived = sum(
        count
        for atom in outcome.atoms.values()
        if isinstance((count := atom.get("survived")), int)
    )
    return weak_atoms, survived


def _controls_semantic_feedback(outcome: ControlsOutcome) -> dict:
    return {
        "controls": {
            name: {
                "status": atom.get("status"),
                "survived": atom.get("survived"),
                "surviving": list(atom.get("surviving", [])),
            }
            for name, atom in sorted(outcome.atoms.items())
        }
    }


def _controls_candidate_is_clean(outcome: ControlsOutcome, mode: str) -> bool:
    if outcome.malformed:
        return False
    if any(
        atom.get("status") in {"weak", "inconclusive"}
        for atom in outcome.atoms.values()
    ):
        return False
    if outcome.unavailable:
        return mode == "warn"
    return outcome.passed


def _print_controls_ranking(mode: str, candidates: list[dict]) -> None:
    if mode != "off":
        print(
            "Heal candidate ranking: "
            + json.dumps(
                {"mode": mode, "candidates": candidates},
                ensure_ascii=False,
            )
        )


def _child_proof_cert_out(cert_dir: str, source_root: Path, source: Path) -> str:
    """Per-source certificate path when ``--proof-cert-out`` names a directory.

    ``<cert_dir>/<relative path of source>.proof.json``, mirroring the tree
    under ``source_root`` so same-named files in different subdirectories never
    collide.
    """
    relative = source.relative_to(source_root)
    return str(Path(cert_dir) / relative.with_suffix(".proof.json"))


def _run_directory_heal(
    source_path: Path,
    args: argparse.Namespace,
    argv0: str,
) -> dict:
    mm_files = sorted(source_path.rglob("*.mm"))
    if not mm_files:
        return {
            "success": False,
            "total_files": 0,
            "succeeded": 0,
            "failed": 0,
            "files": [],
            "error": f"no .mm files found under {source_path}",
        }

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
        return payload

    results: list[dict] = []
    original_argv = list(sys.argv)
    try:
        for path in ordered_files:
            next_argv = [argv0, str(path)]
            if args.max_retries is not None:
                next_argv.extend(["--max-retries", str(args.max_retries)])
            if args.strategy is not None:
                next_argv.extend(["--strategy", args.strategy])
            if args.budget_policy is not None:
                next_argv.extend(["--budget-policy", args.budget_policy])
            if getattr(args, "charter_lock", None) is not None:
                next_argv.extend(["--charter-lock", args.charter_lock])
            if getattr(args, "allow_contract_erosion", False):
                next_argv.append("--allow-contract-erosion")
            controls_gate = getattr(args, "controls_gate", "off")
            if controls_gate != "off":
                next_argv.extend(["--controls-gate", controls_gate])
            if args.proof_cert_out is not None:
                next_argv.extend(
                    [
                        "--proof-cert-out",
                        _child_proof_cert_out(args.proof_cert_out, source_path, path),
                    ]
                )
            sys.argv = next_argv
            try:
                main()
                results.append({"file": str(path), "success": True, "attempts": 0})
            except SystemExit as exc:
                results.append(
                    {
                        "file": str(path),
                        "success": exc.code in (0, None),
                        "attempts": 0,
                        "error": (
                            None if exc.code in (0, None) else f"exit code {exc.code}"
                        ),
                    }
                )
    finally:
        sys.argv = original_argv

    payload = _aggregate_heal_results(results)
    payload["ordered_files"] = [str(path) for path in ordered_files]
    return payload


def sync_to_visualizer(report_data: dict, *, enabled: bool = True) -> None:
    """Write report data to visualizer/ and append to history.

    Args:
        report_data: The report dict (from mumei verify --json).
        enabled: Whether visualizer sync is enabled.
    """
    if not enabled:
        return
    if not report_data:
        return

    vis_dir = ROOT_DIR / "visualizer"
    vis_dir.mkdir(exist_ok=True)
    (vis_dir / "report.json").write_text(
        json.dumps(report_data, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    # Append to history (with file lock to prevent corruption)
    entry = dict(report_data)
    entry["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

    lock_file = HISTORY_FILE.parent / ".report_history.lock"
    lock_file.parent.mkdir(exist_ok=True)
    with open(lock_file, "w", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            history = []
            if HISTORY_FILE.exists():
                try:
                    history = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    history = []
            history.append(entry)
            HISTORY_FILE.write_text(
                json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mumei Self-Healing Loop: AI-driven autonomous fix loop"
    )
    parser.add_argument(
        "source_file",
        nargs="?",
        default="examples/sword_test.mm",
        help=(
            "Path to a .mm source file or directory to heal "
            "(default: examples/sword_test.mm). Directories are searched "
            "recursively and processed in dependency-first order; runtime may "
            "exceed N× single-file healing due to dependency resolution."
        ),
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help="Maximum number of fix attempts (default: from config or 5)",
    )
    parser.add_argument(
        "--strategy",
        choices=["single", "multi-stage"],
        default=None,
        help="Fix strategy: 'single' (one-shot) or 'multi-stage' (diagnose→fix→validate). "
             "Default: from AGENT_STRATEGY env var or 'single'.",
    )
    parser.add_argument(
        "--generate",
        type=str,
        default=None,
        metavar="SPEC_JSON",
        help="Generate mode: path to a JSON spec file describing the atom to generate. "
             "Runs generate → verify → fix loop instead of the normal heal loop.",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        metavar="OUTPUT_FILE",
        help="Output file for generated code (required with --generate).",
    )
    parser.add_argument(
        "--budget-policy",
        type=str,
        default=None,
        metavar="POLICY_JSON",
        help="Path to retry budget policy JSON (default: built-in P8-G policy).",
    )
    parser.add_argument(
        "--proof-cert-out",
        type=str,
        default=None,
        metavar="CERT_JSON",
        help=(
            "After healing, emit a proof certificate for the final source with "
            "the repair outcome attached as self_correction_metadata "
            "(input for mumei benchmarks/evaluation_suite.py --repair-cert-dir). "
            "When SOURCE is a directory this is a directory too: each file gets "
            "<dir>/<relative path>.proof.json."
        ),
    )
    parser.add_argument(
        "--charter-lock",
        type=str,
        default=None,
        metavar="LOCK_JSON",
        help="Use this charter lock instead of discovering one from the source tree.",
    )
    parser.add_argument(
        "--allow-contract-erosion",
        action="store_true",
        help="Disable contract-erosion checks for repair candidates.",
    )
    parser.add_argument(
        "--controls-gate",
        choices=["off", "warn", "require"],
        default="off",
        help="Rank verified heal candidates using negative controls (default: off).",
    )
    return parser


def main() -> None:
    """Run the self-healing loop."""
    parser = _build_parser()
    args = parser.parse_args()
    controls_mode = args.controls_gate

    if args.generate is not None and args.output is None:
        parser.error("--output is required when using --generate")

    source_file = args.source_file
    source_path = Path(source_file)
    if args.generate is None and source_path.is_dir():
        payload = _run_directory_heal(source_path, args, sys.argv[0])
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        if not payload.get("success"):
            sys.exit(1)
        return

    config = AgentConfig()
    if args.strategy is not None:
        config.strategy = args.strategy
    lock_arg = (
        args.charter_lock
        if args.charter_lock is not None
        else config.charter_lock_path
    )
    charter_guard = discover_guard_or_exit(
        source_file,
        lock_arg,
        enabled=config.enable_charter_guard and args.generate is None,
    )
    client = _LazyLLMClient(config)
    # Use the factory so ``USE_MCP_CLIENT=true`` transparently routes
    # verification through the mumei MCP server when it's reachable,
    # while keeping the subprocess CLI as the default/fallback.
    mumei = create_mumei_client(config.mumei_bin)

    max_retries = args.max_retries if args.max_retries is not None else config.max_retries
    budget_policy = load_budget_policy(args.budget_policy)
    max_retries = min(max_retries, budget_policy.max_attempts)
    erosion_guard = None
    if args.generate is None:
        erosion_guard = create_guard(
            source_file,
            enabled=config.enable_erosion_guard and not args.allow_contract_erosion,
            client=mumei,
        )

    if config.enable_self_correction and args.generate is None:
        if controls_mode != "off":
            print(
                "Warning: --controls-gate ranking applies only to the classic "
                "heal loop and is ignored when self-correction is enabled."
            )
        from agent.self_correction import run_self_correction_loop

        try:
            try:
                initial_spec_text = Path(source_file).read_text(encoding="utf-8")
            except OSError:
                initial_spec_text = ""
            initial = enrich_verification_result(
                mumei.verify(source_file), initial_spec_text
            )
            initial_report = initial["report"] or {}
            initial_feedback = initial_report.get("structured_feedback")
            if not isinstance(initial_feedback, dict):
                initial_feedback = {
                    "status": "verification_failed" if not initial.get("success") else "verification_passed",
                    "error_type": initial_report.get("failure_type"),
                    "location": None,
                    "reconstruction_loss": initial_report.get("reconstruction_loss"),
                    "feedback_instruction": "Use the verifier report to repair the source.",
                }
                if triage_summary(initial_report):
                    for key in ("structured_feedback", "atom_feedback", "diagnostics", "failure_triage"):
                        if key in initial_report:
                            initial_feedback[key] = initial_report[key]
            result = run_self_correction_loop(
                source_file,
                initial_feedback,
                config=config,
                client=client,
                mumei_client=mumei,
                guard=charter_guard,
                erosion_guard=erosion_guard,
            )
        finally:
            if erosion_guard is not None:
                erosion_guard.close()
        payload = result.to_dict()
        if args.proof_cert_out:
            write_repair_certificate(
                source_file,
                repair_certificate_metadata(
                    converged=result.converged,
                    repair_attempts=result.repair_attempts,
                    token_cost=result.token_cost,
                    consecutive_successes=result.consecutive_successes,
                    final_error=result.final_error,
                ),
                mumei_bin=config.mumei_bin,
                out_path=args.proof_cert_out,
            )
            payload["proof_cert_out"] = args.proof_cert_out
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        _print_controls_ranking(controls_mode, [])
        return

    # --- Generate mode (P1-A): generate → verify → fix loop ---
    if args.generate is not None:
        if erosion_guard is not None:
            erosion_guard.close()
        success = True
        _run_generate_mode(
            client, config.model, args.generate,
            output_file=args.output,
            max_retries=max_retries,
            mumei_client=mumei,
            erosion_enabled=config.enable_erosion_guard,
        )
        _print_controls_ranking(controls_mode, [])
        return

    print("Mumei Self-Healing Loop Start...")

    # Back up original source before any modifications
    backup_file = source_file + ".bak"
    shutil.copy2(source_file, backup_file)
    print(f"Original source backed up to {backup_file}")

    success = False
    stop_reason: str | None = None
    applied_fixes = 0
    triage_metrics = Metrics()
    last_erosion_failure = False
    controls_ranking: list[dict] = []
    weak_controls_candidates: list[dict] = []

    def stop_if_charter_tampered() -> bool:
        nonlocal stop_reason
        if charter_guard is None:
            return False
        changed_paths = charter_guard.tampered()
        if not changed_paths:
            return False
        shutil.copy2(backup_file, source_file)
        stop_reason = "charter_tampered"
        print(
            "Charter files or lock changed during healing: "
            + ", ".join(changed_paths)
        )
        print(f"Source restored from {backup_file}")
        return True

    outer_history = RetryHistory()
    pattern_lib = PatternLibrary()
    thought = ThoughtProcess(target_file=source_file)
    _loop_span_ctx = telemetry.start_loop_span(
        "heal",
        max_retries=max_retries,
        strategy=config.strategy,
    )
    _loop_span = _loop_span_ctx.__enter__()
    try:
        for attempt in range(max_retries + 1):
            if stop_if_charter_tampered():
                break
            try:
                current_spec_text = Path(source_file).read_text(encoding="utf-8")
            except OSError:
                current_spec_text = ""
            result = enrich_verification_result(
                mumei.verify(source_file), current_spec_text
            )
            last_erosion_failure = False
            if stop_if_charter_tampered():
                break
            if result["success"] and charter_guard is not None:
                outcome = charter_guard.check(mumei, source_file)
                try:
                    thought.add_step(
                        action="charter_check",
                        verification_success=outcome.passed,
                        z3_result={
                            "status": "pass" if outcome.passed else "fail",
                            "reason": outcome.summary,
                        },
                    )
                except Exception:
                    pass
                if stop_if_charter_tampered():
                    break
                if not outcome.passed:
                    result = dict(result)
                    result["success"] = False
                    result["report"] = {
                        "status": "charter_failed",
                        "failure_type": "charter_violation",
                        "reason": outcome.summary,
                        "charter_report": outcome.report,
                    }
                    result["stdout"] = outcome.summary
                    result["stderr"] = ""
            if result["success"] and erosion_guard is not None:
                outcome = erosion_guard.check(mumei, source_file)
                try:
                    thought.add_step(
                        action="erosion_check",
                        verification_success=outcome.passed,
                        z3_result={
                            "status": "skipped"
                            if outcome.skipped
                            else ("pass" if outcome.passed else "fail"),
                            "reason": outcome.summary,
                            "erosion_report": outcome.report,
                        },
                    )
                except Exception:
                    pass
                if stop_if_charter_tampered():
                    break
                current_report = dict(result.get("report") or {})
                current_report["erosion_report"] = outcome.report
                result = dict(result)
                result["report"] = current_report
                if not outcome.passed:
                    last_erosion_failure = True
                    feedback = erosion_feedback(outcome)
                    result["success"] = False
                    result["report"] = {
                        **current_report,
                        "status": "erosion_failed",
                        "failure_type": "contract_erosion",
                        "error_type": "contract_erosion",
                        "reason": outcome.summary,
                        "erosion_report": outcome.report,
                        "loss_vector": feedback,
                        "structured_feedback": feedback,
                    }
                    result["stdout"] = outcome.summary
                    result["stderr"] = ""
            if result["success"] and controls_mode != "off":
                outcome = ControlsGate(controls_mode).check(
                    mumei,
                    source_file,
                    _atom_names(Path(source_file).read_text(encoding="utf-8")),
                )
                controls_clean = _controls_candidate_is_clean(
                    outcome, controls_mode
                )
                weak_atoms, survived = _controls_counts(outcome)
                thought.add_step(
                    action="controls_check",
                    verification_success=controls_clean,
                    z3_result={
                        "status": "skipped"
                        if outcome.unavailable
                        else ("pass" if controls_clean else "fail"),
                        "reason": outcome.summary,
                        "controls": outcome.atoms,
                    },
                )
                if stop_if_charter_tampered():
                    break
                ranking_entry = {
                    "attempt": attempt + 1,
                    "status": "clean" if controls_clean else "weak",
                    "malformed": outcome.malformed,
                    "weak_atoms": weak_atoms,
                    "survived": survived,
                    "selected": controls_clean,
                }
                controls_ranking.append(ranking_entry)
                if not controls_clean:
                    weak_controls_candidates.append(
                        {
                            "attempt": attempt + 1,
                            "source": Path(source_file).read_text(
                                encoding="utf-8"
                            ),
                            "malformed": outcome.malformed,
                            "survived": survived,
                            "weak_atoms": weak_atoms,
                            "summary": outcome.summary,
                            "ranking_index": len(controls_ranking) - 1,
                        }
                    )
                    result = dict(result)
                    result["success"] = False
                    result["report"] = {
                        "status": "controls_weak",
                        "failure_type": "weak_specification",
                        "reason": outcome.summary,
                        "controls": outcome.atoms,
                        "semantic_feedback": _controls_semantic_feedback(outcome),
                    }
                    result["stdout"] = outcome.summary
                    result["stderr"] = ""
            report = result["report"] or {}
            spec_failure = contradiction_evidence(report)
            if spec_failure is not None:
                print(
                    json.dumps(
                        {
                            "event": "spec_failure",
                            "failure_type": "spec_contradiction",
                            "spec_failure": spec_failure,
                        },
                        ensure_ascii=False,
                    )
                )
            try:
                thought.add_step(
                    action="initial_verify" if attempt == 0 else "re_verify",
                    z3_result=summarize_z3_result(result),
                    verification_success=bool(result["success"]),
                    re_verify_success=(
                        bool(result["success"]) if attempt > 0 else None
                    ),
                )
            except Exception:
                pass

            if result["success"]:
                print(f"Success! Blade is flawless (Attempt {attempt + 1}).")
                try:
                    sync_to_visualizer(report, enabled=config.visualizer_sync)
                except Exception:
                    pass
                # Record the successful fix in the pattern library so that
                # single-shot LLM fixes (which are not validated inside
                # get_fix) are captured for future few-shot examples.
                if attempt > 0 and outer_history.attempts:
                    last = outer_history.attempts[-1]
                    try:
                        with open(source_file, "r", encoding="utf-8") as f:
                            fixed_source = f.read()
                        vt = (last.report_data.get("violation_type")
                              or last.report_data.get("failure_type", "unknown"))
                        pattern_lib.record(
                            violation_type=vt,
                            failure_type=last.report_data.get("failure_type", ""),
                            source_before=last.source_code,
                            source_after=fixed_source,
                            report=last.report_data,
                            fix_method="llm",
                        )
                    except Exception:
                        pass
                success = True
                metrics = aggregate_metrics(outer_history)
                print(
                    "Retry budget metrics: "
                    f"attempts={metrics.attempts_to_success}, "
                    f"tokens={metrics.tokens_to_success}, "
                    f"solver_seconds={metrics.solver_seconds_to_success:.3f}, "
                    f"spec_drift={metrics.spec_drift_score:.3f}, "
                    f"policy_fingerprint={compute_policy_fingerprint(budget_policy)}"
                )
                try:
                    thought.final_success = True
                    thought.total_attempts = attempt + 1
                except Exception:
                    pass
                return

            summary = triage_metrics.record_repair_triage(report)
            triage_stop = triage_stop_reason(summary)
            if triage_stop:
                stop_reason = triage_stop
                break

            print(f"Attempt {attempt + 1}: Flaw detected. Consulting AI...")
            logs = result["stdout"] + result["stderr"]

            if not report:
                print("Warning: report.json not found. Using stub report.")
                report = {"status": "error", "reason": "Report not found"}

            # Visualizer sync
            try:
                sync_to_visualizer(report, enabled=config.visualizer_sync)
            except Exception:
                pass

            # On the last iteration, don't generate a fix — all retries exhausted
            if attempt >= max_retries:
                summary = evaluate_budget(
                    BudgetPolicy(max_attempts=len(outer_history.attempts)),
                    outer_history,
                    report,
                    proposed_action_class=classify_action_class(report),
                ).summary
                summary["reason"] = "max_retries_exhausted"
                stop_reason = "max_retries_exhausted"
                print(json.dumps(summary, indent=2, ensure_ascii=False))
                try:
                    _loop_span.set_attribute("mumei.loop.stop_reason", "max_retries_exhausted")
                except Exception:
                    pass
                break

            with open(source_file, "r", encoding="utf-8") as f:
                source = f.read()
            action_class = classify_action_class(
                report,
                repeated_signature=outer_history.same_counterexample_signature_seen(report),
            )
            decision = evaluate_budget(
                budget_policy,
                outer_history,
                report,
                proposed_action_class=action_class,
            )
            if not decision.allowed:
                meta_fixed_code = None
                if decision.trigger_meta_architect:
                    meta_fixed_code = _try_meta_architect_refactor(
                        client=client,
                        model=config.model,
                        mumei=mumei,
                        config=config,
                        source_files=[source_path],
                        source=source,
                        retry_history=outer_history,
                        thought=thought,
                    )
                if meta_fixed_code:
                    try:
                        _loop_span.add_event("meta_architect", {"mumei.strategy": "meta_architect", "mumei.loop.attempt": attempt + 1})
                    except Exception:
                        pass
                    outer_history.add(
                        RetryAttempt(
                            attempt_number=len(outer_history.attempts) + 1,
                            source_code=source,
                            error_log=logs,
                            report_data=report,
                            diagnosis={"strategy": "meta_architect"},
                            action_class="meta_architect",
                            tokens_used=0,
                            solver_time_seconds=_solver_seconds_from_report(report),
                            spec_drift_score=_spec_drift_from_report(report),
                        )
                    )
                    with open(source_file, "w", encoding="utf-8") as f:
                        f.write(meta_fixed_code)
                    if stop_if_charter_tampered():
                        break
                    applied_fixes += 1
                    print("Meta-Architect applied interface refactoring. Retrying...")
                    time.sleep(2)
                    continue
                stop_reason = "budget_denied"
                try:
                    _loop_span.set_attribute("mumei.loop.stop_reason", "budget_denied")
                except Exception:
                    pass
                print(json.dumps(decision.summary, indent=2, ensure_ascii=False))
                return

            if should_trigger_meta_architect(outer_history):
                meta_fixed_code = _try_meta_architect_refactor(
                    client=client,
                    model=config.model,
                    mumei=mumei,
                    config=config,
                    source_files=[source_path],
                    source=source,
                    retry_history=outer_history,
                    thought=thought,
                )
                if meta_fixed_code:
                    try:
                        _loop_span.add_event("meta_architect", {"mumei.strategy": "meta_architect", "mumei.loop.attempt": attempt + 1})
                    except Exception:
                        pass
                    outer_history.add(
                        RetryAttempt(
                            attempt_number=len(outer_history.attempts) + 1,
                            source_code=source,
                            error_log=logs,
                            report_data=report,
                            diagnosis={"strategy": "meta_architect"},
                            action_class="meta_architect",
                            tokens_used=0,
                            solver_time_seconds=_solver_seconds_from_report(report),
                            spec_drift_score=_spec_drift_from_report(report),
                        )
                    )
                    with open(source_file, "w", encoding="utf-8") as f:
                        f.write(meta_fixed_code)
                    if stop_if_charter_tampered():
                        break
                    applied_fixes += 1
                    print("Meta-Architect applied interface refactoring. Retrying...")
                    time.sleep(2)
                    continue

            cegis_result = _try_cegis_repair(
                config=config,
                mumei=mumei,
                source_file=source_file,
                source=source,
                report=report,
                thought=thought,
            )
            if cegis_result is not None:
                fixed_code, result_summary = cegis_result
                outer_history.add(
                    RetryAttempt(
                        attempt_number=len(outer_history.attempts) + 1,
                        source_code=source,
                        error_log=logs,
                        report_data=report,
                        diagnosis={"strategy": "cegis_loop"},
                        action_class="cegis_loop",
                        tokens_used=0,
                        solver_time_seconds=_solver_seconds_from_report(report),
                        spec_drift_score=_spec_drift_from_report(report),
                    )
                )
                if fixed_code:
                    try:
                        _loop_span.add_event("cegis_loop", {"mumei.strategy": "cegis_loop", "mumei.loop.attempt": attempt + 1})
                    except Exception:
                        pass
                    with open(source_file, "w", encoding="utf-8") as f:
                        f.write(fixed_code)
                    if stop_if_charter_tampered():
                        break
                    applied_fixes += 1
                    print(
                        "CEGIS generated loop invariant "
                        f"after {result_summary.iterations} iteration(s). Retrying..."
                    )
                    time.sleep(2)
                    continue

            # Get fix from AI
            try:
                _loop_span.add_event("llm_fix", {"mumei.strategy": "llm", "mumei.loop.attempt": attempt + 1})
            except Exception:
                pass
            fixed_code = get_fix(
                client, config.model, source, logs, report,
                strategy=config.strategy,
                mumei_client=mumei,
                source_path=source_file,
                retry_history=outer_history,
                pattern_library=pattern_lib,
                budget_policy=budget_policy,
                action_class=decision.action_class,
            )
            # Record this accepted attempt after fix selection so nested
            # budget checks only see completed prior attempts.
            outer_history.add(
                RetryAttempt(
                    attempt_number=len(outer_history.attempts) + 1,
                    source_code=source,
                    error_log=logs,
                    report_data=report,
                    diagnosis={},  # outer loop has no standalone diagnosis
                    action_class=decision.action_class,
                    tokens_used=int(report.get("llm_tokens_used") or 0),
                    solver_time_seconds=_solver_seconds_from_report(report),
                    spec_drift_score=_spec_drift_from_report(report),
                )
            )
            try:
                thought.add_step(
                    action="llm_fix",
                    verification_success=False,
                    fix_strategy=infer_fix_strategy(report),
                    fix_description=describe_fix(report),
                    code_diff_summary=(
                        summarize_code_diff(source, fixed_code)
                        if fixed_code
                        else "No candidate fix produced."
                    ),
                )
            except Exception:
                pass

            # Validate before overwriting
            if not fixed_code:
                if "manual_review_required" in report:
                    stop_reason = "manual_review_required"
                    print(json.dumps(report["manual_review_required"], indent=2, ensure_ascii=False))
                    return
                print("Warning: AI returned empty fix. Skipping overwrite.")
                continue

            # Overwrite source file
            with open(source_file, "w", encoding="utf-8") as f:
                f.write(fixed_code)
            if stop_if_charter_tampered():
                break
            applied_fixes += 1

            print("Code updated. Retrying...")
            time.sleep(2)

    except Exception as exc:
        stop_reason = f"exception:{type(exc).__name__}"
        print(f"Error during healing: {exc}")
    finally:
        if (
            not success
            and controls_mode == "warn"
            and weak_controls_candidates
            and not triage_metrics.repair_triage_stop
            and stop_reason
            in {"max_retries_exhausted", "budget_denied", "manual_review_required"}
        ):
            best_candidate = min(
                weak_controls_candidates,
                key=lambda candidate: (
                    candidate["malformed"],
                    candidate["weak_atoms"],
                    candidate["survived"],
                    candidate["attempt"],
                ),
            )
            Path(source_file).write_text(
                best_candidate["source"], encoding="utf-8"
            )
            success = True
            controls_ranking[best_candidate["ranking_index"]]["selected"] = True
            print(
                "Warn mode restored the best controls-ranked candidate "
                f"from attempt {best_candidate['attempt']}."
            )
        try:
            _loop_span.set_attribute("mumei.loop.final_success", success)
            _loop_span.set_attribute("mumei.loop.attempt", len(
                [s for s in thought.steps if s.action in ("initial_verify", "re_verify")]
            ))
        except Exception:
            pass
        try:
            _loop_span_ctx.__exit__(*sys.exc_info())
        except Exception:
            pass
        if erosion_guard is not None:
            erosion_guard.close()
        try:
            thought.final_success = success
            thought.total_attempts = len(
                [s for s in thought.steps if s.action in ("initial_verify", "re_verify")]
            )
            thought_path = ROOT_DIR / "visualizer" / "thought_process.json"
            thought_path.parent.mkdir(exist_ok=True)
            thought_payload = {**thought.to_dict(), **triage_metrics.repair_triage_summary()}
            thought_path.write_text(
                json.dumps(thought_payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            print(
                "Thought process: "
                + json.dumps(thought_payload, ensure_ascii=False)
            )
        except Exception:
            pass
        # Restore original source on failure so the user isn't left with
        # broken code. This runs on retries exhausted, exceptions, and any
        # other non-success exit. On success, `return` executes the finally
        # block but the guard skips restoration.
        if not success:
            if last_erosion_failure and erosion_guard is not None:
                erosion_guard.restore(source_file)
                print(f"Final candidate weakened its contract; source restored from {source_file}")
            else:
                shutil.copy2(backup_file, source_file)
                print(f"Healing failed. Original source restored from {backup_file}")
        certificate_failed = False
        if args.proof_cert_out:
            try:
                write_repair_certificate(
                    source_file,
                    repair_certificate_metadata(
                        converged=success,
                        repair_attempts=applied_fixes,
                        token_cost=outer_history.total_tokens(),
                        consecutive_successes=1 if success else 0,
                        final_error=None if success else (stop_reason or "unknown"),
                    ),
                    mumei_bin=config.mumei_bin,
                    out_path=args.proof_cert_out,
                )
                print(f"Repair certificate written to {args.proof_cert_out}")
            except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
                certificate_failed = True
                print(f"Error: repair certificate not written: {exc}")
        _print_controls_ranking(controls_mode, controls_ranking)
        if not success or certificate_failed:
            sys.exit(1)


def _run_generate_mode(
    client,
    model: str,
    spec_path: str,
    output_file: str,
    max_retries: int,
    mumei_client,
    erosion_enabled: bool = True,
) -> None:
    """Run the generate → verify → fix loop.

    Reads a JSON specification file (single-atom or multi-atom),
    generates Mumei code from it, then verifies and iteratively
    fixes the generated code.  Multi-atom specs are handled
    transparently by ``generate_code()``'s internal dispatch.
    """
    print("Mumei Generate Mode Start...")

    spec_data = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    metrics = Metrics()

    code, verified = generate_code(
        client,
        model,
        spec_data,
        config_max_retries=max_retries,
        mumei_client=mumei_client,
        metrics=metrics,
    )

    if not code:
        print("Error: Generation produced no code.")
        sys.exit(1)

    output = Path(output_file)
    if output.is_file():
        error = apply_checked_edit(output, code, mumei_client, erosion_enabled=erosion_enabled)
        if error:
            print(error, file=sys.stderr)
            sys.exit(1)
    else:
        output.write_text(code, encoding="utf-8")

    if verified:
        print(f"Success! Generated and verified code written to {output_file}")
        print(f"Metrics: {metrics.to_json()}")
    else:
        print(f"Warning: Generated code written to {output_file} but verification failed.")
        print(f"Metrics: {metrics.to_json()}")
        sys.exit(1)


if __name__ == "__main__":
    main()

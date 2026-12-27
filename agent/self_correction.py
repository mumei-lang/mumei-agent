"""P9-F structured-feedback self-correction loop."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from openai import OpenAI

from agent import telemetry
from agent.charter_guard import CharterGuard, discover_guard_or_exit
from agent.config import AgentConfig
from agent.erosion_guard import ErosionGuard, create_guard, structured_feedback as erosion_feedback
from agent.failure_triage import triage_stop_reason, triage_summary
from agent.metrics import Metrics
from agent.mumei_client import MumeiClient, create_mumei_client
from agent.strategies import fix_strategy
from agent.unknown_triage import enrich_verification_result

MAX_REPAIR_ATTEMPTS = 10

# Environment variable read by ``mumei verify --proof-cert``
# (``mumei-core/src/proof_cert/generation.rs``) to attach
# ``self_correction_metadata`` to every atom and derive the certificate-level
# ``self_correction_summary`` that ``benchmarks/evaluation_suite.py
# --repair-cert-dir`` aggregates into the repair-convergence axis.
SELF_CORRECTION_METADATA_ENV = "MUMEI_SELF_CORRECTION_METADATA"

RepairFn = Callable[
    [OpenAI, str, str, dict[str, object], dict[str, object], MumeiClient, Path],
    str | None,
]


@dataclass
class SelfCorrectionLoopIteration:
    iteration: int
    verification_result: str
    success: bool
    consecutive_successes: int
    repair_attempts: int
    token_cost: int
    structured_feedback: dict[str, object] = field(default_factory=dict)
    stop_reason: str | None = None
    erosion_report: dict | None = None


@dataclass
class SelfCorrectionLoopResult:
    converged: bool
    repair_attempts: int
    consecutive_successes: int
    token_cost: int
    iterations: list[SelfCorrectionLoopIteration] = field(default_factory=list)
    stop_reason: str | None = None
    final_error: str | None = None
    triage_summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload.update(payload.pop("triage_summary"))
        payload["self_correction_metadata"] = {
            "converged": self.converged,
            "repair_attempts": self.repair_attempts,
            "consecutive_successes": self.consecutive_successes,
            "token_cost": self.token_cost,
            "stop_reason": self.stop_reason,
            "convergence_condition_met": self.converged or self.stop_reason == "max_retries_reached",
        }
        return payload


def repair_certificate_metadata(
    *,
    converged: bool,
    repair_attempts: int,
    token_cost: int,
    consecutive_successes: int = 0,
    final_error: str | None = None,
) -> dict[str, object]:
    """Per-atom ``SelfCorrectionMetadata`` payload understood by mumei."""
    payload: dict[str, object] = {
        "repair_attempts": int(repair_attempts),
        "converged": bool(converged),
        "consecutive_successes": int(consecutive_successes),
        "token_cost": int(token_cost),
    }
    if final_error:
        payload["final_error"] = str(final_error)
    return payload


def write_repair_certificate(
    source_path: str | Path,
    metadata: dict[str, object],
    *,
    mumei_bin: str,
    out_path: str | Path,
    timeout: float | None = 600.0,
) -> dict[str, object]:
    """Emit a proof certificate carrying ``self_correction_summary``.

    Runs ``mumei verify --proof-cert`` on the (possibly repaired) source with
    :data:`SELF_CORRECTION_METADATA_ENV` set, so the certificate records the
    repair loop outcome for every atom and the summary block the mumei
    evaluation suite reads. Non-zero exit codes are expected for sources the
    loop could not repair; the certificate is still written by mumei. Any
    certificate already at ``out_path`` is removed first so only output of
    this invocation is ever returned.
    """
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    env = {**os.environ, SELF_CORRECTION_METADATA_ENV: json.dumps(metadata)}
    cmd = [
        *mumei_bin.split(),
        "verify",
        "--proof-cert",
        "--output",
        str(out),
        str(source_path),
    ]
    subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout, check=False)
    if not out.is_file():
        raise RuntimeError(f"mumei did not write a proof certificate to {out}")
    cert = json.loads(out.read_text(encoding="utf-8"))
    summary = cert.get("self_correction_summary") if isinstance(cert, dict) else None
    if summary is None:
        raise RuntimeError(
            f"proof certificate {out} lacks self_correction_summary; "
            f"is {mumei_bin} a build that honours {SELF_CORRECTION_METADATA_ENV}?"
        )
    return cert


class StructuredFeedbackSelfCorrectionLoop:
    """Repair a source file using P9-E structured feedback until P9-F convergence."""

    def __init__(
        self,
        client: OpenAI,
        model: str,
        mumei_client: MumeiClient,
        *,
        max_retries: int = MAX_REPAIR_ATTEMPTS,
        convergence_threshold: int = 2,
        max_tokens: int = 10000,
        repair_fn: RepairFn | None = None,
        guard: CharterGuard | None = None,
        erosion_guard: ErosionGuard | None = None,
    ) -> None:
        self.client = client
        self.model = model
        self.mumei_client = mumei_client
        self.max_retries = max(1, min(max_retries, MAX_REPAIR_ATTEMPTS))
        self.convergence_threshold = max(1, convergence_threshold)
        self.max_tokens = max(1, max_tokens)
        self.repair_fn = repair_fn or default_repair
        self.guard = guard
        self.erosion_guard = erosion_guard

    def run(
        self,
        source_path: str | Path,
        structured_feedback: dict[str, object] | str | Path,
    ) -> SelfCorrectionLoopResult:
        with telemetry.start_loop_span(
            "self_correction",
            max_retries=self.max_retries,
        ) as _loop_span:
            return self._run_inner(_loop_span, source_path, structured_feedback)

    def _run_inner(
        self,
        _loop_span: object,
        source_path: str | Path,
        structured_feedback: dict[str, object] | str | Path,
    ) -> SelfCorrectionLoopResult:
        path = Path(source_path)
        original_source = (
            path.read_bytes()
            if self.guard is not None or self.erosion_guard is not None
            else None
        )
        current_feedback = load_structured_feedback(structured_feedback)
        iterations: list[SelfCorrectionLoopIteration] = []
        consecutive_successes = 0
        repair_attempts = 0
        token_cost = 0
        final_error: str | None = None
        loop_result: SelfCorrectionLoopResult | None = None
        last_charter_failure = False
        last_erosion_failure = False
        triage_metrics = Metrics()

        def stop_if_charter_tampered() -> list[str]:
            if self.guard is None:
                return []
            changed_paths = self.guard.tampered()
            if changed_paths:
                if original_source is not None:
                    path.write_bytes(original_source)
                print(
                    "Charter files or lock changed during self-correction: "
                    + ", ".join(changed_paths)
                )
                print(f"Source restored from {path}")
            return changed_paths

        for iteration in range(1, self.max_retries + self.convergence_threshold + 1):
            if token_cost >= self.max_tokens:
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "token_cost_exceeded",
                    final_error,
                )
                break
            if repair_attempts >= MAX_REPAIR_ATTEMPTS:
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "hard_repair_limit_reached",
                    final_error,
                )
                break

            if stop_if_charter_tampered():
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "charter_tampered",
                    "charter_tampered",
                )
                break

            try:
                current_spec_text = path.read_text(encoding="utf-8")
            except OSError:
                current_spec_text = ""
            result = enrich_verification_result(
                self.mumei_client.verify(str(path)), current_spec_text
            )
            report = _report_dict(result.get("report"))
            current_feedback = _structured_feedback(report) or current_feedback
            if result.get("success") and not _structured_feedback(report):
                current_feedback = {
                    "status": "verification_passed",
                    "error_type": None,
                    "reconstruction_loss": None,
                }
            success = bool(result.get("success")) and _reconstruction_loss_empty(report, current_feedback)
            last_charter_failure = False
            last_erosion_failure = False
            erosion_report = None
            tampered_paths: list[str] = []
            if success and self.guard is not None:
                outcome = self.guard.check(self.mumei_client, str(path))
                tampered_paths = stop_if_charter_tampered()
                if tampered_paths:
                    success = False
                elif not outcome.passed:
                    current_feedback = {
                        "status": "verification_failed",
                        "error_type": "charter_violation",
                        "location": None,
                        "reconstruction_loss": None,
                        "feedback_instruction": outcome.summary,
                    }
                    report = {
                        "status": "charter_failed",
                        "failure_type": "charter_violation",
                        "reason": outcome.summary,
                        "charter_report": outcome.report,
                        "structured_feedback": current_feedback,
                    }
                    last_charter_failure = True
                    result = dict(result)
                    result["success"] = False
                    result["stderr"] = outcome.summary
                    result["report"] = report
                    success = False
            if success and self.erosion_guard is not None:
                outcome = self.erosion_guard.check(self.mumei_client, str(path))
                erosion_report = outcome.report
                report["erosion_report"] = erosion_report
                if not outcome.passed:
                    last_erosion_failure = True
                    success = False
                    current_feedback = erosion_feedback(outcome)
                    report.update(
                        {
                            "status": "erosion_failed",
                            "failure_type": "contract_erosion",
                            "error_type": "contract_erosion",
                            "reason": outcome.summary,
                            "erosion_report": erosion_report,
                            "loss_vector": current_feedback,
                            "structured_feedback": current_feedback,
                        }
                    )
                    result = dict(result)
                    result["success"] = False
                    result["stderr"] = outcome.summary
                    result["report"] = report
                    last_charter_failure = False
            consecutive_successes = consecutive_successes + 1 if success else 0
            verification_result = _verification_result(result, report)

            iterations.append(
                SelfCorrectionLoopIteration(
                    iteration=iteration,
                    verification_result=verification_result,
                    success=success,
                    consecutive_successes=consecutive_successes,
                    repair_attempts=repair_attempts,
                    token_cost=token_cost,
                    structured_feedback=current_feedback,
                    erosion_report=erosion_report,
                )
            )

            if not success and not tampered_paths:
                triage_input = (
                    current_feedback
                    if iteration == 1 and not triage_summary(report) else report
                )
                triage_stop = triage_stop_reason(triage_metrics.record_repair_triage(triage_input))
                if triage_stop:
                    iterations[-1].stop_reason = triage_stop
                    loop_result = _finish(
                        False, repair_attempts, consecutive_successes, token_cost,
                        iterations, triage_stop, triage_stop,
                    )
                    break

            if tampered_paths:
                iterations[-1].stop_reason = "charter_tampered"
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "charter_tampered",
                    "charter_tampered",
                )
                break

            if consecutive_successes >= self.convergence_threshold:
                iterations[-1].stop_reason = "converged"
                loop_result = _finish(
                    True,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "converged",
                    None,
                )
                break

            if success:
                continue

            final_error = _final_error(report, result)
            if repair_attempts >= self.max_retries:
                iterations[-1].stop_reason = "max_retries_reached"
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "max_retries_reached",
                    final_error,
                )
                break

            repair_report = dict(report)
            repair_report["structured_feedback"] = current_feedback
            source = path.read_text(encoding="utf-8")
            fixed = self.repair_fn(
                self.client,
                self.model,
                source,
                current_feedback,
                repair_report,
                self.mumei_client,
                path,
            )
            token_cost += _token_cost(repair_report, current_feedback)
            if token_cost >= self.max_tokens:
                iterations[-1].stop_reason = "token_cost_exceeded"
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "token_cost_exceeded",
                    final_error,
                )
                break
            if not fixed:
                iterations[-1].stop_reason = "no_fix_produced"
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "no_fix_produced",
                    final_error,
                )
                break
            path.write_text(fixed, encoding="utf-8")
            tampered_paths = stop_if_charter_tampered()
            if tampered_paths:
                iterations[-1].stop_reason = "charter_tampered"
                loop_result = _finish(
                    False,
                    repair_attempts,
                    consecutive_successes,
                    token_cost,
                    iterations,
                    "charter_tampered",
                    "charter_tampered",
                )
                break
            repair_attempts += 1
            iterations[-1].repair_attempts = repair_attempts
            iterations[-1].token_cost = token_cost

        if loop_result is None:
            loop_result = _finish(
                False,
                repair_attempts,
                consecutive_successes,
                token_cost,
                iterations,
                "max_retries_reached",
                final_error,
            )
        if (
            (self.guard is not None or self.erosion_guard is not None)
            and original_source is not None
            and not loop_result.converged
            and loop_result.stop_reason != "charter_tampered"
            and (last_charter_failure or last_erosion_failure)
        ):
            path.write_bytes(original_source)
            if last_erosion_failure:
                print(f"Final candidate weakened its contract; source restored from {path}")
            else:
                print(f"Final candidate failed charter check; source restored from {path}")
        try:
            _loop_span.set_attribute("mumei.loop.final_success", loop_result.converged)  # type: ignore[union-attr]
            _loop_span.set_attribute("mumei.loop.stop_reason", loop_result.stop_reason or "unknown")  # type: ignore[union-attr]
            _loop_span.set_attribute("mumei.loop.attempt", loop_result.repair_attempts)  # type: ignore[union-attr]
        except Exception:
            pass
        loop_result.triage_summary = triage_metrics.repair_triage_summary()
        return loop_result


def default_repair(
    client: OpenAI,
    model: str,
    source: str,
    structured_feedback: dict[str, object],
    report: dict[str, object],
    mumei_client: MumeiClient,
    source_path: Path,
) -> str | None:
    feedback_json = json.dumps(structured_feedback, indent=2, ensure_ascii=False)
    logs = f"structured_feedback:\n{feedback_json}"
    return fix_strategy.get_fix(
        client,
        model,
        source,
        logs,
        report,
        mumei_client=mumei_client,
        source_path=str(source_path),
    )


def run_self_correction_loop(
    source_path: str | Path,
    structured_feedback: dict[str, object] | str | Path,
    *,
    config: AgentConfig | None = None,
    client: OpenAI | None = None,
    mumei_client: MumeiClient | None = None,
    repair_fn: RepairFn | None = None,
    guard: CharterGuard | None = None,
    erosion_guard: ErosionGuard | None = None,
) -> SelfCorrectionLoopResult:
    effective_config = config or AgentConfig()
    mumei = mumei_client or create_mumei_client(effective_config.mumei_bin)
    owned_guard = None
    if erosion_guard is None:
        owned_guard = create_guard(
            source_path, enabled=effective_config.enable_erosion_guard, client=mumei,
        )
    loop = StructuredFeedbackSelfCorrectionLoop(
        client or effective_config.create_client(),
        effective_config.model,
        mumei,
        max_retries=effective_config.self_correction_max_attempts,
        convergence_threshold=effective_config.self_correction_convergence_threshold,
        max_tokens=effective_config.self_correction_max_tokens,
        repair_fn=repair_fn,
        guard=guard,
        erosion_guard=erosion_guard or owned_guard,
    )
    try:
        return loop.run(source_path, structured_feedback)
    finally:
        if owned_guard is not None:
            owned_guard.close()


def build_self_correct_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(
        description="Run the P9-F structured-feedback self-correction loop."
    )
    parser.add_argument("source_file", nargs="?", help="Mumei .mm source to repair")
    parser.add_argument("--source", help="Mumei .mm source to repair")
    parser.add_argument(
        "--feedback",
        help="Path to structured feedback JSON, or an inline JSON object.",
    )
    parser.add_argument("--max-iterations", type=int, default=None)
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
    parser.add_argument("--metadata-output", help="Write self-correction metadata JSON")
    parser.add_argument(
        "--proof-cert-out",
        help=(
            "After the loop, run `mumei verify --proof-cert` on the repaired "
            "source with the loop outcome attached as self_correction_metadata "
            "and write the certificate here (input for mumei "
            "benchmarks/evaluation_suite.py --repair-cert-dir)."
        ),
    )
    return parser


def main_self_correct(
    args: argparse.Namespace | None = None,
) -> SelfCorrectionLoopResult | fix_strategy.SelfCorrectionResult:
    if args is None:
        args = build_self_correct_parser().parse_args()
    source = args.source or args.source_file
    if not source:
        raise SystemExit("--source or source_file is required")
    config = AgentConfig()
    lock_arg = (
        getattr(args, "charter_lock", None)
        if getattr(args, "charter_lock", None) is not None
        else config.charter_lock_path
    )
    charter_guard = discover_guard_or_exit(
        source,
        lock_arg,
        enabled=config.enable_charter_guard,
    )
    mumei_client = create_mumei_client(config.mumei_bin)
    erosion_guard = create_guard(
        source,
        enabled=(
            config.enable_erosion_guard
            and not getattr(args, "allow_contract_erosion", False)
        ),
        client=mumei_client,
    )
    try:
        if args.feedback:
            result = run_self_correction_loop(
                source_path=source,
                structured_feedback=args.feedback,
                config=config,
                mumei_client=mumei_client,
                guard=charter_guard,
                erosion_guard=erosion_guard,
            )
            payload = result.to_dict()
        else:
            loop = fix_strategy.SelfCorrectionLoop(
                max_iterations=args.max_iterations or config.self_correction_max_attempts,
                convergence_threshold=float(config.self_correction_convergence_threshold),
            )
            llm_client = fix_strategy.ConfiguredLossVectorFixClient(config, mumei_client)
            result = loop.run(
                Path(source),
                mumei_client,
                llm_client,
                guard=charter_guard,
                erosion_guard=erosion_guard,
            )
            payload = result.to_dict()
    finally:
        if erosion_guard is not None:
            erosion_guard.close()
    if args.metadata_output:
        Path(args.metadata_output).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    proof_cert_out = getattr(args, "proof_cert_out", None)
    if proof_cert_out:
        write_repair_certificate(
            source,
            _metadata_from_payload(payload),
            mumei_bin=config.mumei_bin,
            out_path=proof_cert_out,
        )
        payload["proof_cert_out"] = str(proof_cert_out)
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return result


def _metadata_from_payload(payload: dict[str, object]) -> dict[str, object]:
    """Map either loop result shape onto ``repair_certificate_metadata``."""
    meta = payload.get("self_correction_metadata")
    if isinstance(meta, dict):
        return repair_certificate_metadata(
            converged=bool(meta.get("converged")),
            repair_attempts=int(meta.get("repair_attempts") or 0),
            token_cost=int(meta.get("token_cost") or 0),
            consecutive_successes=int(meta.get("consecutive_successes") or 0),
            final_error=(
                str(payload["final_error"]) if payload.get("final_error") else None
            ),
        )
    # ``fix_strategy.SelfCorrectionResult``: success / iterations / history.
    history = payload.get("history")
    token_cost = 0
    if isinstance(history, list):
        for entry in history:
            if isinstance(entry, dict):
                tokens = entry.get("llm_tokens_used") or entry.get("token_cost") or 0
                if isinstance(tokens, (int, float)):
                    token_cost += int(tokens)
    return repair_certificate_metadata(
        converged=bool(payload.get("success")),
        repair_attempts=int(payload.get("repair_attempts") or 0),
        token_cost=token_cost,
        final_error=(
            str(payload["stop_reason"])
            if payload.get("stop_reason") and not payload.get("success")
            else None
        ),
    )


def load_structured_feedback(value: dict[str, object] | str | Path) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    raw = str(value)
    if raw.lstrip().startswith("{"):
        payload = json.loads(raw)
    else:
        text_or_path = Path(raw)
        if text_or_path.exists():
            payload = json.loads(text_or_path.read_text(encoding="utf-8"))
        else:
            payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("structured_feedback JSON must be an object")
    return payload


def _finish(
    converged: bool,
    repair_attempts: int,
    consecutive_successes: int,
    token_cost: int,
    iterations: list[SelfCorrectionLoopIteration],
    stop_reason: str,
    final_error: str | None,
) -> SelfCorrectionLoopResult:
    return SelfCorrectionLoopResult(
        converged=converged,
        repair_attempts=repair_attempts,
        consecutive_successes=consecutive_successes,
        token_cost=token_cost,
        iterations=iterations,
        stop_reason=stop_reason,
        final_error=final_error,
    )


def _report_dict(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _structured_feedback(report: dict[str, object]) -> dict[str, object]:
    feedback = report.get("structured_feedback")
    if isinstance(feedback, dict):
        return feedback
    return {}


def _reconstruction_loss_empty(
    report: dict[str, object],
    structured_feedback: dict[str, object],
) -> bool:
    loss = (
        report.get("reconstruction_loss")
        or _dict_get(report.get("semantic_feedback"), "reconstruction_loss")
        or structured_feedback.get("reconstruction_loss")
    )
    if loss is None:
        return True
    if isinstance(loss, list):
        return len(loss) == 0
    if isinstance(loss, dict):
        is_zero = loss.get("is_zero_loss")
        if isinstance(is_zero, bool):
            return is_zero
        size = loss.get("loss_set_size")
        if isinstance(size, int):
            return size == 0
        counterexample = loss.get("counter_example") or loss.get("counterexample")
        if isinstance(counterexample, dict):
            return len(counterexample) == 0
        vector = loss.get("loss_vector")
        if isinstance(vector, list):
            return len(vector) == 0
    return False


def _dict_get(value: object, key: str) -> object | None:
    if isinstance(value, dict):
        return value.get(key)
    return None


def _verification_result(result: dict[str, object], report: dict[str, object]) -> str:
    if result.get("success"):
        return "unsat"
    return str(
        report.get("z3_check_result")
        or report.get("z3_result_class")
        or report.get("failure_type")
        or report.get("status")
        or "verification_failed"
    )


def _final_error(report: dict[str, object], result: dict[str, object]) -> str:
    return str(
        report.get("failure_type")
        or report.get("error_type")
        or result.get("stderr")
        or "verification_failed"
    )


def _token_cost(report: dict[str, object], structured_feedback: dict[str, object]) -> int:
    value = report.get("llm_tokens_used") or structured_feedback.get("token_cost") or 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0

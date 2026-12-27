"""P9-F self-correction protocol for generate → verify → repair loops."""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from openai import OpenAI

from agent import telemetry
from agent.budget_policy import BudgetPolicy, classify_action_class, compute_policy_fingerprint, evaluate_budget
from agent.charter_guard import CharterGuard, discover_guard_or_exit
from agent.config import AgentConfig
from agent.erosion_guard import ErosionGuard, create_guard, structured_feedback as erosion_feedback
from agent.failure_triage import triage_stop_reason
from agent.metrics import Metrics
from agent.mumei_client import MumeiClient, create_mumei_client
from agent.proofcert import Z3CheckResult
from agent.strategies import fix_strategy
from agent.strategies.generate_strategy import generate_code
from agent.strategies.retry_history import RetryAttempt, RetryHistory
from agent.strategies.self_correction_strategy_helpers import (
    _dict_get,
    _numeric_zero,
)
from agent.unknown_triage import enrich_verification_result


GenerateFn = Callable[[OpenAI, str, dict, int, MumeiClient | None], tuple[str, bool]]


@dataclass
class SelfCorrectionIteration:
    iteration: int
    verification_result: str
    success: bool
    consecutive_successes: int
    repair_attempts: int
    tokens_used: int = 0
    action_class: str = "verify"
    reconstruction_loss_empty: bool = True
    counterexample: dict[str, object] | None = None
    stop_reason: str | None = None
    erosion_report: dict | None = None


@dataclass
class SelfCorrectionResult:
    converged: bool
    repair_attempts: int
    consecutive_successes: int
    total_tokens: int
    iterations: list[SelfCorrectionIteration] = field(default_factory=list)
    final_error: str | None = None
    stop_reason: str | None = None
    triage_summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload.update(payload.pop("triage_summary"))
        payload["self_correction_metadata"] = {
            "repair_attempts": self.repair_attempts,
            "converged": self.converged,
            "final_error": self.final_error,
            "consecutive_successes": self.consecutive_successes,
            "token_cost": self.total_tokens,
        }
        return payload


class SelfCorrectionStrategy:
    """Run a bounded self-correction loop with convergence and token gates."""

    def __init__(
        self,
        client: OpenAI,
        model: str,
        mumei_client: MumeiClient,
        *,
        max_repairs: int = 10,
        required_successes: int = 2,
        max_tokens: int = 10000,
        min_success_rate: float = 0.25,
        budget_policy: BudgetPolicy | None = None,
        metrics: Metrics | None = None,
        guard: CharterGuard | None = None,
        erosion_guard: ErosionGuard | None = None,
    ) -> None:
        self.client = client
        self.model = model
        self.mumei_client = mumei_client
        self.max_repairs = max(1, min(max_repairs, 10))
        self.required_successes = max(1, required_successes)
        self.max_tokens = max_tokens
        self.min_success_rate = min_success_rate
        self.budget_policy = budget_policy or BudgetPolicy(
            max_attempts=self.max_repairs,
            max_tokens=max_tokens,
        )
        self.metrics = metrics or Metrics()
        self.guard = guard
        self.erosion_guard = erosion_guard

    def run(
        self,
        source_path: str | Path,
        *,
        spec: dict | None = None,
        generate_fn: GenerateFn | None = None,
    ) -> SelfCorrectionResult:
        with telemetry.start_loop_span(
            "self_correction_strategy",
            max_retries=self.max_repairs,
        ) as _loop_span:
            try:
                _loop_span.set_attribute(  # type: ignore[union-attr]
                    "mumei.budget_policy.fingerprint",
                    compute_policy_fingerprint(self.budget_policy),
                )
            except Exception:
                pass
            return self._run_inner(_loop_span, source_path, spec=spec, generate_fn=generate_fn)

    def _run_inner(
        self,
        _loop_span: object,
        source_path: str | Path,
        *,
        spec: dict | None = None,
        generate_fn: GenerateFn | None = None,
    ) -> SelfCorrectionResult:
        path = Path(source_path)
        source_existed = path.exists()
        original_source = (
            path.read_bytes()
            if (self.guard is not None or self.erosion_guard is not None) and source_existed
            else None
        )

        def restore_source() -> None:
            if original_source is not None:
                path.write_bytes(original_source)
            elif (self.guard is not None or self.erosion_guard is not None) and not source_existed:
                path.unlink(missing_ok=True)

        def stop_if_charter_tampered() -> bool:
            if self.guard is None:
                return False
            changed_paths = self.guard.tampered()
            if not changed_paths:
                return False
            restore_source()
            print(
                "Charter files or lock changed during self-correction strategy: "
                + ", ".join(changed_paths)
            )
            print(f"Source restored from {path}")
            return True

        if stop_if_charter_tampered():
            return SelfCorrectionResult(
                converged=False,
                repair_attempts=0,
                consecutive_successes=0,
                total_tokens=0,
                stop_reason="charter_tampered",
            )
        if spec is not None and not path.exists():
            generator = generate_fn or self._default_generate
            generated, _verified = generator(
                self.client,
                self.model,
                spec,
                self.max_repairs,
                self.mumei_client,
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(generated, encoding="utf-8")
            if stop_if_charter_tampered():
                return SelfCorrectionResult(
                    converged=False,
                    repair_attempts=0,
                    consecutive_successes=0,
                    total_tokens=0,
                    stop_reason="charter_tampered",
                )

        history = RetryHistory()
        iterations: list[SelfCorrectionIteration] = []
        consecutive_successes = 0
        total_tokens = 0
        final_error: str | None = None
        loop_result: SelfCorrectionResult | None = None
        last_charter_failure = False
        last_erosion_failure = False
        triage_metrics = Metrics()

        for iteration in range(1, self.max_repairs + self.required_successes + 1):
            if stop_if_charter_tampered():
                if iterations:
                    iterations[-1].stop_reason = "charter_tampered"
                loop_result = SelfCorrectionResult(
                    converged=False,
                    repair_attempts=len(history.attempts),
                    consecutive_successes=consecutive_successes,
                    total_tokens=total_tokens,
                    iterations=iterations,
                    stop_reason="charter_tampered",
                    final_error="charter_tampered",
                )
                break
            try:
                current_spec_text = path.read_text(encoding="utf-8")
            except OSError:
                current_spec_text = ""
            result = enrich_verification_result(
                self.mumei_client.verify(str(path)), current_spec_text
            )
            report = dict(result.get("report") or {})
            last_charter_failure = False
            last_erosion_failure = False
            verification_result = self._verification_result(result, report)
            loss_empty = self._reconstruction_loss_empty(report)
            success = verification_result in {Z3CheckResult.UNSAT.value, Z3CheckResult.LEAN_VERIFIED.value} and loss_empty
            erosion_report = None
            if success and self.guard is not None:
                outcome = self.guard.check(self.mumei_client, str(path))
                if stop_if_charter_tampered():
                    iterations.append(
                        SelfCorrectionIteration(
                            iteration=iteration,
                            verification_result=verification_result,
                            success=False,
                            consecutive_successes=0,
                            repair_attempts=len(history.attempts),
                            reconstruction_loss_empty=loss_empty,
                            counterexample=self._counterexample(report),
                            stop_reason="charter_tampered",
                        )
                    )
                    loop_result = SelfCorrectionResult(
                        converged=False,
                        repair_attempts=len(history.attempts),
                        consecutive_successes=consecutive_successes,
                        total_tokens=total_tokens,
                        iterations=iterations,
                        final_error="charter_tampered",
                        stop_reason="charter_tampered",
                    )
                    break
                if outcome.passed:
                    last_charter_failure = False
                else:
                    last_charter_failure = True
                    success = False
                    verification_result = "charter_violation"
                    loss_empty = False
                    charter_feedback = {
                        "status": "verification_failed",
                        "error_type": "charter_violation",
                        "location": None,
                        "reconstruction_loss": {
                            "loss_set_size": 1,
                            "is_zero_loss": False,
                            "loss_vector": [
                                {
                                    "violated_property": "pinned charter",
                                    "counter_example": None,
                                }
                            ],
                        },
                        "feedback_instruction": outcome.summary,
                    }
                    report.update({
                        "status": "charter_failed",
                        "failure_type": "charter_violation",
                        "reason": outcome.summary,
                        "charter_report": outcome.report,
                        "loss_vector": charter_feedback,
                        "structured_feedback": charter_feedback,
                    })
                    result = dict(result)
                    result["success"] = False
                    result["stderr"] = outcome.summary
                    result["report"] = report
            if success and self.erosion_guard is not None:
                outcome = self.erosion_guard.check(self.mumei_client, str(path))
                erosion_report = outcome.report
                report["erosion_report"] = erosion_report
                if not outcome.passed:
                    last_erosion_failure = True
                    success = False
                    verification_result = "contract_erosion"
                    loss_empty = False
                    feedback = erosion_feedback(outcome)
                    report.update(
                        {
                            "status": "erosion_failed",
                            "failure_type": "contract_erosion",
                            "error_type": "contract_erosion",
                            "reason": outcome.summary,
                            "erosion_report": erosion_report,
                            "loss_vector": feedback,
                            "structured_feedback": feedback,
                        }
                    )
                    result = dict(result)
                    result["success"] = False
                    result["stderr"] = outcome.summary
                    result["report"] = report
                    last_charter_failure = False
            consecutive_successes = consecutive_successes + 1 if success else 0

            iterations.append(
                SelfCorrectionIteration(
                    iteration=iteration,
                    verification_result=verification_result,
                    success=success,
                    consecutive_successes=consecutive_successes,
                    repair_attempts=len(history.attempts),
                    reconstruction_loss_empty=loss_empty,
                    counterexample=self._counterexample(report),
                    erosion_report=erosion_report,
                )
            )
            if not success:
                triage_stop = triage_stop_reason(triage_metrics.record_repair_triage(report))
                if triage_stop:
                    iterations[-1].stop_reason = triage_stop
                    loop_result = SelfCorrectionResult(
                        converged=False,
                        repair_attempts=len(history.attempts),
                        consecutive_successes=consecutive_successes,
                        total_tokens=total_tokens,
                        iterations=iterations,
                        final_error=triage_stop,
                        stop_reason=triage_stop,
                    )
                    break
            if consecutive_successes >= self.required_successes:
                iterations[-1].stop_reason = "converged"
                loop_result = SelfCorrectionResult(
                    converged=True,
                    repair_attempts=len(history.attempts),
                    consecutive_successes=consecutive_successes,
                    total_tokens=total_tokens,
                    iterations=iterations,
                    stop_reason="converged",
                )
                break
            if success:
                continue

            if len(history.attempts) >= self.max_repairs:
                final_error = self._final_error(report, result)
                iterations[-1].stop_reason = "max_repairs_exhausted"
                break
            if total_tokens >= self.max_tokens:
                final_error = self._final_error(report, result)
                iterations[-1].stop_reason = "token_cost_exceeded"
                break
            if self._should_stop_for_low_yield(iterations, total_tokens):
                final_error = self._final_error(report, result)
                iterations[-1].stop_reason = "low_success_rate"
                break

            source = path.read_text(encoding="utf-8")
            logs = str(result.get("stdout") or "") + str(result.get("stderr") or "")
            repeated = history.same_counterexample_signature_seen(report)
            action_class = classify_action_class(report, repeated_signature=repeated)
            decision = evaluate_budget(
                self.budget_policy,
                history,
                report,
                proposed_action_class=action_class,
            )
            try:
                _loop_span.add_event(  # type: ignore[union-attr]
                    "budget_decision",
                    {
                        "mumei.loop.attempt": iteration,
                        "action_class": decision.action_class,
                        "budget_policy.allowed": decision.allowed,
                    },
                )
            except Exception:
                pass
            if not decision.allowed:
                final_error = decision.reason or self._final_error(report, result)
                iterations[-1].stop_reason = final_error
                break

            fixed = fix_strategy.get_fix(
                self.client,
                self.model,
                source,
                logs,
                report,
                mumei_client=self.mumei_client,
                source_path=str(path),
                retry_history=history,
                metrics=self.metrics,
                budget_policy=self.budget_policy,
                action_class=decision.action_class,
            )
            tokens = int(report.get("llm_tokens_used") or 0)
            total_tokens += tokens
            if not fixed:
                final_error = "no_fix_produced"
                iterations[-1].stop_reason = final_error
                break

            path.write_text(fixed, encoding="utf-8")
            tampered = stop_if_charter_tampered()
            history.add(
                RetryAttempt(
                    attempt_number=len(history.attempts) + 1,
                    source_code=source,
                    error_log=logs,
                    report_data=report,
                    diagnosis={
                        "root_cause": str(report.get("failure_type") or "verification_failed"),
                        "fix_approach": decision.action_class,
                        "target_section": str(report.get("atom") or "unknown"),
                    },
                    action_class=decision.action_class,
                    tokens_used=tokens,
                )
            )
            iterations[-1].tokens_used = tokens
            iterations[-1].action_class = decision.action_class
            if tampered:
                iterations[-1].stop_reason = "charter_tampered"
                loop_result = SelfCorrectionResult(
                    converged=False,
                    repair_attempts=len(history.attempts),
                    consecutive_successes=consecutive_successes,
                    total_tokens=total_tokens,
                    iterations=iterations,
                    final_error="charter_tampered",
                    stop_reason="charter_tampered",
                )
                break

        if loop_result is None:
            loop_result = SelfCorrectionResult(
                converged=False,
                repair_attempts=len(history.attempts),
                consecutive_successes=consecutive_successes,
                total_tokens=total_tokens,
                iterations=iterations,
                final_error=final_error,
                stop_reason=iterations[-1].stop_reason if iterations else "not_started",
            )
        if (
            (self.guard is not None or self.erosion_guard is not None)
            and (original_source is not None or not source_existed)
            and not loop_result.converged
            and loop_result.stop_reason != "charter_tampered"
            and (last_charter_failure or last_erosion_failure)
        ):
            restore_source()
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

    @staticmethod
    def _default_generate(
        client: OpenAI,
        model: str,
        spec: dict,
        max_repairs: int,
        mumei_client: MumeiClient | None,
    ) -> tuple[str, bool]:
        return generate_code(
            client,
            model,
            spec,
            config_max_retries=max_repairs,
            mumei_client=mumei_client,
        )

    @staticmethod
    def _verification_result(result: dict, report: dict) -> str:
        if result.get("success"):
            raw = report.get("z3_check_result") or report.get("z3_result_class")
            if raw in {Z3CheckResult.LEAN_VERIFIED.value, Z3CheckResult.UNSAT.value}:
                return str(raw)
            atoms = report.get("atoms")
            if isinstance(atoms, list) and atoms:
                atom_results = {
                    str(atom.get("z3_check_result") or atom.get("status"))
                    for atom in atoms
                    if isinstance(atom, dict)
                }
                if atom_results and atom_results <= {
                    Z3CheckResult.UNSAT.value,
                    Z3CheckResult.LEAN_VERIFIED.value,
                    "verified",
                }:
                    return (
                        Z3CheckResult.LEAN_VERIFIED.value
                        if Z3CheckResult.LEAN_VERIFIED.value in atom_results
                        else Z3CheckResult.UNSAT.value
                    )
            return "unsat"
        return str(
            report.get("z3_check_result")
            or report.get("z3_result_class")
            or report.get("failure_type")
            or report.get("status")
            or "failed"
        )

    @staticmethod
    def _reconstruction_loss_empty(report: dict) -> bool:
        loss = (
            report.get("reconstruction_loss")
            or _dict_get(report.get("semantic_feedback"), "reconstruction_loss")
            or _dict_get(report.get("structured_feedback"), "reconstruction_loss")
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
            vector = loss.get("loss_vector")
            if vector is None:
                return not bool(loss.get("counter_example") or loss.get("counterexample"))
            if isinstance(vector, list):
                if all(isinstance(item, int | float) for item in vector):
                    return all(_numeric_zero(item) for item in vector)
                return len(vector) == 0
        return False

    @staticmethod
    def _counterexample(report: dict) -> dict[str, object] | None:
        value = (
            report.get("counterexample")
            or _dict_get(report.get("reconstruction_loss"), "counter_example")
            or _dict_get(report.get("semantic_feedback"), "counterexample")
        )
        return value if isinstance(value, dict) else None

    @staticmethod
    def _final_error(report: dict, result: dict) -> str:
        return str(
            report.get("failure_type")
            or report.get("reason")
            or result.get("stderr")
            or "verification_failed"
        )

    def _should_stop_for_low_yield(
        self,
        iterations: list[SelfCorrectionIteration],
        total_tokens: int,
    ) -> bool:
        if len(iterations) < 4 or total_tokens < self.max_tokens // 2:
            return False
        success_rate = sum(1 for item in iterations if item.success) / len(iterations)
        repeated_failures = self._inefficient_repair_pattern(iterations)
        return success_rate < self.min_success_rate or repeated_failures

    @staticmethod
    def _inefficient_repair_pattern(iterations: list[SelfCorrectionIteration]) -> bool:
        failures = [item for item in iterations if not item.success and item.counterexample]
        if len(failures) < 2:
            return False
        return failures[-1].counterexample == failures[-2].counterexample


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(
        description="Run P9-F self-correction until convergence."
    )
    parser.add_argument("source_file", help="Mumei .mm source to repair")
    parser.add_argument("--spec-file", help="Optional JSON spec to generate initial source")
    parser.add_argument("--metadata-output", help="Write self-correction metadata JSON")
    parser.add_argument("--max-repairs", type=int, default=10)
    parser.add_argument("--required-successes", type=int, default=None)
    parser.add_argument("--max-tokens", type=int, default=10000)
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
    return parser


def main(args: argparse.Namespace | None = None) -> SelfCorrectionResult:
    if args is None:
        args = build_parser().parse_args()
    config = AgentConfig()
    lock_arg = (
        getattr(args, "charter_lock", None)
        if getattr(args, "charter_lock", None) is not None
        else config.charter_lock_path
    )
    guard = discover_guard_or_exit(
        args.source_file,
        lock_arg,
        enabled=config.enable_charter_guard,
    )
    mumei_client = create_mumei_client(config.mumei_bin)
    erosion_guard = create_guard(
        args.source_file,
        enabled=(
            config.enable_erosion_guard
            and not getattr(args, "allow_contract_erosion", False)
        ),
        client=mumei_client,
    )
    required_successes = (
        args.required_successes
        if args.required_successes is not None
        else config.self_correction_convergence_threshold
    )
    try:
        strategy = SelfCorrectionStrategy(
            config.create_client(),
            config.model,
            mumei_client,
            max_repairs=args.max_repairs or config.self_correction_max_attempts,
            required_successes=required_successes,
            max_tokens=args.max_tokens,
            guard=guard,
            erosion_guard=erosion_guard,
        )
        spec = None
        if args.spec_file:
            spec = json.loads(Path(args.spec_file).read_text(encoding="utf-8"))
        result = strategy.run(args.source_file, spec=spec)
    finally:
        if erosion_guard is not None:
            erosion_guard.close()
    payload = result.to_dict()
    if args.metadata_output:
        Path(args.metadata_output).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return result

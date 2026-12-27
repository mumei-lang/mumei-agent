"""Metrics tracking for heal and generate runs."""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agent import telemetry
from agent.failure_triage import RepairCandidateMetrics, triage_stop_reason, triage_summary
from agent.proofcert import Z3CheckResult


_OUTSIDE_DECIDABLE_FRAGMENT_RE = re.compile(
    r"outside_decidable_fragment:.*? uses (?P<tags>[^;\n]+)"
)
_LOGIC_FRAGMENT_TAG_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def metrics_quarter(value: datetime.datetime | None = None) -> str:
    """Return a stable year-quarter key for P8-C/P8-D metrics."""
    timestamp = value or datetime.datetime.now(datetime.timezone.utc)
    quarter = ((timestamp.month - 1) // 3) + 1
    return f"{timestamp.year}-Q{quarter}"


def extract_logic_fragment_tags(text: str) -> list[str]:
    """Extract decidable-fragment tags from verifier warning text."""
    tags: list[str] = []
    for match in _OUTSIDE_DECIDABLE_FRAGMENT_RE.finditer(text):
        for raw_tag in match.group("tags").split(","):
            tag = raw_tag.strip()
            if _LOGIC_FRAGMENT_TAG_RE.fullmatch(tag) and tag not in tags:
                tags.append(tag)
    return tags


def decidable_fragment_tags_from_verify_result(
    verify_result: Mapping[str, object],
) -> list[str]:
    """Extract decidable-fragment tags from a Mumei verification result."""
    tags: list[str] = []
    report = verify_result.get("report")
    if isinstance(report, Mapping):
        decidable_fragment = report.get("decidable_fragment")
        if isinstance(decidable_fragment, Mapping):
            warning_counts = decidable_fragment.get("warning_counts")
            if isinstance(warning_counts, Mapping):
                for tag in warning_counts:
                    if isinstance(tag, str) and tag not in tags:
                        tags.append(tag)

    for key in ("stdout", "stderr", "error"):
        value = verify_result.get(key)
        if isinstance(value, str):
            for tag in extract_logic_fragment_tags(value):
                if tag not in tags:
                    tags.append(tag)
    return tags


@dataclass
class ViolationMetrics:
    """Metrics for a single violation type."""

    attempts: int = 0
    successes: int = 0


@dataclass
class Metrics:
    """Accumulates per-violation-type fix success rates and generation metrics."""

    total_attempts: int = 0
    successes: int = 0
    rule_based_attempts: int = 0
    rule_based_successes: int = 0
    pattern_attempts: int = 0
    pattern_successes: int = 0
    latent_debug_attempts: int = 0
    latent_debug_successes: int = 0
    dense_property_attempts: int = 0
    dense_property_successes: int = 0
    dense_property_compression_ratios: list[float] = field(default_factory=list)
    verification_times_seconds: list[float] = field(default_factory=list)
    dense_verification_times_seconds: list[float] = field(default_factory=list)
    dense_property_baseline_verification_seconds: float = 0.0
    dense_property_verification_seconds: float = 0.0
    extraction_attempts: int = 0
    extraction_successes: int = 0
    new_spec_attempts: int = 0
    outside_decidable_fragment_warnings: int = 0
    z3_unknowns: int = 0
    first_pass_verification_attempts: int = 0
    first_pass_verification_successes: int = 0
    elapsed_seconds: float = 0.0
    challenge_name: str = ""
    llm_tokens_used: int = 0
    by_violation_type: dict[str, ViolationMetrics] = field(default_factory=dict)
    by_logic_fragment: dict[str, ViolationMetrics] = field(default_factory=dict)
    quarterly_new_spec_attempts: dict[str, int] = field(default_factory=dict)
    quarterly_outside_decidable_fragment_warnings: dict[str, int] = field(default_factory=dict)
    repair_candidate_metrics: RepairCandidateMetrics | None = None
    repair_triage_stop: dict = field(default_factory=dict)

    def record_repair_triage(self, report: dict) -> dict:
        summary = triage_summary(report)
        if summary:
            if self.repair_candidate_metrics is None:
                self.repair_candidate_metrics = RepairCandidateMetrics()
            self.repair_candidate_metrics.add(
                RepairCandidateMetrics(**summary["repair_candidate_metrics"])
            )
            if triage_stop_reason(summary):
                self.repair_triage_stop = summary
        return summary

    def repair_triage_summary(self) -> dict:
        summary = dict(self.repair_triage_stop)
        if self.repair_candidate_metrics is not None:
            summary["repair_candidate_metrics"] = asdict(self.repair_candidate_metrics)
        return summary

    def record_tokens(self, count: int) -> None:
        """Record LLM tokens consumed."""
        self.llm_tokens_used += count

    def record_dense_property_attempt(self) -> None:
        """Record a dense property generation attempt."""
        self.dense_property_attempts += 1

    def record_dense_property_success(self) -> None:
        """Record a dense property generation that changed generated code."""
        self.dense_property_successes += 1

    def record_dense_property_compression(self, ratio: float) -> None:
        """Record how much dense property compression retained."""
        self.dense_property_compression_ratios.append(ratio)

    def record_verification_time(self, seconds: float, dense_properties: bool = False) -> None:
        """Record time spent verifying generated contracts."""
        self.verification_times_seconds.append(seconds)
        # NOTE: telemetry.record_verify_duration is already called at the
        # substrate level (mumei_client.py / mcp_client.py) in P15-2, so we
        # do NOT call it here to avoid double-reporting.
        if dense_properties:
            self.dense_verification_times_seconds.append(seconds)

    def record_dense_property_verification_time(
        self,
        baseline_seconds: float,
        dense_seconds: float,
    ) -> None:
        """Record comparable baseline and dense contract verification timings."""
        self.dense_property_baseline_verification_seconds += baseline_seconds
        self.dense_property_verification_seconds += dense_seconds

    def record_extraction_attempt(self) -> None:
        """Record a natural-language spec extraction attempt."""
        self.extraction_attempts += 1

    def record_extraction_success(self) -> None:
        """Record a successful natural-language spec extraction."""
        self.extraction_successes += 1

    def record_new_spec(
        self,
        logic_fragment_tags: list[str] | tuple[str, ...] = (),
        *,
        outside_decidable_fragment: bool = False,
        z3_unknown: bool = False,
        first_pass_verified: bool | None = None,
        generated_at: datetime.datetime | None = None,
    ) -> None:
        """Record P8-C metrics for a newly generated specification."""
        quarter = metrics_quarter(generated_at)
        self.new_spec_attempts += 1
        self.quarterly_new_spec_attempts[quarter] = (
            self.quarterly_new_spec_attempts.get(quarter, 0) + 1
        )
        if outside_decidable_fragment or logic_fragment_tags:
            self.outside_decidable_fragment_warnings += 1
            self.quarterly_outside_decidable_fragment_warnings[quarter] = (
                self.quarterly_outside_decidable_fragment_warnings.get(quarter, 0) + 1
            )
            telemetry.record_decidable_fragment_warning(
                tags=list(logic_fragment_tags) if logic_fragment_tags else None,
            )
        if z3_unknown:
            self.z3_unknowns += 1
            telemetry.record_z3_unknown()
        if first_pass_verified is not None:
            self.first_pass_verification_attempts += 1
            if first_pass_verified:
                self.first_pass_verification_successes += 1
            telemetry.record_first_pass_success_rate(
                self.first_pass_verification_success_rate,
            )
        for tag in logic_fragment_tags:
            if tag not in self.by_logic_fragment:
                self.by_logic_fragment[tag] = ViolationMetrics()
            self.by_logic_fragment[tag].attempts += 1
            if first_pass_verified:
                self.by_logic_fragment[tag].successes += 1

    def record_rule_based_attempt(self, violation_type: str = "unknown") -> None:
        """Record a rule-based fix attempt.

        Only increments ``rule_based_attempts``.  The caller is responsible
        for calling :meth:`record_attempt` / :meth:`record_success` at the
        appropriate point so that ``total_attempts`` accurately reflects
        whether the overall fix attempt (rule-based or LLM) succeeded.
        """
        self.rule_based_attempts += 1

    def record_rule_based_success(self, violation_type: str = "unknown") -> None:
        """Record a successful rule-based fix.

        Also records a general attempt + success so that
        ``total_attempts`` and ``successes`` stay consistent.

        .. warning::

            This method calls :meth:`record_attempt` and
            :meth:`record_success` internally.  Callers must **not** call
            those methods separately for the same fix event, or the
            counts will be double-incremented.
        """
        self.rule_based_successes += 1
        self.record_attempt(violation_type)
        self.record_success(violation_type)

    def record_pattern_attempt(self, violation_type: str = "unknown") -> None:
        """Record a pattern-based fix attempt.

        Must be called **before** the outcome is known (i.e. before
        ``try_pattern_fix``), so that ``pattern_attempts`` always
        includes both successes and failures.
        """
        self.pattern_attempts += 1

    def record_pattern_success(self, violation_type: str = "unknown") -> None:
        """Record a successful pattern-based fix.

        Also records a general attempt + success so that
        ``total_attempts`` and ``successes`` stay consistent.

        .. note::

            The caller must have already called
            :meth:`record_pattern_attempt` for this event, so
            ``pattern_attempts`` is **not** incremented here.
        """
        self.pattern_successes += 1
        self.record_attempt(violation_type)
        self.record_success(violation_type)

    def record_latent_debug_attempt(self, violation_type: str = "unknown") -> None:
        """Record a latent-space debug attempt."""
        self.latent_debug_attempts += 1

    def record_latent_debug_success(self, violation_type: str = "unknown") -> None:
        """Record a successful latent-space debug fix."""
        self.latent_debug_successes += 1
        self.record_attempt(violation_type)
        self.record_success(violation_type)

    @property
    def pattern_success_rate(self) -> float:
        """Return the success rate for pattern-based fixes."""
        if self.pattern_attempts == 0:
            return 0.0
        return self.pattern_successes / self.pattern_attempts

    @property
    def rule_based_success_rate(self) -> float:
        """Return the success rate for rule-based fixes."""
        if self.rule_based_attempts == 0:
            return 0.0
        return self.rule_based_successes / self.rule_based_attempts

    @property
    def latent_debug_success_rate(self) -> float:
        """Return the success rate for latent-space debug fixes."""
        if self.latent_debug_attempts == 0:
            return 0.0
        return self.latent_debug_successes / self.latent_debug_attempts

    @property
    def dense_property_usage_rate(self) -> float:
        """Return the rate at which dense property attempts changed code."""
        if self.dense_property_attempts == 0:
            return 0.0
        return self.dense_property_successes / self.dense_property_attempts

    @property
    def extraction_success_rate(self) -> float:
        """Return the success rate for natural-language spec extraction."""
        if self.extraction_attempts == 0:
            return 0.0
        return self.extraction_successes / self.extraction_attempts

    @property
    def dense_property_average_compression_ratio(self) -> float:
        """Return average retained predicate ratio after compression."""
        if not self.dense_property_compression_ratios:
            return 1.0
        return sum(self.dense_property_compression_ratios) / len(
            self.dense_property_compression_ratios,
        )

    @property
    def dense_property_verification_improvement_rate(self) -> float:
        """Return relative verification-time reduction for dense contracts."""
        baseline = self.dense_property_baseline_verification_seconds
        if baseline <= 0.0:
            return 0.0
        return (baseline - self.dense_property_verification_seconds) / baseline

    @property
    def outside_decidable_fragment_warning_rate(self) -> float:
        """Return the new-spec rate for outside_decidable_fragment warnings."""
        if self.new_spec_attempts == 0:
            return 0.0
        return self.outside_decidable_fragment_warnings / self.new_spec_attempts

    @property
    def z3_unknown_rate(self) -> float:
        """Return the new-spec rate for Z3 unknown outcomes."""
        if self.new_spec_attempts == 0:
            return 0.0
        return self.z3_unknowns / self.new_spec_attempts

    @property
    def first_pass_verification_success_rate(self) -> float:
        """Return the first-pass verification success rate for generated specs."""
        if self.first_pass_verification_attempts == 0:
            return 0.0
        return (
            self.first_pass_verification_successes
            / self.first_pass_verification_attempts
        )

    def logic_fragment_success_rate(self, tag: str) -> float:
        """Return the first-pass success rate for a logic fragment tag."""
        metrics = self.by_logic_fragment.get(tag)
        if metrics is None or metrics.attempts == 0:
            return 0.0
        return metrics.successes / metrics.attempts

    def quarterly_outside_decidable_fragment_warning_rate(self, quarter: str) -> float:
        """Return outside_decidable_fragment warning rate for a quarter."""
        attempts = self.quarterly_new_spec_attempts.get(quarter, 0)
        if attempts == 0:
            return 0.0
        warnings = self.quarterly_outside_decidable_fragment_warnings.get(quarter, 0)
        return warnings / attempts

    def record_verify_result_as_new_spec(
        self,
        verify_result: Mapping[str, object],
        *,
        first_pass_verified: bool | None = None,
        generated_at: datetime.datetime | None = None,
    ) -> list[str]:
        """Record new-spec metrics from a Mumei verification result."""
        tags = decidable_fragment_tags_from_verify_result(verify_result)
        z3_unknown = False
        report = verify_result.get("report")
        if isinstance(report, Mapping):
            atoms = report.get("atoms")
            if isinstance(atoms, list):
                z3_unknown = any(
                    isinstance(atom, Mapping)
                    and atom.get("z3_check_result") == Z3CheckResult.UNKNOWN.value
                    for atom in atoms
                )
        stderr = verify_result.get("stderr")
        if isinstance(stderr, str) and "unknown" in stderr.lower():
            z3_unknown = True
        self.record_new_spec(
            tags,
            outside_decidable_fragment=bool(tags),
            z3_unknown=z3_unknown,
            first_pass_verified=first_pass_verified,
            generated_at=generated_at,
        )
        return tags

    def record_attempt(self, violation_type: str = "unknown") -> None:
        """Record a fix or generation attempt."""
        self.total_attempts += 1
        if violation_type not in self.by_violation_type:
            self.by_violation_type[violation_type] = ViolationMetrics()
        self.by_violation_type[violation_type].attempts += 1
        telemetry.record_fix_attempt(violation_type)

    def record_success(self, violation_type: str = "unknown") -> None:
        """Record a successful fix or generation."""
        self.successes += 1
        if violation_type not in self.by_violation_type:
            self.by_violation_type[violation_type] = ViolationMetrics()
        self.by_violation_type[violation_type].successes += 1
        telemetry.record_fix_success(violation_type)

    def success_rate(self, violation_type: str) -> float:
        """Return the success rate for *violation_type* (0.0 if no attempts)."""
        vm = self.by_violation_type.get(violation_type)
        if vm is None or vm.attempts == 0:
            return 0.0
        return vm.successes / vm.attempts

    @property
    def overall_success_rate(self) -> float:
        """Return the overall success rate across all violation types."""
        if self.total_attempts == 0:
            return 0.0
        return self.successes / self.total_attempts

    def to_dict(self) -> dict:
        """Convert metrics to a JSON-serializable dict."""
        return {
            **self.repair_triage_summary(),
            "total_attempts": self.total_attempts,
            "successes": self.successes,
            "rule_based_attempts": self.rule_based_attempts,
            "rule_based_successes": self.rule_based_successes,
            "pattern_attempts": self.pattern_attempts,
            "pattern_successes": self.pattern_successes,
            "latent_debug_attempts": self.latent_debug_attempts,
            "latent_debug_successes": self.latent_debug_successes,
            "latent_debug_success_rate": self.latent_debug_success_rate,
            "dense_property_attempts": self.dense_property_attempts,
            "dense_property_successes": self.dense_property_successes,
            "dense_property_usage_rate": self.dense_property_usage_rate,
            "dense_property_compression_ratios": self.dense_property_compression_ratios,
            "dense_property_average_compression_ratio": (
                self.dense_property_average_compression_ratio
            ),
            "verification_times_seconds": self.verification_times_seconds,
            "dense_verification_times_seconds": self.dense_verification_times_seconds,
            "dense_property_baseline_verification_seconds": (
                self.dense_property_baseline_verification_seconds
            ),
            "dense_property_verification_seconds": (
                self.dense_property_verification_seconds
            ),
            "dense_property_verification_time": (
                self.dense_property_verification_seconds
            ),
            "dense_property_verification_improvement_rate": (
                self.dense_property_verification_improvement_rate
            ),
            "extraction_attempts": self.extraction_attempts,
            "extraction_successes": self.extraction_successes,
            "new_spec_attempts": self.new_spec_attempts,
            "outside_decidable_fragment_warnings": self.outside_decidable_fragment_warnings,
            "outside_decidable_fragment_warning_rate": self.outside_decidable_fragment_warning_rate,
            "z3_unknowns": self.z3_unknowns,
            "z3_unknown_rate": self.z3_unknown_rate,
            "first_pass_verification_attempts": self.first_pass_verification_attempts,
            "first_pass_verification_successes": self.first_pass_verification_successes,
            "first_pass_verification_success_rate": self.first_pass_verification_success_rate,
            "elapsed_seconds": self.elapsed_seconds,
            "challenge_name": self.challenge_name,
            "llm_tokens_used": self.llm_tokens_used,
            "by_violation_type": {
                vtype: {"attempts": m.attempts, "successes": m.successes}
                for vtype, m in self.by_violation_type.items()
            },
            "by_logic_fragment": {
                tag: {"attempts": m.attempts, "successes": m.successes}
                for tag, m in self.by_logic_fragment.items()
            },
            "quarterly_new_spec_attempts": self.quarterly_new_spec_attempts,
            "quarterly_outside_decidable_fragment_warnings": (
                self.quarterly_outside_decidable_fragment_warnings
            ),
            "quarterly_outside_decidable_fragment_warning_rates": {
                quarter: self.quarterly_outside_decidable_fragment_warning_rate(quarter)
                for quarter in self.quarterly_new_spec_attempts
            },
        }

    @classmethod
    def from_file(cls, path: Path) -> Metrics:
        """Load metrics from a JSON file.

        Args:
            path: Path to a ``metrics.json`` file produced by
                  :meth:`to_dict` / :meth:`to_json`.

        Returns:
            A :class:`Metrics` instance populated from the file.
        """
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        by_vtype: dict[str, ViolationMetrics] = {}
        for vtype, vdata in data.get("by_violation_type", {}).items():
            by_vtype[vtype] = ViolationMetrics(
                attempts=vdata.get("attempts", 0),
                successes=vdata.get("successes", 0),
            )
        by_logic_fragment: dict[str, ViolationMetrics] = {}
        for tag, tag_data in data.get("by_logic_fragment", {}).items():
            by_logic_fragment[tag] = ViolationMetrics(
                attempts=tag_data.get("attempts", 0),
                successes=tag_data.get("successes", 0),
            )
        quarterly_new_spec_attempts = {
            str(quarter): int(count)
            for quarter, count in data.get("quarterly_new_spec_attempts", {}).items()
        }
        quarterly_warnings = {
            str(quarter): int(count)
            for quarter, count in data.get(
                "quarterly_outside_decidable_fragment_warnings", {}
            ).items()
        }
        return cls(
            total_attempts=data.get("total_attempts", 0),
            successes=data.get("successes", 0),
            rule_based_attempts=data.get("rule_based_attempts", 0),
            rule_based_successes=data.get("rule_based_successes", 0),
            pattern_attempts=data.get("pattern_attempts", 0),
            pattern_successes=data.get("pattern_successes", 0),
            latent_debug_attempts=data.get("latent_debug_attempts", 0),
            latent_debug_successes=data.get("latent_debug_successes", 0),
            dense_property_attempts=data.get("dense_property_attempts", 0),
            dense_property_successes=data.get("dense_property_successes", 0),
            dense_property_compression_ratios=data.get(
                "dense_property_compression_ratios", [],
            ),
            verification_times_seconds=data.get("verification_times_seconds", []),
            dense_verification_times_seconds=data.get(
                "dense_verification_times_seconds", [],
            ),
            dense_property_baseline_verification_seconds=data.get(
                "dense_property_baseline_verification_seconds", 0.0,
            ),
            dense_property_verification_seconds=data.get(
                "dense_property_verification_seconds",
                data.get("dense_property_verification_time", 0.0),
            ),
            extraction_attempts=data.get("extraction_attempts", 0),
            extraction_successes=data.get("extraction_successes", 0),
            new_spec_attempts=data.get("new_spec_attempts", 0),
            outside_decidable_fragment_warnings=data.get(
                "outside_decidable_fragment_warnings", 0
            ),
            z3_unknowns=data.get("z3_unknowns", 0),
            first_pass_verification_attempts=data.get(
                "first_pass_verification_attempts", 0
            ),
            first_pass_verification_successes=data.get(
                "first_pass_verification_successes", 0
            ),
            elapsed_seconds=data.get("elapsed_seconds", 0.0),
            challenge_name=data.get("challenge_name", ""),
            llm_tokens_used=data.get("llm_tokens_used", 0),
            by_violation_type=by_vtype,
            by_logic_fragment=by_logic_fragment,
            quarterly_new_spec_attempts=quarterly_new_spec_attempts,
            quarterly_outside_decidable_fragment_warnings=quarterly_warnings,
        )

    def to_json(self) -> str:
        """Return metrics as a formatted JSON string."""
        return json.dumps(self.to_dict(), indent=2)

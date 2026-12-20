"""Shared oracle non-vacuity assertions for mumei-agent test suites (#2056)."""

from __future__ import annotations

from dataclasses import dataclass
import sys


@dataclass(frozen=True)
class OracleRequirements:
    require_comparisons: bool = True
    require_hits: bool = False
    require_invalidations: bool = False
    require_positive_controls: bool = True
    require_negative_controls: bool = True
    require_not_covered_declared: bool = True

    @classmethod
    def invalidation_oracle(cls) -> OracleRequirements:
        return cls(
            require_comparisons=True,
            require_hits=True,
            require_invalidations=True,
            require_positive_controls=True,
            require_negative_controls=True,
            require_not_covered_declared=True,
        )

    @classmethod
    def comparison_oracle(cls) -> OracleRequirements:
        return cls(
            require_comparisons=True,
            require_hits=False,
            require_invalidations=False,
            require_positive_controls=True,
            require_negative_controls=True,
            require_not_covered_declared=True,
        )

    @classmethod
    def controls_oracle(cls) -> OracleRequirements:
        return cls(
            require_comparisons=True,
            require_hits=False,
            require_invalidations=False,
            require_positive_controls=True,
            require_negative_controls=True,
            require_not_covered_declared=True,
        )


@dataclass(frozen=True)
class OracleNonVacuityReport:
    oracle_name: str
    comparisons: int
    hits: int
    invalidations: int
    positive_controls_fired: int
    negative_controls_rejected: int
    not_covered: tuple[str, ...]

    def validate(self, req: OracleRequirements) -> tuple[bool, str | list[str]]:
        violations: list[str] = []
        if not self.oracle_name.strip():
            violations.append("oracle_name must not be empty")
        for field_name, value in (
            ("comparisons", self.comparisons),
            ("hits", self.hits),
            ("invalidations", self.invalidations),
            ("positive_controls_fired", self.positive_controls_fired),
            ("negative_controls_rejected", self.negative_controls_rejected),
        ):
            if value < 0:
                violations.append(f"{field_name} must be >= 0 (got {value})")
        if req.require_comparisons and self.comparisons <= 0:
            violations.append("comparisons must be > 0 (vacuous oracle)")
        if req.require_hits and self.hits <= 0:
            violations.append("hits must be > 0 (reuse/hit path never fired)")
        if req.require_invalidations and self.invalidations <= 0:
            violations.append(
                "invalidations must be > 0 (invalidation path never fired)"
            )
        if req.require_positive_controls and self.positive_controls_fired <= 0:
            violations.append(
                "positive_controls_fired must be > 0 (known positive control never accepted)"
            )
        if req.require_negative_controls and self.negative_controls_rejected <= 0:
            violations.append(
                "negative_controls_rejected must be > 0 (known negative control never rejected)"
            )
        if req.require_not_covered_declared:
            if not self.not_covered:
                violations.append(
                    "not_covered must declare uncovered lanes instead of claiming silent completeness"
                )
            elif any(not lane.strip() for lane in self.not_covered):
                violations.append("not_covered must not contain blank lane names")

        if violations:
            return False, violations

        summary = (
            f"[oracle-non-vacuity] {self.oracle_name}: "
            f"comparisons={self.comparisons} hits={self.hits} "
            f"invalidations={self.invalidations} "
            f"positive_controls={self.positive_controls_fired} "
            f"negative_controls={self.negative_controls_rejected} "
            f"not_covered=[{', '.join(self.not_covered)}]"
        )
        return True, summary

    def assert_non_vacuous(self, req: OracleRequirements) -> str:
        ok, payload = self.validate(req)
        if not ok:
            assert isinstance(payload, list)
            joined = "\n- ".join(payload)
            raise AssertionError(
                f"oracle `{self.oracle_name}` failed non-vacuity check:\n- {joined}"
            )
        assert isinstance(payload, str)
        print(payload, file=sys.stderr)
        return payload

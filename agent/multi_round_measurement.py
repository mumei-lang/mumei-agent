"""Multi-round replacement-iteration measurement — implementation of #1586.

Implements the semantics pinned by #1569 (`agent/iteration_semantics.py`):
evidence-based admission per round, terminal-state stop rules, repeated-failure
caps, digest-bound version lineage, monotone reviewer-burden accounting (via
#1570 `agent/replacement_draft_burden.py` where draft artifacts exist), and the
semantic/infrastructure/admission accounting partition.

Deterministic fixture measurement only: round results are supplied by a caller-
provided `RoundProvider` — this module never calls a network or backend itself.
A series is evidence about how the iteration process behaved on the given inputs,
never adoption, correctness, approval, defect detection, or semantic equivalence.

Schema: mumei-agent.multi-round-measurement/v0
"""

from __future__ import annotations

import hashlib
from typing import Any, Protocol

from agent.iteration_semantics import (
    DEFAULT_CONFIG,
    classify_round_outcome,
    stop_required,
    validate_burden_series,
    validate_config,
)
from agent.draft_replacement_input import iteration_justified

SCHEMA = "mumei-agent.multi-round-measurement/v0"

BOUNDARY = (
    "multi-round measurement outcomes are measurement of the iteration process only — "
    "a validated replacement is never adoption, correctness, approval, defect detection, "
    "or semantic equivalence; stopping early is never evidence of quality; exhausting "
    "the bound is never evidence of defect"
)

SERIES_STOP_REASONS = frozenset({
    "terminal_state_final",
    "no_progress_stationary",
    "no_progress_cap",
    "input_not_established_cap",
    "backend_failure_cap",
    "malformed_output_cap",
    "loop_bound_exhausted",
    "admission_not_justified",
    "backend_not_configured",
    "generation_not_available",
})


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RoundProvider(Protocol):
    """Deterministic fixture interface. Implementations must be deterministic and
    must not perform network or backend execution — they replay pinned evidence."""

    def generate(self, *, version_index: int, parent_draft: str) -> dict:
        """Return a generation record: generation_outcome plus, on bytes_obtained,
        draft_text. Never live execution."""
        ...

    def validate(self, *, version_index: int, draft_text: str) -> dict:
        """Return a validation record: validation_outcome plus, on
        validation_completed, candidates (refinement-candidates-shaped dict or None),
        terminal_state, and optionally burden (non-negative number)."""
        ...


def _cfg(config: dict | None) -> dict:
    return dict(DEFAULT_CONFIG) | dict(config or {})


def measure_series(
    *,
    initial_draft: str,
    initial_validation: dict,
    provider: RoundProvider,
    config: dict | None = None,
) -> dict:
    """Drive one multi-round measurement series under the pinned semantics.

    `initial_validation` carries the v0 machine evidence: candidates (refinement-
    candidates-shaped dict or None) and terminal_state for the initial draft.
    The series record is machine-checkable via `validate_series`.
    """
    cfg = _cfg(config)
    config_problems = validate_config(cfg)
    if config_problems:
        raise ValueError("config rejected fail-closed: " + "; ".join(config_problems))

    rounds: list[dict] = []
    # burden presence tracked per committed version — a sparse numeric series must
    # never read as a complete monotone series
    burden_entries: list[dict] = []
    accounting = {
        "semantic": {},
        "infrastructure": {},
        "admission_failures": {},
    }
    counts = {"no_progress": 0, "input_not_established": 0, "backend_failure": 0, "malformed_output": 0}

    drafts = [initial_draft]
    current = {
        "candidates": initial_validation.get("candidates"),
        "terminal_state": initial_validation.get("terminal_state"),
        "burden": initial_validation.get("burden"),
    }

    def record_stop(reason: str) -> dict:
        committed = [e for e in burden_entries]
        numeric = [e["burden"] for e in committed if e["burden"] is not None]
        missing = [e["version_index"] for e in committed if e["burden"] is None]
        complete = bool(committed) and not missing
        series = {
            "schema": SCHEMA,
            "initial_draft_sha256": sha256_text(initial_draft),
            "rounds": rounds,
            "stop_reason": reason,
            "versions": len(drafts),
            # burden_series exists only when every committed version carries a numeric
            # burden — partial coverage never reads as a complete monotone series
            "burden_series": [e["burden"] for e in committed] if complete else numeric,
            "burden_established": complete,
            "burden_per_version": [
                {"version_index": e["version_index"], "burden": e["burden"]} for e in committed
            ],
            "burden_coverage": {
                "covered_versions": len(committed) - len(missing),
                "total_versions": len(committed),
                "missing_versions": missing,
                "partial": bool(missing) and len(missing) < len(committed),
            },
            "accounting": accounting,
            "boundary": BOUNDARY,
        }
        return series

    burden_entries.append({"version_index": 0, "burden": current.get("burden") if isinstance(current.get("burden"), (int, float)) and not isinstance(current.get("burden"), bool) else None})

    # v0 terminal state may itself end the series before any iteration
    stop, why = stop_required(current.get("terminal_state") or "", no_progress_count=0, config=cfg)
    if stop and current.get("terminal_state") != "no_progress":
        return record_stop("terminal_state_final")

    while len(drafts) < cfg["max_versions"]:
        version_index = len(drafts)
        parent_text = drafts[-1]
        parent_digest = sha256_text(parent_text)

        # admission: only fresh contradiction/vacuity evidence about the current version
        justified, _why_not = iteration_justified(current.get("candidates"))
        if not justified:
            return record_stop("admission_not_justified")

        gen = provider.generate(version_index=version_index, parent_draft=parent_text)
        generation_outcome = gen.get("generation_outcome", "")

        round_record: dict[str, Any] = {
            "version_index": version_index,
            "parent_version_index": version_index - 1,
            "parent_draft_sha256": parent_digest,
            "generation_outcome": generation_outcome,
        }

        if generation_outcome == "backend_not_configured":
            accounting["infrastructure"]["backend_not_configured"] = (
                accounting["infrastructure"].get("backend_not_configured", 0) + 1
            )
            rounds.append(round_record)
            return record_stop("backend_not_configured")
        if generation_outcome == "backend_failure":
            counts["backend_failure"] += 1
            accounting["infrastructure"]["backend_failure"] = accounting["infrastructure"].get("backend_failure", 0) + 1
            rounds.append(round_record)
            if counts["backend_failure"] >= cfg["max_backend_failure_rounds"]:
                return record_stop("backend_failure_cap")
            continue
        if generation_outcome == "malformed_or_schema_invalid_output":
            counts["malformed_output"] += 1
            accounting["infrastructure"][generation_outcome] = accounting["infrastructure"].get(generation_outcome, 0) + 1
            rounds.append(round_record)
            if counts["malformed_output"] >= cfg["max_malformed_output_rounds"]:
                return record_stop("malformed_output_cap")
            continue
        if generation_outcome in ("pending", "admission_refused_no_call"):
            rounds.append(round_record)
            return record_stop("generation_not_available")
        if generation_outcome == "not_justified":
            outcome = classify_round_outcome(generation_outcome)
            if outcome:
                accounting["semantic"][outcome] = accounting["semantic"].get(outcome, 0) + 1
            rounds.append(round_record)
            return record_stop("admission_not_justified")

        if generation_outcome != "bytes_obtained":
            raise ValueError(f"provider returned unknown generation outcome {generation_outcome!r}")

        draft_text = gen.get("draft_text")
        if not isinstance(draft_text, str) or not draft_text:
            raise ValueError("bytes_obtained without draft text — provider record malformed")
        draft_digest = sha256_text(draft_text)
        round_record["draft_sha256"] = draft_digest

        val = provider.validate(version_index=version_index, draft_text=draft_text)
        validation_outcome = val.get("validation_outcome", "")
        round_record["validation_outcome"] = validation_outcome

        if validation_outcome != "validation_completed":
            classify_round_outcome("bytes_obtained", validation_outcome=validation_outcome)
            key = validation_outcome or "missing"
            accounting["infrastructure"][key] = accounting["infrastructure"].get(key, 0) + 1
            rounds.append(round_record)
            counts["backend_failure"] += 1
            if counts["backend_failure"] >= cfg["max_backend_failure_rounds"]:
                return record_stop("backend_failure_cap")
            continue

        # validation completed — semantic round
        terminal = val.get("terminal_state") or ""
        candidates = val.get("candidates")
        burden = val.get("burden")

        if terminal == "input_not_established":
            counts["input_not_established"] += 1
            accounting["admission_failures"]["input_not_established"] = (
                accounting["admission_failures"].get("input_not_established", 0) + 1
            )
            rounds.append(round_record)
            if counts["input_not_established"] >= cfg["max_input_not_established_rounds"]:
                return record_stop("input_not_established_cap")
            continue

        # semantic outcome determination: did the evidence that justified this round resolve?
        prior_kinds = {
            c.get("kind") for c in (current.get("candidates") or {}).get("candidates") or [] if isinstance(c, dict)
        }
        new_kinds = {
            c.get("kind") for c in (candidates or {}).get("candidates") or [] if isinstance(c, dict)
        }
        resolving = {"resolve_contradiction", "resolve_vacuity"}
        new_evidence = new_kinds & resolving
        if new_evidence - (prior_kinds & resolving):
            # new contradiction/vacuity evidence appeared that was absent before —
            # regression dominates any simultaneous resolution
            semantic = "validated_regression"
        elif not new_evidence:
            semantic = "validated_replacement"
        else:
            semantic = "validated_no_progress"

        round_record["semantic_outcome"] = semantic
        round_record["terminal_state"] = terminal
        outcome = classify_round_outcome(
            "bytes_obtained", validation_outcome="validation_completed", semantic_outcome=semantic
        )
        accounting["semantic"][outcome] = accounting["semantic"].get(outcome, 0) + 1

        burden_entries.append({
            "version_index": version_index,
            "burden": burden if isinstance(burden, (int, float)) and not isinstance(burden, bool) else None,
        })

        drafts.append(draft_text)
        rounds.append(round_record)
        current = {"candidates": candidates, "terminal_state": terminal, "burden": burden}

        # stop rules — stationary no_progress detection
        # stationary: the loop emitted byte-identical output to its own input — a
        # fixpoint. further rounds can never progress.
        repeated_identical = terminal == "no_progress" and draft_digest == parent_digest
        if terminal == "no_progress":
            counts["no_progress"] += 1
        stop, why = stop_required(
            terminal,
            repeated_identical_no_progress=repeated_identical,
            no_progress_count=counts["no_progress"],
            config=cfg,
        )
        if stop:
            if terminal == "no_progress" and repeated_identical:
                return record_stop("no_progress_stationary")
            if terminal == "no_progress" and counts["no_progress"] >= cfg["max_no_progress_rounds"]:
                return record_stop("no_progress_cap")
            return record_stop("terminal_state_final")

    return record_stop("loop_bound_exhausted")


def validate_series(series: object) -> list[str]:
    """Fail-closed structural validation of a series record: schema, stop-reason
    vocabulary, lineage, burden monotonicity, accounting partition."""
    problems: list[str] = []
    if not isinstance(series, dict):
        return ["series is not an object"]
    if series.get("schema") != SCHEMA:
        problems.append("series schema mismatch")
    rounds = series.get("rounds")
    if not isinstance(rounds, list):
        problems.append("rounds missing")
        return problems
    if series.get("stop_reason") not in SERIES_STOP_REASONS:
        problems.append(f"stop_reason {series.get('stop_reason')!r} not in closed vocabulary")

    # lineage over committed versions only — a version is committed when its
    # validation completed; failed attempts of the same version are retries, not
    # lineage entries. the first committed record per version index is canonical;
    # a second committed record for the same version is a lineage violation
    # (two different validated drafts claiming one version).
    committed: dict[int, dict] = {}
    for r in rounds:
        if not isinstance(r, dict) or "draft_sha256" not in r:
            continue
        if r.get("validation_outcome") != "validation_completed":
            continue
        idx = r.get("version_index")
        if idx in committed:
            if committed[idx].get("draft_sha256") != r.get("draft_sha256"):
                problems.append(f"version {idx}: two different validated drafts claim the same version — lineage violation")
            continue
        committed[idx] = r
    if committed:
        seen: dict[int, str] = {}
        for idx in sorted(committed):
            expected = max(seen.keys(), default=0) + 1
            if idx != expected:
                problems.append(f"lineage gap: expected version {expected}, got {idx!r}")
                break
            lr = committed[idx]
            if lr.get("parent_version_index") != idx - 1:
                problems.append(f"version {idx}: parent_version_index must be {idx - 1}")
            if idx == 1:
                anchor = series.get("initial_draft_sha256")
                if not isinstance(anchor, str) or len(anchor) != 64:
                    problems.append("initial_draft_sha256 pin missing — v0 is unanchored without it")
                elif lr.get("parent_draft_sha256") != anchor:
                    problems.append("version 1 parent digest does not bind to the pinned initial draft bytes")
            if idx >= 2 and lr.get("parent_draft_sha256") != seen.get(idx - 1):
                problems.append(f"version {idx}: parent digest does not bind to the previous version bytes")
            seen[idx] = lr.get("draft_sha256")

    burden = series.get("burden_series")
    coverage = series.get("burden_coverage")
    per_version = series.get("burden_per_version")
    # cross-consistency is fail-closed: claims in any single field can never
    # contradict the per-version ground truth
    if not isinstance(per_version, list):
        problems.append("burden_per_version missing — per-version presence/absence is mandatory ground truth")
        per_version = []
    pv_nulls = sorted(
        e.get("version_index") for e in per_version
        if isinstance(e, dict) and e.get("burden") is None
    )
    pv_indices = sorted(
        e.get("version_index") for e in per_version if isinstance(e, dict)
    )
    if len(pv_indices) != len(set(pv_indices)):
        problems.append("burden_per_version contains duplicate version indices")
    if series.get("burden_established") and pv_nulls:
        problems.append(
            f"burden_established contradicted by per-version absence at versions {pv_nulls} — "
            "established requires numeric burden on every committed version"
        )
    if not isinstance(coverage, dict):
        problems.append("burden_coverage missing — per-version presence/absence must be machine-readable")
    else:
        total = coverage.get("total_versions")
        covered = coverage.get("covered_versions")
        missing = coverage.get("missing_versions")
        if not isinstance(total, int) or not isinstance(covered, int) or not isinstance(missing, list):
            problems.append("burden_coverage malformed")
        else:
            if series.get("burden_established") and missing:
                problems.append(
                    f"burden_established with missing versions {missing} — partial coverage can never be established"
                )
            if per_version:
                if sorted(missing) != pv_nulls:
                    problems.append(
                        f"coverage missing_versions {sorted(missing)} contradicts per-version absence {pv_nulls}"
                    )
                if total != len(per_version):
                    problems.append("coverage total_versions contradicts burden_per_version length")
                if covered != len(per_version) - len(pv_nulls):
                    problems.append("coverage covered_versions contradicts per-version presence")
                if coverage.get("partial") is False and pv_nulls:
                    problems.append(
                        f"coverage partial=False contradicted by per-version absence at versions {pv_nulls}"
                    )
        if isinstance(burden, list) and len(burden) != total and series.get("burden_established"):
            problems.append("established burden_series length does not cover all committed versions")
    if series.get("burden_established"):
        problems.extend(validate_burden_series(burden))

    accounting = series.get("accounting")
    if not isinstance(accounting, dict) or not all(
        isinstance(accounting.get(k), dict) for k in ("semantic", "infrastructure", "admission_failures")
    ):
        problems.append("accounting partition missing or malformed — semantic/infrastructure/admission must be separate")
    else:
        infra = accounting["infrastructure"]
        for k in infra:
            if k in ("validated_replacement", "validated_no_progress", "validated_regression", "not_justified"):
                problems.append(f"semantic outcome {k!r} found in infrastructure accounting — partition violated")
    if series.get("boundary") != BOUNDARY:
        problems.append("boundary text missing or weakened")
    return problems


def aggregate_series(series_list: list[dict]) -> dict:
    """Aggregate measurement series keeping the three accounting partitions disjoint."""
    problems: list[str] = []
    agg = {
        "schema": SCHEMA + ":aggregate",
        "series_count": 0,
        "semantic": {},
        "infrastructure": {},
        "admission_failures": {},
        "stop_reasons": {},
        "rejected_series": 0,
        "boundary": BOUNDARY,
    }
    for series in series_list:
        errs = validate_series(series)
        if errs:
            agg["rejected_series"] += 1
            problems.extend(errs)
            continue
        agg["series_count"] += 1
        for part in ("semantic", "infrastructure", "admission_failures"):
            for k, v in series["accounting"][part].items():
                agg[part][k] = agg[part].get(k, 0) + v
        sr = series["stop_reason"]
        agg["stop_reasons"][sr] = agg["stop_reasons"].get(sr, 0) + 1
    if problems:
        agg["validation_problems"] = sorted(set(problems))
    return agg

"""Machine-readable config sketch for multi-round replacement iteration semantics (#1569).

This module is a *design artifact*, not an implementation of multi-round iteration.
It pins the semantics the design document
`docs/analysis/2026-12-04-multi-round-iteration-semantics.md` describes, as a
machine-checkable contract: config validation, terminal-state stop rules, failure
caps, draft-version lineage validation, and reviewer-burden accounting rules.
No loop driver exists here and none may exist before these semantics are pinned;
`stop_policy` values other than `single_step` remain unimplemented by design.

Nothing in this module is evidence of adoption, correctness, approval, or semantic
equivalence. Iteration outcomes are semantic only when they derive from machine
validation artifacts; backend and infrastructure failures are never semantic outcomes.
"""

from __future__ import annotations

import re
from typing import Any

SCHEMA = "mumei-agent.iteration-semantics-config/v0"

# Terminal states where the loop must stop without further iteration, and why.
# `draft_candidate_for_review` is a *successful* stop: internal validation is clean,
# the draft goes to human review — iteration never continues past it, because a clean
# draft is not a rewrite trigger (production rule in agent/draft_replacement_input.py).
STOP_TERMINAL_STATES = frozenset({
    "draft_candidate_for_review",
    "human_decision_required",
    "solver_limitation",
    "input_not_established",
    "loop_bound_exhausted",
})

# `no_progress` is the only non-final terminal state in this design: it stops the
# loop when it repeats identically (same draft digest) or reaches its cap.
NON_FINAL_TERMINAL_STATES = frozenset({"no_progress"})

# Semantic outcome vocabulary for aggregation. Backend/infrastructure failures are
# disjoint from semantic outcomes by construction: a round whose generation outcome is
# a failure class below contributes NOTHING to semantic iteration statistics.
SEMANTIC_ROUND_OUTCOMES = frozenset({
    "validated_replacement",      # replacement validated; candidates resolved or escalated
    "validated_no_progress",      # replacement validated; the same candidates persist
    "validated_regression",       # replacement validated; new contradictions/vacuity appeared
    "not_justified",              # no machine evidence justified this round — never a failure
})
INFRASTRUCTURE_ROUND_OUTCOMES = frozenset({
    "backend_not_configured",
    "backend_failure",
    "malformed_or_schema_invalid_output",
})

# `input_not_established` is a terminal state (admission side), never a generation
# outcome. Series-level accounting counts it in a separate admission-failure counter,
# disjoint from both semantic and infrastructure round statistics.
ADMISSION_FAILURE_COUNTERS = frozenset({
    "input_not_established",
})

BOUNDARY = (
    "iteration semantics govern reviewable draft generation only — a validated "
    "replacement is never adoption, approval, correctness, or semantic equivalence, "
    "and raising the iteration bound is never evidence of improvement. Every round's "
    "justification derives exclusively from machine validation evidence about the "
    "immediately preceding draft version."
)

PROHIBITED_CLAIMS = (
    "adoption",  # prohibited claim — never assertable by iteration evidence
    "correctness",  # prohibited claim — never assertable by iteration evidence
    "approval",  # prohibited claim — never assertable by iteration evidence
    "semantic_equivalence",  # prohibited claim — never assertable by iteration evidence
)

DEFAULT_CONFIG: dict[str, Any] = {
    "schema": SCHEMA,
    # Maximum honest bound: v0 plus at most 2 replacement iterations. See design doc §8.
    "max_versions": 3,
    # Failure termination caps (per measurement series, not per round):
    # identical no_progress (same parent digest + same resulting digest) terminates
    # immediately on the first repeat; distinct no_progress rounds cap at 2.
    "max_no_progress_rounds": 2,
    "max_input_not_established_rounds": 1,
    "max_backend_failure_rounds": 2,
    "max_malformed_output_rounds": 1,
    # Lineage: every round after v0 must carry parent_version_index exactly one less
    # and the sha256 digest of the exact parent draft bytes it was generated from.
    "require_digest_lineage": True,
    # Reviewer burden accounting: cumulative, monotone non-decreasing across versions,
    # never reset by a successful round. Owned by #1570; this config only pins the
    # interface constraint the measurement layer must satisfy.
    "burden_monotone_across_versions": True,
}


def validate_config(config: object) -> list[str]:
    """Fail-closed validation of an iteration-semantics config sketch."""
    problems: list[str] = []
    if not isinstance(config, dict):
        return ["config is not a JSON object"]
    if config.get("schema") != SCHEMA:
        problems.append("schema must be exactly mumei-agent.iteration-semantics-config/v0")
    max_versions = config.get("max_versions")
    if not isinstance(max_versions, int) or isinstance(max_versions, bool) or max_versions < 2:
        problems.append("max_versions must be an integer >= 2 (v0 plus at least one iteration)")
    elif max_versions > 3:
        problems.append(
            "max_versions above 3 is unmeasurable complexity — no evidence supports honest "
            "multi-round iteration beyond v0 + 2 replacements; raising the bound without "
            "stop-rule evidence is config theater"
        )
    for key in (
        "max_no_progress_rounds",
        "max_input_not_established_rounds",
        "max_backend_failure_rounds",
        "max_malformed_output_rounds",
    ):
        v = config.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            problems.append(f"{key} must be a positive integer — unlimited repetition is never honest")
    if config.get("require_digest_lineage") is not True:
        problems.append("require_digest_lineage must be true — undigested lineage is never evidence")
    if config.get("burden_monotone_across_versions") is not True:
        problems.append("burden_monotone_across_versions must be true — burden resets hide reviewer cost")
    return problems


def stop_required(terminal_state: str, *, repeated_identical_no_progress: bool = False,
                  no_progress_count: int = 0, config: dict | None = None) -> tuple[bool, str]:
    """Whether the loop must stop given a round's terminal state.

    Fail-closed: unknown terminal states stop the loop. `no_progress` stops when it
    repeats identically (same input digest producing the same output digest — the loop
    is stationary) or when its count reaches the configured cap.
    """
    cfg = config or DEFAULT_CONFIG
    if terminal_state in STOP_TERMINAL_STATES:
        return True, f"terminal state {terminal_state} is final"
    if terminal_state == "no_progress":
        if repeated_identical_no_progress:
            return True, "identical no_progress repeat — the loop is stationary, further rounds manufacture churn"
        cap = cfg.get("max_no_progress_rounds", 2)
        if no_progress_count >= cap:
            return True, f"no_progress cap {cap} reached"
        return False, "no_progress without repeat and below cap — one retry is honest"
    return True, f"unknown terminal state {terminal_state!r} — fail-closed stop"


def validate_lineage(rounds: object) -> list[str]:
    """Validate draft-version lineage: contiguous indices, digest binding, no gaps.

    `rounds` must be a list of dicts with version_index (0-based, contiguous),
    draft_sha256 (64-hex), and for every version after 0 a parent_version_index exactly
    one less and parent_draft_sha256 equal to the parent's own digest. Any break is a
    lineage violation — partial chains are never evidence of iteration.
    """
    problems: list[str] = []
    if not isinstance(rounds, list):
        return ["rounds is not a list"]
    seen: dict[int, str] = {}
    hex64 = re.compile(r"^[0-9a-f]{64}$")
    for i, entry in enumerate(rounds):
        if not isinstance(entry, dict):
            problems.append(f"round {i} is not an object")
            continue
        idx = entry.get("version_index")
        digest = entry.get("draft_sha256")
        if idx != i:
            problems.append(f"round {i}: version_index must be contiguous (expected {i}, got {idx!r})")
            continue
        if not isinstance(digest, str) or not hex64.match(digest):
            problems.append(f"version {idx}: draft_sha256 missing or malformed")
            continue
        if idx == 0:
            if "parent_draft_sha256" in entry or "parent_version_index" in entry:
                problems.append("version 0 must not declare a parent")
        else:
            if entry.get("parent_version_index") != idx - 1:
                problems.append(f"version {idx}: parent_version_index must be {idx - 1}")
            if entry.get("parent_draft_sha256") != seen.get(idx - 1):
                problems.append(f"version {idx}: parent digest does not bind to the exact parent draft bytes")
        seen[idx] = digest
    return problems


def validate_burden_series(burden_per_version: object) -> list[str]:
    """Reviewer burden must be cumulative and monotone non-decreasing across versions.

    A decrease means either undercounting (dropped review obligations) or an
    illegitimate reset — both hide reviewer cost. Burden entries must be non-negative
    numbers; anything else is malformed.
    """
    problems: list[str] = []
    if not isinstance(burden_per_version, list):
        return ["burden series is not a list"]
    prev = None
    for i, v in enumerate(burden_per_version):
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
            problems.append(f"burden[{i}] is not a non-negative number")
            continue
        if prev is not None and v < prev:
            problems.append(
                f"burden[{i}] ({v}) < burden[{i - 1}] ({prev}) — burden decreased across versions: "
                "undercounting or illegitimate reset"
            )
        prev = v
    return problems


# Closed generation-outcome vocabulary, mirroring production
# agent/draft_refinement_loop.py::REPLACEMENT_GENERATION_OUTCOMES. Semantic iteration
# evidence may only ever derive from rounds whose replacement bytes actually entered
# the deterministic validation path — pinned here as `bytes_obtained` PLUS an explicit
# per-round `validation_outcome` of `validation_completed`. `bytes_obtained` alone
# means only that bytes exist; it says nothing about validation.
GENERATION_OUTCOMES = frozenset({
    "not_justified",
    "pending",
    "bytes_obtained",
    "backend_not_configured",
    "backend_failure",
    "malformed_or_schema_invalid_output",
    "admission_refused_no_call",
})

VALIDATION_OUTCOMES = frozenset({
    "validation_completed",
    "validation_not_attempted",
    "validation_infrastructure_failure",
})


def classify_round_outcome(
    generation_outcome: str,
    *,
    validation_outcome: str | None = None,
    semantic_outcome: str | None = None,
) -> str | None:
    """Aggregation discipline, fail-closed in both vocabularies.

    Returns the semantic outcome only for rounds that provably entered and completed
    the deterministic validation path; None for infrastructure/non-semantic rounds
    carrying no semantic label. Raises ValueError on unknown vocabulary in any of the
    three dimensions, and on contradictory records (semantic labels attached to rounds
    that never entered the validation path) — malformed round records are never
    silently partitioned or silently dropped.
    """
    if generation_outcome not in GENERATION_OUTCOMES:
        raise ValueError(f"unknown generation outcome {generation_outcome!r} — round record malformed")
    if validation_outcome is not None and validation_outcome not in VALIDATION_OUTCOMES:
        raise ValueError(f"unknown validation outcome {validation_outcome!r} — round record malformed")
    if semantic_outcome is not None and semantic_outcome not in SEMANTIC_ROUND_OUTCOMES:
        raise ValueError(f"unknown semantic outcome {semantic_outcome!r} — round record malformed")

    if generation_outcome == "not_justified":
        # a semantic determination by itself: machine evidence did not justify iteration
        if semantic_outcome == "not_justified":
            return "not_justified"
        if semantic_outcome is not None:
            raise ValueError(
                f"contradictory round record: not_justified generation cannot carry {semantic_outcome!r}"
            )
        return "not_justified"
    if generation_outcome in ("pending", "admission_refused_no_call",
                              "backend_not_configured", "backend_failure", "malformed_or_schema_invalid_output"):
        if semantic_outcome is not None:
            raise ValueError(
                f"contradictory round record: {generation_outcome} cannot carry semantic outcome "
                f"{semantic_outcome!r} — no validation-path entry exists"
            )
        return None
    # bytes_obtained: semantic outcome only when validation actually completed
    if validation_outcome != "validation_completed":
        if semantic_outcome is not None:
            raise ValueError(
                f"contradictory round record: semantic outcome {semantic_outcome!r} without "
                "validation_completed — unvalidated bytes carry no semantic evidence"
            )
        return None
    return semantic_outcome

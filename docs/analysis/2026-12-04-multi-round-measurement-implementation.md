# Multi-round replacement-iteration measurement implementation (#1586)

Date: 2026-12-04. Implements the semantics pinned by #1569 in
`agent/multi_round_measurement.py` (schema `mumei-agent.multi-round-measurement/v0`).
Deterministic fixture measurement only — the driver consumes caller-supplied
`RoundProvider` scripts and never performs network or backend execution.

## What was implemented

- **Evidence-based admission**: every round re-evaluates production
  `iteration_justified` on the current version's candidates evidence. No
  contradiction/vacuity evidence → `admission_not_justified` stop before any
  generation. A clean draft never iterates.
- **Terminal-state stop rules** exactly as pinned, via
  `iteration_semantics.stop_required`; unknown terminal states fail-closed stop.
- **Repeated-failure termination**: stationary `no_progress` detection is fixpoint
  detection — byte-identical output to the loop's own input stops immediately.
  Distinct `no_progress` rounds cap at 2, input_not_established at 1, backend
  failure at 2, malformed output at 1. Caps are series totals, never reset by
  interleaved successes. `backend_not_configured` is permanent and stops
  immediately without burning retry budget.
- **Digest lineage**: every committed version binds parent bytes by sha256.
  Lineage validation distinguishes *committed* versions (validation completed)
  from retries — a failed validation attempt does not commit a version, and two
  different validated drafts claiming the same version index is a lineage
  violation.
- **Accounting partition**: semantic / infrastructure / admission-failure
  counters are structurally disjoint; series records carrying a semantic key in
  infrastructure accounting fail validation.
- **Reviewer burden**: per-version burden numbers accumulate into a monotone
  series validated by `validate_burden_series` (#1569 semantics). Burden
  *content* uses the #1570 component model where draft artifacts exist; when a
  provider supplies no burden numbers the series reports
  `burden_established: false` — absence is `not_established`, never zero.
- **Maximum honest bound**: `max_versions` above 3 rejected fail-closed as
  config theater, before any round executes.

## Negative results (themselves evidence)

The fixture-driven measurement surfaced design-relevant behaviors worth recording:

1. **Stationary detection must be fixpoint detection, not input-output pairing.**
   An early draft of the driver compared consecutive input/output digest pairs and
   missed the true stationary case: a loop emitting bytes identical to its own
   input. Byte-identity to input is the correct stationary signal — anything else
   is bypassable by alternating drafts.
2. **Retries are not versions.** Treating failed validation attempts as lineage
   entries produced false lineage gaps on the honest retry path
   (infrastructure failure → retry → commit). The committed-version distinction
   is load-bearing: without it, either honest series fail validation or dishonest
   retry-padding inflates apparent iteration.
3. **`backend_not_configured` must not consume the retry budget.** It is a
   permanent configuration fact; retrying it manufactures infrastructure noise
   indistinguishable from measurement.
4. **Regression dominates resolution.** When a replacement resolves the evidence
   that justified it but introduces *new* contradiction/vacuity evidence, the round
   is `validated_regression` — counting it as resolution would reward evidence
   displacement.
5. **Semantic outcomes are per-round, not per-series.** A series can contain both
   a regression round and a later resolution round; series-level aggregation must
   preserve the round-level partition rather than collapse to a verdict.
6. **Sparse burden series must never read as complete.** Per-version burden
   presence/absence is machine-readable (`burden_per_version`, `burden_coverage`);
   `burden_established` is true only when every committed version carries a numeric
   burden. A series with partial coverage carrying a sparse numeric list is
   indistinguishable from a complete one without per-version presence tracking —
   the failure mode independent review caught.
7. **v0 needs its own anchor.** Without `initial_draft_sha256` in the series record,
   a series with zero iterations leaves the initial draft entirely unanchored, and
   even with iterations v1's parent binding could not be checked against an
   independent pin. The pin is now mandatory and validated against v1's parent digest.
   Residual limitation: for a zero-iteration series the anchor binds nothing further —
   consumers verifying the initial draft must still match it against the pinned digest
   externally.

## Clarifications

- `input_not_established` is both a final terminal state and capped at 1: the cap is
  fixed at exactly 1 (`max_input_not_established_rounds` default) and exists for
  defense in depth against drivers that misclassify the state as retryable — the two
  mechanisms never conflict, because both produce immediate termination.

## Boundary

Nothing here is evidence of adoption, correctness, approval, defect detection, or
semantic equivalence. Validated replacements are reviewable drafts. Fixture
measurement measures the iteration *process* on pinned inputs; it says nothing
about live backend behavior, which this slice never executes.

## Test coverage

`tests/test_multi_round_measurement.py` — 40 tests: config theater rejection,
missing-evidence admission refusal, clean-draft non-iteration, stop-rule bypass
(stationary fixpoint, cap circumvention by distinct outputs), lineage breaks
(gaps, digest tampering, double-committed versions), burden undercounting,
backend failure misclassification, malformed output confusion, retry/commit
lineage validity, accounting partition enforcement, malformed series rejection
in aggregation.

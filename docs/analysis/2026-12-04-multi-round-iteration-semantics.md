# Multi-round replacement iteration measurement semantics (#1569)

Date: 2026-12-04. Status: design, pre-implementation. No implementation of multi-round
iteration exists or may exist before these semantics are pinned; `stop_policy` values
other than `single_step` remain unimplemented by design
(`scripts/measure_replacement_iteration.py` already rejects `fixed_bound` as config
theater). The machine-checkable contract lives in `agent/iteration_semantics.py`
(schema `mumei-agent.iteration-semantics-config/v0`).

## 1. What evidence justifies another iteration after a validated replacement

Another iteration is justified **only** by fresh machine evidence about the
immediately preceding draft version — never by the original evidence, reviewer
preference, or a sense that improvement is possible. Concretely, the production rule
`agent/draft_replacement_input.py::iteration_justified` is re-evaluated on the
post-replacement validation artifacts of the current version: iteration round *n+1* is
admitted only when `resolve_contradiction` or `resolve_vacuity` candidates exist in the
validation of version *n*. A validated replacement whose re-validation is clean is a
terminal success state, not a rewrite trigger — iterating on a clean draft manufactures
churn and unmeasured reviewer burden. Anything else — clean drafts, warnings without
contradiction/vacuity candidates, aesthetic objections — is not a rewrite trigger.

Justification evidence is version-scoped: quoting evidence from version *n−1* to admit
round *n+1* is stale-evidence admission and is prohibited, because the replacement may
have resolved or displaced exactly that evidence.

## 2. Terminal-state-specific stop rules

Terminal states reuse the production vocabulary in
`agent/draft_refinement_loop.py::TERMINAL_STATES`. The stop table is machine-pinned in
`agent/iteration_semantics.py`:

| terminal state | stop? | semantics |
|---|---|---|
| `draft_candidate_for_review` | yes, final | success stop: internal validation clean; human review only, never adoption |
| `human_decision_required` | yes, final | the loop cannot make domain/specification decisions |
| `solver_limitation` | yes, final | no honest spec edit exists for the loop to attempt |
| `input_not_established` | yes, final | honest iteration impossible on missing validation input |
| `loop_bound_exhausted` | yes, final | the configured bound is spent |
| `no_progress` | conditional | stops on identical repeat or cap — see §3 |
| *unknown state* | yes, fail-closed | unrecognized terminal vocabulary never continues the loop |

## 3. Repeated-failure termination

Failure termination is cap-based, measured per measurement series:

- **identical `no_progress` repeat** (same input draft digest producing the same output
  draft digest) terminates immediately on the first repeat: the loop is stationary and
  further rounds manufacture churn. This is the strongest stop signal in the design.
- **distinct `no_progress` rounds** cap at `max_no_progress_rounds = 2`: one retry of a
  non-stationary stall is honest; a third is not.
- **`input_not_established`** caps at 1 — and is already a final terminal state; the
  cap exists for defense in depth against drivers that misclassify it as retryable.
- **backend failure** caps at `max_backend_failure_rounds = 2` total:
  infrastructure problems are not iteration evidence and must not burn the semantic
  budget.
- **malformed or schema-invalid output** caps at `max_malformed_output_rounds = 1`:
  a backend that produces malformed output once may be retried once; twice is a
  systematic incompatibility, not an iteration outcome.

Caps are totals across the series, not consecutive-only: interleaving a successful
round between failures must not reset failure memory, or caps become bypassable by
alternation.

## 4. Draft-version lineage and digest binding

Every round carries `version_index` (0-based, contiguous), `draft_sha256` of the exact
draft bytes, and — after v0 — `parent_version_index` exactly one less plus
`parent_draft_sha256` equal to the parent's own digest. Lineage validation is
fail-closed: gaps, non-contiguous indices, wrong or missing digests, v0 declaring a
parent, or a version generated from anything other than the immediately preceding
version are all lineage violations, and a series with broken lineage is never evidence
of iteration. This makes post-hoc substitution (replacing an intermediate failed draft
with a better one) mechanically detectable.

## 5. Reviewer burden growth across versions

Reviewer burden is cumulative and monotone non-decreasing across versions within a
series: each new version adds review obligations (the full new draft plus the
version-to-version delta), and a successful round never resets or reduces accumulated
burden. A decrease in the burden series is either undercounting or an illegitimate
reset and is machine-rejected. **Interface with #1570** (in progress in another
session): the burden *model* — what exactly counts as a burden unit — is owned by the
reviewer-burden design slice; this slice pins only the interface constraint the
measurement layer must satisfy (monotone non-decreasing series per version, no resets)
and consumes whatever per-version burden numbers the #1570 model produces. No direct
implementation integration is attempted here.

## 6. Aggregation: semantic outcomes vs backend/infrastructure failures

Aggregation must never count infrastructure failure rounds in semantic iteration
statistics. Round outcomes are disjoint by construction:

- semantic: `validated_replacement`, `validated_no_progress`, `validated_regression`,
  `not_justified` — only for rounds whose replacement bytes were actually validated
  through the deterministic harness path;
- infrastructure: `backend_not_configured`, `backend_failure`,
  `malformed_or_schema_invalid_output` — these aggregate only into
  infrastructure failure counts and never into iteration-quality statistics such as
  resolution rates. `input_not_established` is not in this list; it is an
  admission-side terminal state counted separately, as the table below pins.

Round records carry **three disjoint vocabularies**, never to be conflated:

| vocabulary | values | meaning |
|---|---|---|
| generation outcome | `not_justified`, `pending`, `bytes_obtained`, `backend_not_configured`, `backend_failure`, `malformed_or_schema_invalid_output`, `admission_refused_no_call` | what the replacement-generation step did (pinned to production `REPLACEMENT_GENERATION_OUTCOMES`) |
| validation outcome | `validation_completed`, `validation_not_attempted`, `validation_infrastructure_failure` | whether the obtained bytes actually entered and completed the deterministic validation path |
| terminal state | the production `TERMINAL_STATES` vocabulary | the loop-level state machine result — never a round generation outcome |

`input_not_established` is a terminal state only. It is deliberately absent from the
generation vocabulary: series-level accounting counts it in a separate admission-failure
counter (`ADMISSION_FAILURE_COUNTERS`), disjoint from both semantic and infrastructure
round statistics. Mixing it into generation outcomes would launder an admission failure
into round statistics.

`classify_round_outcome` enforces the partition fail-closed in all three dimensions:
a semantic outcome is returned only when the round's generation outcome is
`bytes_obtained` **and** the round record carries `validation_outcome:
validation_completed` — bytes existing is never evidence of validation, so round
records must pin validation completion explicitly. Unknown generation, validation, or
semantic vocabulary **raises** rather than silently partitioning. Contradictory records
— a semantic label attached to `pending`, `admission_refused_no_call`, any
backend/infrastructure outcome, a `not_justified` round, or bytes without
`validation_completed` — **raise** as malformed rather than dropping to None: silently
erasing a contradictory record would make it indistinguishable from an honest
infrastructure round, which is exactly the laundering channel this partition exists to
close. The single-step precedent (#1565) already separates
`not_measurable` rows from headline denominators; multi-round aggregation extends the
same discipline per round.

## 7. Prohibited claims

No iteration artifact may claim or imply adoption, correctness, approval, or semantic
equivalence. A validated replacement is reviewable draft material only; a series of
validated replacements is a series of reviewable drafts, never a ratchet toward
correctness. Raising the iteration bound is never evidence of improvement.

## 8. Maximum honest bound and why

**Recommendation: `max_versions = 3` — v0 plus at most 2 replacement iterations.**

Rationale:

1. *Evidence basis*: fixture measurement (#1565) shows single-step replacements already
   resolve some evidence and produce regressions in others; no measurement exists
   showing a second round helps. A bound beyond what has ever been measured is
   unmeasurable complexity by definition.
2. *Reviewer burden*: burden grows at least linearly in versions (§5). At 3 versions a
   reviewer faces the original plus two deltas; at 5+ the series exceeds what honest
   per-version review can sustain, and the marginal round is reviewed worse, not better.
3. *Failure-mode dominance*: the stationary-repeat stop (§3) means most series that
   would use a third round terminate on `no_progress` first; a larger bound mostly
   licenses failure repetition, not progress.
4. *Asymmetry of cost*: too small a bound loses nothing unrecoverable — the series
   terminates `loop_bound_exhausted` and a human decides. Too large a bound manufactures
   unreviewed churn silently. The honest error direction is small.

Raising the bound is legitimate only with committed measurement evidence that round 3+
resolves evidence rounds 1–2 could not — which does not exist today. The config
validator rejects `max_versions > 3` as config theater.

## 9. Negative test plan (implemented in `tests/test_iteration_semantics.py`, 41 tests)

- **stop-rule bypass**: identical stationary `no_progress` repeat must stop immediately;
  unknown terminal states must fail-closed stop; a clean draft must never continue;
  caps reject zero/negative/unlimited values.
- **version lineage breaks**: gaps in indices, wrong parent digests, missing digests,
  v0-with-parent, skipping an intermediate version, malformed digests — all rejected.
- **burden undercounting**: decreasing series and resets-to-zero rejected as
  undercounting; negative/boolean/string burdens malformed.
- **config theater**: `max_versions` above 3 rejected with the config-theater
  rationale; exact schema pin; lineage/burden flags mandatory.
- **aggregation laundering**: infrastructure rounds carrying a semantic outcome label,
  unvalidated bytes carrying a semantic label, contradictory `not_justified` records,
  and unknown semantic vocabulary all raise as malformed rather than silently dropping
  into non-semantic statistics.

## 10. Compatibility and boundary

This slice adds one new module and its tests; nothing in the production loop,
measurement scripts, or artifact schemas changes. `single_step` remains the only
implemented stop policy. The config schema is `v0` — a design sketch, explicitly not a
stability commitment. Nothing here is evidence about any specification, draft, or
implementation; it is a measurement-semantics design, and its machine parts measure
only whether future iteration evidence is honestly constructed.

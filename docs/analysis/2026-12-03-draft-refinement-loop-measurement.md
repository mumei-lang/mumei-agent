# Draft-refinement loop offline measurement (#1552)

Pre-registered offline measurement of the bounded draft-refinement loop
against the digest-pinned LLM-contract benchmark. **Measurement slice, not
a tuning slice**: no prompt, threshold, mutation operator, or iteration
policy was adjusted against known false acceptances. Negative results are
reported as evidence.

Regenerate with `python3 scripts/measure_draft_refinement_loop.py <output.json>`.
Committed raw report: `docs/analysis/draft_refinement_loop_measurement_report.json`
(per-case rows sufficient for independent rechecking). Baseline for
comparison: `docs/analysis/spec_validation_false_acceptance_report.json`
(#1517 validation-only measurement).

## What was recorded

- fixture `tests/fixtures/spec_validation_benchmark/llm_contract_benchmark.json`,
  sha256 `5f32710cb40d…` (exact digest in report `fixture_sha256`); mutation check
  before/after: **fixture unmodified**
- loop configuration: iteration bound 3, schema versions
  (`draft-refinement-loop/v1`, `spec-refinement-candidates/v1`,
  `spec-validation/v1`), measurement mode **deterministic single-pass** —
  no LLM backend, no operator replacement input; replacement iteration is
  never fabricated (iterations = 0 for every case, honestly)
- backend identity: no LLM backend used, no network access — nothing
  secret exists to disclose; mumei solver binary sha256 recorded in report
- outcome labels are verbatim committed benchmark labels, never recomputed

## Headline results (213 case-runs)

| metric | value |
|---|---|
| false acceptances in benchmark (buggy proven) | 13 rows (5 cases) |
| false-acceptance rows routed to review | 7 rows (3 cases: PY04-D10, SOL03-D02 partially, TS03-D09) |
| false-acceptance rows not routed | 6 rows (PY03-D05 all runs, SOL03-D02 runs 1–2, TS03-D05) |
| correct-behavior rows routed to review | **88 rows (35 cases)** |
| discriminatory routing cases (strict case-level definition) | **0** |
| proof-attempt reachability | reached 163, spec_lowering_failed 26, render_failed 12, unknown_output_shape 11, harness defect 1 |
| terminal states | no_progress 113, input_not_established 51, solver_limitation 49, draft_candidate_for_review 0 |
| warnings | clause_informativeness 142, postcondition_vacuity 26 |
| routed-to-review rate (single pass) | 0.53 |
| reviewer burden | 1 version/case, 0 changed clauses, 75 candidates total, 0 human-decision items, unresolved proxy 26 |
| harness defects | 1 measurement error row — separated from loop evidence |

Vocabulary note: routing-to-review is reviewer burden, never defect
detection or rejection — candidates are reviewable proposals and terminals
are iteration-honesty states. The benchmark's per-row both-right outcome
label (buggy refuted + fixed proven) is a separate concept from the
case-level discriminatory-routing metric above and is not claimed anywhere
here. This table uses corrected vocabulary only; the numeric values are
unchanged by the correction except the discriminatory-routing row, which is
an honestly stricter definition (see correction section).

## Comparison against the committed baseline (#1517)

The baseline measured validation signals alone: 3/13 false acceptances
flagged by solver checks, 4/13 by deterministic heuristics, 34 false-positive
rows. The loop measurement flags more false acceptances (7 rows) — but the
increase is driven almost entirely by `resolve_vacuity` candidates on
**warning-level** vacuity evidence, and the same signal produces 88
false-positive rows. Definitional caveat: baseline false positives counted
any warning/invalid validation status; loop false positives count
terminal/candidate flagging — definitions differ and are not interchangeable.

## Honest findings (negative results included)

1. **Single-pass loop flagging does not discriminate.** The loop's terminal
   evidence flags 53% of all drafts including correct ones. Vacuity-driven
   flagging catches some false acceptances (PY04-D10, TS03-D09) at the cost
   of flagging correct contracts with the same signal shape. This is
   consistent with the #1517 conclusion that validation signals alone do
   not separate false acceptance from acceptance.
2. **No draft ever reaches `draft_candidate_for_review` in this benchmark.**
   Every case carries unknown/not_checkable evidence or defect signals —
   the all-valid path is unreachable for LLM-written benchmark contracts.
3. **Reviewer burden is non-trivial even in single pass**: 75 candidates
   across 213 rows, all requiring human review with no automatic resolution.
4. **Proof-attempt reachability remains the binding constraint**: 50/213
   rows never reached a solver proof attempt (lowering/render/output-shape
   failures) — harness limitations, not loop evidence; these are recorded
   separately and never counted as defect signals.
5. **What the loop adds over validation-alone is packaging, not detection**:
   candidate generation + honest terminal states + reviewer-burden
   accounting. Any discrimination improvement requires the replacement
   iteration path (operator or LLM), which this measurement deliberately
   never invoked — measuring it requires a separately pre-registered
   measurement with its own backend-disclosure rules.

## What was not done

- no tuning of prompts, thresholds, mutation operators, or iteration policy
- no benchmark mutation or expectation rewriting (fixture digest verified
  identical before/after)
- no LLM backend calls, no network access
- no acceptance-rate chasing: the 88-row false-positive result is reported
  at full prominence, not buried

## Correction (post-merge review verification)

Independent verification requested by reviewer found a **category error in
the original framing**: `loop_flagged`/`draft_rejection_rate` treated
contradiction/vacuity candidates and `no_progress`/`human_decision_required`
terminals as defect rejection. They are not: candidates are reviewable
proposals and those terminals are iteration-honesty states. The loop never
positively classifies any draft as defective. Corrected vocabulary:

- `false_acceptances_flagged_by_loop` → `false_acceptances_routed_to_review`
- `false_positive_count` → `correct_behavior_routed_to_review_count`
- `draft_rejection_rate` → `routed_to_review_rate`

The routing numbers are unchanged (7 FA rows routed, 88 correct-behavior
rows routed, 0.531 routing rate) — what changes is what they mean:
**routing-to-review burden, not detection**.

A second correction followed on review: `both_right_cases` conflated the
benchmark's both-right outcome label with a case-level discrimination
claim. It is now `discriminatory_routing_cases`, machine-readably defined
as: at least one false-acceptance row routed AND at least one
correct-behavior row existing for the case AND no correct-behavior row
routed (cases without correct-behavior rows are excluded — routing nothing
there proves nothing). **This changes the number honestly: 3 → 0.** Under
the strict definition no case in the benchmark demonstrates discriminatory
routing in single pass — every case whose false acceptances are routed
also has correct-behavior rows routed. The substantive negative result
strengthens rather than weakens: single-pass routing is non-selective.

# Replacement-iteration fixture measurement against the real benchmark — #1561 fourth slice

**Read first — capability boundary.** Every replacement in this measurement was authored by an agent as a pre-committed deterministic fixture. This measurement exercises harness plumbing, outcome structure, and the production admission/terminal/routing rules end-to-end. It measures **no live LLM capability whatsoever** — no model was run, no network was touched, no cost was incurred. Nothing here is evidence that a live replacement loop would produce these corrections, nor that the corrections are semantically right for the domain. Fixture bytes are untrusted draft bytes of exactly the same class as LLM output and pass through the same validation path.

## Evidence grade — read before any other section

This is a **remediated second execution, not an untouched single-shot pre-registered measurement**. The measured specification content (requires/ensures clauses) was frozen before the first execution and never changed; however, the witness/render scaffolding was added only after the first execution observed the stub-body blind spot. The pilot observation and remediation are fully disclosed here and in git history — treat the evidence grade as pilot-informed infrastructure remediation, not pure pre-registration.

## Pre-registration

The measurement is pinned in `artifacts/replacement_measurement/measurement_config.json`:

- input digests: benchmark fixture bytes, measurement rows bytes, replacement fixture bytes, all sha256-pinned; stale or wrong bytes fail closed before any interpretation
- backend: `fixture` — the only no-network backend; any provider/model/backend-shape outside the pre-registered kind is refused
- rows derivation: the pure derived rows (`measurement_rows_derived.json`) derive deterministically from `docs/analysis/draft_refinement_loop_measurement_report.json` (#1558, digest in config disclosure) with verbatim semantics — 213 rows kept, harness-defect rows never dropped, no post-hoc manual edits. The measurement input (`measurement_rows_input.json`) is the pure derivation **plus a separate documented evidence-attachment enrichment step** (digest-bound v0 candidates references on the 26 justified rows); base semantic fields are byte-identical between the two artifacts, enrichment provenance is explicit in `measurement_rows.json`. Derivation rules (`is_false_acceptance` = buggy outcome `proven`; `is_correct_behavior` = buggy `refuted` + fixed `proven`; `routed_to_review`, `iteration_justified`, `proof_attempt_reached` mappings) are explicit in `artifacts/replacement_measurement/measurement_rows.json` provenance
- `iteration_justified` is the **production admission rule** of `agent/draft_replacement_input.py::iteration_justified` — contradiction/vacuity machine evidence only, never speculative rewriting of clean drafts. This measurement reproduces the shipped rule; it is not a measurement-time tuning choice and not evidence the rule is optimal
- v0 validation artifacts are **regenerated deterministic evidence**, never the original measurement bytes — mumei binary sha256/version, solver, correction rule, and created_at pinned in `artifacts/replacement_measurement/regeneration_provenance.json`. The solver-evidence correction of #1556 applies: where lowering is not `reached`, solver-basis checks are corrected to `not_checkable` and never treated as loop evidence

## Semantic measurement rules (fixed before the remediating execution; the v1 recompute rule itself postdates the pilot observation and is disclosed as such)

- rows with a validated replacement recompute terminal state and routing from the **v1** validation artifact through the canonical candidates machinery (`generate_candidates` → `determine_terminal_state`); routing is the shipped predicate of `measure_draft_refinement_loop.py::tabulate` verbatim: `bool(contradiction_or_vacuity_candidates) or terminal_state in ("no_progress", "human_decision_required")`
- v0 terminal/routing are preserved as `baseline_terminal_state`/`baseline_routed_to_review`; final semantic fields are the v1 results — never mixed
- justified rows whose replacement is absent, malformed, or backend-failed drop routing fields entirely and terminate `not_measurable` — unmeasurable rows never mix into semantic counting, so strict discriminatory aggregation degrades to `not_established` rather than manufacturing a count
- fixture keys are measurement row identity `(id, run)` — never bare case id; duplicate/missing/mixed keys fail closed; there is no case-id fallback

## Results — including the negative ones

Execution: 213 rows, 26 iteration-justified rows attempted, **26/26 validated, zero backend failures, zero malformed outputs** (expected — the fixture was authored against the validated shape; a live backend is where these failures live).

### Strict discriminatory routing: **zero cases — a negative result, published prominently**

No case in the benchmark satisfies the strict discriminatory definition (#1558 verbatim): at least one false-acceptance row routed AND at least one correct-behavior row existing AND no correct-behavior row routed. Baseline (#1558, pre-replacement) was already zero; post-replacement it remains zero. The measurement provides **no evidence** that routing discriminates false acceptance from correct behavior.

Post-replacement routing counts: false-acceptance rows routed 4/13 (baseline 7/13 — only 3 of 13 false-acceptance rows were iteration-justified and thus eligible for replacement at all), correct-behavior rows routed 65/150 (baseline 88/150). Caveat on the denominators: these aggregate counts include the measurability-loss row (`TS01-D07` run 3) as unrouted — a row whose spec validation could not be established is not evidence of correct-behavior routing improvement, and per-row `routing_change_classification` is the honest disaggregation; the counts are not a measurable-rows-only denominator.

### Honest subtlety: routing removal here measures spec-strengthening, not bug detection

For validated rows, routing was removed in 25/26 cases because the replacement spec validates clean (no contradiction/vacuity candidates, terminal `draft_candidate_for_review`), and in 1/26 (`TS01-D07` run 3) because measurability itself was lost — the two classes are machine-readably separated by `routing_change_classification` (`routing_removed_after_clean_validation` vs `routing_removed_due_to_measurability_loss`), since measurability-loss removal is not evidence of improvement. **This is not evidence the false acceptance was fixed.** Validation covers requires-satisfiability and vacuity of the specification as written — never whether the buggy implementation would now be refuted. Nothing in this measurement re-runs the benchmark's buggy/fixed implementations against the strengthened specs. The false-acceptance rows losing their routing did so because the spec no longer exhibits vacuity evidence, not because anyone checked whether the bug still passes.

### Terminal state transitions

- baseline (all 26 validated rows): `no_progress` — vacuity evidence present, no replacement input
- post-replacement: **25/26 `draft_candidate_for_review`** — internal validation clean, candidate for human review only; internal consistency is not intent fidelity, correctness, or adequacy
- **1/26 `input_not_established`**: `TS01-D07` run 3 — its echo-plus-default contract needs conditional value selection inexpressible in the renderable expression subset, so no honest satisfying witness exists. Rather than fabricating one, the row stays honestly unmeasurable. This is a genuine expressiveness limitation of the render path, not a semantic outcome

### Validation transitions

26/26 validated rows transition `warning → valid` (25 rows) or remain `unknown` (the unwittnessable row). `validation_transitions_review` burden: 26 meaningful transitions over 26 validated rows, denominator visible (`validated_rows`/`rows_with_transitions`/`rows_without_transitions` — zero validated rows would be `not_established`, never zero burden).

### Reviewer burden — and what it does not mean

- `candidates_v0`: 26 candidate items across 26 unique artifacts, all unresolved — the pre-replacement reviewer load is real
- `candidates_v1`: **0 candidate items** — replacements validate clean, so the candidates artifact is empty

**This is burden transferred, not burden eliminated.** The terminal state `draft_candidate_for_review` means the replacement draft itself awaits human review. The candidates-artifact metric going to zero says nothing about the review work of validating 26 agent-authored spec replacements against domain intent — work this measurement cannot even in principle perform, because correctness-against-intent is not machine-checkable here. Consumers reading `unresolved_items: 0` as "no review needed" would be misreading the artifact boundary.

`loop_report_components` and `terminal_draft_versions` remain `not_established` — outside this slice's resolution scope, enumerated so consumers know they exist.

### Proof reachability

163/213 input rows carry `proof_attempt_reached`; lowering distribution is unchanged from #1558 (replacement iteration does not affect reachability of the original rows — reported, not hidden).

## The stub-body blind spot — a production-relevant negative finding

The first execution exposed a systematic limitation, preserved in git history rather than hidden: the extraction render path uses trivially-unsatisfying stub bodies (`body: 0;` / zero-valued struct literals). Any replacement spec strong enough to require successful behavior — exactly the corrections vacuity evidence demands — makes the stub fail verification, which aborts before the vacuity mutation analysis runs, yielding `unknown`/`input_not_established` for 23/26 rows. **The production validation path cannot validate the very replacements the loop exists to produce.**

The fix in this slice: atoms may carry an optional `witness_body` — a minimal satisfying implementation whose only purpose is letting the vacuity mutation analysis execute. Solver evidence extraction still covers only the specification (requires-satisfiability, vacuity); body correctness evidence is never extracted, witness or stub alike. Witnesses were added to the fixture **after** the first execution observed the blind spot; the measured specification content (requires/ensures) is unchanged since authoring — the freeze applies to measured content, and the full history is disclosed in the fixture provenance and in git. `TS01-D07` run 3 has no expressible honest witness and stays unmeasurable rather than fabricating one.

A production consequence worth its own investigation: a live draft-replacement loop that strengthens specs in the success direction will hit this same wall unless the validation path gains witness synthesis or spec-only vacuity analysis. That is a real adoption blocker surfaced by this measurement — arguably the most valuable output of the slice.

## Fail-closed verification

- wrong/stale digest pins: measurement refuses before interpretation (`measurement not established`) — exercised live when the fixture digest changed and the run correctly refused until re-registered
- missing/invalid candidates artifacts, path traversal, digest mismatches: resolution fails closed per #1564 semantics, tested in `tests/test_measurement_aggregation.py` (48 tests) and `tests/test_replacement_iteration_measurement.py`
- artifact references carry repo-relative path + sha256; resolution re-hashes bytes, never trusts the path alone

## Fixture authoring disclosure

Each replacement is a minimal correction addressing the specific vacuity evidence: informative bounded requires (32-bit bounds mirroring the benchmark's own convention) plus the success-requiring direction evident in the original one-sided implications. Rounding/business policy is never invented — `TS03-D09` keeps its division-tolerance disjunction because rounding policy is an open domain decision. Per-case rationales are embedded in the fixture. Whether these corrections are *right* is a domain question this measurement does not and cannot answer.

## What this measurement is not

- not evidence about live LLM replacement capability — no model ran
- not evidence that routing-to-review detects false acceptance — strict discriminatory count is zero, and routing-to-review is not detection, rejection, defect proof, correctness, or adoption
- not evidence the strengthened specs are correct against intent — internal consistency only
- not a performance measurement — fixture rows are deterministic; acceptance-rate tuning is explicitly out of scope and the artifacts are report-only, never tuning input

## #1561 remaining items

- live LLM-backed measurement (explicitly separate slice, requires its own pre-registration)
- iteration beyond `single_step` — multi-round iteration semantics unmeasured
- witness synthesis or spec-only vacuity analysis in the production validation path — the blind spot above is currently a structural limitation any live loop will hit
- re-running benchmark buggy/fixed implementations against strengthened specs — the missing link between spec-strengthening and false-acceptance resolution
- reviewer-burden accounting for the replacement drafts themselves (burden transfer is currently invisible in the candidates-artifact metric)

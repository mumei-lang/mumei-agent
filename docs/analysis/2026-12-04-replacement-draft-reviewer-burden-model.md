# Replacement-draft reviewer-burden model — design (#1570)

Measurement/evidence design slice — not a UI, not an approval workflow.
The minimal validator implementing this model is
`agent/replacement_draft_burden.py`; artifact schema
`mumei-agent.replacement-draft-burden/v1`.

## Motivation

#1565 measured v0 candidates 26 → v1 candidates 0 and disclosed it as burden
*transfer*, not elimination: the replacement drafts themselves still require
human review against domain intent. The candidates-count metric cannot
represent that load — it counts validation outcomes, not the structure a
reviewer must read. This model measures the missing half.

## What counts as reviewer load — component vocabulary

Machine-readable, closed vocabulary. Each component is a structural property
of the draft that a human reviewer must read and judge against domain intent:

| component | load unit | rationale |
|---|---|---|
| `clause_diff_review` | one per clause added or removed vs the base spec | every changed clause must be read and judged — added clauses assert new claims, removed clauses drop old ones |
| `rationale_review` | 1 when a rationale is present | a rationale is a claim to *verify*, never to trust — its presence is load; its absence is genuinely zero for this component but visible |
| `unresolved_domain_questions` | one per question | questions the draft itself flags as requiring domain judgment are non-delegable |
| `validation_transitions_review` | 1 per draft with meaningful transition evidence (before/after both non-null) — same semantics as the #1564 aggregation | the reviewer must understand what the replacement changed in validation outcomes |
| `terminal_state_review` | 1 for every state in the closed canonical loop vocabulary (`draft_refinement_loop.py`), classified `semantic_review` vs `operational_followup` — see below | unknown strings are `not_established` — a producer cannot erase load with an unrecognized state |

Textually unchanged clauses contribute zero diff load by construction — a
modified clause appears as a removed+added pair. Semantic renegotiation
without textual change is undetectable at this layer and stated as a limit,
not papered over.

## Digest-bound, resolvable references

Draft-version references are `{path, sha256}` pairs. Resolution requires:
both fields present and well-formed; the path confined to the evidence root;
the file present and readable; the sha256 matching the exact bytes; the
content parseable as a JSON object. Any failure is a resolution failure —
never skipped, never zero. References escaping the evidence root are
rejected. Duplicate references collapse by digest: the same draft bytes are
one unit of load, and the collapse is visible in
`denominator.duplicates_collapsed`.

## Denominator and partial-coverage semantics

- `drafts_total` — every reference row supplied (before dedup)
- `drafts_resolved` — references whose digest binding resolved
- `drafts_unresolved` — visible with per-failure reasons
- per-component coverage: `drafts_established` / `drafts_not_established`
  count only *resolved* drafts — a missing `unresolved_domain_questions`
  field is `not_established` for that component because absent data cannot
  be distinguished from unrecorded questions, while a recorded empty list
  is genuinely zero

Overall status: `established` only when every reference resolves;
`partially_established` when some do; `not_established` when none do — or
when no references are supplied at all. **Empty input is absence of
evidence, never zero burden.**

## Fail-closed record-keeping semantics (parent-review hardened)

- **Recorded empty vs absent field.** A recorded empty clause list is genuine
  zero diff; a missing clause field is `not_established` — absent data is
  never zero diff. Same for rationale: field absence is `not_established`
  (a producer cannot erase load by dropping the field); explicit null/empty
  string is a *recorded* no-rationale statement — genuine zero, and visible
  as informative in itself.
- **Resolution ≠ burden evidence.** Overall status composes both reference
  resolution AND component coverage: `established` requires every reference
  resolved AND every component established on every resolved draft; all-
  component-absent drafts yield `not_established` even when fully resolved.
- **Schema enforcement.** References must carry
  `schema: mumei-agent.replacement-draft/v1` — arbitrary JSON objects are
  not replacement-draft evidence; mismatch or absence fails closed at
  resolution.

## Terminal-state load mapping (closed, canonical)

Vocabulary mirrors `agent/draft_refinement_loop.py` exactly. Every state is
positive load — the question is only which *kind*:

- **semantic_review** — a human must judge spec content against intent:
  `draft_candidate_for_review` (the terminal state IS the review burden this
  model exists to measure), `human_decision_required`, `no_progress` (why no
  progress was possible must be investigated against intent)
- **operational_followup** — no spec-content judgment, but a human must act
  on process evidence: `solver_limitation`, `input_not_established`,
  `loop_bound_exhausted`. Design decision: counted as load but classified
  separately so operational states never impersonate semantic review load

Unknown strings are `not_established`, never zero. References deduplicate
order-independently: grouped by digest, any one resolvable reference per
digest counts the draft as resolved — order cannot manufacture failures.

## What burden never means

Embedded in every artifact as `ceiling`: burden measures structural
reading-and-judgment load only. It never means approval, correctness,
adequacy, defect detection, or semantic equivalence, and a low burden never
licenses skipping review. The same burden number with different content is
different difficulty — these numbers are not a proxy for review time.

## Integration plan — existing consumers unbroken

The #1564 reviewer-burden resolution in
`scripts/aggregate_replacement_measurement.py` (`resolve_reviewer_burden`)
aggregates *validation-transition* burden over measurement rows. This model
is additive, not a replacement:

1. **No changes to existing aggregation semantics.** `resolve_reviewer_burden`
   keeps its exact component names and status behavior; current consumers
   (`measurement_report.json` shape) are untouched.
2. **Composition order.** The existing aggregation measures burden of the
   *process evidence* (transitions, candidate artifacts); this model measures
   burden of the *draft content*. A consuming report would place them as
   sibling sections — `process_burden` (existing) and `draft_content_burden`
   (this model) — never summed into one number, because they measure
   different things and summing would launder the distinction.
3. **Shared vocabulary.** `validation_transitions_review` is deliberately
   the same component name with the same before/after-non-null semantics in
   both, so a future consumer can verify consistency rather than reconcile
   divergent definitions.
4. **Wiring is future work.** This slice ships the model and validator only;
   no measurement pipeline consumes it yet. Integration into
   `run_replacement_fixture_measurement.py` requires: replacement drafts
   persisted as digest-bound `replacement-draft/v1` artifacts, references
   threaded into measurement rows, and a pre-registered statement of what
   the burden numbers will be used for — never a silent semantic addition.

## Residual limits — honest

- Load counts structure, not difficulty: a one-clause diff can be trivial or
  domain-critical; the model cannot tell.
- Rationale quality is invisible — presence is load, but a misleading
  rationale costs *more* reviewer effort than an honest one, and nothing
  here measures that.
- `unresolved_domain_questions` depends on producer honesty: a draft that
  never records questions shows `not_established` (visible) rather than
  zero — but nothing forces producers to record them.
- Diff detection is textual: semantically renegotiated but textually
  unchanged clauses are invisible to this layer.

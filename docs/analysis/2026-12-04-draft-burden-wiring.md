# Replacement-draft reviewer-burden wiring (#1585) — implementation reality

Implements the narrowest wiring of the #1570 burden model into the
measurement pipeline. Additive evidence emission only — no pipeline
behavior change.

## Implementation reality vs design

- **Draft persistence**: validated replacement bytes are written as
  `replacement-draft/v1` artifacts under `replacement-drafts/`, one per
  (case id, run), digest-bound. Rows carry additive
  `replacement_draft_ref` — existing consumers unaffected (regression-tested)
- **Burden section**: aggregation emits `draft_content_burden` as a sibling
  to the process-evidence `reviewer_burden` — never summed (pinned in a
  `never_summed_note` machine-readable field)
- **Honest deviations recorded**:
  - the measurement harness does not know the base spec, so
    `base_requires`/`base_ensures` are absent from harness-persisted
    drafts — `clause_diff_review` is `not_established` for harness runs,
    never fabricated zero. Drafts authored with base clauses (e.g. loop
    output) resolve fully
  - `terminal_state` is not carried into harness drafts — same honest
    not_established
- **Zero vs not_established preserved**: missing refs, missing artifacts,
  digest mismatch, duplicates, partial coverage all surface exactly per
  the #1570 semantics — resolution failures are never zero, empty input
  is absence of evidence

## Deterministic fixture run

`tests/test_replacement_draft_burden_wiring.py` runs the measurement CLI
against a deterministic fixture backend (no network, no solver) and
aggregates: refs digest-verify on disk, sibling burden computes with
honest not_established components, negative paths (missing root/artifact/
digest mismatch/duplicates) fail closed.

## What this is not

Not approval, correctness, adequacy, defect detection, or semantic
equivalence evidence. The burden ceiling travels inside every artifact.

# Diagnostics compression: encoding-gap separation and underspecified volume

Date: 2026-11-29
Scope: implementation design record for the additive diagnostics compression
projections in the same PR — Wave 1 follow-up of
`2026-11-29-intent-fidelity-inventory.md`.

## Constraint analysis: why rows stay in `findings`

Encoding-gap findings already carry `category="model_limitation"` and
`triage_bucket="model_limitation"` on every row; what they lack is an
aggregate surface. Physically removing the rows from `findings` was rejected:

- baselines key on finding fingerprints, so removing rows orphans baseline
  entries consumers already adopted (breaking);
- SARIF upload and artifact consumers count rows, so a silent drop would be a
  behavior change invisible to version pinning.

The implemented separation is therefore a **derived additive projection**,
`finding_summary`:

```
{schema, total, actionable, non_actionable, by_bucket: {...}}
```

`actionable` = `code_review` + `spec_review` rows (evidence the consumer can
act on in their code or its documented intent). `model_limitation` rows are
evidence about the audit tooling's encoding coverage and `operational` rows
about the run itself; both count as `non_actionable`. Rows and fingerprints
are unchanged — verified byte-identical on the payment fixture before/after.

Consumers can now gate CI on `finding_summary.actionable` instead of raw
finding totals, which is the operationally meaningful count. In the urllib3
Wave 1 measurement, 20 of 21 spec-area rows were encoding gaps, so the
actionable count collapses the triage surface by ~95% there.

## Underspecified volume compression

Measured volume (Wave 1): packaging 734 / requests 358 / click 633 /
urllib3 641 / dateutil 416 underspecified subjects. Per-row triage is
impractical at that scale.

Implemented compression, all additive or display-only (no fingerprint/exit
impact — `next_steps` rows are a human-review surface and are not
fingerprinted):

1. **Display cap**: the per-file human-review row lists at most 10 subjects
   with an overflow suffix; the full list moves to the step's additive
   machine-readable `subjects` key with `subject_count`. Directory-level
   aggregation now prefers the structured count, so totals stay exact even
   when display is capped.
2. **Public-API priority**: subjects are ordered public-first
   (non-underscore-prefixed) within the row, so the visible head of the list
   is the intent a module consumer relies on; private-helper ambiguity sorts
   behind it. Ordering inside each tier is declaration order (stable).

Not implemented (out of scope, needs more evidence): per-subject hot-path
scoring beyond the public/private split — call-frequency data is not
available to the audit pipeline, and fabricating a proxy would violate the
no-guessing design principle.

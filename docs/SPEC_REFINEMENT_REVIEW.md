# Specification refinement review artifact

`mumei-agent.spec-refinement-review/v1` records specification refinement
decisions as review evidence: before/after linkage, rationale, impacted
clauses, evidence references and explicit approval state, derived by
diffing two `mumei-agent.requirement-traceability/v1` revisions.

## Trust boundary

This is **review/refinement evidence, not business-domain adequacy
proof** — and artifact creation is never approval. Entries default to
`unreviewed`; only a human decision recorded with an actor moves an
entry to `human_reviewed` (or `rejected`).

## What it records

Per requirement id: `change_type` (`added`/`dropped`/`modified`/
`unchanged`), before/after snapshots (status + sorted clause linkage),
`impacted_clauses` with direction, a `weakening` flag when coverage is
lost (fewer links, loss of `formalized` status, or changed clause text),
optional `rationale`/`evidence_refs`, and approval state. When validation
artifacts are supplied, the artifact additively records
`validation_transitions`: per-atom and per-check status movement between the
two `mumei-agent.spec-validation/v1` revisions.

## Fail-closed rules

- entries must cover exactly the union of before/after requirement ids —
  a missing id means validation fails, so **silent requirement dropping
  is not representable** as a valid refinement
- `dropped` and `weakening` entries require an explicit rationale —
  **silent clause weakening is not representable**
- snapshots must match the actual before/after artifacts exactly — a
  **linkage typo or fabricated claim is inconsistent input**, not a
  valid refinement
- reviewer inputs (rationales/approvals/evidence refs) referencing
  unknown ids are an error, so a reviewer typo never attaches to nothing
- `human_reviewed`/`rejected` approval requires an actor
- validation improvement never carries or implies approval; malformed or
  missing validation input degrades only the validation comparison to
  explicit `not_established`, leaving traceability refinement evidence intact

## Usage (report-only)

```bash
python -m agent refine-review \
  --before traceability-r1.json --after traceability-r2.json \
  --output refinement-review.json \
  [--rationales rationales.json] [--approvals approvals.json] \
  [--before-validation spec-validation-r1.json] \
  [--after-validation spec-validation-r2.json]
```

The CLI validates the artifact against both inputs before writing and
never modifies the input artifacts, the spec, or any proof verdict.

## Validation transitions

Validation comparison classifications include `contradiction_fixed`,
`contradiction_introduced`, `warning_resolved`, `warning_introduced`,
`checkability_gained`, `checkability_lost`, `atom_added`, `atom_removed`,
`contradiction_no_longer_observed`, `unchanged`, `status_changed`,
`malformed_check_status`, and `no_positive_evidence_unchanged`. `unknown` and `not_checkable` remain
distinct inputs; movement away from them is only checkability gain, never
approval. Movement toward them is checkability loss, never improvement.
An `invalid` to `valid` transition is internal contradiction-resolution
evidence only — it does not establish business adequacy or that the
specification says the right thing.

## Failure-classification linkage (additive, optional)

When the discovery pipeline emits refinement evidence alongside failure classification (#1525), the refinement artifact carries an additive optional `failure_classification_evidence` block binding the exact artifact bytes by path + sha256 for both the `before` and `after` revisions. Exact-bytes digest is the binding because the artifact is machine-generated and byte-stable; canonical-content digesting would add a parse trust step without strengthening the binding.

Absence is backward-compatible and never weakens validation transition semantics. A missing, unreadable, malformed, or wrong-schema classification artifact degrades only that linkage entry to `not_established` with an explicit reason — never invalidating unrelated validation/refinement evidence. The linkage never implies approval, business adequacy, implementation correctness, or host semantic equivalence.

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
optional `rationale`/`evidence_refs`, and approval state.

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

## Usage (report-only)

```bash
python -m agent refine-review \
  --before traceability-r1.json --after traceability-r2.json \
  --output refinement-review.json \
  [--rationales rationales.json] [--approvals approvals.json]
```

The CLI validates the artifact against both inputs before writing and
never modifies the input artifacts, the spec, or any proof verdict.

# Mutation-survivor structured capture (2026-12-06)

## Scope

This note records the mutation-survivor structured-field capture added to the
additive audit projection. It is not a correctness, adequacy, proof, approval,
or specification-rewrite claim.

## Implemented behavior

Solver vacuity diagnostics expose mutation evidence only inside strings of the
form `surviving mutants [...]; tested N, killed M, unanalyzable U`. The audit
finalizer now performs exact-shape parsing of those strings into the additive
`AuditResult.mutation_evidence` field with schema
`mumei-agent.mutation-evidence/v0`:

- tested/killed/unanalyzable counts;
- survivor token, operator, before/after text and numeric mutation site;
- `unparsed_survivor_tokens` for operator spellings outside the narrow token
  grammar;
- an explicit interpretation ceiling.

When a `spec_refinement_candidate` row is derived from the same vacuity
message, the matching parsed payload is attached as additive
`mutation_evidence` on that row. The structured payload is intentionally not
part of the stable fingerprint inputs, so machine-readable capture does not
re-open consumer baselines for the same text finding.

## Boundary

The parser does not infer mutation semantics. `before`/`after` remain solver
token text, not typed values. Unparseable vacuity text still emits the existing
spec-health and refinement-candidate rows but no structured mutation payload.
The original `spec_health_issues` entry is never erased or rewritten.

Absent mutation evidence is omitted from JSON output to preserve byte-level
compatibility for audits without parseable mutation diagnostics.

## Negative controls and unreachable cases

Tests cover:

1. multiple survivor operators and negative literal text;
2. `none` survivor lists;
3. unparseable operator tokens retained in `unparsed_survivor_tokens`;
4. vacuity text without the exact solver count shape producing no structured
   payload while retaining the refinement candidate;
5. the structured payload passing audit-tier validation;
6. original spec-health findings and counts remaining visible;
7. absence of the top-level key in JSON when no mutation evidence exists.

Cases intentionally not reached by this slice:

- mutation semantics beyond the solver token grammar;
- mapping mutation operators to specification rewrite operations;
- proof that a survivor means the specification is wrong;
- correlation to implementation correctness;
- directory-level deduplication or aggregation beyond per-file artifacts.

## Five-pass self-review record

Five separate reviews were performed before opening the PR:

1. parser exactness: malformed text cannot manufacture counts; unknown tokens
   remain explicit in `unparsed_survivor_tokens`;
2. evidence boundary: messages state solver-only postcondition discrimination
   and never implementation correctness/spec adequacy;
3. consumer compatibility: tier validation accepts the additive payload and
   JSON omits the absent optional key;
4. baseline stability: structured evidence is outside fingerprint inputs and
   original text findings remain unchanged;
5. regression coverage: focused mutation tests and existing refinement/tier
   tests pass locally.

The authoritative gate remains CI plus Devin Review.

# Intent traceability schema `mumei-agent.intent-traceability/v0` — analysis

Scope slice of mumei-agent#1608: schema + fail-closed validator only. No
extraction pipeline, no LLM interpretation, no acceptance target.

## What the schema establishes

The artifact connects `atomic requirement -> specification clause ->
validation evidence -> implementation/verification evidence -> unformalized
remainder` as **linkage bookkeeping**: every row carries exactly one terminal
disposition (`formalized`/`unformalized`/`rejected`), provenance
(source reference, extraction class, optional explicit human approval), and
clause links that resolve only through declared clause ids. The validator
establishes, for one document, that these shapes are internally consistent:
ids unique, links resolvable, dispositions in vocabulary, approval channels
explicit, validation evidence classes recorded separately and honestly.

## What it does not establish — ever

- **Correctness, adequacy, approval, semantic equivalence.** Traceability is
  bookkeeping. A valid document means the linkage claims are well-formed,
  not that they are true. The validator never executes or re-verifies the
  referenced evidence; `established` statuses are producer-supplied claims
  with mandatory inspectable references, not facts the validator confirms.
- **Adequacy is never mathematically established by the artifact itself.**
  An adequacy entry with `artifact_internal_check` basis and `established`
  status is a validation problem; adequacy may only reference external
  evidence or human/domain approval.
- **Human approval is explicit and externally referenceable, or absent.**
  Absence is never approval. Approval-shaped keys outside
  `provenance.human_approval` (e.g. `approved`, `signoff`, `lgtm` at any
  level) are hidden approval channels and fail closed. No natural-language
  text is ever interpreted as approval.
- **Empty coverage is `not_established`, never zero coverage read as
  success.** An empty or missing requirements list yields explicit
  `not_established` in the summary.
- **Unformalized remainder stays visible.** A row dispositioned
  `unformalized` must carry a non-empty `unformalized_remainder`; the
  validation summary lists unformalized ids explicitly so partial
  formalization can never read as total coverage.

## Fail-closed decisions worth noting

- Exact-key shapes at every level: unknown keys are problems, and
  approval-shaped unknown keys are double-signaled because they represent
  the highest-risk laundering channel.
- `formalized` requires at least one clause link, and formalization resting
  on dangling links is a distinct, louder problem.
- Unknown enum values everywhere (disposition, extraction class, evidence
  status/basis) reject rather than degrade.
- The validator never raises on malformed input; the worst input produces a
  problem list, not an exception.

## Known limitations (honest boundaries)

- The validator cannot tell whether a referenced external evidence string
  points at anything real — references are opaque inspectable strings, and
  their resolution is future consumer work, deliberately out of scope here.
- `implementation_evidence` is shape-checked only as an object; its internal
  semantics are lane-specific and intentionally unpinned in v0.
- A fully consistent fabricated document passes validation. This schema
  makes fabrication *inspectable* (every claim carries a reference), never
  impossible — consumer-side independent re-derivation, of the kind the
  consumer-pilot performs, remains necessary.

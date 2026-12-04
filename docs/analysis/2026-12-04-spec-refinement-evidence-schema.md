# Specification refinement evidence schema `mumei-agent.spec-refinement/v0` — analysis

Scope slice of mumei-agent#1611: schema + fail-closed validator for ONE
refinement transition. No automatic proposal generation, no LLM approval
interpretation, no acceptance target.

## What the schema establishes

For one transition it binds exactly one prior and one revised specification
(id or digest), a pinned machine-readable trigger classification
(counterexample, contradiction, vacuity, missing assumption, reachability,
solver limitation, external evidence, not_established, other), a pinned
disposition (strengthening, weakening, narrowing, broadening, clarification,
correction, mixed, unknown), rationale, evidence references, impact entries
and an optional explicit approval. Validation establishes **shape honesty**:
bindings present and non-identical, enums in vocabulary, ids unambiguous,
evidence references non-dangling, approval externally referenceable when
claimed.

## What it does not establish — ever

- **The refinement is not correct, adequate, or approved because the
  artifact validates.** Validation is shape-checking of producer-supplied
  claims. References are opaque inspectable strings; the validator never
  resolves or re-executes them.
- **No silent weakening, but weakening is not forbidden.** `weakening` is a
  legal declared disposition — what the schema forbids is *invisibility*.
  The validation summary carries machine-readable `weakening_declared` and
  `unapproved_weakening` flags plus the explicit list of
  `weakened_impact_targets`, so a consumer can enforce its own policy.
  Absence of approval is never approval; a rejected approval still counts
  as unapproved for the visibility flag.
- **Empty coverage is `not_established`, never zero.** Empty or missing
  evidence/impact lists yield explicit `not_established` coverage fields.
- **The boundary field is documentation text, never a payload channel.**
  `boundary` must be a non-empty string; object-shaped boundaries are
  rejected outright rather than scanned, because a free-form object position
  would be an ever-expanding attack surface.
- **Weakening visibility is derived, not declared.** The summary flags come
  from BOTH the disposition AND impact effects — a `clarification`
  disposition over weakened targets is still visible weakening.
- **Approval channels are closed at any depth.** Free-form payloads and
  detail fields (evidence payload, trigger detail, impact detail) are
  recursively scanned for approval-shaped keys; hits and even scan-depth
  overflow are validation problems, never silent.

## Fail-closed decisions worth noting

- Identical prior/revised bindings are rejected: a no-op binding is not a
  refinement transition.
- Duplicate impact entries for one target are ambiguous — contradictory or
  repeated effects never validate. Target identity is kind-qualified
  (`requirement:R1` and `clause:R1` are distinct).
- Duplicate evidence ids, dangling (empty) references, unknown enums
  everywhere fail closed.
- The validator never raises on malformed input, including mixed-type keys.

## Known limitations (honest boundaries)

- Impact targets are opaque ids — this slice does not cross-check them
  against an intent-traceability document; that linkage is future
  integration work and is deliberately out of scope here.
- `mixed`/`unknown` dispositions are honest admissions of unclassified
  change; they are valid shapes but a consumer should treat them as
  requiring human review, which the schema cannot enforce.
- A fully consistent fabricated refinement passes validation. The schema
  makes specification evolution inspectable, never correct — consumer-side
  independent re-derivation remains necessary.

## approval external_reference shape validation

`approval.external_reference` must be URI-shaped: `http`/`https` require a
non-empty netloc, custom schemes require `scheme:` plus a non-empty path
(e.g. `review:gh/99`). Scheme character rules and whitespace fail closed.
This validates **shape only** — an offline validator can never prove the
reference exists or resolves; re-fetching and verifying the external
reference remains the consumer's responsibility.

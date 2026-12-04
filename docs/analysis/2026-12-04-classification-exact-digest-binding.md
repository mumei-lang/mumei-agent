# Exact digest binding of failure-classification evidence in spec-refinement export (#1625)

Date: 2026-12-04. Scope: evidence plumbing only — never approval, correctness,
adequacy, implementation approval, defect proof, or semantic equivalence.

## Binding model

`spec-refinement-review/v1` artifacts pin failure-classification evidence in
the real linkage shape `failure_classification_evidence.before/after`, where
each side is `{status: "linked", path, sha256}` (or an honest
`not_established` entry). The linkage block binds digests only and never
embeds content.

`derive_transition_candidate` now accepts `classification_blobs`: the exact
bytes of classification artifacts as the producer persisted them. A blob may
narrow trigger classification only when all three hold:

1. its exact sha256 matches a digest pinned in the review linkage
   (`before` or `after`) — byte/exact-digest semantics, never canonicalized
   or re-serialized comparison;
2. it parses as JSON;
3. the parsed artifact passes `validate_classification_artifact` —
   malformed input never narrows anything.

The emitted transition record carries the exact digest of every bound
artifact as `evidence` entries `failure-classification:before` /
`failure-classification:after` with `sha256:<digest>` references, so a
consumer can independently re-fetch and re-verify the exact bytes the
derivation consumed.

## Failure/degradation semantics (fail-closed, never fabricated)

- pinned linkage but no matching bytes supplied → trigger degrades to
  `not_established` with an explicit detail; the narrowing is never emitted
  as if bound;
- digest-mismatched or unpinned blobs → excluded, recorded in the trigger
  detail, never silent;
- malformed JSON or schema-invalid artifacts → excluded even when
  digest-pinned (a pin over malformed bytes is evidence of nothing usable);
- the legacy flat linkage shape (`{status, sha256}` at the top level) is not
  the real shape and is never consumed;
- solver-limitation-only behavior, no-evidence behavior, and all report-only
  boundaries are unchanged.

## Remaining producer/consumer verification boundary

The export verifies exact-byte binding and schema validity offline. It does
not and cannot verify that the pinned classification artifact's content is
true of the world — that remains the consumer's re-check responsibility,
exactly as with traceability digest pins. Internal review state never becomes
approval; no LLM interpretation is involved anywhere in the chain.

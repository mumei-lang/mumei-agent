# Export-side classification evidence binding model (2026-12-04, #1625)

## The gap closed

Two binding gaps existed between review linkage and transition export:

1. the emitted evidence block read a top-level `status`/`sha256` shape that
   the real `spec-refinement-review/v1` linkage never uses — the actual shape
   is `failure_classification_evidence.before/after` entries — so correctly
   linked evidence never appeared in transition records;
2. `_derive_trigger` consumed caller-supplied parsed artifacts without
   validating them or binding them to the digest-linked bytes, so a malformed
   or mismatched artifact could narrow the trigger while the record carried
   no independently inspectable exact reference.

## The binding model

A classification artifact may narrow trigger derivation only when all hold:

- the caller supplies the **exact artifact bytes** — the export digests them
  internally, so the binding can never diverge from what is consumed
  (parsed-but-unverifiable objects never narrow);
- the bytes parse as `mumei-agent.failure-classification/v1` and validate
  clean under `validate_classification_artifact` — structurally invalid
  artifacts never narrow, even when exactly digest-bound;
- the exact sha256 matches a well-formed `linked` entry in the review's
  `failure_classification_evidence.before/after` linkage — either side binds.

Emitted transition evidence carries one entry per linked side
(`failure-classification-before` / `failure-classification-after`) with the
exact `sha256:` reference. Malformed linkage digests never propagate.

Degradation is explicit, never silent: supplied-but-unbindable evidence
produces a `not_established` trigger whose detail names the binding failure.
Solver-limitation-only runs remain non-transitioning; contradiction still
dominates vacuity; all report-only boundaries are unchanged.

## The remaining producer/consumer verification boundary

This binding proves only that the export consumed the same bytes the review
linked — internal consistency. It does **not** prove:

- that the linked artifact's content is true (a consistent fabrication is
  indistinguishable — the producer side is a trust root);
- that the classification itself is correct, adequate, or approving of
  anything — classification is report-only taxonomy evidence;
- that the transition says the right thing — the record is shape-honest
  bookkeeping, never approval, correctness, adequacy, defect proof, or
  semantic equivalence.

Consumers must verify the digest chain independently: review linkage digest
→ classification artifact bytes → validation of that artifact. The export
makes that verification possible; it cannot perform it for them.

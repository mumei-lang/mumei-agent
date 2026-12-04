# Spec-only escape evidence → classification/trigger chain integration (2026-12-04, #1622)

## What is established

- failure-classification inputs can now reference digest-pinned
  `mumei-agent.spec-escape-analysis/v1` or `mumei-agent.replacement-escape-evidence/v2`
  artifacts (`--escape-evidence` on the CLI, `escape_evidence`/`escape_ref` on
  `classify_outcome`/`build_classification_artifact`)
- an exact atom-bound `escape_detected` outcome for a cataloged class is
  machine-checkable `vacuity_or_weakness_evidence` for
  `weak_or_vacuous_specification`, with the catalog/class binding preserved in
  the evidence ref (`escape_classes`)
- consumers distinguish evidence kinds explicitly: `spec_only_escape` vs
  `body_relative_solver_vacuity` on the evidence ref
- trigger derivation maps machine-checkable `weak_or_vacuous_specification`
  classifications (with the exact evidence ref kind) to the pinned `vacuity`
  trigger class — emitted records remain shape-honest bookkeeping, never
  approval, correctness, adequacy, or semantic equivalence
- contradictions still dominate vacuity when both are present;
  solver-limitation-only evidence still emits no transition

## Fail-closed boundaries (all test-covered)

- malformed/wrong-schema escape artifacts never classify
- atom mismatch never classifies another atom; duplicate conflicting entries
  are ambiguous and fail closed
- `no_cataloged_escape_detected` is absence-of-detection only — never
  strength, non-vacuity, correctness, or approval, and never upgrades anything
- `not_established` never becomes defect or trigger evidence
- verifier operational failure stays operational, never semantic
- the forbidden strength token is rejected both in escape inputs and in
  classification artifact output validation
- internal review states are never upgraded to approval

## What remains not established

- no automatic specification edit, adoption, or CI gate change — this slice is
  report-only plumbing
- absence of cataloged escape is never proof of absence: uncataloged escape
  shapes are indistinguishable from strength
- the escape catalog itself is unchanged; witness synthesis is not implemented
- whether any refinement is correct, adequate, or semantically faithful is
  never established by this chain

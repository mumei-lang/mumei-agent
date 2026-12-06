# Spec refinement candidate emitter wiring (2026-12-06)

## Scope

This note records the production emitter boundary for `spec_refinement_candidate` finding rows. It does not claim proof, approval, correctness, adequacy, or automatic spec rewrite capability.

## Implemented wiring

`build_file_findings` now emits additive rows in the existing findings projection when candidate evidence is already present in fixed audit keys:

- vacuity / near-vacuity / surviving-mutant spec-health messages produce `resolve_vacuity` candidates with `verification_basis=refinement-vacuity`
- structured counterexample values produce `human_decision_required` candidates with `verification_basis=refinement-counterexample`, deduplicated by function

Both row types are `severity=info`, `evidence_tier=spec_refinement_candidate`, and explicitly say they are unreviewed proposals, never proof. They do not erase or rewrite the underlying defect/spec rows.

## Why these sources only

Vacuity signals are direct evidence that measured postcondition discrimination is weak. Counterexamples are valid refinement-review triggers, but they do not distinguish implementation defect from specification defect; therefore they can only produce `human_decision_required` candidates.

Mutation-survivor category evidence is not currently present as a structured field on `AuditResult`. The emitter does not infer it from free text beyond the existing vacuity/surviving-mutant spec-health signals. Adding a structured mutation-evidence field is future work, not hidden string scraping.

## Production consumer path assessment

`agent.audit_tier_validation.validate_report` remains a library/test-boundary validator rather than a dedicated production CLI in this PR. Wiring a CLI is mechanically straightforward, but it is a separate output-surface decision: command name, input contract for single-file versus directory audits, exit-code semantics, and generated CLI reference documentation all need review. This PR instead closes the producer-side gap and extends the producer/consumer contract tests so the newly emitted rows pass the existing fail-closed validator.

## Boundary

A `spec_refinement_candidate` row means only that reviewable evidence exists. It is never proof that the spec is wrong, never proof that the implementation is correct, and never approval to rewrite the spec.

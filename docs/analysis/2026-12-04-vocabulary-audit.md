# Vocabulary audit: validation/replacement/refinement/measurement artifacts

Date: 2026-12-04. Audit slice of mumei-agent#1576. Machine-checked inventory: `scripts/audit_vocabulary.py` (CI-runnable, exit nonzero on forbidden findings); regression pins: `tests/test_vocabulary_audit.py`.

## Audit question

Schema names outlive documentation. Can any vocabulary in validation, replacement, refinement, measurement, or consumer-facing artifacts be read by a consumer as strength, correctness, adequacy, approval, detection, or semantic equivalence evidence? In particular: is `non_vacuous` or bare `vacuity` ever used as a positive verdict, including in the escape and witness-sensitivity artifacts added in #1577/#1579?

## Machine-checked inventory

Scanned **253 modules recursively** under `agent/**/*.py` — including nested artifact-producing modules (`agent/strategies/` etc., 63 modules a non-recursive scan would miss) — and 111 produced artifacts under `artifacts/` (schemas: `spec-validation/v1` ×52, `spec-refinement-candidates/v1` ×52, replacement-iteration measurement config/report/rows/fixture/provenance ×5, regeneration provenance ×1). The audit script's scope is machine-declared in the inventory itself (`scan_scope` field), so a future regression to non-recursive scanning is visible in the machine output.

Guarded-token inventory is classification-backed, not prose-asserted: every exact-quoted occurrence of `valid`/`vacuity`/`sensitivity`/`candidate`/`resolution`/`correct`/`review`/`adoption`/`approved`/`adequacy`/`vacuous`/`verified`/`detection`/`sound` in source is classified by an exact normalized-line reviewed allowlist into `internal_consistency_status`, `operational_verifier_verdict`, `operational_validity_check`, `prohibition_scan_token`, `approval_state_machine`, `evidence_data_key`, `check_name_key`, `control_or_mutation_context`, `explicit_not_checkable_block`, `operational_profile_resolution`, `review_state_machine`, `extraction_heuristic_keyword`, or `negated_or_ceiling`. **Any occurrence with no exact allowlist entry is `ambiguous` and fails the audit** — extending coverage requires a human review writing the line's classification into the allowlist explicitly, which is the machine-checked form of the manual review. Artifact-side, the exact-token histogram is machine-inventoried: `value:valid` ×337 (per-check internal-consistency statuses in validation artifacts), `key:valid` ×52 (`summary.valid` counts), `key:adequacy` ×52 (the explicit not_checkable blocks), and zero exact-value occurrences of `correct`, `sensitivity`, `candidate`, `approval`, `resolution`, `adoption`, `sound`, or `detection` in any produced artifact. Composite canonical labels (`is_correct_behavior` etc.) are pinned measurement vocabulary covered by the doc-level review in finding 4 — they are not exact-token positions and are never renamed.

### Findings

1. **`non_vacuous` never appears as a verdict value anywhere** — in source it occurs only inside visibly-negated prohibition statements (4 allowlisted mentions: the module docstrings and vocabulary pins of `spec_escape_analysis.py` and `witness_sensitivity.py`, which state the ceiling *by naming the forbidden token*). In produced artifacts: zero occurrences, value position or otherwise. The strongest positive vacuity-adjacent vocabulary in use is `no_cataloged_escape_detected`, exactly as #1566/#1571 required.

2. **Escape and witness-sensitivity artifacts carry machine-readable ceilings** — `spec_escape_analysis` emits a `ceiling` field ("internal-consistency evidence about the specification…") and `witness_sensitivity` emits `interpretation_ceiling` plus the vocabulary pin `mutation_sensitivity_around_witness — never bare vacuity or non_vacuous`. Bare `vacuity` as a positive verdict does not occur; `vacuity` appears only as a check name (`postcondition_vacuity`) whose negative finding is the absence signal, never a strength claim.

3. **One correction applied: spec-validation artifacts lacked a top-level machine-readable interpretation ceiling.** The artifact carried the ceiling only inside `adequacy.reason` prose, while `summary.valid` counts and per-check `valid` statuses sat in verdict-adjacent positions with no machine-readable guard. A consumer diffing `summary: {valid: N}` could read internal-consistency checks as validation verdicts. Correction (additive, no semantic behavior change): artifacts now emit `interpretation_ceiling` at top level, and `validate_spec_validation_artifact` requires it fail-closed — a weakened or absent ceiling is a structural validation problem.

4. **Guarded vocabulary inspected and found honest in context**: `valid` (per-check internal-consistency status; the draft-refinement loop pairs it verbatim with "internal consistency is not intent fidelity, correctness, or adequacy"), `correct_behavior`/`is_correct_behavior` (canonical benchmark-shape measurement labels — renamed nowhere, per the standing rule that canonical vocabulary is never unilaterally renamed), `candidate` (always review-required, approval state `unreviewed`/`human_reviewed` — never affirmative without human state), `resolution`/`resolved` (proofcert resolution of imports — operational, not spec resolution), `complete` (stdout completeness in verification attempts — operational), `detection` (only in negated ceiling contexts), `approval` (refinement/traceability artifacts carry explicit state machines, never bare affirmative), `adequacy` (always explicit `not_checkable`).

## Compatibility notes

- `interpretation_ceiling` is an **additive** field on `mumei-agent.spec-validation/v1` artifacts. Existing consumers parsing artifacts as data are unaffected; consumers strictly validating unexpected keys do not exist in-repo (the validator is tolerant-additive by design).
- **Frozen pre-ceiling artifacts are never rewritten**: the 52 validation artifacts in `artifacts/replacement_measurement/` were generated before the ceiling field and are digest-chained downstream (consumer-pilot vendoring at producer commit `2fa67daf`). They keep their generation-time schema; the audit inventories them explicitly as `legacy_pre_ceiling_frozen_artifacts` (52) rather than failing or editing them. The ceiling requirement is enforced at generation/validation time for all new artifacts. This is the deliberate compat posture: digest-pinned evidence is immutable, schema enforcement is forward-looking.

## Anti-reintroduction controls

- `scripts/audit_vocabulary.py`: forbidden verdict tokens (`non_vacuous`) fail the audit in any unguarded source occurrence or artifact value position; spec-validation artifacts outside frozen paths missing/weak ceilings fail the audit. Prohibition mentions are allowlisted only when visibly negated.
- `tests/test_vocabulary_audit.py` (23 tests): audit passes on the repository, injection of unguarded tokens fails, validator requires the ceiling, weakened ceiling fails closed, newly generated artifacts carry the ceiling verbatim, frozen legacy artifacts are inventoried never rewritten.

### Exact-context allowlist (fail-closed by construction)

Guarded-token occurrences are classified by an exact normalized-line allowlist
(`REVIEWED_ALLOWLIST` in `scripts/audit_vocabulary.py`, 124 reviewed entries), not by
pattern rules. There is deliberately no regex in the classification path: any new
occurrence of a guarded token — and any edit drifting an existing line — has no exact
key, classifies `ambiguous`, and fails the audit. Comment lines receive no automatic
pass; a comment without an explicit negation marker and without an allowlist entry is
ambiguous like any other line. Visibly negated lines (exact negation markers such as
"never a positive verdict") still classify `negated_or_ceiling` without an entry.
Tautology resistance is proven by negative tests: `claim = "verified"  # proof of
correctness`, a bare positive `"adequacy"` comment, and plain comments asserting that
"valid" means spec correctness all classify `ambiguous` — a token can never self-match
because nothing is matched at all. Coverage extension requires a human review writing
the line's classification into the allowlist explicitly.

## Boundary

This audit covers vocabulary and honesty boundaries only. It establishes nothing about the semantic adequacy of the checks themselves, and no semantic behavior changed: the only code change is the additive ceiling field and its fail-closed validation.

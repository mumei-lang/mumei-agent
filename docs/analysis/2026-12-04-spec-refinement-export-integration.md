# Spec refinement transition export — what the integration can and cannot establish

Date: 2026-12-04. Implements mumei-agent#1614: additive export of
`mumei-agent.spec-refinement/v0` transition candidates from the existing
discovery/refinement machinery.

## What was built

`agent/spec_refinement_export.py` — `derive_transition_candidate` consumes a
`spec-refinement-review/v1` artifact (plus optional traceability artifacts for
digest binding and optional parsed failure-classification artifacts for
trigger derivation) and produces an export outcome envelope
(`mumei-agent.spec-refinement-export/v0`):

- `emitted` — a fully validated spec-refinement/v0 record plus its validation output;
- `not_established` — no record, with explicit machine-readable reasons.

Existing schemas and artifacts (`requirement-traceability/v1`,
`spec-refinement-review/v1`, `spec-refinement-candidates/v1`,
`draft-refinement-loop/v1`) are untouched. The export is purely additive.

## Derivation rules and their honesty boundaries

1. **Bindings.** Prior/revised bindings exist only when explicit
   ids/digests are supplied or traceability content digests can be computed.
   Missing bindings → `not_established`, never fabricated. Identical
   digests or identical artifact ids are caught by the v0 validator and
   publication fails closed.
2. **Trigger.** Derived only from machine-readable failure-classification
   evidence: solver-backed `validation_contradiction` evidence refs map to
   `contradiction`; uniform `solver_limitation` classifications never emit a
   transition at all (checkability evidence never justifies a spec edit);
   anything else present-but-unmapped is `other` with explicit rationale;
   nothing linked is `not_established`. Free text never implies a class.
3. **Disposition.** `mixed`/`unknown` unless machine evidence exactly
   supports a narrower class. The only exact machine signal today is the
   review artifact's per-requirement `weakening` flag: uniform weakening →
   `weakening`; weakening mixed with other directions → `mixed` (never
   masked); undetermined modified entries → no narrowing.
4. **Impact.** Entries are emitted only where machine evidence exactly
   determines an effect: dropped → `removed`, added → `added`,
   weakening-flagged modified → `weakened`. Modified entries without the
   machine weakening flag are **not impact-mapped** — the effect direction
   is honestly undetermined, so impact coverage stays `not_established` or
   partial rather than fabricated.
5. **Approval.** Internal review states (`unreviewed`, reviewer-controlled
   approval metadata without an externally referenceable URI) are never
   upgraded to an approval object. Approval passes through only with a
   URI-shaped external reference (`https:`/`http:` with netloc or custom
   scheme with non-empty path). Shape validation only — external existence
   is the consumer's re-fetch responsibility.
6. **Publication.** Every candidate is validated with
   `validate_spec_refinement` before emission; a record failing validation
   is never published — the outcome degrades to `not_established` with the
   validation problems as reasons.

## What this integration cannot establish

- **Consistent-fabrication limitation**: a fully consistent fabricated
  review artifact (plausible digests, plausible refinements) exports a
  valid-looking record. The export establishes shape honesty of the
  transition record only — never that the refinement actually happened,
  that the digests correspond to real specifications anyone reviewed, or
  that the refinement is correct or adequate. End-to-end authenticity
  requires consumers to re-fetch digest-pinned artifacts.
- **Trigger evidence is thin in practice**: the review artifact's linkage
  blocks bind failure-classification artifacts by digest but never embed
  their content, so trigger derivation needs the caller to supply parsed
  classification artifacts. Without them the trigger is honestly
  `not_established` — which will be the common case.
- **Modified-non-weakening requirements are impact-invisible**: the machine
  cannot distinguish strengthening from clarification without further
  evidence, so those requirements produce no impact entries. Impact
  coverage is partial by construction.
- **`refinement_id` derivation is determinism, not identity semantics**:
  digest-derived ids deduplicate identical inputs but say nothing about
  whether two different runs refining the same artifact are "the same"
  refinement.

## Tests

37 tests in `tests/test_spec_refinement_export.py` covering every negative
test required by #1614 (missing/fabricated bindings, no-op rejection,
internal approval states, weakening visibility, dangling/empty coverage,
unknown enums via validator, malformed inputs never raising) plus positive
paths (fully bound contradiction-triggered emission, solver-limitation
refusal, deterministic ids, input artifacts never mutated).

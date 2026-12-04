# Audit evidence trust tiers — validation boundary and default CI policy

mumei-agent#1600 slice: separates audit evidence into machine-readable trust
tiers and adds the fail-closed consumer validation boundary.

## What existed before

`agent/audit_findings.py` already emitted an additive `evidence_tier` field
per finding (vocabulary: `verified_defect_evidence`, `llm_hypothesis`,
`spec_quality`, `unsupported_extraction`, `environment`,
`spec_refinement_candidate`) and per-tier counts in the finding summary.
That emission was one-directional: nothing validated the metadata, the
default CI/policy behavior was implicit, and absence of evidence was
invisible to consumers.

## What this slice adds

1. **Consumer validation boundary** (`agent/audit_tier_validation.py`):
   every finding row must carry an explicit in-vocabulary tier, a
   verification basis, and the pinned findings schema. Unknown tier,
   missing tier, schema drift, and contradictory tier/basis combinations
   (per the pinned compatibility matrix — e.g. operational noise laundered
   into defect evidence, or solver-backed defect evidence laundered into a
   report-only tier) fail closed. Validation verifies internal consistency
   of metadata only — never defect truth, never approval. A consistent
   producer fabrication passes by design; constraining that is independent
   re-derivation's job, out of scope here.

2. **Machine-readable default CI policy** (`tier_policy` block in the
   finding summary): only `verified_defect_evidence` may fail CI by
   default; hypotheses, spec-quality signals, extraction limitations and
   environment rows are report-only. The validator rejects silent policy
   loosening (hypotheses appearing in default-fail tiers).

3. **Honest absence accounting** (`not_established_files`): files whose
   evidence production was prevented — extraction gaps, timeouts, rate
   limiting, empty inputs — are counted explicitly in the summary. Absence
   of evidence is not_established, never zero coverage.

## What each tier means and does not mean

- `verified_defect_evidence`: deterministic evidence chain — native replay
  of the real code, direct static analysis, or solver-backed evidence from
  a deterministic extraction. It is defect evidence about the audited
  code. It is not a correctness or approval verdict.
- `llm_hypothesis`: solver-confirmed defect in an LLM-influenced model of
  the code. Strong but unverified as evidence about the code itself —
  model fidelity is unverified. Never becomes verified evidence without
  independent verifier-backed proof; never fails CI by default.
- `spec_quality`: weak-spec/intent-alignment signals. Not defects, not
  coverage measurements.
- `unsupported_extraction`: tooling could not represent the input —
  evidence about the tooling, not the code.
- `environment`: operational failures. Nothing was learned about the code.
- `spec_refinement_candidate`: refinement workflow candidates (reserved —
  no current emitter).

## Measurement consequences

Consumers that previously treated all findings uniformly can now separate
verified defect evidence from hypotheses without re-implementing
classification. Recall measurement of hypotheses remains possible behind
explicit reporting — the tier field is not part of the fingerprint, so
reclassification never re-opens triage state, and acceptance-rate chasing
is structurally unrewarded because tiers classify evidence machinery, not
severity or desirability.

## Boundaries

No existing finding content changes; rows and fingerprints are unchanged.
Validation never judges whether a finding is true — only whether the tier
metadata is internally consistent.

## Producer/consumer matrix alignment follow-up

The initial validation matrix named the conceptual `spec-health` basis but
omitted the producer's emitted `z3-spec-health` basis, so valid spec-quality
rows failed closed as contradictory metadata. The matrix now pins the legacy
conceptual basis and the emitted solver-backed spec-health basis under
`spec_quality` only, and no longer accepts raw `z3` defect-evidence basis as
spec quality. Solver-backed spec diagnostics must carry the explicit
`z3-spec-health` basis. This does not promote spec diagnostics into defect
evidence and is covered by producer/consumer round-trip tests plus
deterministic validation-output coverage.

The same round-trip review exposed one producer inconsistency in the other
direction: explicit `mumei verify failed to start` violation rows tiered as
`environment` while their basis fell through to `deterministic-static-analysis`.
They now carry `verification_basis="operational"`. That corrects metadata for
an operational row which previously could not validate; it is not a verdict or
exit-policy change. Because `verification_basis` participates in the legacy
fingerprint, this correction can rekey that specific already-misclassified
startup-failure row in a hand-maintained baseline. Normal baseline generation
and suppression semantics are unchanged, and no other finding rows or
fingerprints change.

The audit contract documentation is aligned with the merged tier-aware exit
policy: `legacy` is the explicit pre-tier compatibility mode, while the
default policy keeps hypotheses and diagnostics report-only rather than
default CI failures. That policy documentation is descriptive of the existing
implementation; this follow-up does not expand enforcement or change verdict,
baseline, fingerprint, schema, or exit-code behavior.

# Escape-analysis evidence integration (#1583)

Additive, report-only wiring of spec-only escape analysis (#1573/#1577)
into replacement-draft validation and measurement evidence.

## What the integration does

- When a replacement draft validates through the measurement harness,
  spec-only escape analysis runs over the replacement atoms and is packaged
  as `mumei-agent.replacement-escape-evidence/v1` artifacts — one per case,
  written under `escape-evidence/` and referenced from the measurement
  report with exact-bytes sha256 digest bindings
- Invocation-time inputs are digest-bound: exact draft bytes sha256 +
  length, validation path when present, verifier provenance
  (binary presence honestly recorded, never fabricated)
- Outcome propagation uses only the source vocabulary:
  `escape_detected` / `no_cataloged_escape_detected` / `not_established`.
  `non_vacuous` is structurally forbidden in the artifact — its presence
  anywhere is a validation failure
- Failure separation is explicit per atom: `verifier_operational_failure`,
  `spec_lowering_failure`, `malformed_draft_input`, `genuine_semantic_verdict`,
  `not_applicable_shape` — never conflated. Malformed drafts get their own
  artifact constructor, never a semantic verdict
- Coverage catalog disclosure is verbatim from the source analysis, with
  uncovered-shape honesty: shapes outside the catalog are `not_established`,
  never silently strong

## What it does NOT do

- **No routing, adoption, approval, correctness, defect detection, or
  semantic-equivalence use.** The artifact's interpretation ceiling is
  pinned verbatim inside it; the measurement report's escape section
  carries the same note. Row outcomes are harness-level and never mutated
  by escape evidence (regression-tested)
- No acceptance-rate target, no tuning surface — the module contains no
  threshold or tuning vocabulary (source-scanned)
- Absence of detected escape is never claimed as specification strength:
  uncataloged escape shapes are indistinguishable from strength, by design
- No change to validation verdict semantics anywhere

## Limits, honestly

- Verifier provenance is machine-readable: binary sha256, resolved path,
  and source commit (or honest not_established) — required keys, validated
  fail-closed
- Artifact filenames are (case id, run)-scoped so multi-run cases never
  overwrite each other
- Coverage is two cataloged escape classes (never_success, constant_output)
  over a renderable subset — most real-world shapes are `not_established`
- Verifier operational failure dominates in environments without a trusted
  solver binary; the integration is honest about it rather than silent
- The artifact is evidence for a human reviewer, not a gate: nothing in
  the measurement pipeline consumes it for control flow
- Report refs carry no aggregate outcome: atoms are listed per-atom with
  names — first-atom-only aggregation would misrepresent mixed outcomes
- Source-commit provenance uses a path-layout heuristic (solver repo two
  levels above the binary). On layouts that differ it honestly reports
  not_established, and on coincidental layouts it can misattribute — it is
  reproduction assistance, never a trust root

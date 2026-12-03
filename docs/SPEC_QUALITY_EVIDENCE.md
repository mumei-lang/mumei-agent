# Specification-quality evidence in audit output

`python -m agent audit --spec-quality-evidence-dir <dir>` embeds a
report-only `specification_quality` section (`mumei-agent.spec-quality-evidence/v1`)
in audit JSON output, assessing which specification-process evidence
layers are `established` / `weak` / `unsupported` / `not_established`.

## Consumer interpretation

This is **specification process quality evidence — not business/domain
adequacy evidence and not a proof claim**. It changes nothing: no audit
keys, verdicts, fingerprints, gate order or exit codes. When the option
is not used the key does not appear in output at all (byte-compatible).

Absent evidence is explicit `not_established` — missing input never
looks like success.

## Layer tiers (conservative by design)

- `requirement_traceability`: `unsupported` when no requirement is
  formalized; `weak` when formalized linkage exists but carries no
  independent evidence paths — **an LLM-produced contract linkage alone
  never rises above weak**; `established` only when formalized entries
  reference independent evidence
- `spec_refinement_review`: `weak` while any weakening/dropped entry is
  unreviewed or nothing is human-reviewed; `established` requires
  human-reviewed entries with actors
- `spec_validation` / `contract_fidelity`: not yet produced by the
  pipeline — always `not_established` with the reason recorded, so the
  gap is visible to consumers instead of silent

Point `--spec-quality-evidence-dir` at a `discover-spec --output-dir`
directory: the assessment picks up `traceability.json` and
`refinement-review.json` by their pipeline names.

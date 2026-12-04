# Coverage-limitation rows vs adoption noise — report-only measurement (mumei-agent#1606)

## Pre-registered decision questions (fixed before first evaluation)

- Q1 pattern frequency: raw row counts per corpus file; no threshold, no target.
- Q2 noise explanation: a file counts as "noise-explained" exactly when at least one cataloged
  pattern row makes a previously silent unmodeled region explicitly not_established — never when
  a defect disappears (rows never remove defects).
- Q3 non-interference: defect findings, verdicts and solver evidence must be structurally unchanged
  by rows. The pass condition is a per-file control comparison: the same file validated with the scan
  enabled vs disabled must differ only in `coverage_limitations` — never a cross-file comparison.
- Q4 residual scanner error: false positives/negatives of the scanner itself, assessed by documented
  spot-inspection limits; nothing independently unjustified leaves hypothesis-level.

Committed machine-readable report: `evidence/coverage-noise-measurement.json`
(script: `scripts/measure_coverage_noise_explanation.py`, deterministic on the commit-pinned
`tests/corpora/oss` manifest inputs, sha256 per file).

## Results (pinned corpus, 13 files, explicit denominators)

- Q1 frequency: 12 rows total, all in `python/packaging_utils.py` — dynamic keys 6, EAFP 3,
  negative index/slicing 2, count/maxsplit 1. 0 rows in the other python file and in every
  rust/typescript/go/solidity file.
- Q2 noise explanation: 1 of 13 files (7.7%) has cataloged patterns now explicitly not_established.
  12 of 13 files are pattern-free **or non-Python** — for non-Python files the scanner emits no rows
  because no patterns are cataloged for those languages; that is a coverage limitation of this
  measurement itself, not evidence of pattern absence.
- Q3 non-interference, measured as a real control comparison: each file is validated twice — once
  normally and once with the pattern scan disabled (monkeypatched to emit nothing). For all 13 files,
  the complete `ForeignCodeValidationResult` surface except `coverage_limitations` — every dataclass
  field including verification, proof certificate, lean bridge, source line map, language, issues,
  warnings, errors and verdict, canonicalized via `dataclasses.asdict` plus a json round-trip — is
  identical between treatment and control. Comparison is three-run: treatment (scan on), control
  (scan off), reproducibility (scan on again). Keys diverging between the two scan-on runs are pipeline
  nondeterminism — measured per file and disclosed in the report (`proof_certificate` timestamp on the
  solidity address file), never silently excluded; interference counts only divergence beyond that
  disclosed nondeterminism.
  Limitation: scan interference ON a nondeterministic key is undetectable in principle by this three-run
  comparison — for those keys, non-interference is not measured at all and remains an assumption resting
  on code structure (the scan only writes into coverage_limitations), not on measurement
  (`non_interference_verified: true`, zero diverged keys). Comparing two different files would prove
  nothing, so the control is the same file through the same pipeline with the scan off; the comparison
  is non-vacuous because the treatment run of `packaging_utils.py` carries 12 rows.
- Q4 residual scanner error: not_established beyond spot inspection — the scanner over-approximates
  dynamic subscripts (mapping vs sequence indistinguishable) by design; precision/recall against a
  hand-labeled corpus was not measured and stays not_established rather than claimed.

## What remains not_established

- overlap with live LLM-audit findings — no committed audit outputs exist for these corpus files and
  live audits are out of scope (no network, no paid backend);
- non-Python adoption noise — no cataloged patterns exist for other languages;
- whether corpus pattern frequency generalizes to urllib3/dateutil-scale adoption — this corpus is
  small and deliberately fragile-oriented; generalization is hypothesis-level at best.

## Boundaries

Rows are finite static syntax observations. This measurement never tuned the scanner, never set an
acceptance target, never reclassified a defect, and is not a CI gate. No approval/correctness/adequacy
score exists anywhere in the report.

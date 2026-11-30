# Directory audit granularity analysis: keep worst-of aggregation

Date: 2026-11-30
Question: should directory audit granularity move finer — to per-file or
per-function top-level verdicts — or is the current conservative
aggregation correct? Verdict: **keep the worst-of directory verdict**;
the actionable granularity consumers need already exists one layer down.

## What the current pipeline actually does

The aggregation is a three-layer structure, not a single lossy verdict:

1. **Function level.** Z3 verification runs per function inside each
   file; `function_verification` records per-function outcomes, and
   violation messages carry function names.
2. **File level.** `file_results` keeps every per-file verdict,
   findings rows carry `source_file` and optional `line`, SARIF results
   are file-level, and the `triage` projection groups *files* by verdict
   (`refuted` / `verified` / `unverifiable` causes) with counts.
3. **Directory level.** `verification_status` is worst-of: one refuted
   file refutes the directory; unverifiable dominates verified
   (`_VERDICT_SEVERITY` in `audit_reporting.py`).

Nothing is aggregated away — the directory layer adds a gate, it does
not replace the detail.

## The headline verdict is a gate, not a report

`verification_status` answers exactly one question: *may this change
ship under the audit contract?* For that question worst-of is the only
sound semantics:

- A directory containing one refuted file is not verified — shipping it
  ships refuted code. Any aggregate weaker than worst-of would be a
  false verification claim.
- A directory with unverifiable files is honestly "we do not know";
  averaging it into "mostly verified" would misrepresent the evidence.

Making the *gate* finer cannot change what CI must block: a refuted
file blocks either way. What finer top-level granularity would actually
do is move the blocking decision into consumer-specific policy — i.e.
invite every adopter to reinvent the same worst-of rule, badly.

## The actionable granularity already exists where consumers act

Consumers do not act on the headline; they act on file-level structure
that already exists:

- Review automation consumes `triage.refuted` — a machine-readable
  *file list*, per the audit contract.
- Dogfooding triage buckets files, not the directory headline
  (`dogfood_triage.py` re-buckets `triage` per file).
- Baseline policy operates on finding fingerprints, which are
  file-attributed.

The lossy-headline concern — 100 verified files plus one unverifiable
file reports `unverifiable` — is real but cosmetic: the triage counts
carry the distribution, and the consumers that need it already read it
there.

## Why finer would be worse, not just unnecessary

1. **Baseline creep.** Per-file or per-function gates dilute the
   blocking decision into many small acceptance decisions, each a place
   where an exception can quietly accumulate. The single conservative
   aggregate is what makes the audit contract auditable as a whole.
2. **False precision.** Per-function top-level verdicts would imply a
   guarantee granularity the evidence does not support: contract
   extraction is file-scoped, cross-validation is file-scoped, and
   several detectors are file-level. Reporting per-function verdicts as
   the headline would claim more precision than the pipeline has.
3. **Migration cost with zero information gain.** Every consumer —
   the composite action, SARIF ingestion, dogfooding, the evidence
   verifier — already handles the file-level detail. No consumer is
   blocked by the current design.

## Counter-evidence sought

Looked for operational pain in dogfooding that finer granularity would
fix: the triage machinery already operates per file, so noise
distribution (unverifiable causes) is visible per file today. No
consumer-side evidence found that the headline granularity misleads
anyone who reads the contract — the contract documents worst-of as the
intended semantics.

## Recommendation

Keep the worst-of directory verdict and record it as deliberate design,
not a conservative accident. If anything changes, it should be consumer
guidance documentation pointing integrators at `triage` and
`file_results` rather than the headline — but the contract already
describes those keys, so even that is optional. Revisit only if a real
consumer appears whose decision is *file-scoped shipping* (partial
releases), which none of the current adopters do.

# Witness-sensitivity evidence integration (#1584)

Additive, report-only wiring of witness/mutation sensitivity heuristics
(#1574/#1579) into replacement-draft measurement evidence.

## What the integration does

- For validated replacement drafts, witness-sensitivity analysis runs over
  atoms paired with caller-supplied witnesses carried in the digest-pinned
  replacement fixture (additive `witnesses` key). Packaged as
  `mumei-agent.replacement-witness-evidence/v1` artifacts, one per
  (case id, run), referenced with exact-bytes sha256
- Four states propagate exactly: `witness_absent`, `provenance_rejected`,
  `analysis_aborted`, `completed` — unknown upstream states fail closed to
  `analysis_aborted`, never read as completed
- Witness provenance is verified upstream (source class closed vocabulary,
  bytes sha256 recomputed — mismatch is provenance stripping and rejects)
- Verifier provenance uses the single-resolver pattern: one binary
  resolution (env > PATH) feeds both provenance digests and analysis —
  they can never diverge
- Evidence-absence ambiguity is machine-readable: clean runs cannot
  distinguish all-killed from absent/unreached mutation analysis because
  the verifier emits no counts for clean runs — the artifact says so
- Report refs carry per-atom states, never aggregated — mixed states
  cannot look uniform via the first atom

## What it does NOT do

- **No witness synthesis.** Absent witnesses stay `witness_absent`.
  Synthesis remains deferred per #1575/#1578
- No routing/adoption/approval/correctness/defect-detection/semantic-
  equivalence use. The ceiling is pinned verbatim in every artifact and
  in the report note. Row outcomes never mutate
- Never overrides spec-only escape evidence; the two evidence layers are
  independent additive surfaces

## Honest limits

- The signal is a heuristic of body-relative local tightness around one
  specific witness — a different witness is a different test. It says
  nothing about the specification independent of that witness
- Most real runs end `analysis_aborted` without a trusted solver binary,
  and `witness_absent` dominates until witness supply exists — this is
  expected and honest, not a gap to close by synthesis
- Source-commit provenance uses a path-layout heuristic: reproduction
  assistance, never a trust root; misattribution possible on coincidental
  layouts

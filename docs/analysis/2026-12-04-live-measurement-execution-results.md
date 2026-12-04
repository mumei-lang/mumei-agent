# Live-backend measurement execution results — 2026-12-04

Scope: the single approved execution of the pre-registered live-backend
measurement (mumei-agent#1623), approval artifact
https://github.com/mumei-lang/mumei-agent/issues/1623#issuecomment-7406713419
(sha256 `65a089b9…`, linkage to pre-approval registration bytes `621b59d0…`
machine-verified). Report: `reports/live_measurement/execution-2026-12-04-final.json`.
Nothing here is evidence, approval, correctness, adequacy, defect proof,
detection, rejection, or semantic equivalence. Live backend output is
untrusted draft bytes only — and in this execution, no output bytes exist at all.

## What happened, exactly

Two runs exist; only the second is the measurement.

1. **First attempt — harness provisioning failure, not a measurement.**
   `reports/live_measurement/execution-2026-12-04.json` (preserved
   unmodified, byte-identical to the post-run bytes). The fixture-control
   gate stopped the run before any network use: the verifier binary was
   unresolvable (`MUMEI_BIN` unset), control validation degraded to
   `unknown`, and the driver refused live interpretation fail-closed.
   Transport calls: 0. Network/cost use: 0. This is the control mechanism
   working as designed — harness behavior separated from backend
   variability. The provisioning defect was fixed in #1627 (pre-flight
   binary gate), which is why the measurement ran on merged commit
   `2348203d` rather than the original merge.

2. **The single measurement — executed once, honestly negative.**
   `reports/live_measurement/execution-2026-12-04-final.json`, merged
   commit `2348203db19c44b9d58d5a2ca36a40c260588fe3`, working tree clean.
   - Pre-execution verification chain: approval artifact digest verified,
     approval→registration linkage verified, cost-envelope and
     backend-identity correspondence verified, input bytes verified
     byte-for-byte against the registered digests.
   - Fixture control: **matched** — the harness reproduced the pinned
     control expectations before any live attempt, so backend variability
     is separable from harness behavior in this run.
   - Exactly one transport attempt was made (the approved
     `max_attempts: 1`), on the first iteration-justified row
     (`GO03-D06` run 1), with the production-path replacement-input
     prompt. Conservative cost upper bound consumed: $0.05 of the $5.00
     ceiling.
   - **Outcome: `backend_failure` (error class `http_error`).** The
     backend returned no parseable output — no draft bytes exist, no
     validation was possible, and there is nothing to route anywhere.
     `response_sha256` is null because there was no response body to
     digest. Error details are recorded only as the closed-vocabulary
     class; no response content, no credential material.
   - 27 rows within the case cap were correctly classified
     `not_applicable_no_iteration_justification` (no cost spent on them),
     and 70 rows were not reached after the single-attempt cap halted
     the run — they are disclosed as unreached, never as success or as
     semantic outcomes.

## What this establishes

- The end-to-end machinery works as pre-registered: digest verification,
  approval linkage, cost enforcement, control separation, fail-closed
  gates, redaction, honest classification, and full-prominence negative
  reporting all operated correctly under live conditions.
- Within the approved envelope, the configured backend endpoint did not
  produce a usable response for the production-path replacement prompt:
  one attempt, one backend failure, class `http_error`.

## What this does not establish

- **Nothing about the backend's replacement-generation capability.** A
  transport-level failure is not a semantic outcome. Whether the model
  can or cannot produce schema-valid replacement drafts is exactly as
  unknown after this measurement as before — the measurement honestly
  establishes only that this attempt failed at the backend boundary.
- Nothing about correctness, quality, adoption readiness, approval, or
  semantic equivalence of anything.
- Nothing about other rows: 8 rows within the cap were iteration-justified
  but the approved single attempt covered only the first; the rest are
  not measured.
- The specific HTTP error cause is deliberately unrecorded (closed
  vocabulary only). Diagnosing it would require another backend call,
  which the approval does not permit.

## Boundary on interpretation

Per the pre-registration: no re-execution, no prompt/row/criteria tuning
after seeing results. Any follow-up measurement requires a fresh
pre-registration and fresh approval. The negative result is published at
full prominence precisely because it is negative — hiding it would be
structural failure of the measurement program.

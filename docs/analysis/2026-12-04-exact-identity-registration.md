# Exact-identity registration advancement — what remains blocked (2026-12-04, #1620)

## What changed

The live-backend pre-registration advanced from `template_not_executable` to
`exact_identity_pinned`:

- provider/model identity (`openai` / `gpt-6-luna`) derived deterministically
  from the digest-pinned benchmark evidence provenance — never hand-picked
- `benchmark_fixture` / `rows` / `control_fixture` pins are real lowercase
  sha256 values recomputed byte-for-byte from the exact input bytes
- the control fixture (`artifacts/replacement_measurement/control_fixture.json`)
  is derived deterministically: atoms copied verbatim from the committed
  replacement fixture, expected statuses copied verbatim from the committed
  v1 validation artifacts — never re-measured, never hand-written
- `execution_permitted` remains **false**; `approval_artifact_ref` remains
  **null** — no external user approval has been recorded
- cost ceilings, single-step bounds, redaction rules, output provenance,
  honesty boundary, negative-results policy and the CI prohibition are
  unchanged

## What remains blocked — exactly

1. **Any execution whatsoever.** `exact_identity_pinned` is structurally
   executable but never permission. The driver (#1616) refuses at this stage
   before any transport call, verified by test.
2. **Network access and credential use.** Nothing in this slice touched the
   network or a credential; execution additionally requires the user's
   explicit network/cost approval.
3. **`approved_for_execution` stage.** Reachable only when an externally
   recorded, digest-bound user approval artifact exists. Self-approval or
   fabricated approval is forbidden and structurally rejected (the validator
   rejects approval refs outside the approved stage and demands digest-bound
   external evidence inside it).
4. **The witness/spec-only vacuity design blocker** from the go/no-go
   prerequisites is independent of this slice and remains open.

## What this stage never means

Exact identity pinning is not approval, not evidence, not correctness or
adequacy of anything, and not a claim that a live measurement has occurred —
the artifact carries no execution results whatsoever.

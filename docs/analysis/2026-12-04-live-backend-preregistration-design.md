# Live-backend measurement pre-registration design (#1568)

This document records the pre-registration design for a future live-backend
replacement-iteration measurement. **No live execution happened or will
happen under this issue** — the issue itself is deferred until the
witness/spec-only vacuity design blocker is resolved, and any execution
additionally requires explicit user approval of network and cost use.

## What is pinned

`scripts/validate_live_backend_preregistration.py` —
`mumei-agent.live-backend-measurement-preregistration/v1`, validated
fail-closed; a committed instance is at
`docs/analysis/live-backend-measurement-preregistration.json`:

- **backend disclosure**: kind pinned `llm`; provider/model identity
  required at the level safe to publish; network use honestly declared;
  endpoint disclosure forbidden from carrying userinfo/query/fragment
- **cost controls**: positive-integer attempt/iteration/case limits;
  per-case iterations capped at the loop's fixed bound of 3;
  `requires_explicit_user_approval` pinned true — live use is never implicit
- **go/no-go prerequisites**: non-empty pinned list — the vacuity design
  blocker resolution, explicit user approval, fixture controls published
  alongside, exact backend identity pinned before execution
- **input digests**: benchmark fixture sha256 pinned
- **classification**: malformed output / backend failure pinned
  `separate_from_semantic_outcomes`
- **redaction rules**: exact standard text verbatim — endpoints without
  userinfo/query/fragment, no credential values anywhere (only whether
  set), prompt contents never logged verbatim by default, backend
  responses recorded as digests plus classification, checkout-local paths
  redacted
- **honesty boundary**: exact pinned text — live output is untrusted
  draft bytes only, never evidence/approval/correctness/adequacy/defect
  proof/detection/rejection/semantic equivalence; routing is not
  detection; no acceptance-rate gate
- **negative results policy**: `publish_regardless_of_outcome` pinned
  true, with meaning stated — negative results are measurement outcomes
  about the production path, published at full prominence
- **CI execution**: pinned false — live network execution in CI forbidden

## What is deliberately NOT done

- No live execution, no network, no credentials, no cost — this slice is
  design/config validation only
- The committed instance uses placeholder provider/model identity
  (`to-be-pinned-at-execution-time`): the go/no-go prerequisites pin that
  exact identities must replace placeholders before any execution. The
  artifact is a template-grade pre-registration, not an executed
  measurement plan.
- No acceptance-rate target, no tuning surface

## What remains of #1561 after this slice

- fixture-backed measurement execution against the real benchmark and
  results publication (fourth slice — in flight on the issue queue)
- the live measurement itself, gated on the vacuity design blocker and
  explicit user approval

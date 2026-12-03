# Live-backend measurement pre-registration design (#1568)

Pre-registration design for a future live-backend replacement-iteration
measurement. **No live execution happened or will happen under this issue**
— execution is deferred until the witness/spec-only vacuity design blocker
resolves, and additionally requires externally recorded user approval of
network and cost use.

## Schema pins (`mumei-agent.live-backend-measurement-preregistration/v1`)

`scripts/validate_live_backend_preregistration.py` validates fail-closed;
the committed instance is `docs/analysis/live-backend-measurement-preregistration.json`.

- **backend disclosure**: kind pinned `llm`; provider/model identity at
  publish-safe level; honest network declaration; endpoint disclosure
  barred from userinfo/query/fragment
- **iteration semantics**: `stop_policy` pinned from closed vocabulary
  (`single_step`/`fixed_bound`), `iteration_bound` pinned within the loop's
  fixed bound, consistency fail-closed — single_step requires exactly one
  iteration per case; caps may not exceed the pinned bound
- **cost controls**: positive-integer attempt/iteration/case limits;
  positive `estimated_cost_ceiling_usd` required — attempt caps alone do
  not price a run. Enforcement: the ceiling is a hard cap; the measurement
  driver process owns enforcement, checking cumulative cost before every
  attempt. No enforcement exists in CI because execution never happens in CI
- **input digests**: benchmark fixture, measurement rows, and deterministic
  control fixture all sha256-pinned — the controls separate backend
  variability from harness behavior. The committed template pins the real
  existing inputs (`artifacts/replacement_measurement/measurement_rows.json`,
  `replacement_fixture.json`, benchmark fixture)
- **classification**: malformed output / backend failure pinned
  `separate_from_semantic_outcomes`
- **redaction rules**: exact standard text verbatim — endpoints without
  credentials, no credential values anywhere, prompts never logged verbatim
  by default, responses as digests plus classification, checkout-local
  paths redacted
- **output provenance**: schema-pinned — draft bytes recorded as sha256
  digests never raw text; backend responses as digest+classification with
  raw responses never persisted; model/provider identity copied verbatim;
  input digest binding; UTC timestamps per attempt; numeric cost metadata;
  raw response retention: none
- **honesty boundary**: exact pinned text — live output is untrusted draft
  bytes only, never evidence/approval/correctness/adequacy/defect
  proof/detection/rejection/semantic equivalence; no acceptance-rate gate
- **negative results policy**: `publish_regardless_of_outcome` pinned true
- **CI execution**: pinned false
- **created_at honesty**: ISO shape enforced; future timestamps structural
  failure; non-template registrations require full UTC instants

## Three-stage execution readiness (fail-closed)

| stage | meaning | never means |
|---|---|---|
| `template_not_executable` | placeholders allowed; `execution_permitted` pinned false | any execution |
| `exact_identity_pinned` | exact identity + real digest pins; structurally executable | user approval — approval is external evidence, never self-asserted |
| `approved_for_execution` | additionally requires `approval_artifact_ref` pointing at externally recorded approval | output being evidence/approval/correctness |

Zero digests are placeholders, not pins — non-template registrations
carrying them are structural failures.

## What is deliberately NOT done

- No live execution, no network, no credentials, no cost — design/config
  validation only
- The committed instance is template-grade: provider/model identity is a
  placeholder pinned non-executable by the stage semantics
- No acceptance-rate target, no tuning surface

## What remains of #1561

- fixture-backed measurement execution results publication (parallel slice)
- the live measurement itself, gated on the vacuity design blocker and
  externally recorded approval

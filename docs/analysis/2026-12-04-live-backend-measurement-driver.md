# Live-backend measurement driver — what it can and cannot establish (2026-12-04, #1616)

## What the driver is

`agent/live_measurement_driver.py` implements the execution side of the
`mumei-agent.live-backend-measurement-preregistration/v1` contract: given an
`approved_for_execution` registration, it verifies every input byte-for-byte
against the pinned digests, executes deterministic fixture controls first,
then drives injected transport attempts under worst-case cost enforcement,
routing every backend output through the same validation path as
fixture-backed untrusted drafts.

The driver never performs network I/O itself — the transport is injected.
All tests use fake transports. Live network execution remains blocked on an
externally recorded user approval artifact, and even then happens outside CI.

## What the driver can establish

- **Provenance integrity of a measurement run**: provider/model identity is
  copied verbatim into the report, input digests are verified before any
  transport call, and the approval artifact must digest-match the registered
  reference. A run whose inputs or approval do not match the registration
  never reaches a transport call.
- **Cost ceiling honesty**: before every attempt the driver verifies
  `cumulative + conservative_upper_bound <= ceiling` using worst-case
  per-attempt bounding — never disclosed-usage accounting. The ceiling is a
  hard cap because enforcement uses the conservative bound, not estimates.
- **Classification separation**: `backend_failure`,
  `malformed_or_schema_invalid_output`, `backend_no_output` and semantic
  validation outcomes are machine-separate classes. A no-output backend is
  explicit `backend_no_output`, never zero success.
- **Harness/backend separability**: deterministic fixture controls execute
  first; a control mismatch invalidates interpretation fail-closed before
  any network access rather than silently passing.
- **Redaction discipline**: raw responses, prompts and exception text are
  never persisted — responses are digests plus classification, token usage
  only when actually disclosed, never estimated silently.

## What the driver cannot establish

- **Nothing about correctness, adequacy, detection, rejection or semantic
  equivalence.** Live output is untrusted draft bytes only. Routing to
  review is not detection. This boundary is carried verbatim in every
  report.
- **Nothing about approval content.** The approval artifact is verified by
  digest binding only — the driver never interprets it, never checks who
  approved, and never treats approval as evidence about measurement output.
- **Nothing when controls mismatch or inputs fail verification.** Those
  outcomes are `interpretation_invalidated` / `not_established`, and no
  transport call is made.
- **Negative results are not evidence that replacement iteration does or
  does not work.** They are measurement outcomes about the production path,
  published at full prominence.
- **No acceptance-rate gate exists.** There is no target and no tuning
  against known false acceptances.

## Trust boundaries preserved from #1568

The registration validation (`scripts/validate_live_backend_preregistration.py`)
remains the design-time gate; the driver re-runs it fail-closed at execution
time and adds the runtime-only checks (approval artifact digest match,
input byte verification, control execution). A swapped or mutated
registration cannot silently pass because identity is copied verbatim into
the report — never corrected — and the approval digest binds the exact
approved artifact bytes.

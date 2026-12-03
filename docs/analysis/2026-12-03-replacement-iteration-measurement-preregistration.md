# Replacement-iteration measurement pre-registration (#1561)

Pre-registration for measuring the draft-refinement loop when replacement
iteration is actually exercised. **This document and the machine-readable
config schema are declared before any measurement interpretation** — backend
identity, network use, input digests, iteration bounds, stop policy, and
failure handling are pinned in advance.

## What this slice implements

- Machine-readable config schema
  `mumei-agent.replacement-iteration-measurement-config/v1` with fail-closed
  validation: incomplete backend disclosure is a structural failure.
  Backend kind pinned to `none` / `fixture` / `llm`; `llm` requires
  provider+model identity and honest network declaration; `none`/`fixture`
  cannot claim network use; fixture requires its sha256 pin; benchmark
  input digests pinned; redaction statement is exact pinned text.
- Deterministic `none` (control) and `fixture` (digest-pinned pre-committed
  replacement bytes) backend execution paths. Fixture bytes are untrusted
  draft bytes of exactly the same class as LLM output — validated through
  the same harness path, never privileged.
- Replacement-outcome classification separated from semantic validation
  outcomes: `validated` / `malformed_replacement_output` /
  `backend_no_output` / `not_attempted`. Malformed output never counts as
  an iteration.
- Report schema `mumei-agent.replacement-iteration-measurement/v1` carrying
  the config verbatim — provenance travels with the evidence.

## What is deliberately NOT in this slice

- **No live LLM backend measurement.** Live measurement introduces network
  access, backend-version variability, cost, and additional provenance
  requirements — it is a separate follow-up that must publish its completed
  pre-registration before interpretation.
- No prompt/threshold/mutation/iteration tuning. `stop_policy` is pinned
  to `single_step` only in this slice (see below); acceptance-rate-chasing
  vocabulary like "until it passes" is a structural validation failure.
- No acceptance-rate target treated as a gate.

## Honesty boundary (verbatim, pinned in every config and report)

Routing to review is not detection, rejection, defect proof, correctness,
adoption, or semantic equivalence; LLM output is untrusted draft bytes
only; no acceptance-rate target is a gate.

## What is established vs not established

Established: the pre-registration machinery is fail-closed for incomplete
disclosure; deterministic fixture/none paths are reproducible and
network-free (structurally enforced in tests); malformed backend output is
separated from validation outcomes.

Not established: any claim about whether replacement iteration improves
discriminatory routing — no measurement with real replacement content has
run yet, and this slice deliberately does not fabricate one. Negative
results, when the measurement runs, will be reported at full prominence.

## Backend execution policy (post-review pinning)

- `llm` pre-registrations are **unsupported** in the deterministic harness
  and fail closed (`unsupported_backend`, nonzero exit) — executing them here
  would falsify backend provenance by emitting `not_attempted` rows under an
  llm label. Live-backend measurement is a separate follow-up.
- Measurement rows are digest-pinned (`input_digests.rows`) in addition to
  the benchmark fixture pin: the measured input is exactly the registered
  input, or nothing is reported.

## Iteration scope honesty (round-3 pinning)

- `iteration_bound` is pinned to exactly 1 and `stop_policy` to
  `single_step`: this slice executes one single-pass replacement step per
  case. Larger bounds or `fixed_bound` declare iteration the harness cannot
  execute — configuration theater — and are structural validation failures.
  Iteration beyond single-step is a separate slice.
- Backend/config consistency is structural: a `none` registration never
  executes a backend object, and a `fixture` registration never executes
  without one. Either direction is provenance falsification and fails the
  entire measurement closed.

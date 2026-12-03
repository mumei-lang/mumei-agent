# Measurement aggregation semantics — follow-up slice of #1561

This document records the aggregation semantics slice: how deterministic
harness output rows are aggregated into the pre-registered reporting
vocabulary. **No live LLM measurement and no fixture measurement results
are produced or published in this slice** — execution against the real
benchmark is a separate slice with its own pre-registration.

## What is implemented

`scripts/aggregate_replacement_measurement.py` —
`mumei-agent.replacement-iteration-measurement-aggregation/v1`:

- **strict discriminatory_routing_cases** — verbatim #1558 definition:
  at least one false-acceptance row routed to review AND at least one
  correct-behavior row exists for the case AND no correct-behavior row
  routed; cases without correct-behavior rows are excluded entirely
- false-acceptance rows routed to review / total
- correct-behavior rows routed to review / total
- proof-attempt reachability (reached / not_reached / not_applicable)
- terminal-state distribution (absent terminal is honestly
  `not_measured_in_this_slice`, never imputed)
- replacement-outcome distribution with backend failures and malformed
  output separated from semantic validation outcomes — never conflated
- iteration counts and validation transitions
- reviewer burden: **never invented** — marked unresolvable unless the
  underlying artifact evidence is resolvable (this slice does not resolve
  artifacts)

## Fail-closed input contract

Rows missing required base measurement fields (id, run,
is_false_acceptance, is_correct_behavior, routed_to_review) are excluded
from every semantic aggregate and counted as malformed inputs; the
aggregation degrades to `partially_not_established`. Nothing is imputed.
Non-list input is fully `not_established`.

## Digest binding

Aggregation in the measurement CLI consumes exactly the pin-verified rows
— input binding is established before any row is produced, so aggregated
output cannot describe anything other than the registered input.

## What is NOT in this slice

- Live LLM backend measurement (network/cost/provenance — separate slice)
- Fixture-backed measurement execution against the real benchmark and any
  publication of results — separate slice, to be declared on the issue
- Reviewer-burden artifact resolution

## Vocabulary boundary

Routing to review is not detection, rejection, defect proof, correctness,
adoption, or semantic equivalence — pinned verbatim in every aggregation
output. The aggregation contains no acceptance-rate target and no tuning
surface.

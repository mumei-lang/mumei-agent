# Witness-to-atom identity binding (#1596)

## Problem

#1584/#1592 integrated witness-sensitivity evidence with positional binding:
`witnesses[index]` was attached to `atoms[index]`. Provenance validation covers
witness bytes, not association — a reordered or miscounted fixture could attach
a witness to the wrong atom while every digest still validated. Positional
binding was the weakest link in the evidence chain.

## Design

`agent/replacement_witness_evidence.bind_witnesses_to_atoms` binds witnesses
by explicit atom identity, never by position:

- every witness entry must carry a non-empty `atom` string;
- duplicates, atom identities outside the measured atom set, and non-object
  entries are ambiguous input and fail closed;
- witnesses must appear in atom order (a subsequence of the measured atoms).
  Binding itself is by name, so reordering can never misattach — but a
  reordered list is still rejected, because disagreement between declared
  identity and declared order is evidence of fixture corruption, not of a
  valid input;
- atoms with no witness entry bind `None` and propagate `witness_absent` —
  partial coverage is honest, never fabricated and never zero.

At the measurement wiring, non-empty binding problems produce **no artifact**
for that row; the rejection is machine-visible in
`witness_evidence.binding_rejections` (case id, run, problems). Row outcomes
are unchanged — the integration remains additive/report-only.

## Compatibility decision: positional-only input is rejected, not downgraded

The issue offered two migrations: reject legacy positional inputs fail-closed,
or accept them with a machine-visible lower-confidence status. We reject.
Rationale: a lower-confidence tier would still attach witnesses to atoms by
position — the exact failure mode this slice exists to remove — and would
create a second, weaker evidence class that consumers must distinguish
forever. The only in-repo producers of witness input are test fixtures, so
rejection costs nothing upstream; any future producer must name atoms, which
is trivially satisfiable at authoring time. If a legitimate positional-only
corpus ever appears, the honest migration is an offline rewriting tool that
adds atom names explicitly — never a weakened runtime tier.

## What this does not change

- no witness synthesis — synthesis remains deferred per #1575/#1578;
- 4-state propagation (`witness_absent`, `provenance_rejected`,
  `analysis_aborted`, `completed`) is exact; unknown upstream states still
  fail closed;
- digest-pinned witness bytes and provenance validation are unchanged —
  `bytes_sha256` mismatch and stripped provenance still yield
  `provenance_rejected`;
- witness evidence remains additive heuristic report-only evidence: never
  routing input, adoption evidence, approval, correctness, defect detection,
  semantic equivalence, or vacuity evidence; no acceptance-rate target.

## Negative test inventory

Reordering, duplicate atom names, missing atom names (incl. empty/non-string),
extra witness atoms, count mismatch, missing witness atoms (absent never
completed), non-object entries, legacy positional-only rejection — unit-level
plus CLI end-to-end for legacy/extra/duplicate rejection, machine-visible
`binding_rejections`, unchanged row outcomes, and the aligned control case.
Digest mismatch and provenance stripping remain covered by the pre-existing
#1584 tests.

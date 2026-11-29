# Execution-chain checker packaged distribution — design memo

Recorded as a follow-up to the pilot-consumer friction analysis (mumei-audit-consumer-pilot `docs/EXECUTION_CHAIN_ADOPTION.md`). This memo is design scoping only; no implementation.

## Problem

The independent consumer checker (`check_execution_chain.py`, maintained in mumei-demo) is consumed by fetching a single file from a pinned commit. This works but:

- versioning is informal — the checker version does not move in lockstep with the action ref, so a format change requires consumers to update two independent pins;
- there is no integrity or authenticity story beyond the commit pin itself;
- discovery is poor — consumers must know the checker exists and where it lives.

## Options

1. **Ship the checker inside the mumei-agent action** (same pattern as `verify_audit_evidence_artifact.py` with the `evidence_verifier_ref` output). Consumers fetch it at the action-reported revision, so checker version moves in lockstep with the action — one pin total. Cost: the checker is consumer-side evidence tooling conceptually independent of the producer action; embedding it in the producer's repo blurs the producer/consumer boundary that gives the independent verification its meaning. Mitigation: the checker is already an independent implementation; its location does not change what it verifies, only distribution. The lockstep benefit is real.
2. **Versioned artifact release** (checker published with mumei releases, checksummed). Best versioning story, highest release-engineering cost, and mumei-demo is not the release-owning repo.
3. **Status quo plus documentation**: keep single-file fetch, document the pin-update requirement in the consumer spec. Zero cost, keeps the informal-versioning friction.

## Recommendation

Option 1 is the best cost/benefit if the producer/consumer boundary concern is answered by the checker's implementation independence (it is — the checker never invokes mumei and reimplements the chain math in stdlib Python). Before implementing: move or copy `check_execution_chain.py` maintenance into mumei-agent, keep mumei-demo consuming it the same way pilots do, and extend `evidence_verifier_ref`-style derivation. This is a medium-sized change touching two repos and is intentionally deferred from the visibility/artifact-contract fix that shipped in the accompanying PR.

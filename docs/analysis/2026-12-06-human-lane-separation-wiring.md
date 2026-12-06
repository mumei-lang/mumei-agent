# Default human audit lane separation wiring (2026-12-06)

## Scope

consumer-pilot#318 independently re-verified mumei-demo#760 and confirmed that
its published deterministic/LLM human captures were byte-identical. Those
captures were produced with Agent pin `3aae5c059e071ebd`, which predates the
lane-separation formatter work merged in mumei-agent#1672.

The current production formatter already renders the evidence-lane section when
finalized audit findings exist. A direct current-develop no-LLM probe of the
published `tiny_ledger.py` input produced `verified defect evidence lane` count
1 and `LLM hypothesis lane` count 0 in default human output. The remaining gap
was therefore regression coverage of the production wiring, not a missing JSON,
SARIF, or gate behavior.

## Implemented regression coverage

The new regression test builds a finalized `AuditResult`, renders it through
the same `_format_result(result, "human")` production path used by the CLI
harness, and asserts:

- verified lane count is 1;
- hypothesis lane count is 0;
- the presentational boundary text remains explicit;
- the finding fingerprint preview is rendered.

## Output-surface boundary

No JSON schema, SARIF projection, tier metadata, fingerprint, fail-on policy,
or gate behavior changes. Human lane separation remains presentational only:
an LLM hypothesis never becomes verified without independent verifier-backed
evidence, and lane counts are not a measured false-alarm-zero claim.

Synced copy of the proof-certificate schema from the `mumei` repository
(`schema/proof-cert.schema.json` in https://github.com/mumei-lang/mumei).

Treat `mumei` as the source of truth for this contract. Refresh this copy when
the schema changes upstream.

`unknown-triage-v1.schema.json` is owned by this repository. It pins the
machine-readable solver-unknown routing vocabulary documented in
`docs/UNKNOWN_TRIAGE.md`.

`canonical-contract-report-v1.schema.json` is the consumer-interface
contract for future mumei core canonical-contract inspection output. It is an
inspection input contract only, not a proof-approval or verdict-override
channel.

## Schema budget

`inventory/schema-budget.v1.json` records the active schema families. Adding
a schema requires deprecating or retiring one, or raising `max_active` with a
recorded consolidation reason. Check the registry with
`python3 scripts/check_schema_budget.py`.

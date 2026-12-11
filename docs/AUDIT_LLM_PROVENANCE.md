# Audit LLM provenance sidecar

`mumei-agent audit --llm-provenance-output PATH` writes an opt-in JSON-lines
sidecar containing final OpenAI-compatible chat-completion provenance metadata
for the audit process.

This artifact is operational provenance only. It is not correctness evidence,
not approval, not production adequacy, not semantic-equivalence evidence, and
not proof that any audit finding is true or false.

## Capture boundary

The minimum capture slice records only chat completions created through
`AgentConfig.create_client` in the audit process. The CLI activates this
process-wide factory capture while the audit pipeline runs, so audit-internal
components that construct a fresh capture-disabled `AgentConfig` (including
the in-process self-healing lazy client) use the same provenance run. Automatic
capture is bound to that run: such a client does not record after the window
stops or into a later provenance run. Outside that active audit window, factory
capture remains opt-in through `AgentConfig(llm_provenance_capture=True)`.
Explicit opt-in clients intentionally retain their capture behavior.

The slice captures the final parsed SDK result or final SDK exception. OpenAI
SDK-internal retries are collapsed into that final event; intermediate retry
response IDs are not captured by this slice.

Out of scope for this slice:

- clients injected directly by tests or library consumers;
- `OpenAI(...)` clients constructed outside `AgentConfig.create_client`;
- MCP sampling, which has no OpenAI-compatible response object;
- subprocesses, including separately spawned audit/summary workers;
- successful streaming chat completions, whose chunked objects are not one final
  response object (current agent call sites are non-streaming); a streaming
  call that raises before a successful return may still produce an error event;
- alternate SDK accessors invoked directly by application code, such as
  `with_raw_response` / `with_streaming_response` (current agent call sites use
  `chat.completions.create`; the capture wrapper itself may observe transport
  metadata internally without changing the request shape);
- concurrent independent audit invocations in one Python process, because this
  slice has no logical-run context propagation (the CLI starts a fresh
  process-wide run for each sequential invocation);
- unrelated non-audit factory clients in the same Python process during an
  active audit window, because this slice cannot distinguish them from audit
  calls without logical-callsite propagation;
- capture-disabled factory clients constructed before the active audit window
  and reused during it, because automatic capture is attached at
  client-construction time; explicit opt-in clients remain capture-enabled
  and are subject to the unrelated-client attribution limitation above;
- unmanaged programmatic capture in long-running processes, because the
  minimum recorder is an unbounded in-memory buffer until exported/reset;
- logical callsite, source-file, artifact-digest, logical-call, cache-hit,
  transport-attempt, mumei-agent commit/config-digest, process, and thread
  attribution.

`response_id` is the response body's `id` when present. `request_id` is one
unambiguous HTTP `x-request-id` or `request-id` response-header value when the
capture path can observe it. The capture hook reads only these two header
names; equal values across both names are accepted, conflicting distinct
values fail closed to `null`, and the SDK-populated `_request_id` attribute
remains a fallback for clients or test doubles outside the hook path. Absent
values are explicit JSON `null`; the recorder never fabricates an identifier.

Schema v2 additionally records capture-state attribution for that header path:
`unobserved` means no final response-header mapping reached the recorder,
`absent` means an observed mapping contained neither allowlisted header name,
`unambiguous` means a valid value was observed, `conflict` means the two names
carried distinct values, and `invalid` means the otherwise selected value was
malformed or was not bounded printable ASCII. `unobserved` and `absent` are
capture-path facts only; neither is proof of provider emission, provider
non-emission, or complete wire visibility. Schema v2 records only the fixed
allowlisted header names that were present and the bounded capture source
(`response_header`, `sdk_fallback`, or `none`); it does not record wholesale
response-header mappings.

## What is never recorded

The recorder never reads or writes prompts, messages, completions, response
content, provider error bodies, wholesale headers, cookies, API keys,
authorization material, or environment dumps. Identifier strings are accepted
only as bounded printable ASCII; malformed or overlong values become `null`.
Export writes through a temporary file with restrictive owner-only permissions
and atomically replaces the requested path. If the path already exists, it is
replaced atomically; this follows the other audit output flags rather than
providing immutable-output or `--force` semantics. Consumers that need immutable
evidence should write to a fresh path and digest-pin the resulting bytes.

## JSONL shape

Schema/version: `mumei-agent.llm-provenance/v1` by default for compatibility.
`mumei-agent audit --llm-provenance-output PATH --llm-provenance-schema-version 2`
selects `mumei-agent.llm-provenance/v2`. The version flag requires the output
flag; v1 and v2 rows must not be mixed in one sidecar.

The sidecar contains:

1. exactly one `run_start` row;
2. zero or more `event` rows with contiguous one-based `sequence` values;
3. exactly one `run_end` row whose `event_count` equals the number of event
   rows.

Row shapes are closed-world: consumers should reject unknown or missing keys
rather than silently absorbing schema drift.

`run_start` exact keys:

- `schema`
- `record_type` (`run_start`)
- `run_id`
- `timestamp_utc`
- `capture_scope`
- `capture_coverage`
- `limitations`

`event` exact keys:

- `schema`
- `record_type` (`event`)
- `run_id`
- `sequence`
- `timestamp_utc`
- `provider` (`openai-compatible`)
- `operation` (`chat.completions.create`)
- `model` (bounded printable ASCII string or `null`)
- `status` (`success` or `error`)
- `status_code` (integer HTTP status or `null`)
- `error_type` (bounded printable ASCII exception class name or `null`)
- `response_id` (bounded printable ASCII string or `null`)
- `request_id` (bounded printable ASCII string or `null`)
- `attribution` (exact keys `source_file` and `callsite`, both `null` in this
  minimum slice)

Schema v2 event rows add exactly these keys:

- `request_id_capture_state` (`unobserved`, `absent`, `unambiguous`,
  `conflict`, or `invalid`)
- `request_id_source` (`response_header`, `sdk_fallback`, or `none`)
- `request_id_header_names` (the present subset of the fixed allowlist
  `x-request-id`, `request-id`, in that pinned order)

The validator enforces consistency among these fields: unambiguous IDs must
come from response headers, conflict/invalid states must fail closed to null,
SDK fallback IDs are allowed only when header capture is unobserved, and
header-name presence must match the capture state.

`run_end` exact keys:

- `schema`
- `record_type` (`run_end`)
- `run_id`
- `timestamp_utc`
- `event_count`

The per-row JSON Schemas are
[`schema/llm-provenance-row.schema.json`](../schema/llm-provenance-row.schema.json)
for v1 and
[`schema/llm-provenance-row-v2.schema.json`](../schema/llm-provenance-row-v2.schema.json)
for v2. Because the artifact is JSON Lines, validate each line independently
against the row schema selected by the sidecar and then validate cross-row
ordering/count consistency. The implementation validator is
`agent.llm_provenance.validate_jsonl_bytes`. It checks UTF-8 decoding, row
JSON shape, exact key sets, schema/type values, run identity consistency,
contiguous sequence values, event count consistency, provider/operation/status
vocabulary, bounded identifier shape, HTTP status shape, timestamp
shape/calendar validity, success/error metadata consistency, attribution
key/value shape, exact canonical `limitations` set/order/count, and schema-v2
request-ID capture-state/source consistency.

## Relationship to audit JSON

The audit JSON schema and fixed audit keys are unchanged. The sidecar is a
separate opt-in artifact; this slice does not embed response/request ID history
or a sidecar digest in audit JSON. Historical artifacts without IDs remain
unrecoverable and must not be retroactively annotated as if the IDs had been
captured.

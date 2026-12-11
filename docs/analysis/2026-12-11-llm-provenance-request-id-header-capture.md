# LLM provenance request-ID header capture analysis (2026-12-11)

Status: **static capture-path mismatch established; implementation expanded to both observed OpenAI-compatible header names; provider emission in real audit calls remains unmeasured**

## Scope

This analysis covers the minimum provenance capture path in
`agent.llm_provenance` / `AgentConfig.create_client` and the pinned OpenAI
Python SDK installed for this repository. It does not measure a live provider
call and does not change the JSONL schema version.

## Established static facts

1. Before this change, successful-response capture read only
   `response._request_id` from the parsed SDK object.
2. In the pinned OpenAI Python SDK 3.60.0 installation,
   `APIResponse.request_id` and `AsyncAPIResponse.request_id` read only the
   HTTP `x-request-id` header (`openai/_response.py`, lines 277-278 and
   386-387). `_response.py` passes that value to `add_request_id`, and
   `openai/_models.py` line 885 stores it as `obj._request_id`.
3. The fresh consumer-controlled OpenRouter HTTP 200 evidence vendored in
   `mumei-audit-consumer-pilot` exposes `request-id` as an
   `Access-Control-Expose-Headers` token, without an emitted `request-id` or
   `x-request-id` header in that single direct-HTTP response. That token is not
   evidence of emission, but it does place the x-less `request-id` name in the
   provider-visible header vocabulary while the SDK-attached `_request_id`
   convenience field recognizes only `x-request-id`.
4. Consequently, the pre-change success path structurally could not observe a
   provider-emitted `request-id` header. This is a capture-path limitation
   established from pinned source bytes; it is not evidence that OpenRouter did
   emit such a header in the observed response.

## Implemented capture change

The capture path now uses a response hook that reads only the two allowlisted
response-header names `x-request-id` and `request-id`, without adopting the
SDK raw-response request mode and without adding the SDK's raw-response control
header to outbound requests. The existing v1 `request_id` field records one
unambiguous value. Matching duplicate values are accepted; conflicting distinct
values fail closed to JSON `null`. The SDK-populated `_request_id` attribute
remains a fallback for clients or test doubles outside the hook path.

Regression tests use mock transports for:

- `x-request-id` success capture;
- plain `request-id` success capture;
- matching duplicate header names;
- conflicting distinct header names failing closed;
- plain `request-id` error capture;
- absent identifiers remaining explicit `null`;
- final-only retry capture for both header names;
- direct raw-response accessors remaining outside the documented capture path;
- concurrent client calls keeping response-header capture thread-isolated;
- no `X-Stainless-Raw-Response` header being added to the outbound request;
- prompts, completions, credentials, cookies, provider error bodies, and
  non-allowlisted header material remaining absent from the exported sidecar.

## Not established

- that OpenRouter or any other provider emits `request-id` or `x-request-id`
  in actual audit calls;
- per-audit-call wire completeness;
- universal provider behavior;
- historical audit-call identifiers, which remain unrecoverable when never
  recorded;
- network authenticity, correctness, semantic equivalence, adequacy, approval,
  or production acceptance.

## Digest pins

Repository/input artifacts:

| artifact | sha256 | bytes |
|---|---:|---:|
| `uv.lock` in this repository at analysis time | `89ddf15f27dd59e8655ba043c3df292e4a05ac98fe2087ee7e08c3c4652b52c8` | 494691 |
| installed `openai/_response.py` (OpenAI SDK 3.60.0) | `ad2f85458777620449b6f088086bd9ec8102cf68f64f77d0833702aa912751d7` | 30900 |
| installed `openai/_models.py` (OpenAI SDK 3.60.0) | `859732b2bcd10abb8673adffedf7c5283015dd5e3d198c6da4a5f0001ff84297` | 37759 |
| pre-change `agent/llm_provenance.py` at commit `f939d7c355d072ac2da17d4380669636275639c5` (git blob `f82645797c6ae111d407df66910dee9e6ca33f51`) | `46e0a1e485d31410d2e57e5af00817f790215423e527c4cda2f2ca7a28be4df4` | 16489 |
| consumer `valid-openrouter-key-2026-12-11/metadata.json` at consumer commit `bc25ce8649f43ee227575157ec937e318bd42b97` | `f70dad585427928b233824d99b1c5422e2c2fe9c2ac72fad8e34c5c89393dd61` | 2325 |
| consumer `valid-openrouter-key-2026-12-11/request-body.json` at the same consumer commit | `62ba8b66f943565f6c25c0a027b1da60bb835b4c7e023e988489b0eebc7199e2` | 111 |
| consumer `valid-openrouter-key-2026-12-11/response-body.bin` at the same consumer commit | `1f95719b281c2c026b7915443ec7c1d8b6f6d3c8bc489acb7a849b2497ba4c3c` | 3540 |

The installed SDK files are local realizations of the `openai==3.60.0` package
selected by `uv.lock`; the lockfile also records the package archive hashes.
They are pinned here as analysis inputs, not as edited repository source.

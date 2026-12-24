# External artifact transport and consumer checker design

Scope: design the narrow next slice selected in [offline-recheckable verifier candidates](2026-12-24-offline-recheckable-verifier-candidates.md): transport one external proof artifact out of a scheduled adapter attempt and let a consumer re-check it offline under a consumer-owned policy. The first target is cvc5 CPC stdout checked by Ethos. This is not adapter adoption, not semantic-correspondence validation, not a Core acceptance authority, and not a default production route.

## Decision

Use two explicit lanes instead of embedding artifact validation opaquely in schedule selection:

1. **Artifact capture** in `verify-schedule`: an opt-in, host-controlled file-descriptor stream captures one artifact byte stream and exports a self-contained capture bundle. This lane records bytes and digests only; it is not validation.
2. **External artifact recheck** as a separate consumer command: `python -m agent external-artifact-recheck` validates the capture bundle against a consumer-owned policy, runs the pinned checker under fixed arguments and emits a bounded report. This lane never reruns the producer solver as the evidence.

This split preserves the existing meaning of `mumei.attempt-schedule/v1`: schedule `selected` remains a dispatch observation, never Evidence acceptance or artifact validity. It also matches the existing native-artifact pattern, where rechecking is a separate consumer action rather than a producer self-report. A later composite wrapper may require both Core Evidence acceptance and artifact recheck before export, but this slice must not make `mumei claims` believe that Core itself checked a foreign proof artifact.

## Non-goals

- No `.mm`-to-SMT semantic correspondence is established. The strict input extraction below binds bytes only; Evidence `correspondence.status` remains at most `assumed` for the pilot.
- No proof-grade promotion, Seal Grade, Claim Book atom authority or reuse-policy authority is created.
- No multi-artifact bundle format, producer-chosen artifact paths, remote fetch, archive extraction or artifact transport over stdout is supported.
- No MCP or audit integration is added in the first slice.
- Ethos is feasibility-pilot infrastructure, not an organizationally independent or kernel-verified final checker.

## Artifact transport: `fd-append-argv/v1`

The initial transport carries exactly one artifact stream and no metadata frames. In the host-owned argv map, an adapter invocation may opt in:

```json
{
  "cvc5cli-pilot": {
    "argv": ["/absolute/cvc5cli_adapter.py", "/absolute/cvc5"],
    "stdin": "source",
    "artifact_stream": "fd-append-argv/v1"
  }
}
```

In v1 `artifact_stream` is valid only together with `"stdin": "source"`; otherwise the capture could not byte-bind the adapter input preparation to the declared source. When `artifact_stream` is declared, the runner creates an additional pipe, appends the decimal write file descriptor as the final argv element, passes only that descriptor to the child and collects the read end concurrently with stdout and stderr. The adapter writes exactly the artifact bytes to that descriptor. No length prefix, tar file, JSON frame, path or producer-chosen filename is part of the transport.

This shape is deliberate:

- stdout remains the bounded Evidence/marker channel and never carries large proof bytes;
- the adapter needs no filesystem-write permission and no writable scratch directory;
- the host, not the producer, owns capture bounds, completeness and digest calculation;
- the descriptor number is dynamic, so no fixed fd collides with runner, namespace or adapter descriptors;
- EOF plus process termination provides completeness without trusting adapter-declared sizes.

The transport must fail closed on missing bytes, an open descriptor held by a grandchild after the bounded collector join, collector truncation, capture over the fixed transport ceiling or a non-regular runtime capture error. Captured bytes are untrusted input and must never appear in schedule output, logs or diagnostics.

`AttemptRunResult` may expose the artifact bytes only to the host orchestration layer. The normalized schedule record may contain only size, SHA-256, transport kind, completeness and oversize/truncation booleans. An incomplete or oversize digest is diagnostic only and must never satisfy a witness pin.

## Capture bundle: `mumei.artifact-capture/v1`

`verify-schedule --export-artifact-capture DIR` exports the selected attempt only. The capture directory must be distinct from the evidence-acceptance export directory and must not overwrite any declared input or output; the similar fixed name `evidence.json` in both export kinds is never a license to share one directory. It must clear stale capture output before dispatch using the same fail-closed ownership rules as the acceptance triple: fixed names only, no symlinks, never delete foreign files, and no stale successful bundle may survive a failed run.

Fixed member names:

```text
capture-manifest.json
source.mm
evidence.json
artifact.bin
```

`source.mm` is the exact source byte string fed to input preparation. `evidence.json` is the exact selected adapter stdout byte string; the name reflects the pilot lane, while validity remains for Core to decide. `artifact.bin` is the exact transport byte string. `capture-manifest.json` is a closed JSON object:

```json
{
  "schema_version": "mumei.artifact-capture/v1",
  "adapter_id": "cvc5cli-pilot",
  "request_fingerprint": "<64 lowercase hex>",
  "terminal_state": "exited",
  "exit_code": 0,
  "transport": "fd-append-argv/v1",
  "source": {"sha256": "<64 lowercase hex>", "size_bytes": 1234},
  "stdout": {"sha256": "<64 lowercase hex>", "size_bytes": 2000, "complete": true},
  "artifact": {"sha256": "<64 lowercase hex>", "size_bytes": 54367, "complete": true, "oversized": false}
}
```

The manifest shape is closed: every field shown is mandatory, unknown fields are invalid, `transport` is exactly `fd-append-argv/v1`, digests are lowercase SHA-256 hex, sizes are nonnegative integers within the member bounds and completeness flags are booleans. The manifest is an index, not authority. The consumer rechecks every digest from member bytes and rejects extra, missing, symlinked, non-regular or oversized members. `capture-manifest.json` is at most 65,536 bytes; `source.mm` at most 1,048,576 bytes; `evidence.json` at most 65,536 bytes; and `artifact.bin` at most `MAX_ARTIFACT_CAPTURE_BYTES`. `size_bytes` means retained member bytes, not an attacker-supplied total; when collection truncates, the retained size and completeness booleans are diagnostic and validation fails. Because capture export is restricted to a selected dispatch, `terminal_state` is exactly `exited` and `exit_code` is the observed integer. Export is observability only: it does not mean the artifact checked, the Evidence is valid, or the schedule accepted anything. Because the bundle contains the exact source bytes, treat the export directory with the same confidentiality as the source input.

## Consumer policy: `mumei.external-artifact-consumer-policy/v1`

The policy is consumer-owned, closed and bounded at 65,536 bytes. Example:

```json
{
  "schema_version": "mumei.external-artifact-consumer-policy/v1",
  "witness_type": "cvc5.cpc-proof/v1",
  "input_extraction": {
    "kind": "line-delimited-smtlib2-block/v1",
    "begin_marker": "// external-smtlib2-begin",
    "end_marker": "// external-smtlib2-end"
  },
  "max_artifact_bytes": 16777216,
  "checker": {
    "kind": "ethos-cpc-reference/v1",
    "executable_sha256": "<64 lowercase hex>",
    "signature_manifest_sha256": "<64 lowercase hex>",
    "timeout_ms": 30000,
    "memory_mb": 1024
  }
}
```

Validation rules:

- every field above is mandatory and unknown fields are invalid;
- `input_extraction.kind` is exactly `line-delimited-smtlib2-block/v1`;
- `witness_type` is at most 128 characters, matches the adapter metadata label grammar `[A-Za-z][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)*`, and must exactly match the Evidence witness type;
- markers are nonempty UTF-8 byte strings of at most 128 bytes without NUL, carriage return or line feed, compared as complete source lines;
- `max_artifact_bytes` is positive and no greater than the initial hard transport ceiling `MAX_ARTIFACT_CAPTURE_BYTES = 16 * 1024 * 1024`. The capture path uses the same hard ceiling even when no consumer policy is loaded, so an adapter cannot make the runner retain unbounded bytes. Raising the ceiling is a separate resource-design decision, not an adapter setting;
- `timeout_ms` is in `1..=300_000` and `memory_mb` in `1..=4_096`;
- both digests are lowercase SHA-256 hex;
- `checker.kind` is exact. There are no user-supplied checker flags, because a flag such as one disabling reference validation or proof-of-false requirements would weaken the checker contract silently.

The checker executable path and signature root are separate trusted CLI inputs, not policy-selected producer input:

```text
python -m agent external-artifact-recheck \
  --bundle /path/to/capture \
  --policy /path/to/policy.json \
  --checker /path/to/ethos \
  --checker-signature-root /path/to/cpc-signature \
  --output /path/to/report.json
```

The CLI paths must be absolute regular-file/directory paths, and `--output` must not overwrite any of them. The executable digest and recursive signature manifest digest are recomputed immediately before the checker attempt; drift is failure. Digest verification does not authenticate upstream provenance by itself — the consumer chooses what to pin. The first Ethos build may be dynamically linked; the executable digest pins that file only. The dynamic loader, libc/libstdc++/GMP and other runtime libraries remain host trusted computing base unless a later static binary or runtime-manifest lane pins them.

## Strict input extraction: `line-delimited-smtlib2-block/v1`

The pilot input remains an embedded foreign SMT-LIB block, not a translation of `.mm` semantics. Extraction is consumer-side and deterministic:

1. the begin and end markers are complete lines;
2. each marker occurs exactly once as an LF-terminated or final line, begin before end; CRLF marker lines are not equivalent aliases;
3. bytes outside the marked region never become solver input;
4. the extracted byte string is nonempty and at most the existing 65,536-byte attempt-feed bound;
5. multiple blocks, nested begins, missing end lines or marker text embedded in a non-marker line are invalid.

For `ethos-cpc-reference/v1`, the extracted input is parsed with a small SMT-LIB tokenizer, not a regex over raw text. The initial accepted shape is intentionally narrower than all of SMT-LIB:

- optional leading `set-logic`;
- zero or more `declare-const` or `declare-fun` commands;
- one or more `assert` commands;
- exactly one final `check-sat` command;
- no `push`, `pop`, incremental query, `check-sat-assuming`, `define-fun`, solver-specific `set-option`, `get-*`, `exit` or other command.

This avoids the unsupported Ethos reference-input surface identified in the candidate assessment. Unsupported input is a consistency failure before checker execution.

## CPC artifact consistency rules

For witness type `cvc5.cpc-proof/v1`, the artifact bytes are the complete cvc5 stdout bytes, not a pre-normalized proof fragment. The consumer validates all of the following before running Ethos:

1. capture and stdout completeness are true and artifact oversize is false;
2. every capture manifest digest and size matches the corresponding member bytes;
3. the Evidence stdout is a bounded duplicate-free JSON object declaring `mumei.verification-evidence/v1` — full representation and requirement validation still belong to Core, but malformed or ambiguous JSON never enters artifact validation;
4. the capture adapter id matches the Evidence provenance adapter id;
5. the Evidence subject SHA-256 equals the capture `source.mm` digest;
6. strict extraction succeeds and the extracted input SHA-256 equals Evidence `specification.sha256`;
7. Evidence `artifact_paths` is empty;
8. Evidence contains exactly one external witness, its type equals the policy `witness_type`, and its statement digest equals the artifact SHA-256;
9. the artifact size is no greater than `max_artifact_bytes`;
10. strict artifact extraction sees exactly `unsat` on the first line, `(` on the second line, `)` as the final line, no other output outside that wrapper and a nonempty proof body.

Anything else fails closed. The proof body is extracted only after the artifact digest has been pinned; digest pinning always covers the complete stdout bytes, so consumer normalization can never rewrite producer bytes before identity binding.

## Signature manifest digest

The CPC signature root is validated as a closed recursive tree. For `ethos-cpc-reference/v1` the root is the directory containing `Cpc.eo` and its local include dependencies. Every regular file must have a portable relative POSIX path whose segments contain only ASCII letters, digits, `.`, `_` and `-`. Symlinks, devices, sockets and control-character names are invalid. The tree is bounded before hashing at 256 regular files, 1 MiB per file and 4 MiB total; the current CPC tree is far below those bounds, and exceeding them is a policy/dependency-review event rather than silent truncation.

The manifest digest is SHA-256 over the canonical concatenation, in byte-wise sorted relative-path order, of:

```text
<file sha256 lowercase hex>  ./<relative POSIX path>\n
```

This matches ordinary sha256sum output for the restricted portable names while remaining implementation-independent. The first pilot may pin the digest measured in the candidate assessment, but the implementation must document and test the canonical algorithm rather than shelling out to `find` in the consumer path.

## Checker execution

`external-artifact-recheck` writes the consumer-extracted `input.smt2` and strict proof body into a fresh host-owned temporary directory with restrictive permissions, then runs the pinned checker once through `AttemptRunner`:

```text
ethos \
  --require-proof-of-false \
  --include=<signature-root>/Cpc.eo \
  --reference=<tempdir>/input.smt2 \
  <tempdir>/proof.cpc
```

The invocation is fixed by `checker.kind`; there is no policy-supplied argv tail. The runner applies the declared timeout and memory ceiling, network isolation, filesystem-write isolation, an empty process environment and a disabled core-file limit; if the core-file limit cannot be disabled, the checker attempt fails closed. Filesystem-read isolation must be extended to the exact checker executable, signature root and temporary input directory before the live pilot; if that boundary cannot be enforced, the checker attempt fails closed rather than running with broad host read access.

Acceptance of the artifact check requires all of:

- process terminal state `exited`;
- exit code 0;
- stdout exactly `correct\n`;
- stderr empty;
- no timeout, cancellation, resource failure or collector truncation.

Any other outcome is failure or inconclusive, never acceptance. Checker diagnostics are not copied into the report because they can echo hostile input or local paths.

## Report boundary

The command emits `mumei.external-artifact-recheck-report/v1` with digest-level consistency facts, checker identity digests, the normalized attempt outcome and explicit `checks_not_performed`. The minimum closed shape is:

```json
{
  "schema_version": "mumei.external-artifact-recheck-report/v1",
  "outcome": "rechecked",
  "capture": {
    "adapter_id": "cvc5cli-pilot",
    "source_sha256": "<64 lowercase hex>",
    "stdout_sha256": "<64 lowercase hex>",
    "artifact_sha256": "<64 lowercase hex>",
    "artifact_size_bytes": 54367
  },
  "consistency": {
    "capture_members_valid": true,
    "evidence_json_decode_valid": true,
    "adapter_binding_valid": true,
    "source_binding_valid": true,
    "input_binding_valid": true,
    "witness_binding_valid": true,
    "input_contract_valid": true,
    "proof_envelope_valid": true
  },
  "checker": {
    "kind": "ethos-cpc-reference/v1",
    "executable_sha256": "<64 lowercase hex>",
    "signature_manifest_sha256": "<64 lowercase hex>",
    "terminal_state": "exited",
    "exit_code": 0,
    "stdout_exactly_correct": true,
    "stderr_empty": true
  },
  "failure_reasons": [],
  "checks_not_performed": [
    "claim_truth",
    "semantic_correspondence",
    "producer_authenticity",
    "freshness",
    "proof_grade",
    "core_acceptance_authority",
    "cpc_calculus_soundness",
    "organizational_checker_independence",
    "checker_runtime_library_pinning"
  ]
}
```

`outcome` is either `rechecked` or `not_rechecked`; `failure_reasons` is a bounded machine-readable enum list, never checker text. `rechecked` requires every consistency boolean true. `not_rechecked` deliberately does not distinguish an invalid proof from a checker timeout, crash, pin mismatch or malformed bundle: those are all merely absence of consumer recheck evidence. The initial failure enum is closed:

```text
missing_artifact_stream
empty_artifact
incomplete_artifact
oversized_artifact
invalid_capture_member
capture_digest_mismatch
invalid_evidence_json
adapter_binding_mismatch
source_binding_mismatch
input_extraction_failed
input_contract_violation
specification_binding_mismatch
witness_shape_invalid
witness_digest_mismatch
artifact_paths_not_empty
proof_envelope_invalid
checker_pin_mismatch
signature_pin_mismatch
checker_timeout
checker_nonzero_exit
checker_output_mismatch
checker_stderr_nonempty
checker_cancelled
checker_resource_failure
```

`checks_not_performed` must state at least:

```text
claim_truth
semantic_correspondence
producer_authenticity
freshness
proof_grade
core_acceptance_authority
cpc_calculus_soundness
organizational_checker_independence
checker_runtime_library_pinning
```

A successful report means only this: under the pinned Ethos executable and pinned CPC signature, the pinned complete cvc5 stdout artifact contains a CPC proof whose assumptions are reference-bound to the pinned strict input bytes, and the strict input bytes are digest-bound to the pinned Evidence specification. It does not validate `.mm` correspondence or make the adapter a proof backend.

## Composition with Evidence acceptance

Artifact recheck is conjunctive with, never a replacement for, existing Evidence acceptance and consumer trust policy checks. A valid artifact must not rescue:

- an invalid Evidence representation;
- requirement mismatch;
- wrong subject or specification digest;
- mismatched witness digest;
- `assumed` correspondence the consumer did not explicitly allow;
- missing producer signature, stale Evidence or revoked producer key.

For the feasibility pilot, automation may promote a gate triple only when all independent lanes pass:

1. Core Evidence requirement-list acceptance is `accepted`;
2. external artifact recheck succeeds;
3. the Core consumer trust policy check succeeds when producer authenticity/freshness are required;
4. the exported artifact capture bundle and acceptance triple are digest-consistent.

Because the first slice keeps artifact recheck outside `mumei claims`, the exported triple alone is not portable evidence that artifact recheck happened. This is acceptable only for a host-local feasibility pilot in which the operator treats the orchestrating consumer as part of the consumer-side enforcement boundary. Portable consumer evidence requires either a signed/checkable artifact-check descriptor or later Core typed acceptance integration; both remain roadmap work, not implicit consequences of this design.

## Negative controls

The implementation lane must cover at least:

- no artifact stream, empty artifact and fd held open by a grandchild;
- artifact over the byte cap and collector truncation;
- stale capture bundle after a failed run;
- manifest digest mismatch, missing member, extra member, symlinked member and non-regular member;
- wrong source digest, wrong specification digest and wrong witness digest;
- duplicate or additional external witnesses and nonempty `artifact_paths`;
- multiple/no extraction blocks and unsupported SMT-LIB commands;
- wrong proof for the input, corrupted proof body, missing final proof step and malformed stdout envelope;
- checker executable or signature digest drift;
- checker nonzero exit, crash, stderr output, timeout and exact-output mismatch;
- valid artifact plus invalid Evidence or requirement mismatch.

## Implementation order

1. Add `fd-append-argv/v1` capture to the runner/schedule boundary and capture-bundle export tests.
2. Add policy/schema parsing, capture validation, strict extraction and report emission without checker execution.
3. Add checker execution through `AttemptRunner` with digest pins, extended read-isolation roots and negative controls.
4. Add a cvc5 pilot adapter fixture that feeds the strict input bytes to cvc5 on stdin with fixed arguments (`--produce-proofs --no-proof-allow-trust --dump-proofs --proof-format-mode=cpc --proof-print-reference`), forwards complete cvc5 stdout to the artifact fd while emitting Evidence on stdout.
5. Only after those lanes exist, evaluate a small live cvc5 CPC/Ethos feasibility run and decide whether a composite export gate is justified.

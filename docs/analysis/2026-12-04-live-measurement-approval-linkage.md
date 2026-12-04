# Live measurement approval linkage and execution preparation (2026-12-04, #1623)

## Approval verification chain

The externally recorded approval is the GitHub issue comment
`https://github.com/mumei-lang/mumei-agent/issues/1623#issuecomment-7406713419`
by `AkiraTamai`. The exact artifact bytes are defined as the comment `body`
string UTF-8 encoded with no added trailing newline; those bytes are vendored
verbatim at `docs/approval/live-backend-measurement-approval.json`
(sha256 `65a089b9f9b2d86f98634cdd5a63166d24d1a7d334219308dc47c9ad0be649bd` —
independently re-fetched and digest-verified).

Verified before execution, fail-closed, machine-checked:

1. the approval artifact digest-matches the registered `approval_artifact_ref`;
2. **registration linkage** (`verify_approval_linkage` hardening): the approval
   JSON's `registration_sha256` equals the sha256 of the exact pre-approval
   registration bytes (`621b59d0…`, vendored at
   `docs/approval/live-backend-preregistration-exact-identity-pinned.json`),
   and the approved registration differs from those bytes only in the three
   transition keys (`registration_status` / `execution_permitted` /
   `approval_artifact_ref`). An approval issued for a different or mutated
   registration — changed cost controls, input digests, backend identity,
   stop policy — can never be reused;
3. cost envelope correspondence: the approval's `cost_limits` match the
   registration exactly (ceiling $5.00, 1 attempt, 1 iteration per case,
   ≤71 cases, 4096 max tokens per attempt, $0.05 conservative per-attempt
   upper bound);
4. backend identity correspondence: approval `openai` / `gpt-6-luna` matches
   the registration exactly;
5. input digests verify byte-for-byte before any network access (driver);
6. deterministic fixture controls must match before interpretation (driver).

## What the execution is

Case-cap honesty: the pinned measurement-rows input is the
`replacement-iteration-measurement-rows/v1` wrapper (213 rows); within the
approved `max_total_cases: 71` exactly **8 rows are iteration-justified**, and
the approved `max_attempts: 1` means at most one of them is attempted.
Non-justified and unreached rows are explicitly classified
(`not_applicable_no_iteration_justification` / `not_attempted`) — never
counted as success or as semantic outcomes.

Prompt construction (production-path conformance): the prompt sent to the
backend is the canonical JSON of the same replacement-input artifact shape
`agent.draft_replacement_input.build_replacement_input` produces —
digest-pinned benchmark draft atoms, quoted validation findings and
refinement candidates as prompt auxiliaries, prohibitions, the honesty
boundary, and the output-only-JSON instruction. Every digest pinned in the
row's evidence_refs (and in the candidates artifact's validation refs) is
re-verified against the supplied exact bytes before the prompt exists; any
missing artifact, digest mismatch, or ambiguous binding fails the row closed
as `input_not_established` before any cost is spent. Reports record the
prompt sha256 plus construction provenance — never raw prompt text. All
prompt content derives exclusively from the committed public benchmark
fixture and machine artifacts.

Output classification honesty: `validated` means schema-validatable output
only — the production `extract_draft_bytes` shape (top-level object,
non-empty atoms list of objects, each with a non-empty `name` string and
requires/ensures present as string or string list). Empty atoms, missing or
non-string identity, and malformed clauses classify as
`malformed_or_schema_invalid_output`, never as validated. Validated output
is never semantic correctness, approval, adequacy, or evidence — validation
statuses are recorded separately. Draft atoms in the prompt are
deterministically normalized to the production `name`-keyed schema so the
backend output can round-trip the production acceptance path.

Endpoint pinning: the approval pins provider `openai` without an endpoint.
For this approved run the endpoint is fixed to `https://api.openai.com/v1`
and any `LLM_BASE_URL` override is refused — an override could redirect the
prompt to a host outside the approved scope.

Production-path conformance of the measurement channel: the transport
receives the exact production `build_messages(artifact)` composition — the
same system text plus the canonical user artifact — because measurement of
the production replacement generation path requires the production message
composition (backend behavior is message-composition dependent). The
artifact passes `validate_replacement_input_artifact` before the prompt
exists; invalid artifacts fail closed before cost. Output classification
delegates its schema gate to production `extract_draft_bytes` itself, so
the measurement schema IS the production acceptance schema.

Operational robustness: a validation-path exception never crashes the
one-shot run — the row is explicitly recorded as
`validation_operational_error`, preserving negative evidence.

Execution provenance: the report records the exact merged commit SHA and
whether the working tree was clean or dirty (state classification only —
never content), because measurement semantics depend on the exact code
revision beyond the input/registration digests.

One single-step measurement run, outside CI, within the approved envelope:
at most 1 transport attempt total (the approved `max_attempts` is 1), worst-case
cost bounded pre-attempt by the conservative upper bound. Only
iteration-justified rows are replacement candidates — non-justified rows are
never attempted. Raw prompts/responses/credentials are never persisted;
responses are recorded as digests plus classification. Backend failure,
malformed output, no-output and negative outcomes publish at full prominence.

## What it never establishes

Live output is untrusted draft bytes only — never evidence, approval,
correctness, adequacy, defect proof, detection, rejection, or semantic
equivalence. A validated replacement reaching the validation path is routing
evidence at most; routing to review is not detection. There is no
acceptance-rate target, and nothing is re-tuned after seeing results without
a fresh pre-registration.

## Credential handling

The execution reads `OPENAI_API_KEY`/`LLM_API_KEY` from the environment at
runtime; the value is never printed, logged, persisted, or written to any
artifact — only whether a credential is set. Endpoint URLs are printed
without userinfo/query/fragment.

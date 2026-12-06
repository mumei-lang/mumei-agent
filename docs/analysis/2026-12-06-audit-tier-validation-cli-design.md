# Audit tier validation production CLI design (2026-12-06)

## Scope

`agent.audit_tier_validation.validate_report` currently exists as a library and
producer/consumer contract-test boundary, not as a production CLI path. This
document is a design proposal only; no CLI implementation is included. It does
not claim correctness, adequacy, defect truth, or approval.

## Decision needed

There are two different surfaces that could consume validation:

1. **producer-side validation** — `mumei-agent audit` validates the JSON report
   it is about to emit;
2. **consumer-side validation** — a user or CI system validates a previously
   written audit JSON artifact before trusting tier counts or policy.

Treating these as the same surface would confuse producer bugs with consumer
input validation. The design therefore separates them.

## Recommended design

### 1. Mandatory producer self-check inside `mumei-agent audit`

Before any JSON output artifact is written, the audit command should validate
the exact in-memory payload it is about to serialize:

- single-file audit: validate top-level `findings` plus `finding_summary` using
  the existing validator input mapping;
- directory audit: validate every `file_results[]` entry independently, then
  validate the aggregate top-level `findings` plus `finding_summary`;
- operational-output formats that do not carry the fixed keys are not partial
  substitutes: SARIF, human, markdown and text remain renderings, never the
  validation input.

If validation fails, production output is internally inconsistent. The correct
producer behavior is fail-closed:

- do not write the JSON artifact as a valid audit result;
- report the validation problems as an operational error;
- exit `2`, consistent with existing operational/extraction failure semantics;
- never drop, repair, or re-tier contradictory rows to make validation pass.

This is not an opt-in check because silently emitting internally inconsistent
tier metadata would let taxonomy drift launder into consumer trust. If a
compatibility escape hatch is later required, it must be explicit and noisy;
the recommended initial implementation has **no opt-out**.

### 2. Opt-in consumer validator command

Add a separate consumer command, tentatively:

```bash
mumei-agent validate-audit-tiers --input audit.json --format json
```

Recommended semantics:

- input must be a single-file or directory audit JSON artifact carrying the
  fixed audit keys;
- output is the existing `mumei.audit-tier-validation/v1` object, extended only
  with input-shape metadata if needed;
- exit `0` when every applicable report validates;
- exit `1` when input is well-formed JSON but validation returns
  `not_established`;
- exit `2` for missing/unreadable/malformed JSON or an input shape that cannot
  be identified as an audit report;
- never infer missing tiers, never repair schema drift, never emit a pass for
  partial input.

The command is opt-in because it is a consumer tool: existing audit artifact
production should not require a second command. CI systems that consume tier
counts can explicitly use it as a gate.

### 3. No validation of SARIF as the primary contract

SARIF carries per-result tier properties and run-level counts, but it is not
the canonical fixed-key audit artifact. Validating SARIF as if it were the
audit JSON would create a second trust contract. If SARIF validation is later
needed, it should be a separate schema/payload validator, not a loose reuse of
`validate_report`.

## Alternatives considered

| alternative | decision | reason |
| --- | --- | --- |
| validate only in tests | reject | production consumers remain exposed to schema/tier drift |
| validate inside audit but exit 0 | reject | inconsistent metadata would be silently accepted |
| make producer validation opt-in | reject | trust-tier integrity should not depend on remembering a flag |
| make consumer validation mandatory in audit | reject | audit production and artifact consumption are separate operations |
| validate SARIF instead of JSON | reject | SARIF is a rendering/integration format, not the canonical fixed-key artifact |
| automatic repair or tier fallback | reject | repairing contradictory evidence is acceptance-rate-favorable silent suppression |

## Open naming question

The command name `validate-audit-tiers` is a proposal, not final. Before
implementation, `docs/NAMING.md` and the CLI naming tests must decide whether
the verb should instead be `validate-audit` with a tier-specific output schema.
The semantic requirement is stronger than the spelling: the name must not imply
defect truth or approval; it validates internal tier-metadata consistency only.

## Implementation order after approval

1. Add producer-side serialization-time validation with directory recursion and
   regression tests proving contradictory rows exit `2` without being rewritten.
2. Add the opt-in consumer command behind the naming decision above.
3. Regenerate CLI reference docs and run naming/reference/config tests because
   this adds a command/flag surface.
4. Emit no secrets, environment dumps, or path-sensitive data in validation
   output; problems contain schema/metadata facts only.

## Boundary

Validation proves only internal consistency of tier metadata. A consistent but
fabricated report can still pass by design; only independent re-derivation and
verifier-backed evidence constrain that risk. Validation is never approval,
never correctness, never adequacy, and never zero-coverage evidence.

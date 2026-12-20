# Proof-certificate evidence-generation consumption

This note is the mumei-agent consumer contract for the per-atom
`evidence_generation` metadata introduced by Mumei Core as
`mumei.evidence-generation/v1`.

## Rule

Semantic-mode-sensitive consumers understand exactly one evidence-generation
schema: `mumei.evidence-generation/v1`. They fail closed when any consumed atom
or candidate has:

- no `evidence_generation` metadata (`unknown_generation` legacy evidence),
- an unknown schema value (`unsupported_version`),
- malformed v1 metadata or an unknown field in the closed metadata object
  (`malformed`).

Unknown-generation evidence is never inferred, recorded, or reported as a
default semantic mode. Adding metadata to an old certificate by hand is evidence
fabrication and is forbidden; regenerate the certificate with a current Mumei
Core instead.

`evidence_generation` itself is a closed object. Unknown fields inside it are
semantic-bearing extensions because they may change the semantic/checking mode.
They are not silently ignored. Other certificate extension fields, such as Lean
provenance metadata, remain ordinary certificate data unless a future schema
defines them as semantic-bearing; those fields do not bypass the per-atom
evidence-generation gate.


## Fail-closed diagnostic hygiene

Certificate metadata is untrusted input. Evidence-generation blockers therefore
use stable, value-free reasons: they must not echo an unknown schema value, an
unknown extension key, or a raw atom name into stderr, MCP responses,
verify-distribution reports, Lean fallback diagnostics, or blocker JSON rows.
Rows identify offending atoms by flattened certificate position (`atom_index`)
and expose the schema field only for the exact understood v1 constant. This
keeps fail-closed output useful for routing without turning untrusted
certificate content into an output-injection or secret-echo channel.

## Consumer classification

| Path | Classification | Behavior for legacy / unsupported / malformed metadata |
| --- | --- | --- |
| `verify-distribution` proof-certificate independent recheck | Semantic-sensitive | The proof-certificate role is `unsupported` with `unknown_generation_evidence`, `unsupported_evidence_generation_schema`, or `malformed_evidence_generation`; Core `verify-cert` is not used as silent acceptance evidence. |
| Lean bridge certificate, escalation-bundle, and positive Lean-certificate output ingestion (`agent.lean_bridge`) | Semantic-sensitive | The bridge returns a structured failure before invoking mumei-lean, and suppresses legacy/unsupported/malformed positive `lean_verified` output rows instead of exposing them as accepted evidence. |
| Known-witness verification, AI proof repair, and certificate merge | Semantic-sensitive | The entrypoint returns a structured failure or raises `EvidenceGenerationError`; no atom is promoted. AI proof repair also gates each positive bridge row locally before accepting it, so direct entrypoint calls cannot promote legacy/unsupported/malformed positive rows. Merge requires exact metadata on the original certificate and on each consumed positive Lean-certificate row. |
| Forge/proliferate Lean fallback | Semantic-sensitive when a persisted proof-certificate artifact is consumed | `lean_fallback` records the explicit error code and does not promote unknown atoms. The legacy `proof_certificate` key in publish output is a same-run verify report and is never substituted for a certificate. Fallback reloads only the persisted artifact named by `proof_certificate_file`; when that artifact is absent or unreadable, fallback records `no_certificate`/`certificate_input_error` instead of using the report. |
| Forge sibling-lemma extraction through `mumei claims --cert` | Semantic-sensitive persisted-certificate consumption | `_collect_g4_lemmas` validates the generated certificate before passing its path to the separate claims command. Legacy/unsupported/malformed certificates yield no shared lemmas rather than silently grading claims. |
| Spec-health certificate analysis (`check-spec-health`, MCP `check_spec_health`, audit spec health) | Semantic-sensitive when a proof certificate is consumed | CLI/MCP report an explicit error. Audit records `evidence-generation-error`, makes the file unverifiable, and does not report audit success. |
| Publish artifact-path collection/validation (`agent.publish`, `agent.proofcert.artifact_paths_of`) | Integrity/artifact-inventory only | Legacy certificates remain usable because these paths do not consume semantic strength. |
| Old/new certificate drift detection (`detect_spec_drift`) | Content identity/freshness comparison only | Legacy certificates remain usable; content-hash drift is not a semantic-mode judgment. |
| Migration execution certificate path/hash recording | Integrity and artifact provenance only | Legacy certificates remain recordable. `contract_proved` comes from the verification report, not from reinterpretation of certificate semantic metadata. |
| Self-correction summary extraction | Harness metadata only | Legacy certificates remain usable when only `self_correction_summary` is read. |
| Same-run raw `mumei verify --json` stdout reports | Same-run operational report, not an external certificate reload | Not independently gated here. Once a proof certificate, escalation bundle, or Lean certificate is persisted/reloaded and its z3/Lean result is interpreted or promoted, the proof-certificate gate applies. |
| Self-healing/fix-loop `all_verified` and NLAE loss-vector decisions from the just-returned verify report | Same-run operational control flow | Not certificate acceptance evidence. If their output is later exported or bridged as a proof certificate/escalation bundle, that artifact boundary is gated. |
| Forge trust inventory / contract-edit guard `mumei claims` calls without `--cert` | Same-run Core operational flow | Core generates and consumes the certificate inside one claims invocation; the agent does not reread a persisted proof-certificate artifact. Explicit `--cert` artifact use is the semantic-sensitive row above. |
| Publish `proof_certificate` result key | Same-run operational report despite the legacy key name | Never substituted for a proof certificate in Lean fallback; see the persisted-artifact row above. |
| Proliferate scale/report summaries of producer verdicts | Report-only projection / harness metrics | Producer fields such as counts and `all_verified` are preserved as producer output, not independently accepted as semantic evidence. No metadata is invented. |
| NLAE or foreign-code synthetic bridge inputs | Semantic-sensitive when fed to Lean | They are blocked unless they carry genuine regenerated exact-v1 metadata. The consumer must not synthesize metadata to keep these paths green. |

The low-level extraction helpers `iter_atoms` and `extract_unknown_atoms` are
syntax accessors, not an acceptance policy. Callers that make a semantic decision
from the extracted atoms must apply the gate first.

## Test fixture provenance

Positive tests may construct exact-v1 certificates only as explicitly synthetic
fixtures (`tests.evidence_generation_fixtures.synthesize_exact_v1_evidence_certificate`)
or use evidence genuinely regenerated by current Mumei. They must not take a
legacy or old-`mumei_version` fixture and mass-add `evidence_generation` while
retaining that producer identity. Legacy fixtures remain legacy inputs and are
used for fail-closed or freshness/integrity-only regressions.

## Exact-v1 structural validation

The consumer-side validator checks the closed object shape before semantic use:

- `schema` is exactly `mumei.evidence-generation/v1`;
- `semantic_model` contains exactly `integer_encoding` (`int` or `bv64`) and
  `f64_model` (`exact_rational` or `ieee754`);
- `additional_checks` contains exactly the boolean
  `fixed_width_overflow_check`;
- `assurance_checks` contains exactly the boolean `vacuity_check`;
- `execution_envelope` contains exactly `status: "deferred"` and a non-empty
  `detail` string;
- the legacy `encoding` field must agree with
  `semantic_model.integer_encoding`; an omitted legacy encoding is the Core
  default `int`, so it cannot silently correspond to `bv64` metadata.

Consumers that ingest a whole certificate require every atom and candidate
reachable in that certificate, including nested modules and escalation-bundle
candidates, to be exact-v1. Consumers that select candidates before semantic use
apply the same rule to the selected candidate set. A mixture of exact and legacy
atoms inside the consumed evidence is unknown-generation evidence, not partial
default-mode evidence.

Current Core escalation-bundle candidates do not propagate
`evidence_generation`; escalation-bundle ingestion therefore fails closed until
the producer emits that metadata through a regenerated evidence path. This is an
intentional trust-boundary failure, not permission to synthesize metadata in the
consumer.

Import-reused atoms also intentionally omit `evidence_generation` in current
Core output because the importing run must not relabel evidence produced under
another certificate's modes. A certificate containing those atoms is mixed
unknown-generation evidence for semantic-sensitive consumers until the producer
propagates generation identity through regeneration.

## `verify-cert --evidence-pin`

`verify-distribution` can forward `--evidence-pin PATH` to Core
`mumei verify-cert`. mumei-agent does not reimplement the pin comparison; Core is
the adjudicator. The pin file must use `mumei.evidence-pin/v1` and the
certificate must already pass the exact-v1 gate above.

Core's comparison semantics are:

- semantic-model dimensions use exact equality or an explicit `*` wildcard;
- `additional_checks` and `assurance_checks` use minimum-strength requirements
  (`required` accepts only enabled checks; `unconstrained` accepts either);
- execution-envelope policy is outside evidence-pin v1 and must be declared
  separately.

A pin mismatch is not consumable evidence. Even a pin match is only one input to
`verify-cert`; integrity, freshness, verdict/coverage, toolchain, strict Lean
acceptance, and runtime gates can still block consumption. Core reports those
failures in `blocking_checks`; mumei-agent must not treat pin equality as proof
acceptance or as permission to bypass the other checks.

## Solidity guard-trace certificates

Audit and cross-validation can synthesize Solidity guard-trace certificates.
Those certificates do not currently carry Core-generated
`evidence_generation` metadata. They are therefore honest unknown-generation
evidence. Their optional Lean bridge escalation is blocked unless the producer
later emits exact-v1 metadata through a real, regenerated evidence path. The
agent must not invent `int`/`exact_rational` metadata for them merely to keep
the bridge green.

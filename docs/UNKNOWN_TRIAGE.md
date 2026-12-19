# Solver Unknown Triage and Canonical Contract Consumer Interface

`mumei-agent` treats a Z3 `unknown`, timeout, or solver resource-limit outcome as an inconclusive solver outcome, never as a proof failure or proof success. The unknown-triage artifact gives deterministic, machine-readable routing evidence so an orchestrator can choose the next honest action without making the agent a proof approver.

Schema: `mumei-agent.unknown-triage/v1` (`schema/unknown-triage-v1.schema.json`)

## Trust boundary

The artifact is routing evidence only. It is not:

- a proof or refutation;
- approval of a specification, implementation, repair, or LLM candidate;
- evidence of specification adequacy, implementation correctness, termination, resource safety, or runtime behavior;
- a reason to treat a process exit code, finite execution, finite replay, timeout, solver resource exhaustion, secret presence, or LLM output as deductive evidence.

A timeout or resource-limit result remains an operational non-result. It can inform narrowing or escalation, but it never counts as evidence for or against the mathematical claim.

## Category vocabulary

| Category | Meaning | Recommended action |
|---|---|---|
| `quantifier_shape` | Quantifier nesting, alternation, or trigger shape is a likely solver-fragment cause | `fragment_narrowing` |
| `nonlinear_arithmetic` | Nonlinear arithmetic is a likely cause | `lean_escalation` |
| `string_sequence_reasoning` | String or sequence reasoning is a likely cause | `fragment_narrowing` |
| `boundedness_insufficient` | Missing finite bounds or overflow/index discipline is a likely cause | `spec_rewrite` |
| `missing_invariant_or_measure` | Loop/recursive invariant or decreases-measure evidence is missing or suspect | `manual_invariant` |
| `unsupported_semantic_fragment` | The verifier could not encode/check the semantic fragment | `fragment_narrowing` |
| `solver_timeout_or_resource_limit` | Solver timeout/resource budget caused an operational non-result | `fragment_narrowing` |
| `genuinely_hard_mathematical_claim` | No more specific limitation was identified | `lean_escalation` |

The action vocabulary is pinned to:

- `spec_rewrite`
- `fragment_narrowing`
- `manual_invariant`
- `lean_escalation`
- `human_review`

A category can carry alternatives, but the deterministic `recommended_action` is the primary route. `human_review` is always available when the semantic intent is unclear; automation must not silently rewrite a contract merely because the solver returned `unknown`.

## MCP interface

`triage_unknown(report_json, spec_text="")` accepts a `mumei verify` report JSON object and optional source/specification text. It returns:

```json
{
  "ok": true,
  "triage": {
    "schema": "mumei-agent.unknown-triage/v1",
    "triage_status": "unknown_detected",
    "primary_category": "nonlinear_arithmetic",
    "recommended_action": "lean_escalation"
  }
}
```

The output contains stable labels and hygiene flags only. It does not echo source text, report free text, counterexample values, secrets, or environment contents. When full Mumei source is supplied, semantic hint extraction is contract-facing only: implementation bodies, comments, and string literals are suppressed rather than treated as specification evidence.

## Contradiction-first repair handling

Contradiction evidence (`requires_unsat`, `ensures_unsat`, explicit mutually-contradictory constraint evidence, or a vacuous verification context) is a specification failure signal. The heal paths surface `spec_failure` before any repair-success branch can consume the result. A contradiction never makes an arbitrary postcondition true for assurance purposes and never makes a repaired implementation deductively correct.

## Canonical contract inspection consumer interface

The mumei core canonical-contract inspection output is a future input to semantic review. The consumer interface is documented as `mumei.canonical-contract-report/v1` in `schema/canonical-contract-report-v1.schema.json` and exposed descriptively through the MCP tool `get_canonical_contract_input_interface`.

Expected top-level input fields:

| Field | Meaning |
|---|---|
| `schema` | Producer schema marker (`mumei.canonical-contract-report/v1`) |
| `version` | Producer report version |
| `file` | Inspected source file |
| `boundary` | Producer trust-boundary statement |
| `atoms` | Canonical per-atom entries |
| `summary` | Aggregate warning/unlowerable-construct counts |

Expected per-atom fields:

| Field | Meaning |
|---|---|
| `name` | Atom name |
| `surface` | Surface requires/ensures/cover/decreases/effect representation |
| `canonical` | Canonical clauses, quantifiers, verification views, effects, termination data, fragment status, and trust data |
| `canonical_contract_hash` | Hash of the canonical elaborated contract representation |
| `canonical_contract_hash_algorithm` | Hash algorithm used by the producer |
| `canonical_contract_hash_scope` | Exact hash-input scope declared by the producer |
| `atom_content_hash` | Hash of the atom content declared by the producer |
| `warnings` | Machine-readable inspection warnings |

This is an inspection input only. `canonical_contract_hash` is a correspondence key over the producer-declared canonical representation, not a semantic-equivalence hash. mumei-agent may use the report to route semantic review findings, but must not overwrite producer verdicts, treat inspection as proof approval, or convert finite replay/process success into deductive proof.

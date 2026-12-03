# Contract fidelity artifact

`mumei-agent validate-contract-fidelity` emits the additive `mumei-agent.contract-fidelity/v1` artifact ([mumei-agent#1491](https://github.com/mumei-lang/mumei-agent/issues/1491)): a report-only assessment of whether a generated or extracted contract is strong enough to represent intent.

```bash
uv run python -m agent validate-contract-fidelity \
  --contracts-json contracts.json \
  --spec-validation-json specval.json \
  --traceability-json trace.json \
  --mutations-json mutations.json
```

## What it combines

Per contract, a classification in `supported` / `weak` / `unsupported` / `contradicted` / `needs_review`, from three evidence layers:

1. **spec-validation** (`mumei-agent.spec-validation/v1`) — internal consistency and vacuity of the contract as written. Weak/vacuous detection is read from this layer, never reimplemented. Atoms `invalid` → `contradicted`; `warning` → `weak`; missing positive solver evidence blocks `supported`.
2. **requirement-traceability** (`mumei-agent.requirement-traceability/v1`) — requirement coverage. Unformalized requirements mean the contract cannot claim full intent coverage.
3. **mutation/boundary sensitivity** — semantic mutations of the behavior that a strong contract must reject. An accepted should-reject mutation is a fidelity gap → `unsupported`; unrun or absent mutation evidence blocks `supported`.

## Trust boundary

- `supported` never means adequacy to business reality. It means: deterministic extraction, positive solver evidence, complete mutation sensitivity against the tested mutations, and full requirement coverage. Human/domain approval remains external evidence.
- Mutation rejection is sensitivity evidence, not semantic equivalence — a rejected mutation shows the contract notices that change, nothing more.
- LLM-produced contract text caps at `needs_review` unless independently checked; solver validation establishes internal consistency of the extracted model, not fidelity to the source.
- Fail closed: missing inputs are explicit `not_established` in the artifact — never a silent pass, never omission. This is report-only: findings never fail the process (exit 0); input errors exit 2.
- Additive: no audit keys, proof verdicts, fingerprints, gate order or exit-code semantics of existing surfaces change.

## Non-goals for this slice

- No automatic weakening, rewriting, or approval of specifications
- No mandatory CI gate
- No claim that mutation testing proves semantic equivalence

## Deterministic evidence assembly (workflow slice)

`agent.mutation_producer.assemble_fidelity_inputs(spec_path, mumei_bin=...)` runs the full deterministic loop for one `.mm` file: spec-validation plus produced mutation evidence plus optional traceability, assembled into the fidelity artifact. The producer (`deterministic-operator-mutations/v1`) mutates body operators (`+`/`-`/`*` substitution) and observes verification:

- mutant rejected → the contract notices the change — sensitivity evidence
- mutant accepted → the contract is blind to it — a fidelity gap
- mutant invalid (unparseable verdict, verifier unavailable, requires-unsat rejection independent of the body change) → excluded, never counted either way

Two evidence-boundary decisions baked into the producer:

- **vacuity analysis is disabled when verifying mutants.** A vacuous contract fails verification regardless of the body, so its diagnostic would masquerade as sensitivity. The sensitivity question is purely whether postconditions hold against the mutated body — which correctly shows `ensures: true` accepting every mutant.
- **requires-unsat rejection invalidates the mutant** rather than counting as rejection, because that failure is independent of the body change.

Mutation evidence is attributed per atom, and unattributed suites cannot evidence atoms they never ran against.

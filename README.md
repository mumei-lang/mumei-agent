# Mumei Agent

Mumei Agent connects existing source code and specifications to Mumei verification workflows. It proposes candidate contracts, code repairs, and observations; it is not a proof authority.

## Why use it

- Audit Python, Rust, TypeScript, Go, and Solidity without starting from a `.mm` file.
- Keep deterministic verifier findings distinct from LLM-generated hypotheses.
- Orchestrate extraction, migration, repair, and MCP tools; consumers decide what evidence to accept.

## Ecosystem

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 240}}}%%
flowchart TB
  dev["<b>Developer or AI coding agent</b><br/>[Person]"]
  subgraph eco["Mumei ecosystem [Software System]"]
    agent["<b>mumei-agent</b><br/>[Container: Python CLI, MCP]<br/>Proposes: audit, extract-spec, migrate, heal"]
    core["<b>mumei</b><br/>[Container: Rust CLI, Z3]<br/>Decides .mm contracts"]
    lean["<b>mumei-lean</b><br/>[Container: Python, Lean 4]<br/>Decides selected Z3 unknowns"]
    demo["<b>mumei-demo</b><br/>[Container: scenarios, benchmarks]<br/>Measures; never strengthens evidence"]
  end
  llm["<b>LLM provider</b><br/>[External System, optional]"]
  ci["<b>Consumer or CI</b><br/>[External System]<br/>verify-cert, claims"]
  dev -- "existing code or spec" --> agent
  dev -- ".mm contracts" --> core
  agent -- "candidate .mm" --> core
  agent -. "generation, repair" .-> llm
  core -- "unknown obligations" --> lean
  lean -- "lean_verified" --> core
  core -- "counterexample → heal" --> agent
  core -- "proof certificate" --> ci
  demo -. "measures" .-> core
  classDef person fill:#08427b,stroke:#073b6f,color:#fff
  classDef container fill:#438dd5,stroke:#3c7fc0,color:#fff
  classDef ext fill:#999999,stroke:#8a8a8a,color:#fff
  class dev person
  class agent,core,lean,demo container
  class llm,ci ext
  style eco fill:none,stroke:#444,stroke-dasharray:5 5
```

Zoom in or out: [C4 context, container and component views](https://github.com/mumei-lang/mumei/blob/develop/docs/ARCHITECTURE.md#c4-views).

Across the ecosystem, LLMs, agents, and adapters propose; Mumei Core + Z3, the Lean kernel, and explicit acceptance rules decide; the demo measures results and never strengthens evidence. See the canonical [Verification-Native boundary](https://github.com/mumei-lang/mumei/blob/develop/docs/VERIFICATION_NATIVE.md).

| Repository | Role | Authority | Start here when |
| --- | --- | --- | --- |
| [`mumei`](https://github.com/mumei-lang/mumei) | Language, Z3 verifier, compiler, proof certificates and evidence checks | Decides: Core + Z3 and explicit acceptance rules | you write or verify `.mm` contracts |
| **[`mumei-agent`](https://github.com/mumei-lang/mumei-agent)** | Audit, specification extraction, generation, repair and verifier orchestration (CLI and MCP) | Proposes: candidates and observations only | you start from existing code or a natural-language spec |
| [`mumei-lean`](https://github.com/mumei-lang/mumei-lean) | Lean 4 backend for obligations Z3 leaves `unknown` | Decides selected obligations: Lean kernel, then Mumei acceptance | Z3 returns `unknown`, or you want a dual check |
| [`mumei-demo`](https://github.com/mumei-lang/mumei-demo) | Reproducible scenarios, benchmark lanes and negative controls | Measures: never strengthens evidence | you want evidence of what works and what does not |

## Trust boundary

Agent outputs are proposals and observations. Mumei Core, Z3, Lean, and explicit consumer acceptance rules decide which evidence can support a claim.

`--enable-body-port` checks an LLM-translated port, not the original foreign code. `--enable-native-replay` is a finite observation of selected executions, not semantic equivalence.

## Try it

Find a crash in existing code without tests, specs or an LLM key (needs `mumei` and [`uv`](https://docs.astral.sh/uv/)). This Go function returns the last element, but crashes with `index out of range` when `values` is empty:

```go
// last.go
package lists

func last(values []int) int {
	return values[len(values)-1]
}
```

```bash
uv tool install git+https://github.com/mumei-lang/mumei-agent   # once
mumei-agent audit --code-file last.go --format text
```

```text
verification_status: refuted
verification_violations: ['Go function `last` can index `values[len(values)-1]` without a bounds contract (Z3 counterexample: len_values=0)']
```

- `refuted`: some input makes `last` crash.
- `len_values=0`: that input is an empty slice, `last([]int{})`.
- Tests check only the inputs you wrote; audit checks every input.
- Add `if len(values) == 0 { return 0 }` and rerun: `verification_status: verified`.

**Next steps:**

- `migrate-suggest` → `heal` turn findings into a `.mm` candidate and repair it. Plain `audit` writes no `.mm` files; use the subcommands or `--auto-migrate` / `--auto-heal`. LLM-backed generation and repair need `LLM_API_KEY` (or `OPENAI_API_KEY`).
- Supported-code `extract-spec` is deterministic and keyless.
- Docstring-only Python intent can stay `verified`; `next_steps` marks it underspecified.

Audit reports retain the stable keys `spec_health_issues`, `verification_violations`, `verification_status`, `cross_validation_gaps`, `next_steps`, `migration_hints`, `healed_files`, `heal_errors`, and `trusted_atoms`.

## Commands

Invoke every CLI subcommand as `uv run python -m agent <subcommand>`.

<table>
<thead><tr><th>Purpose</th><th>Subcommands and descriptions</th></tr></thead>
<tbody>
<tr><th scope="row">Audit &amp; validation</th><td>
<code>audit</code> — Audit existing code; optional migration/healing.<br><code>check-spec-health</code> — Find contradictions, overconstraints, and vacuity.<br><code>classify-failure</code> — Emit report-only failure classification.
<code>cross-validate</code> — Compare a `.mm` spec with implementation code.<br><code>harvest-tests</code> — Harvest deterministic Python/Rust test observations.<br><code>observe-tests</code> — Check harvested observations against atoms.
<code>validate-audit-tiers</code> — Check audit evidence-tier metadata.<br><code>validate-code</code> — Infer and verify contracts from foreign code.<br><code>validate-code-to-spec</code> — Detect code/spec drift.
<code>validate-contract-fidelity</code> — Assess whether contracts represent intent.<br><code>validate-spec</code> — Check natural-language specification health.<br><code>validate-spec-artifact</code> — Check spec consistency and vacuity boundaries.
<code>validate-spec-to-code</code> — Report missing implementation constraints.<br><code>verify-conformance</code> — Report natural-language spec-to-code conformance.<br><code>verify-traceability</code> — Report bidirectional spec/code traceability.
</td></tr>
<tr><th scope="row">Specification</th><td>
<code>discover-spec</code> — Mine requirements, acquire a spec, and emit traceability.<br><code>extract-spec</code> — Extract a spec from natural language; optionally generate and verify code.<br><code>migrate-suggest</code> — Generate `.mm` migration skeletons.
<code>mine-requirements</code> — Find atomic requirement candidates in text.<br><code>refine-review</code> — Diff requirement revisions for human review.<br><code>refine-spec</code> — Refine a spec with guards and acceptance checks.
</td></tr>
<tr><th scope="row">Generation &amp; repair</th><td>
<code>forge</code> — Generate verified standard-library atoms from task specs.<br><code>generate</code> — Generate Mumei code from a JSON spec.<br><code>heal</code> — Run the repair pipeline on `.mm` source.
<code>proliferate</code> — Coordinate gap analysis, generation, checks, and repair.<br><code>propose</code> — Turn standard-library gaps into forge tasks.<br><code>publish</code> — Run the autonomous generate/verify/delivery workflow.
<code>self-correct</code> — Iteratively repair `.mm` using verification feedback.
</td></tr>
<tr><th scope="row">Lean escalation &amp; MCP</th><td>
<code>mcp-server</code> — Expose agent tools over MCP stdio.
</td></tr>
<tr><th scope="row">Evidence &amp; conformance</th><td>
<code>binding-eval</code> — Bind a subject document to declared record bytes.<br><code>evidence-accept-list</code> — Normalize requirements for a saved evidence list.<br><code>evidence-acceptance-eval</code> — Evaluate a Core acceptance descriptor.
<code>evidence-check</code> — Check a declared Core Evidence representation.<br><code>evidence-check-accept</code> — Evaluate a check against its saved attempt sequence.<br><code>evidence-check-adapter</code> — Check adapter-manifest representation and consistency.
<code>evidence-check-attempt-acceptance</code> — Check saved acceptance representation and producer consistency.<br><code>evidence-check-consistency</code> — Check cross-record list consistency.<br><code>evidence-check-list</code> — Check an Evidence list envelope.
<code>evidence-check-schedule</code> — Check attempt-schedule representation.<br><code>evidence-compare</code> — Compare bound subject/spec claims across records.<br><code>evidence-identity-check</code> — Check source binding to a declared file.
<code>evidence-producer-check</code> — Check provenance against producer expectations.<br><code>freshness-eval</code> — Evaluate freshness against a declared reference time.<br><code>recovery-eval</code> — Evaluate performed checks across supporting records.
<code>signature-eval</code> — Evaluate a producer-signature envelope.<br><code>signature-sign</code> — Sign a record digest in a detached envelope.<br><code>signature-verify</code> — Verify a detached signature.
<code>verify-accept</code> — Evaluate source-evidence acceptance.<br><code>verify-attempt</code> — Produce source evidence as a declared attempt.<br><code>verify-distribution</code> — Verify a distribution through declared consumer routes.
<code>verify-plan</code> — Plan a route through the verifier registry.<br><code>verify-recheck</code> — Recheck source evidence against current inputs.<br><code>verify-schedule</code> — Run a declared adapter schedule.
</td></tr>
<tr><th scope="row">Native artifacts</th><td>
<code>external-artifact-recheck</code> — Validate a captured artifact under consumer policy.<br><code>external-evidence-composite-gate</code> — Require correspondence, artifact recheck, and Core acceptance.<br><code>native-accept</code> — Evaluate native artifact acceptance.
<code>native-artifact-recheck</code> — Reproduce a pinned object and executable.<br><code>native-attempt</code> — Produce a native bundle as a declared attempt.<br><code>native-check</code> — Check bundle snapshot identities against a build ID.
<code>native-evidence-accept</code> — Accept saved native Evidence after fresh checks.<br><code>native-evidence-recheck</code> — Replay saved native Evidence through a fresh recheck.<br><code>native-exit-status-accept</code> — Accept after the exit-status pin check.
<code>native-exit-status-recheck</code> — Compare execution exit status with its pin.<br><code>native-machine-tv-recheck</code> — Recheck the bounded machine-code TV profile.<br><code>native-object-accept</code> — Accept bounded object-stage evidence.
<code>native-object-acceptance-recheck</code> — Replay a saved object-acceptance descriptor.<br><code>native-object-recheck</code> — Recheck bounded object correspondence.<br><code>native-observations-accept</code> — Accept pinned exit/stdout/stderr observations.
<code>native-observations-recheck</code> — Recheck combined runtime observations.<br><code>native-recheck</code> — Recheck native consumer evidence.<br><code>native-source-recheck</code> — Recheck the source snapshot and postcondition.
<code>native-stderr-accept</code> — Accept after the stderr pin matches.<br><code>native-stderr-recheck</code> — Compare stderr digest with its pin.<br><code>native-stdout-accept</code> — Accept after the stdout pin matches.
<code>native-stdout-recheck</code> — Compare stdout digest with its pin.<br><code>semantic-correspondence-recheck</code> — Recheck correspondence without running a solver.
</td></tr>
<tr><th scope="row">Summary adapters &amp; utilities</th><td>
<code>analyze-std-gaps</code> — Analyze standard-library roadmap gaps.<br><code>config</code> — Show effective settings and their sources.<br><code>harness-ablation</code> — Compare harness metrics across profiles.
<code>health</code> — Measure standard-library proof health.<br><code>scale-report</code> — Report composability and trust-surface measurements.<br><code>summaries-plan</code> — Plan a declared summary-derivation route.
<code>go-summaries</code> — Derive Go dependency summaries.<br><code>go-summaries-accept</code> — Accept one Go summary under a whole-context check.<br><code>go-summaries-attempt</code> — Run Go summary derivation as a declared attempt.
<code>go-summaries-check</code> — Check a Go manifest against fresh derivation.<br><code>go-summaries-reuse</code> — Reuse unchanged Go summaries.<br><code>go-summaries-reuse-attempt</code> — Run declared Go summary reuse as an attempt.
<code>rust-bindings</code> — Emit conservative Rust lexical bindings.<br><code>rust-summaries</code> — Emit conservative Rust dependency summaries.<br><code>rust-summaries-accept</code> — Accept one Rust summary under a whole-context check.
<code>rust-summaries-attempt</code> — Run Rust summary derivation as a declared attempt.<br><code>rust-summaries-check</code> — Check a Rust manifest against fresh derivation.<br><code>rust-summaries-reuse</code> — Reuse unchanged Rust summaries.
<code>rust-summaries-reuse-attempt</code> — Run declared Rust summary reuse as an attempt.<br><code>sol-bindings</code> — Emit conservative Solidity lexical bindings.<br><code>sol-summaries</code> — Emit conservative Solidity dependency summaries.
<code>sol-summaries-accept</code> — Accept one Solidity summary under a whole-context check.<br><code>sol-summaries-attempt</code> — Run Solidity summary derivation as a declared attempt.<br><code>sol-summaries-check</code> — Check a Solidity manifest against fresh derivation.
<code>sol-summaries-reuse</code> — Reuse unchanged Solidity summaries.<br><code>sol-summaries-reuse-attempt</code> — Run declared Solidity summary reuse as an attempt.<br><code>ts-bindings</code> — Emit conservative TypeScript lexical bindings.
<code>ts-summaries</code> — Emit conservative TypeScript dependency summaries.<br><code>ts-summaries-accept</code> — Accept one TypeScript summary under a whole-context check.<br><code>ts-summaries-attempt</code> — Run TypeScript summary derivation as a declared attempt.
<code>ts-summaries-check</code> — Check a TypeScript manifest against fresh derivation.<br><code>ts-summaries-reuse</code> — Reuse unchanged TypeScript summaries.<br><code>ts-summaries-reuse-attempt</code> — Run declared TypeScript summary reuse as an attempt.
</td></tr>
</tbody>
</table>

## MCP

Install the optional extra with `uv sync --extra mcp`; the `mumei-agent-mcp` entry point starts the agent MCP server. It works with MCP clients such as Claude Code, Devin, and Codex; see the [MCP server guide](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/MCP_SERVER.md).

## Documentation

- **Start:** [CLI guide](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CLI_GUIDE.md) · [Configuration](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CONFIGURATION.md)
- **Use:** [Audit contract](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/AUDIT_CONTRACT.md) · [MCP server](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/MCP_SERVER.md)
- **Reference:** [CLI options](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CLI_REFERENCE.md) · [Environment variables](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/ENV_REFERENCE.md)
- **Trust & design:** [Verification workflow](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/VERIFICATION_WORKFLOW_GUIDE.md) · [Lean fallback](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/LEAN_FALLBACK.md)
- **Project:** [Roadmap](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/ROADMAP.md) · [Changelog](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CHANGELOG.md)

The complete categorized guide is in [docs/README.md](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/README.md).

## License

[Apache-2.0](https://github.com/mumei-lang/mumei-agent/blob/develop/LICENSE)

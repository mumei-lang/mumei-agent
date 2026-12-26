# Mumei Agent

Mumei Agent connects existing source code and specifications to Mumei verification workflows. It proposes candidate contracts, code repairs, and observations; it is not a proof authority.

## Why use it

- Audit Python, Rust, TypeScript, Go, and Solidity without starting from a `.mm` file.
- Keep deterministic verifier findings distinct from LLM-generated hypotheses.
- Orchestrate extraction, migration, repair, and MCP tools; consumers decide what evidence to accept.

## Ecosystem

![Mumei ecosystem: mumei-agent proposes, mumei and mumei-lean decide, mumei-demo measures](docs/assets/ecosystem.svg)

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

Audit the linked Go fixture without an LLM, then request a deterministic migration suggestion:

```bash
uv sync
```

Save [scenarios/no_mm_audit/buggy_nth.go](https://github.com/mumei-lang/mumei-demo/blob/main/scenarios/no_mm_audit/buggy_nth.go) as `nth.go`:

```go
package lists

func nth(values []int, idx int) int {
    return values[idx]
}
```

```bash
MUMEI_BIN="$HOME/repos/mumei/target/debug/mumei" uv run python -m agent audit --code-file nth.go --language go --format json --output report.json
python -c 'import json; r=json.load(open("report.json")); print("verification_status=" + r["verification_status"] + "; verification_violations=" + str(r["verification_violations"]))'
uv run python -m agent migrate-suggest --code-file nth.go --language go --output generated/mm
```

```text
verification_status=refuted; verification_violations=['Go function `nth` can index `values[idx]` without a bounds contract (Z3 counterexample: idx=-1, len_values=0)']
"migration_hints": []
```

- Set `MUMEI_BIN` to the Mumei binary; audit needs it for verifier checks. This deterministic/no-LLM suggestion run emitted no `.mm` skeleton.

## Start from existing code

- No `.mm` is needed: audit → `migrate-suggest` → `heal`. Plain audit writes no migration or healed `.mm` files; use explicit subcommands or `--auto-migrate` / `--auto-heal`.
- `extract-spec` deterministically extracts supported source contracts without a provider key. LLM-backed extraction, generation, and healing use `LLM_API_KEY` or the `OPENAI_API_KEY` fallback; `LLM_BASE_URL`, `LLM_MODEL`, and `MUMEI_LLM_PROFILE` configure the provider.
- Python docstring-only intent can remain `verified`; `next_steps` marks it underspecified. Audit does not infer intent from the docstring.

Audit reports retain the stable keys `spec_health_issues`, `verification_violations`, `verification_status`, `cross_validation_gaps`, `next_steps`, `migration_hints`, `healed_files`, `heal_errors`, and `trusted_atoms`.

## Commands

Invoke every CLI subcommand as `uv run python -m agent <subcommand>`.

<table>
<thead><tr><th>Purpose</th><th>Subcommands and descriptions</th></tr></thead>
<tbody>
<tr><th scope="row">Audit &amp; validation</th><td>
<code>audit</code> — Audit existing code; optional migration/healing.<br><code>check-spec-health</code> — Find contradictions, overconstraints, and vacuity.<br>
<code>classify-failure</code> — Emit report-only failure classification.<br><code>cross-validate</code> — Compare a `.mm` spec with implementation code.<br>
<code>harvest-tests</code> — Harvest deterministic Python/Rust test observations.<br><code>observe-tests</code> — Check harvested observations against atoms.<br>
<code>validate-audit-tiers</code> — Check audit evidence-tier metadata.<br><code>validate-code</code> — Infer and verify contracts from foreign code.<br>
<code>validate-code-to-spec</code> — Detect code/spec drift.<br><code>validate-contract-fidelity</code> — Assess whether contracts represent intent.<br>
<code>validate-spec</code> — Check natural-language specification health.<br><code>validate-spec-artifact</code> — Check spec consistency and vacuity boundaries.<br>
<code>validate-spec-to-code</code> — Report missing implementation constraints.<br><code>verify-conformance</code> — Report natural-language spec-to-code conformance.<br>
<code>verify-traceability</code> — Report bidirectional spec/code traceability.
</td></tr>
<tr><th scope="row">Specification</th><td>
<code>discover-spec</code> — Mine requirements, acquire a spec, and emit traceability.<br><code>extract-spec</code> — Extract a spec from natural language; optionally generate and verify code.<br>
<code>migrate-suggest</code> — Generate `.mm` migration skeletons.<br><code>mine-requirements</code> — Find atomic requirement candidates in text.<br>
<code>refine-review</code> — Diff requirement revisions for human review.<br><code>refine-spec</code> — Refine a spec with guards and acceptance checks.
</td></tr>
<tr><th scope="row">Generation &amp; repair</th><td>
<code>forge</code> — Generate verified standard-library atoms from task specs.<br><code>generate</code> — Generate Mumei code from a JSON spec.<br>
<code>heal</code> — Run the repair pipeline on `.mm` source.<br><code>proliferate</code> — Coordinate gap analysis, generation, checks, and repair.<br>
<code>propose</code> — Turn standard-library gaps into forge tasks.<br><code>publish</code> — Run the autonomous generate/verify/delivery workflow.<br>
<code>self-correct</code> — Iteratively repair `.mm` using verification feedback.
</td></tr>
<tr><th scope="row">Lean escalation &amp; MCP</th><td>
<code>mcp-server</code> — Expose agent tools over MCP stdio.
</td></tr>
<tr><th scope="row">Evidence &amp; conformance</th><td>
<code>binding-eval</code> — Bind a subject document to declared record bytes.<br><code>evidence-accept-list</code> — Normalize requirements for a saved evidence list.<br>
<code>evidence-acceptance-eval</code> — Evaluate a Core acceptance descriptor.<br><code>evidence-check</code> — Check a declared Core Evidence representation.<br>
<code>evidence-check-accept</code> — Evaluate a check against its saved attempt sequence.<br><code>evidence-check-adapter</code> — Check adapter-manifest representation and consistency.<br>
<code>evidence-check-attempt-acceptance</code> — Check saved acceptance representation and producer consistency.<br><code>evidence-check-consistency</code> — Check cross-record list consistency.<br>
<code>evidence-check-list</code> — Check an Evidence list envelope.<br><code>evidence-check-schedule</code> — Check attempt-schedule representation.<br>
<code>evidence-compare</code> — Compare bound subject/spec claims across records.<br><code>evidence-identity-check</code> — Check source binding to a declared file.<br>
<code>evidence-producer-check</code> — Check provenance against producer expectations.<br><code>freshness-eval</code> — Evaluate freshness against a declared reference time.<br>
<code>recovery-eval</code> — Evaluate performed checks across supporting records.<br><code>signature-eval</code> — Evaluate a producer-signature envelope.<br>
<code>signature-sign</code> — Sign a record digest in a detached envelope.<br><code>signature-verify</code> — Verify a detached signature.<br>
<code>verify-accept</code> — Evaluate source-evidence acceptance.<br><code>verify-attempt</code> — Produce source evidence as a declared attempt.<br>
<code>verify-distribution</code> — Verify a distribution through declared consumer routes.<br><code>verify-plan</code> — Plan a route through the verifier registry.<br>
<code>verify-recheck</code> — Recheck source evidence against current inputs.<br><code>verify-schedule</code> — Run a declared adapter schedule.
</td></tr>
<tr><th scope="row">Native artifacts</th><td>
<code>external-artifact-recheck</code> — Validate a captured artifact under consumer policy.<br><code>external-evidence-composite-gate</code> — Require correspondence, artifact recheck, and Core acceptance.<br>
<code>native-accept</code> — Evaluate native artifact acceptance.<br><code>native-artifact-recheck</code> — Reproduce a pinned object and executable.<br>
<code>native-attempt</code> — Produce a native bundle as a declared attempt.<br><code>native-check</code> — Check bundle snapshot identities against a build ID.<br>
<code>native-evidence-accept</code> — Accept saved native Evidence after fresh checks.<br><code>native-evidence-recheck</code> — Replay saved native Evidence through a fresh recheck.<br>
<code>native-exit-status-accept</code> — Accept after the exit-status pin check.<br><code>native-exit-status-recheck</code> — Compare execution exit status with its pin.<br>
<code>native-machine-tv-recheck</code> — Recheck the bounded machine-code TV profile.<br><code>native-object-accept</code> — Accept bounded object-stage evidence.<br>
<code>native-object-acceptance-recheck</code> — Replay a saved object-acceptance descriptor.<br><code>native-object-recheck</code> — Recheck bounded object correspondence.<br>
<code>native-observations-accept</code> — Accept pinned exit/stdout/stderr observations.<br><code>native-observations-recheck</code> — Recheck combined runtime observations.<br>
<code>native-recheck</code> — Recheck native consumer evidence.<br><code>native-source-recheck</code> — Recheck the source snapshot and postcondition.<br>
<code>native-stderr-accept</code> — Accept after the stderr pin matches.<br><code>native-stderr-recheck</code> — Compare stderr digest with its pin.<br>
<code>native-stdout-accept</code> — Accept after the stdout pin matches.<br><code>native-stdout-recheck</code> — Compare stdout digest with its pin.<br>
<code>semantic-correspondence-recheck</code> — Recheck correspondence without running a solver.
</td></tr>
<tr><th scope="row">Summary adapters &amp; utilities</th><td>
<code>analyze-std-gaps</code> — Analyze standard-library roadmap gaps.<br><code>config</code> — Show effective settings and their sources.<br>
<code>harness-ablation</code> — Compare harness metrics across profiles.<br><code>health</code> — Measure standard-library proof health.<br>
<code>scale-report</code> — Report composability and trust-surface measurements.<br><code>summaries-plan</code> — Plan a declared summary-derivation route.<br>
<code>go-summaries</code> — Derive Go dependency summaries.<br><code>go-summaries-accept</code> — Accept one Go summary under a whole-context check.<br>
<code>go-summaries-attempt</code> — Run Go summary derivation as a declared attempt.<br><code>go-summaries-check</code> — Check a Go manifest against fresh derivation.<br>
<code>go-summaries-reuse</code> — Reuse unchanged Go summaries.<br><code>go-summaries-reuse-attempt</code> — Run declared Go summary reuse as an attempt.<br>
<code>rust-bindings</code> — Emit conservative Rust lexical bindings.<br><code>rust-summaries</code> — Emit conservative Rust dependency summaries.<br>
<code>rust-summaries-accept</code> — Accept one Rust summary under a whole-context check.<br><code>rust-summaries-attempt</code> — Run Rust summary derivation as a declared attempt.<br>
<code>rust-summaries-check</code> — Check a Rust manifest against fresh derivation.<br><code>rust-summaries-reuse</code> — Reuse unchanged Rust summaries.<br>
<code>rust-summaries-reuse-attempt</code> — Run declared Rust summary reuse as an attempt.<br><code>sol-bindings</code> — Emit conservative Solidity lexical bindings.<br>
<code>sol-summaries</code> — Emit conservative Solidity dependency summaries.<br><code>sol-summaries-accept</code> — Accept one Solidity summary under a whole-context check.<br>
<code>sol-summaries-attempt</code> — Run Solidity summary derivation as a declared attempt.<br><code>sol-summaries-check</code> — Check a Solidity manifest against fresh derivation.<br>
<code>sol-summaries-reuse</code> — Reuse unchanged Solidity summaries.<br><code>sol-summaries-reuse-attempt</code> — Run declared Solidity summary reuse as an attempt.<br>
<code>ts-bindings</code> — Emit conservative TypeScript lexical bindings.<br><code>ts-summaries</code> — Emit conservative TypeScript dependency summaries.<br>
<code>ts-summaries-accept</code> — Accept one TypeScript summary under a whole-context check.<br><code>ts-summaries-attempt</code> — Run TypeScript summary derivation as a declared attempt.<br>
<code>ts-summaries-check</code> — Check a TypeScript manifest against fresh derivation.<br><code>ts-summaries-reuse</code> — Reuse unchanged TypeScript summaries.<br>
<code>ts-summaries-reuse-attempt</code> — Run declared TypeScript summary reuse as an attempt.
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

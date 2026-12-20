# Mumei Agent

AI orchestration layer for the verification-native [Mumei](https://github.com/mumei-lang/mumei) platform. It connects LLMs (Qwen/Ollama/OpenAI) and MCP clients to specification extraction, existing-code audit, `.mm` generation and repair, migration suggestions, evidence collection, and replaceable verifier adapters. LLMs propose candidates and transformations; Mumei Core, Z3, Lean 4, and explicit evidence-acceptance policy decide what counts as proof.

> **Note:** 本ドキュメントのコマンドは uv 管理のプロジェクト環境で実行することを前提とし、`uv run` を付けて表記している。仮想環境をアクティベート済み（`source .venv/bin/activate`）の場合は `uv run` を省略できる。

## Architecture

```mermaid
flowchart TD
    Code["existing code"] --> Audit["audit / MCP scan_and_fix"]
    NL["natural-language requirements"] --> Extract["extract-spec / MCP extract_spec"]
    MM[".mm source or forge spec"] --> Work["generate / heal_file"]
    Audit -->|contracts and validation inputs| Core["mumei CLI + Z3"]
    Extract -->|candidate specs| Work
    LLM["optional LLM provider"] -->|untrusted extraction candidates| Extract
    LLM -->|untrusted specs and ports| Audit
    LLM -->|untrusted code and repairs| Work
    Work -->|subprocess: check + verify --json| Core
    Core -->|counterexamples + diagnostics| Work
    Proliferate["proliferate / forge fallback"] -->|Z3 unknown atoms| Lean["mumei-lean escalation"]
    Audit -->|CLI-only Solidity guard-trace bridge| Lean
    Core --> Evidence["audit JSON / proof evidence"]
    Lean --> Evidence
    Schedule["verify-schedule / explicit CLI audit schedules"] --> Adapters["external verifier adapters"]
    Adapters -->|normalized observations, not proof| Evidence
```

The LLM and verifier adapters propose candidates or produce observations; they do not accept proofs. Mumei Core, Z3, Lean 4, and the explicit evidence-acceptance policy decide what becomes verified evidence. The cross-repository ownership boundary is defined in [mumei's verification-native architecture](https://github.com/mumei-lang/mumei/blob/develop/docs/VERIFICATION_NATIVE.md).

The detailed generate flow, MCP relationships, and harness vocabulary are in [`docs/CLI_GUIDE.md`](docs/CLI_GUIDE.md) and [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md).

Generated exhaustive references: [CLI options](docs/CLI_REFERENCE.md) and
[environment variables and defaults](docs/ENV_REFERENCE.md).

## Background

This repository was extracted from the [mumei](https://github.com/mumei-lang/mumei)
compiler repository. The self-healing agent and Streamlit visualizer were originally
developed in-tree and moved here as a standalone project
(see [mumei-lang/mumei#90](https://github.com/mumei-lang/mumei/pull/90)).

## Prerequisites

- Python 3.10+ and [uv](https://docs.astral.sh/uv/)
- On Intel macOS, a Rust toolchain for the `cryptography` source build (upstream no longer publishes Intel macOS wheels)
- A running Mumei checkout/binary for verification
- Ollama (default) or another OpenAI-compatible LLM provider

## Quick Start

```bash
uv sync
uv run mumei-agent examples/effect_test.mm
uv run mumei-agent audit --code-file src/example.py --auto-migrate --auto-heal
```

Use `uv run mumei-agent --help` for the full command-line help. Configuration, provider setup, retry budgets, and observability are in [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

## No-.mm audit

`audit` is the single contract for auditing existing Python, Rust, TypeScript, Go, or Solidity code before a `.mm` file exists. It reports stable audit fields, migration hints, and healing evidence; the vocabulary and layer details are in [`docs/AUDIT_CONTRACT.md`](docs/AUDIT_CONTRACT.md).

The stable audit keys are `spec_health_issues`, `verification_violations`,
`verification_status`, `cross_validation_gaps`, `next_steps`, `migration_hints`,
`healed_files`, `heal_errors`, and `trusted_atoms`.

```bash
uv run mumei-agent audit --code-file src/example.py --auto-migrate --auto-heal
```

Plain `audit` performs the audit/validation stage only; it does not run migration or healing. Those stages are opt-in through `--auto-migrate` / `--auto-heal` or explicit `migrate-suggest` / `heal`. MCP `scan_and_fix` enables migration but runs healing only when its `auto_heal` argument is true. By default, extracted contracts are checked against trusted atoms with empty bodies; `--enable-body-port` verifies an LLM-translated port, not the original foreign body, and `--enable-native-replay` is a finite behavioral observation rather than semantic-equivalence proof.

## External verifier orchestration

The verification-native C04/C11 planner/plugin contract supports declarative adapter registration, selection, configuration, budgets, permission checks, bounded execution records, and normalized outputs. Adapter self-reports remain dispatch observations; evidence meaning, acceptance, and grade promotion stay with Mumei Core and the relevant trusted checker. The current Z3 CLI pilot is non-promotable and only checks the pre-dispatch input-contract boundary. See [`docs/ROADMAP.md`](docs/ROADMAP.md) and [`docs/EXTERNAL_VERIFIER_PILOT.md`](docs/EXTERNAL_VERIFIER_PILOT.md).

## Lean fallback and AI-generated Lean proofs (Task 2-C / 2-D)

`proliferate` escalates Z3 `unknown` atoms to a `mumei-lang/mumei-lean` checkout
(`MUMEI_LEAN_REPO`): the generated-module path and known witness modules run
first (Task 2-C). With `--enable-lean-ai-proof` / `ENABLE_LEAN_AI_PROOF=1`
(Task 2-D, opt-in) the atoms still `unknown` afterwards are handed to an LLM that
writes only the tactic script for a translator-generated theorem statement; the
atom is promoted to `lean_verified` solely when `lake build` succeeds (no
`sorry`, axiom audit clean), and the lean-cert records `ai_proof_used` /
`ai_proof_attempts` with `lean_fallback_strategy = "ai_generated_proof"`.
Anything the AI stage cannot discharge stays `unknown` and is the only input to
the human witness path. See [`docs/LEAN_FALLBACK.md`](docs/LEAN_FALLBACK.md).

## P9 NLAE Integration

P9 NLAE connects loss-vector self-correction with the mumei-lean fidelity checker. Run `uv run mumei-agent self-correct ...` or the integrated pipeline; details are in [`docs/NLAE_INTEGRATION.md`](docs/NLAE_INTEGRATION.md).

## Examples and Generate Mode

Generate verified `.mm` code from a JSON specification with `uv run mumei-agent generate --spec-file spec.json`. The E2E demo and P11 natural-language extraction recordings are documented in [`docs/CLI_GUIDE.md`](docs/CLI_GUIDE.md); video: [`docs/e2e_demo.mp4`](docs/e2e_demo.mp4).

## Subcommands

| Command | Purpose | Example |
|---|---|---|
| `heal` | Iteratively repair a `.mm` file | `uv run mumei-agent heal examples/effect_test.mm` |
| `generate` | Generate and verify code from a spec | `uv run mumei-agent generate --spec-file spec.json` |
| `audit` | Audit foreign code, optionally migrate and heal | `uv run mumei-agent audit --code-file src/foo.py --auto-migrate` |
| `migrate-suggest` | Generate `.mm` migration skeletons | `uv run mumei-agent migrate-suggest --code-file src/foo.py` |
| `validate-spec` | Check natural-language specs | `uv run mumei-agent validate-spec --input spec.txt --format nl` |
| `validate-code` | Infer and verify contracts from code | `uv run mumei-agent validate-code --input code.ts` |
| `validate-spec-to-code` | Compare specs to implementation | `uv run mumei-agent validate-spec-to-code --spec spec.txt --code src/foo.py --language python` |
| `validate-code-to-spec` | Detect spec drift | `uv run mumei-agent validate-code-to-spec --code src/foo.py --spec spec.txt --language python` |
| `verify-conformance` | Produce a spec-to-code conformance matrix | `uv run mumei-agent verify-conformance --spec spec.txt --code src/foo.py --language python --format human` |
| `verify-traceability` | Combine conformance and drift summaries | `uv run mumei-agent verify-traceability --code src/foo.py --spec spec.txt --language python --format human` |
| `extract-spec` | Extract a forge specification | `uv run mumei-agent extract-spec --code-file src/foo.py` |
| `harvest-tests` | Extract examples, relations, property predicates, and expected failures | `uv run mumei-agent harvest-tests tests/ --target add` |
| `check-spec-health` | Check contradictions, over-constraints, and vacuity | `uv run mumei-agent check-spec-health spec.mm` |
| `cross-validate` | Cross-validate specs and code | `uv run mumei-agent cross-validate spec.mm src/foo.py --language python` |
| `proliferate` | Analyze gaps, generate, heal, and deliver | `uv run mumei-agent proliferate --mumei-repo ../mumei --max-proposals 3` |
| `propose` | Generate forge task specs | `uv run mumei-agent propose --gaps-json gaps.json` (from `analyze-std-gaps --output-json gaps.json`; `--auto` needs the mumei `mcp_server` module on `PYTHONPATH`) |
| `analyze-std-gaps` | Identify standard-library gaps | `uv run mumei-agent analyze-std-gaps --std-dir ../mumei/std` |
| `health` | Show provider and binary health | `uv run mumei-agent health` |
| `mcp-server` | Run the MCP server | `uv run mumei-agent mcp-server` |

Pass `--clause-labels` to label existing `requires` clauses from issues whose JSON includes `required_contracts`; auto-detected issues do not carry these labels yet. This option needs a Mumei build with clause-label support (v0.6.21 or later).

```sh
uv run mumei-agent migrate-suggest --code-file src/divide.py --language python --issues-json '[{"kind":"postcondition_violated","location":"safe_divide","message":"divisor must be nonzero","required_contracts":["b != 0"]}]' --clause-labels
```

## Test Harvest

`harvest-tests` statically extracts test examples, relations, property-test
predicates, and expected failures from Python and Rust source. It supports
Hypothesis `@given` strategies and Rust `proptest!` ranges without importing or
running tests. See the [CLI guide](docs/CLI_GUIDE.md#test-harvest) for the
`mumei.test-harvest/v1` observation schema and supported forms. Property
observations can also be checked with `observe-tests` or
`extract-spec --from-tests`.

```bash
uv run mumei-agent harvest-tests tests/ --target add --output observations.json
```

## MCP Server

`uv run mumei-agent mcp-server` exposes forge, heal, audit, health, and verification tools over stdio for Claude Code, Devin, Codex, and other MCP clients. The exported-tools table, `.mcp.json`, proof-friendly guidance, and fallback diagnostics are in [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md).

## Forge Mode

Forge extends the mumei standard library with verified atoms from `forge_tasks/`:

```bash
uv run mumei-agent forge --tasks-dir forge_tasks/ --mumei-repo ../mumei --max-tasks 1
```

See [`forge_tasks/README.md`](forge_tasks/README.md) for the task schema.

## CI and Reports

The `report.json` schema is documented in [mumei's REPORT_SCHEMA.md](https://github.com/mumei-lang/mumei/blob/develop/docs/REPORT_SCHEMA.md). The reusable CI verification gate, existing-code audit composite action, timing publication, and standalone script are in [`docs/CI_WORKFLOWS.md`](docs/CI_WORKFLOWS.md).

### Distributed proof artifacts

mumei release and Homebrew distributions include per-module proof certificates
under `std/certs/` and the corresponding proof bundle. A consumer can verify a
distribution without the source checkout that produced it by running
`mumei verify-cert --strict` against each packaged certificate and its packaged
source. The locations are exposed through the existing `MUMEI_PROOF_CERTS` and
`MUMEI_PROOF_BUNDLE` settings; proof artifact paths are reported under the
existing `artifact_paths` key. Consumers handling Lean provenance should inspect
`lean_provenance` and use `--allow-lean-verified` only on the acceptance path
that explicitly permits `lean_verified`.

## Roadmap

See [`docs/ROADMAP.md`](docs/ROADMAP.md) and the [cross-project roadmap](https://github.com/mumei-lang/mumei/blob/develop/docs/CROSS_PROJECT_ROADMAP.md).

## Documentation

| Document | Contents |
|---|---|
| [`docs/AUDIT_CONTRACT.md`](docs/AUDIT_CONTRACT.md) | No-.mm audit contract, vocabulary, layers, and review flow |
| [Cross-Repo Adoption Guide](https://github.com/mumei-lang/mumei/blob/develop/docs/ADOPTION_GUIDE.md) | Minimal safe defaults, CI maturity, and option-risk boundaries across mumei/mumei-agent/mumei-lean |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | Environment variables, retry budgets, OTel, and Ollama tuning |
| [`docs/ENV_REFERENCE.md`](docs/ENV_REFERENCE.md) | Generated list of environment variables and defaults |
| [`docs/CLI_GUIDE.md`](docs/CLI_GUIDE.md) | Examples, generate mode, E2E demos, and P11 extraction |
| [`docs/CLI_REFERENCE.md`](docs/CLI_REFERENCE.md) | Generated exhaustive command and option reference |
| [`docs/EVIDENCE_GENERATION_CONSUMPTION.md`](docs/EVIDENCE_GENERATION_CONSUMPTION.md) | Proof-certificate evidence-generation consumer gates and pin semantics |
| [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md) | MCP tools, configuration, diagnostics, and verification |
| [`docs/CI_WORKFLOWS.md`](docs/CI_WORKFLOWS.md) | CI verification gate, audit action, and standalone usage |
| [`docs/NLAE_INTEGRATION.md`](docs/NLAE_INTEGRATION.md) | P9 NLAE integration |
| [`docs/OBSERVABILITY.md`](docs/OBSERVABILITY.md) | OpenTelemetry spans, metrics, and SLO alerts |
| [`docs/OLLAMA_TUNING.md`](docs/OLLAMA_TUNING.md) | Ollama KV-cache and long-context tuning |
| [`docs/AGENT_HARNESS_SPEC.md`](docs/AGENT_HARNESS_SPEC.md) | Harness and MCP sampling contract |
| [`docs/VERIFICATION_WORKFLOW_GUIDE.md`](docs/VERIFICATION_WORKFLOW_GUIDE.md) | Verification workflows |
| [`docs/LEAN_FALLBACK.md`](docs/LEAN_FALLBACK.md) | Lean fallback stages (generated module → known witness → AI proof → human), error codes, provenance |
| [`docs/ROADMAP.md`](docs/ROADMAP.md) | Agent roadmap |

## License

[Apache-2.0 license](LICENSE)

# Mumei Agent

Mumei Agent connects source-code and specification workflows to the Mumei verifier. It turns LLM output into candidates and evidence records; it is not a proof authority.

## Ecosystem — this repository: mumei-agent

Across the ecosystem, LLMs, agents, and adapters propose; Mumei Core + Z3, the Lean kernel, and explicit acceptance rules decide; the demo measures results and never strengthens evidence. See the canonical [Verification-Native boundary](https://github.com/mumei-lang/mumei/blob/develop/docs/VERIFICATION_NATIVE.md).

| Repository | Role | Decision boundary |
| --- | --- | --- |
| `mumei` | Core language, Z3 verifier, compiler, and evidence producers. | Mumei Core + Z3 decide solver obligations; LLMs, agents, and adapters propose inputs. |
| `mumei-agent` | Agent workflows and source/spec adapters that produce candidate contracts and repair proposals. | Agents and LLMs propose; explicit acceptance rules govern evidence admission. |
| `mumei-lean` | Bridge that translates selected obligations into Lean statements for kernel checking. | The Lean kernel decides theorem validity; adapters propose translated obligations. |
| `mumei-demo` | Reproducible evaluation lanes for contracts, audits, and migration evidence. | Measures recorded results; never strengthens or promotes evidence. |

## Trust boundary

**Guarantees:** workflows expose their reports, routing decisions, and evidence inputs so results can be reviewed and checked by Mumei Core, Z3, Lean, or an explicit acceptance rule.

**Does not guarantee:** LLM-generated contracts or repairs are correct, adapter observations prove behavior, or a successful audit establishes arbitrary source-code correctness.

## Quick start

Install the project environment:

```bash
uv sync
```

> Commands below use `uv run`; after activating `.venv`, omit that prefix.

```bash
uv run mumei-agent audit --code-file path/to/source.py --language python
uv run mumei-agent extract-spec --code-file path/to/source.py --output spec.json
uv run mumei-agent forge --tasks-dir forge_tasks/ --mumei-repo ../mumei --dry-run
```

## Capabilities

- **Audit and extraction:** audit Python, Rust, TypeScript, Go, and Solidity; `extract-spec --code-file` has a deterministic path that can work without an LLM key when source contracts are extractable. Audit reports retain the stable keys `spec_health_issues`, `verification_violations`, `verification_status`, `cross_validation_gaps`, `next_steps`, `migration_hints`, `healed_files`, `heal_errors`, and `trusted_atoms`.
- **Generation and repair:** generate or heal `.mm` candidates, with verification, contract-erosion checks, and optional negative-control ranking.
- **Independent checks:** escalate selected Z3 `unknown` obligations through the Lean bridge; opt-in AI-written tactics count as `lean_verified` only after `lake build` and the axiom audit succeed.
- **Evidence and adapters:** `evidence-compare` compares declared evidence records; external verifier adapters produce bounded, normalized observations, not proof acceptance.
- **Interfaces:** use the CLI or optional MCP server for audit, extraction, repair, and verification workflows.

## Documentation

- **Start:** [CLI guide](docs/CLI_GUIDE.md) · [Configuration](docs/CONFIGURATION.md)
- **Use:** [Audit contract](docs/AUDIT_CONTRACT.md) · [MCP server](docs/MCP_SERVER.md)
- **Reference:** [CLI options](docs/CLI_REFERENCE.md) · [Environment variables](docs/ENV_REFERENCE.md)
- **Trust & design:** [Verification workflow](docs/VERIFICATION_WORKFLOW_GUIDE.md) · [Lean fallback](docs/LEAN_FALLBACK.md)
- **Project:** [Roadmap](docs/ROADMAP.md) · [Changelog](docs/CHANGELOG.md)

The complete categorized guide is in [docs/README.md](docs/README.md).

## License

[Apache-2.0](LICENSE)

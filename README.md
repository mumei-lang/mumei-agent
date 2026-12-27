# Mumei Agent

Audit existing Python, Rust, TypeScript, Go, or Solidity code without writing a Mumei specification first.

- [L0–L4 learning and documentation path](https://mumei-lang.github.io/mumei-agent/docs/README.html#learning-and-documentation-path)
- [Browser Playground walkthrough](https://mumei-lang.github.io/mumei/docs/README.html#l1-try-browser-playground)

## Start with an audit

With [Mumei](https://github.com/mumei-lang/mumei) on your PATH and [uv](https://docs.astral.sh/uv/) installed:

```sh
uv tool install git+https://github.com/mumei-lang/mumei-agent
```

Save this example as `last.go`, or point the audit command at one of your own source files:

```go
package lists

func last(values []int) int {
    return values[len(values)-1]
}
```

```sh
mumei-agent audit --code-file last.go
```

1. **Inspect the scoped result.** Read the audit evidence scope (`監査証拠の範囲` or `Audit evidence scope`) and the findings. For this file, the Go bounds check reports a counterexample: an empty slice. A clean audit is not proof of the whole program.
2. **Repair the finding.** Decide how empty input should behave, then guard the indexing operation. To generate and repair a `.mm` candidate instead, follow the [repair walkthrough](docs/CLI_GUIDE.md#audit-repair-and-review).
3. **Inspect the evidence.** Rerun the same audit and check that the original finding is gone. Review the recorded scope again before accepting the result.

## Go deeper

- [Workflow guide and examples](docs/CLI_GUIDE.md)
- [Repair and review](docs/CLI_GUIDE.md#audit-repair-and-review): healing uses structured `failure_triage` to route underspecified intent and contract-weakening suggestions to human review.
- [PR assurance diff (Python API)](agent/assurance_diff.py): compare baseline and head audit reports for changes in recorded refutations, evidence statuses, and review flags.
- [Full CLI reference](docs/CLI_REFERENCE.md) · [Configuration](docs/CONFIGURATION.md) · [MCP server](docs/MCP_SERVER.md)
- [Audit contract](docs/AUDIT_CONTRACT.md)

[Apache-2.0](https://github.com/mumei-lang/mumei-agent/blob/develop/LICENSE)

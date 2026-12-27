# Audit a small change in five languages

From the checkout root, set up the agent and point it at a trusted Mumei
executable. The empty keys select deterministic extraction even with a local
`.env`. No model credentials or native language compilers are needed for
plain audit.

```sh
uv sync
. .venv/bin/activate
export MUMEI_BIN=/absolute/path/to/mumei
export LLM_API_KEY= OPENAI_API_KEY=
stage=docs/tutorials/examples/before
```

Run a language's command below, then set `stage=docs/tutorials/examples/after`
and rerun it. You can also call the snippets from a test in the corresponding
language.

## Read the human summary

For every language, start with **Audit evidence scope**, then find the
named warning and its witness in **Findings**. In JSON, look in
`verification_violations` and `counterexample_values`. After the edit, look
for that specific finding to disappear. “Passed” only means no defect
evidence was established in the recorded scope.

- **Extraction lane:** deterministic source-direct findings are evidence for
  the modeled check. Solver evidence on an LLM-influenced extraction is a
  hypothesis about the source until its fidelity is established.
- **Trusted/empty-body boundary:** the default extracted-contract check uses
  trusted atoms with empty bodies. It does not verify host function bodies or
  establish equivalence between the source and its projection.
- **Unestablished evidence:** `unknown` (for example, an inconclusive solver
  result) and `unverifiable` (incomplete or unsupported evidence) are neither
  proof nor refutation. Do not count a vanished finding as an improvement if
  the check stopped producing evidence.

## Go

`mumei-agent audit --code-file "$stage/example.go"`

Call `First(nil)`: the bounds witness is `len_values=0`. Return zero before indexing an empty slice.

Before:

```go
package tutorial

func First(values []int) int {
	return values[0]
}
```

After:

```go
package tutorial

func First(values []int) int {
	if len(values) == 0 {
		return 0
	}
	return values[0]
}
```

## Rust

`mumei-agent audit --code-file "$stage/example.rs"`

Call `divide(8, 0)`: the zero-divisor witness is `b=0`. Checked division returns `None` for zero, so the fallback returns zero.

Before:

```rust
pub fn divide(a: u64, b: u64) -> u64 {
    return a / b;
}
```

After:

```rust
pub fn divide(a: u64, b: u64) -> u64 {
    a.checked_div(b).unwrap_or(0)
}
```

## Python

`mumei-agent audit --code-file "$stage/example.py"`

Call `divide(8, 0)`: look for `b=0`. Guard the divisor before floor division and return zero in that case.

Before:

```python
def divide(a: int, b: int) -> int:
    return a // b
```

After:

```python
def divide(a: int, b: int) -> int:
    if b == 0:
        return 0
    return a // b
```

## TypeScript

`mumei-agent audit --code-file "$stage/example.ts"`

Call `size(null)`: look for `values_is_null=true`. The `!` assertion is erased at runtime; optional chaining and `??` handle null with a zero fallback.

Before:

```typescript
export function size(values: number[] | null): number {
    return values!.length;
}
```

After:

```typescript
export function size(values: number[] | null): number {
    return values?.length ?? 0;
}
```

## Solidity

`mumei-agent audit --code-file "$stage/example.sol"`

With Solidity 0.8.20 or compatible, deploy `Example` and call `valueAt([], 0)`. The bounds witness has `index=0` and `len_values=0`. Both versions revert for this input; the explicit `require` states and enforces the bound before indexing.

Before:

```solidity
// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract Example {
    function valueAt(uint256[] calldata values, uint256 index) external pure returns (uint256) {
        return values[index];
    }
}
```

After:

```solidity
// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract Example {
    function valueAt(uint256[] calldata values, uint256 index) external pure returns (uint256) {
        require(index < values.length);
        return values[index];
    }
}
```

## Review the same change in CI

Use the same audit settings and checkout-relative paths on the base and PR
revisions. Save each result with `--format json --output <path>` and upload
both artifacts even on a failing audit. The [audit CI action](../CI_WORKFLOWS.md)
preserves the audit exit code; the default `--fail-on refuted` gates on
eligible verified defect evidence, not LLM hypotheses. Operational or
extraction errors still fail separately.

When a verifier report includes [`failure_triage`](../../agent/failure_triage.py),
use its category, guidance and review flags to route the failure. Send
inconclusive results or suggestions that would weaken a contract to human
review; a suggested repair is not an accepted edit. Plain audit need not
emit structured verifier triage.

Render a PR assurance diff as a job summary using the library API:

```sh
python - <<'PY' >> "$GITHUB_STEP_SUMMARY"
import json
from pathlib import Path
from agent.assurance_diff import format_assurance_diff

base, head = (json.loads(Path(path).read_text()) for path in ("base.json", "head.json"))
print(format_assurance_diff(base, head, lang="en"))
PY
```

Review introduced, resolved and persisting refutations alongside changes
in extraction lanes, unresolved states and human-review flags. The diff is
review evidence, not a new gate or proof of the host function. See the
[audit contract](../AUDIT_CONTRACT.md) for the evidence tiers and report fields.

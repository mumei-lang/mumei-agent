# Go loop-deferred close evidence

Date: 2026-12-06

## Scope

This note documents the finite lexical evidence row emitted when Go source opens a file with `os.Open` or `os.OpenFile` inside a `for` statement and then executes a direct `defer file.Close()` inside the same loop body.

Go `defer` runs when the enclosing function or function literal returns, not when a loop iteration ends. In a worker loop this can keep many file descriptors open until the worker exits. The audit row is finite static evidence of that lifecycle shape. It does not prove exploitability, descriptor exhaustion in a particular deployment, or the absence of other resource-management bugs.

## Exact positive shape

A row is emitted only when tree-sitter Go parsing succeeds and all of the following hold:

- a `for_statement` contains `name, err := os.Open(...)` or `name, _ := os.OpenFile(...)` before the defer;
- a direct `defer name.Close()` call occurs inside that same loop;
- both uses refer to the same simple identifier spelling.

## Exclusions and limits

The detector intentionally does not report:

- direct `file.Close()` inside the loop body;
- function-scope `defer file.Close()` outside the loop;
- closing variables that were not opened in the same loop;
- helper-mediated close calls, wrapper methods, or closure capture;
- ownership transfer, asynchronous ownership changes, or cross-function resource invariants;
- source that tree-sitter cannot parse.

These exclusions mean the row is narrow positive evidence, not a complete resource-leak proof and not a correctness or adequacy claim.

## Regression controls

Regression tests cover the positive loop shape, direct close in the same loop, function-scope defer, loop-deferred close without a matching open, ordinary open/close escape controls, methods, ownership returns, and composite literal boundaries.

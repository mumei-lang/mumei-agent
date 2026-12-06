# Go loop-deferred close evidence

Date: 2026-12-06

## Scope

This note documents the finite lexical evidence row emitted when Go source opens a file with `os.Open` or `os.OpenFile` inside a `for` statement and then executes a direct `defer file.Close()` inside the same loop owner.

Go `defer` runs when the enclosing function or function literal returns, not when a loop iteration ends. In a worker loop this can keep many file descriptors open until the worker exits. The audit row is finite static evidence of that lifecycle shape. It does not prove exploitability, descriptor exhaustion in a particular deployment, or the absence of other resource-management bugs.

## Exact positive shape

A row is emitted only when tree-sitter Go parsing succeeds and all of the following hold:

- a `for_statement` contains a file-opening declaration binding a simple identifier before the defer;
- the declaration is lexically visible at the defer, including declarations in the innermost enclosing block, an `if` initializer, a switch initializer, or a loop initializer when that scope contains the defer;
- a direct `defer name.Close()` call occurs inside that same loop and in the same function literal owner as the loop;
- both uses refer to the same simple identifier spelling;
- the detector does not find a direct close that is guaranteed to execute after the open without an intervening control-flow bypass.

For close suppression, the scan is limited to lexical statement lists inside the opening declaration's scope, including the list containing the defer and the enclosing loop-body list when that list is in scope. A close in an `if` initializer counts, as does a close in a condition when it is not nested in a function literal and is not in the short-circuited right operand of `&&` or `||`. Rebinding the resource identifier before the close invalidates suppression. Control transfers in an open-failure consequence are not treated as success-path bypasses, but transfers in the success/`else` path are; direct `err` assignments before guard evaluation invalidate that treatment.

## Exclusions and limits

The detector intentionally does not report:

- direct `file.Close()` inside the loop body when the narrow post-open close scan shows no bypass;
- function-scope `defer file.Close()` outside the loop;
- closing variables that were not opened in the same visible loop scope before the defer;
- a defer inside a per-iteration immediate function literal, because that defer runs at the end of the literal rather than accumulating in the outer loop owner;
- helper-mediated close calls, wrapper methods, or closure capture;
- ownership transfer, asynchronous ownership changes, or cross-function resource invariants;
- source that tree-sitter cannot parse.

These exclusions mean the row is narrow positive evidence, not a complete resource-leak proof and not a correctness or adequacy claim.

## Regression controls

Regression tests cover the positive loop shape, direct close in the same loop, same-branch close, conditional close evaluation order, error reassignment, function-scope defer, loop-deferred close without a matching open, per-iteration function literals, methods, ownership returns, and composite literal boundaries.

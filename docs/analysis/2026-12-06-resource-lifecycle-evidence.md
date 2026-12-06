# Resource lifecycle evidence

This change adds narrow host-language evidence for two visible resource lifecycle shapes:

- Python: a same-receiver `.acquire()`/`.release()` pair where a `return` appears after acquisition and before the first visible release, unless a matching release is present in a `finally` body.
- Go: a local `os.Open`/`os.OpenFile` result with no visible `.Close()` call, unless the file is returned or passed to another function as an ownership escape.

The rows are active defect evidence rows, not coverage rows. They are limited to same-function lexical evidence where the leak path or missing close is directly visible.

## Exclusions and unreachable cases

The implementation deliberately does not report:

- asynchronous ownership transfer through channels, callbacks, or structs;
- Python context managers or non-`acquire`/`release` resource APIs;
- Go files closed through helper calls when the file is not visibly passed as an argument;
- Go `defer file.Close()` inside loops that may still delay close until function exit;
- Rust socket timeouts or other non-close lifecycle policies;
- cross-function proof that ownership transfer actually closes the resource.

Those cases are outside the exact lexical model rather than proven safe.

## Validation boundary

Unit coverage includes positive Python acquire/early-return and Go open-without-close shapes, plus negative controls for release-before-return, `finally` release, nested-function returns, visible close, returned files, and ownership escape. The specimen-shaped `create_expense` and `auditRequests` rows were checked locally.

This is finite static evidence about the exact visible shape only. It is not a correctness, adequacy, precision, recall, false-alarm-zero, exploitability, or defect-absence claim.

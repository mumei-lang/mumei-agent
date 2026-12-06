# Swallowed parse/decode error evidence (2026-12-06)

## Scope

This change adds narrow host-language evidence for parse/decode error paths that are syntactically discarded or silently swallowed:

- Rust: direct `parse::<T>().unwrap()` panic paths.
- Go: blank-assigned `time.Parse`/`time.ParseInLocation`/`strconv.Parse*`/`json.Unmarshal`/`xml.Unmarshal` errors and bare `json.Unmarshal`/`xml.Unmarshal` calls, plus direct `Decode` calls only when the receiver is visibly a JSON/XML decoder.
- Python: broad or bare `except` regions inside loops whose handler consists only of `pass`, `break`, or `continue`, when the protected `try` body contains a parse/decode/load-like call.
- TypeScript: empty `catch` regions or `catch` regions consisting only of `break`/`continue` inside loops, when the protected `try` body contains a parse/decode/load-like call.

The rows are active defect evidence rows, not coverage rows. They are limited to shapes where malformed input is visibly discarded, converted to a zero value, skipped silently, or routed to a panic path. They do not attempt interprocedural caller-controlled reachability analysis.

## Exclusions and unreachable cases

The implementation deliberately does not report:

- checked Go errors such as `if err := dec.Decode(...); err != nil` or non-blank `timestamp, err := time.Parse(...)`;
- Rust fallback paths such as `unwrap_or`/`unwrap_or_else`, or non-parse `unwrap()` calls;
- Python narrow exception handlers such as `except ValueError`, handlers that log/re-raise/handle the error, non-loop code, or non-parse work;
- TypeScript rethrown/logged errors, non-loop code, or non-parse work;
- arbitrary callbacks, asynchronous error propagation, or cross-function proof that a particular input source is attacker-controlled;
- direct Go decoder `Decode` calls when the Go tree-sitter grammar is unavailable and regex fallback extraction is used, because multiline conditions cannot be distinguished fail-closed without the syntax tree.

Those cases are outside the exact lexical model rather than proven safe.

## Validation boundary

Unit coverage includes positive and negative shapes for all four languages. The specimen-shaped fixed variants were also checked locally: the fixed Rust, Python, TypeScript, and Go forms do not emit these rows. A lexical scan of the five pinned Python adoption targets (`packaging`, `requests`, `click`, `urllib3`, `dateutil`) produced zero rows for the new Python shape.

This is finite static evidence about the exact visible shape only. It is not a correctness, adequacy, precision, recall, false-alarm-zero, exploitability, or defect-absence claim.

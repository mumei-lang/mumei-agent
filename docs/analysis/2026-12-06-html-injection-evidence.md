# HTML text-injection construction evidence (2026-12-06)

## Scope

Adds narrow cross-language evidence for dynamic data visibly interpolated into an HTML text node without a directly recognized HTML escape:

- Python f-strings, with simple same-function assignment tracking so already-composed HTML variables such as `items` are not treated as scalar data.
- TypeScript template literals, including nested templates in a function body.
- Go `fmt.Fprintf` string formats and dynamic `%s`/`%v`/`%q` arguments.
- Rust `format!` inline captures and positional arguments.

Rows are cataloged `html_text_injection_sink` coverage limitations, not verification violations. They record exact construction shape only; caller-controlled provenance, sanitization outside the immediate expression, template ownership, browser context, exploitability, correctness, and adequacy are not established.

## Boundaries and negative controls

Regression tests cover positive text-node interpolation in all four languages, direct escaping (`html.escape`, `escapeHtml`, `html.EscapeString`, `html_escape`), static arguments, nested function attribution, composed HTML rows after escaping, and coverage-lane projection. Attribute-context interpolation is deliberately outside the modeled text-node shape. Unsupported cases include concatenated HTML, template engines, DOM APIs, Markdown/URL/CSS/JavaScript contexts, aliased scalar dataflow, custom escaping functions with unrecognized names, indexed Rust format parameters, raw Go string formats, and nested template literals inside TypeScript `${...}` expressions. Unsupported cases fail closed by omission rather than speculative defect evidence.

# Audit tier validation production CLI implementation (2026-12-06)

## Scope

This note records implementation of the approved design in
`2026-12-06-audit-tier-validation-cli-design.md`. It does not claim correctness,
adequacy, defect truth, or approval.

## Implemented producer boundary

`mumei-agent audit` now validates the canonical fixed-key JSON projection before
emitting the audit output. The validation input is the exact audit JSON shape
(`findings` plus `finding_summary`), with directory audits recursively validated
per `file_results[]` entry and as the aggregate report.

If validation does not return `validated`, the audit command:

- prints an operational evidence-tier validation error;
- omits additional problems after the first five rather than dumping a large report;
- exits `2` before writing `--output` JSON;
- never rewrites, repairs, re-tiers, or drops contradictory rows.

The check is mandatory and has no opt-out in this implementation. SARIF remains
a rendering and is not the canonical validation input.

## Implemented consumer command

```bash
mumei-agent validate-audit-tiers --input audit.json --format json
```

Semantics:

- exit `0` when every applicable audit unit validates;
- exit `1` when well-formed audit-shaped JSON returns `not_established`;
- exit `2` for unreadable/malformed JSON or input not identifiable as an audit
  report;
- `json` output is the machine-readable `mumei.audit-tier-validation/v1` verdict;
- `human` output is a rendering of the same verdict, not a separate trust contract.

The validator never infers missing tier metadata, never repairs schema drift,
and never treats partial input as a pass.

## Tests

Coverage includes the valid single-file payload, recursive directory payload,
nested contradictory metadata, unidentified input shape, CLI exit `0`/`1`/`2`,
producer success writing JSON only after validation, and producer fail-closed
behavior leaving `--output` absent. Existing CLI fixture tests were adjusted to
use finalized production-shaped `AuditResult` objects because unfinalized mock
results lack the required tier summary and are not valid producer output.

# `underspecified_intent` phase-1 reduction boundary (2026-12-06)

## Scope

This note records the first limited implementation step from
`2026-12-06-underspecified-intent-noise-inventory.md`: grouped presentation and
protocol-aware additive triage. It does not implement semantic completion,
manual adjudication, or suppression, and makes no correctness or adequacy
claim.

## Implemented grouped presentation

`alpha.requires` and `alpha.ensures` rows for the same function are projected
as one display group, `alpha.requires+ensures`. The file-level step also emits
additive machine-readable `subject_groups` / `subject_group_count` keys.

The ungrouped `subjects` list and row-level `subject_count` are unchanged and
remain complete. Grouping is therefore presentational compression only: no
subject is removed, merged semantically, marked false-positive, or hidden from
machine consumers.

Directory aggregation now displays both row and group counts, for example
`3003件（1630グループ） / 35ファイル`. Rows emitted by older versions without
`subject_group_count` conservatively fall back to row counts.

## Implemented protocol-aware triage context

A second additive `info` row is emitted when underspecified subjects use these
explicit Python protocol names:

- context manager protocol: `__enter__`, `__exit__`
- iterator protocol: `__iter__`, `__next__`
- sequence protocol: `__getitem__`, `__len__`, `__contains__`

The row carries machine-readable `protocol_contexts` and an explicit `never`
boundary. It is not evidence that the contract is known, not evidence that the
row is noise, and not permission to complete the clause. It only helps a
reviewer route protocol-shaped clarification separately from free-form API
intent.

## Negative controls and rejection boundaries

- no dunder automatic contract completion;
- no manual TP/FP adjudication;
- no coverage-only suppression;
- no removal of row-level `subjects`;
- no verdict, fingerprint, exit-code, or defect-finding change;
- protocol recognition is fixed-name mechanical triage only, not a claim that
  every matching function implements the protocol correctly.

## Remaining limitations

- Qualified names are reduced only to their final function component; the
  extractor does not prove class protocol conformance.
- Protocol rows do not use AST shape beyond the subject vocabulary available
  at this reporting layer.
- Transparent-body extraction, resource lifecycle modeling, and call-site
  propagation remain future implementation work as inventoried.

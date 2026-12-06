# `underspecified_intent` phase-2 provenance-density separation (2026-12-06)

## Scope

This note records the second limited implementation step from the noise
inventory: provenance-density separation. It implements review ordering and
additive machine-readable context only. It does not implement semantic clause
completion, manual adjudication, or suppression, and makes no correctness or
adequacy claim.

## Implemented separation

For Python audit inputs the pipeline now builds a mechanical docstring-presence
map keyed by bare function name. Underspecified contract subjects are separated
into three additive buckets:

- `docstring_present`: the same-named function has a docstring;
- `source_mention_only`: the extraction layer reported a mention, but the
  same-named function has no docstring in this mechanical proxy;
- `unknown`: the function is absent from the map, the source is not Python, the
  source cannot be parsed, or the subject is not a contract-shaped function
  subject.

`docstring_present` subjects are ordered before `source_mention_only` subjects
within the existing public/private triage ordering. The complete ungrouped
`subjects` list, `subject_count`, grouped presentation and all machine-readable
subjects remain present. Reordering is review routing only.

## Output shape

The main underspecified `next_steps` row carries additive
`provenance_density`. When at least one subject is mechanically classifiable as
docstring-present or source-mention-only, a separate `info` row summarizes the
counts and carries an explicit `never` boundary:

- density never proves or disproves intent;
- density never completes a clause;
- density never suppresses a subject.

## Negative controls

- no automatic contract completion;
- no manual TP/FP adjudication;
- no coverage-only suppression;
- no row-count reduction claim;
- no verdict, fingerprint, exit-code, defect-finding, or fixed-key removal;
- no treatment of missing docstrings as missing intent.

## Limitations

The docstring proxy is deliberately shallow. It uses bare function names because
the extraction layer keys atoms that way, so same-named methods in different
classes can collapse. It does not measure docstring quality, semantic density,
or whether the prose actually caused extraction. `unknown` is honest absence of
mechanical evidence, not low intent. Transparent-body extraction, lifecycle
modeling, and call-site propagation remain future work.

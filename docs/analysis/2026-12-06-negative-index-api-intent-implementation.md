# Python negative-index / API-intent implementation boundary (2026-12-06)

## Scope

This note records the implementation of the design in
`2026-12-06-python-negative-index-api-intent-design.md`. It does not manually
adjudicate dateutil rows and does not claim correctness, adequacy, or complete
Python sequence semantics.

## Implemented mechanical boundary

Python variable-index safety evidence now uses Python's negative-index range:
an index is out of range when `index < -len(seq)` or `index >= len(seq)`.
The generated contract lower bound is therefore `index >= -len_seq` rather
than `index >= 0` for Python sequence indexing. Other languages keep their
non-negative lower bound.

This preserves the defect-review shapes called out in the design:

- **empty container**: when `len(seq) == 0`, no index satisfies both bounds,
  so unguarded indexing remains visible as defect evidence;
- **below negative bound**: `index < -len(seq)` remains a violation;
- **valid negative indexing**: negative values inside the range are no longer
  treated as inherently invalid merely because they are negative.

The exit-guard recognizer now accepts the matching Python guard shape
`index < -len(seq) or index >= len(seq)` with an immediate exit. The older,
stricter `index < 0 or index >= len(seq)` guard remains accepted because it is
also sound, though it rejects valid negative indexes.

## Sequence-protocol context rows

A new additive coverage row pattern,
`python_sequence_protocol_index_error_intent`, is emitted when a function both
contains a subscript and is mechanically sequence/API-exception shaped:

- the function is named `__getitem__`, or
- its own body raises or catches `IndexError`.

The row is finite static observation only. It does not decide author intent,
does not reclassify a defect row, and does not suppress any finding. Nested
functions are separate execution units and do not mark the outer function.

## Remaining limitations

- Literal negative subscripts and negative slice bounds are still represented
  by the existing `python_negative_index_slicing` narrowing row; they are not
  fully modeled as direct contract expressions.
- Containers are modeled through symbolic lengths only. Aliasing, mutation
  through another reference, and concurrent mutation are outside the model.
- `len(seq) == 0` alone is not a complete guard for a variable index: it does
  not establish the required lower/upper relation. The implementation only
  recognizes complete range guards.
- Sequence-protocol context is additive evidence only. Whether intentional
  `IndexError` is part of an API contract remains human review evidence, not
  a verdict.
- This change does not manually adjudicate the pinned dateutil rows. A later
  controlled re-measurement can mechanically compare row shape changes.

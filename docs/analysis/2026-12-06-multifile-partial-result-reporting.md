# Multi-file partial-result reporting (2026-12-06)

## Decision

Directory audit artifacts now carry additive machine-readable extraction
completeness metadata:

- per-file `extraction_status`: `full`, `partial`, or `failed`;
- aggregate `extraction_summary`: counts and file lists plus directory status
  `full_success`, `partial`, or `failed`.

`failed` means the file produced no usable forge spec. `partial` means extraction
produced structured output but some extracted structure was omitted or blocked.
The aggregate is `partial` when any file is partial/failed while at least one
file produced extraction evidence, and `failed` when every file failed.

## Exit-code boundary

No exit-code relaxation was introduced. A per-file extraction failure remains an
operational/extraction failure and the audit process remains fail-closed
(exit 2 under the existing classifier). The machine-readable artifact is the
partial/full distinction made available to measurement harnesses. This is a
 deliberate integrity boundary: a partial directory is never represented as a
fully successful audit, and extraction failure never becomes evidence about the
audited code.

## Non-goals and negative controls

- no all-pass requirement is relaxed;
- no extraction error is suppressed;
- no defect finding is created or suppressed by this metadata;
- `partial` is reporting metadata only, never correctness/adequacy evidence.

## Validation

Tests cover mixed full/failed directories, all-full directories, all-failed
directories, and partial-file-only directories, including JSON artifact shape
and the unchanged exit-2 classification for extraction failure.

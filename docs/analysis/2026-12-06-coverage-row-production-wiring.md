# Coverage-row production wiring correction (2026-12-06)

## Scope

The post-batch-4 remeasurement observed a production wiring gap:
`scan_python_source` could emit generic adoption coverage rows, including
sequence-protocol context rows, but the directory-audit production lane forwarded
only narrow handled-pattern EAFP rows from `ForeignCodeVerifier.verify`.

This change corrects visibility only. It is not semantic modeling, not defect
suppression, not a correctness claim, and not an adequacy claim.

## Implemented behavior

`ForeignCodeVerifier.verify` now combines:

1. generic catalog rows from `scan_source(source, language)`; and
2. narrower handled-pattern EAFP rows derived from safety findings.

Exact duplicate rows are collapsed by `(pattern, line, detail)`. Overlapping
rows are intentionally retained: a generic syntax-usage row and a narrower
handled-finding row are different evidence granularities. Defect findings,
`success`, extraction failure behavior, verification status, fingerprints and
`--fail-on` handling are outside this helper and unchanged.

## Negative controls

- no defect row is removed or reclassified;
- no fail-closed extraction behavior is weakened;
- no coverage row is treated as proof, acceptance, or zero coverage;
- no automatic protocol-intent adjudication;
- no suppression of underspecified or defect evidence.

## Expected output effect

Sequence-protocol or explicit `IndexError` control-flow contexts can now appear
as `python_sequence_protocol_index_error_intent` coverage rows in production
JSON artifacts. Generic EAFP, dynamic-key, count/maxsplit, TYPE_CHECKING and
negative-index/slicing rows can also appear when their syntax is present. This
may increase report-only row counts; that is visibility of previously
non-forwarded finite static observations, not a new defect class.

## Validation

Targeted foreign verifier and audit projection tests cover:

- sequence-protocol context visibility in `ForeignCodeVerifier.verify` while
  the defect finding remains active;
- exact duplicate collapse;
- EAFP generic plus handled rows remaining distinct;
- wrong-exception EAFP remaining a defect while coverage context stays additive.

Full relevant validation: 1085 passed, 17 skipped across foreign-code, audit,
findings, vocabulary and lane-registration tests; lane registration gate ok.

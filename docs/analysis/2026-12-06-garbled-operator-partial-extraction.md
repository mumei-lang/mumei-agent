# Garbled-operator partial extraction (2026-12-06)

## Observed signature

Lane C LLM extraction can emit mumei-incompatible comparison text such as
`==>` inside an `ensures` clause. Treating the whole extraction as an
operational failure discards every other extracted clause in the file.

## Decision record

Implemented option (a): clause-level partial extraction. A clause containing
only garbled comparison-operator corruption is omitted from the generated
verification input and recorded in additive `spec_extraction_gaps` rows with
`action: clause_not_extracted`. The remaining clauses and atoms continue through
the normal verification lanes.

Not implemented:

- operator normalization (`==>` to implication or another operator): requires
  semantic-equivalence evidence and remains docs-first only;
- retry-with-repair prompt: changes measurement machinery and is outside this
  slice.

## Honesty boundary

`true` substituted for the omitted clause is the neutral absence of a
constraint, not a recovered contract. It is never represented as the original
intent. Any file/atom that would otherwise be `verified` is downgraded to
`unverifiable` when such a gap exists, and per-function `verified` entries are
likewise downgraded. The row is extraction-coverage evidence, never a defect
verdict, never acceptance, and never proof of correctness or adequacy.

Combined corruption remains stricter: a clause with both garbled comparison
operators and split hexadecimal literals stays on the existing whole-atom
blocking path because the corruption is not isolated to the operator.

## Negative controls

- normal requires/ensures clauses are unchanged (input spec object is not
  rewritten in place);
- no clause text is reinterpreted or normalized;
- malformed-hex extraction behavior remains fail-closed/atom-blocking;
- no defect row is suppressed.

## Validation

Targeted tests cover `==>`, `== >`, and `<= >`, normal-clause invariance,
combined hex/operator corruption, and production audit behavior. Full CI is
authoritative for this PR.

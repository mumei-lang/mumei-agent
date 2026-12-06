# Canonical implication surface normalization (2026-12-06)

## Evidence boundary

Mumei's parser accepts implication as the source operator `=>`, while verifier-side diagnostic rendering spells `Op::Implies` as `==>` in invariant/dataflow/call-graph output. Lane C round 2 extraction gaps were dominated by LLM output that copied the display spelling `==>` back into contract source.

This is evidence for a narrow surface-syntax round-trip mismatch. It is not evidence that every `==>` means implication: the same text could also be a corrupted comparison. Normalization is therefore allowed only when every operand segment separated by `==>` is explicitly boolean-shaped by mechanical lexical evidence (a comparison, quantifier, or boolean literal). Bare variables, connective-only operands, opaque predicate calls, quoted text, incomplete comparison operands, and generic-looking angle-bracket operands do not satisfy that criterion.

## Implemented behavior

- `overflow == true ==> result >= 0` normalizes to `overflow == true => result >= 0` and emits an additive `spec_extraction_transformations` row with action `clause_normalized`.
- `balance ==> result >= 0` remains fail-closed because `balance` is only a bare operand.
- `<=>`, split hexadecimal literals, and other malformed operator shapes remain unnormalized extraction gaps.
- Recovered clauses are not spec extraction gaps and do not by themselves force partial extraction. Unrecovered clauses retain the existing `clause_not_extracted` behavior. Because the ordinary implementation verifier does not consume these recovered LLM-extracted clauses as implementation obligations, a transformation still prevents a `verified` implementation verdict until an independent enforcement lane consumes the clause; extraction completeness and implementation enforcement remain separate evidence.

## Lane C round-2 retrospective projection

The 41 round-2 `garbled_comparison_operators` rows preserve their original clause text indirectly through `spec_provenance` in the committed artifacts. Applying this exact mechanical rule to those preserved fragments gives:

- 7 rows that would normalize;
- 34 rows that would remain fail-closed;
- 0 rows without provenance text.

This is a retrospective projection over the preserved fragments, not a re-run of Lane C and not a detection/correctness measurement. Some provenance fragments are split around commas by the extractor, so the count is conservative evidence about the rule's effect rather than a new benchmark outcome.

## Interpretation ceiling

The transformation row is provenance for auditability. It is not proof that the recovered contract expresses user intent, not specification strengthening or weakening evidence, and never moves LLM-only findings into the verified lane.

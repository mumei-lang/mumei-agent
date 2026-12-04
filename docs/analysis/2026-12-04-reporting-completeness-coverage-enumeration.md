# Reporting completeness: explicit coverage enumeration in the live measurement driver (#1630)

Date: 2026-12-04. Scope: reporting completeness only — measurement semantics,
registration, cost/prompt/backend/input digests unchanged. Historical reports
(`execution-2026-12-04*.json`) are never rewritten.

## Problem

After a halt (max_attempts / cost ceiling), rows past the stop point were
absent from the report's rows array. In the 2026-12-04 execution the array
covered 29 of 71 in-cap rows; consumers had to recompute the remaining rows
from the pinned input bytes. Additionally `rows_not_reached` conflated
post-halt unreached rows with rows that were reached but never attempted
(non-justified / input-not-established rows carry no attempts).

## Fix

- The driver now enumerates every in-cap row exactly once: rows the halt
  never reached are appended as `{id, run, attempts: [], iterations: 0,
  classification: "not_reached"}`. The row loop's 1-entry-per-row invariant
  makes the unreached suffix exact — no recomputation, no fabrication.
- `rows_not_reached` semantics fixed honestly: it now counts exactly the
  rows never reached because of the halt. Reached-but-unattempted rows
  (`not_applicable_no_iteration_justification`, `input_not_established`,
  `not_attempted`) are never counted. This is a semantics correction to the
  machine report field, not a rewrite of any historical artifact.
- A `coverage` block gives consumers recompute-free enumeration:
  in-cap/beyond-cap counts, rows enumerated, enumeration_complete flag,
  attempted / classified-without-attempt / not-reached breakdown, and the
  exact field semantics in prose.

## Boundary

Rows beyond the max_cases cap are outside the registered measurement scope;
they are counted (`rows_beyond_max_cases_cap`) but not enumerated. Nothing
here is approval, correctness, adequacy, defect proof, or semantic
equivalence — reporting completeness only.

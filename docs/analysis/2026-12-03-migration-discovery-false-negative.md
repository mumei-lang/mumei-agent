# Migration discovery false negative: dateutil/easter.py (2026-12-03)

Issue: mumei-agent#1508. Evidence: mumei-demo#490 (the easter method-3 arithmetic core
later proved a strong real migration candidate under review).

## Reproduction

Deterministic audit of pinned `dateutil/easter.py` (`--auto-migrate`, no LLM,
real `mumei` binary):

- `verification_status: unverifiable`, zero violations, zero cross-validation gaps
- `migration_hints: 0` — the false negative

## Cause classification

**Defect-triggered discovery** (the "no defect signal" class in the issue's taxonomy,
compounded by prioritization logic). Two structural layers:

1. `agent/audit.py` only consulted the migration advisor when
   `verification_violations or cross_validation_gaps` was non-empty. Correct pure
   arithmetic code produces no defect signal, so the advisor was never called.
2. `mm_migration_advisor._function_names_with_issues` only generated hints for
   functions issues mapped to — even had the gate not short-circuited, a file with
   zero issues yields zero names.

Extraction absence and unsupported-type assumptions contributed noise (`unverifiable`
status — the host `datetime.date` return is not representable), but they are *not*
the cause of the miss: even a perfectly extracted defect-free arithmetic function
surfaced no candidate, because candidacy required a defect.

## Fix

`mm_migration_advisor` now carries an AST-based suitability classifier
(`classify_function_suitability` / `suitability_verdicts`, python-only in this slice):

- **positive evidence**: >= 3 integer arithmetic operations (incl. floor division /
  modulo / power), at least one value-returning `return`
- **disqualifying features** (any one blocks promotion): string methods, regex use,
  I/O or effectful module calls, object attribute mutation, subscript mutation,
  container mutators, generators, async
- **boundary notes** (recorded, not disqualifying): capitalized constructor calls —
  the host object type is not representable in `.mm` and requires deliberate
  refinement, never host fidelity

Suitability-discovered hints are re-labelled: `priority: "triage"` and an explicit
reason — "recall-oriented migration triage — not defect evidence, not approval
evidence". Defect-driven hints are unchanged and take precedence per function.

Verified end-to-end: the pinned `easter.py` audit now surfaces exactly one candidate
(`easter`, priority `triage`, 56 arithmetic operations). Negative controls
(string-heavy, regex, object-mutation, I/O, trivial passthrough) stay unpromoted.

## Boundary — read this before consuming candidates

- Discovery is **recall-oriented triage, not correctness evidence**. A triage
  candidate says "this shape is worth human review for migration"; it says nothing
  about defects, correctness, or approval.
- Candidate generation must never be treated as approval evidence: no defect signal
  is fabricated, and the `triage` priority scores *below* `low` in migration
  readiness (unknown priorities score 10).
- The classifier is intentionally conservative: it errs toward *not* promoting.
  Container-mutating accumulation loops, mixed arithmetic/string code, and
  non-python languages remain undiscovered in this slice — recall gaps, not errors.
- Constructor detection is syntactic (capitalized names); lowercase factory calls
  such as `datetime.date(...)` are not noted. Downstream readiness scoring already
  treats `datetime.` as a nondeterminism effect pattern, so this does not inflate
  readiness.
- Blocked/weak true/true provenance handling elsewhere in the pipeline is untouched.

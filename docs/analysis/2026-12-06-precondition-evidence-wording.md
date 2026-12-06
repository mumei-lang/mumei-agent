# Non-zero precondition evidence wording

## Scope

This note records a narrow audit-reporting change for precondition evidence:

- direct foreign-function division findings now say that an enforced non-zero
  precondition is missing;
- cross-validation precondition gaps whose complete `requires` clause is a
  simple `<name> != 0` comparison are labelled as non-zero precondition gaps.

The implementation remains lexical and fail-closed. It does not infer intent,
prove that a defect exists, weaken a specification, or adjudicate true/false
positives. The non-zero label is only a shape classification of an already
reported precondition gap; the guarded variable name and clause text are not
echoed.

## Controlled specimen spot check

On this branch, two audit outputs were inspected as implementation evidence:

- `go-02-logscan-cli`: `formatSummary` reported division by
  `int64(len(records))` "without an enforced non-zero precondition";
- `sol-01-token-vault`: `sharePrice` reported "spec non-zero precondition
  assumed, not enforced".

These are reporting-evidence observations only. They are not a corpus score,
a precision measurement, a correctness claim, or evidence that the underlying
planted-defect semantics were independently adjudicated.

## Boundaries

- Other precondition shapes keep the generic wording.
- `0 != <name>` and compound clauses remain unclassified rather than being
  approximated.
- The change does not claim missing-precondition or division-by-zero detection
  coverage; keyword-visible reporting is only more explicit about evidence the
  analyzer already produced.

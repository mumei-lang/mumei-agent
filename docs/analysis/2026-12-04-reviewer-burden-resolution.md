# Reviewer-burden artifact resolution — third slice of #1561

This document records the reviewer-burden resolution slice: how measurement
rows' digest-bound artifact references are resolved into reviewer-burden
evidence. **No measurement execution, no live backend, no fixture results**
— those remain separate slices.

## Burden definition (pinned in artifact)

Reviewer burden is the structural load of proposals and terminal states a
human reviewer must inspect to make decisions. It is **never** human
approval, correctness, defect rejection, or adoption.

## Component model

Every burden component is enumerated; unresolvable components are
`not_established` — **never zero, never absent, never imputed**:

| component | this slice |
|---|---|
| `candidates_v0` / `candidates_v1` | resolved when digest-bound refs verify: safe relative path + exact-bytes sha256 + canonical `validate_candidates_artifact` pass |
| `validation_transitions_review` | established from row-level transition evidence |
| `terminal_draft_versions` | `not_established` — loop-report territory, belongs to the reviewer-consumption layer |
| `loop_report_components` | `not_established` — enumerated so consumers know it exists and is not established |

Component-level establish state is authoritative: a partially established
burden is never reported as fully resolvable. `resolvable` is true only
when established components exist **and** no reference resolution failed.

## Fail-closed resolution rules

- Path safety: stable relative paths only — absolute, `..` traversal,
  `~`, and staging prefixes refused before any byte is read (same rules
  as the reviewer-consumption layer)
- Exact-bytes sha256 must match the reference — stale or tampered
  bindings are unresolvable with the reason
- Malformed JSON or canonically invalid candidates artifacts are
  unresolvable — burden counts never come from wrong-schema content
- Backend failure / malformed output / not_attempted / input_not_established
  rows never contribute candidate burden — semantic outcomes stay separated
- No imputation anywhere: missing refs are `not_established`, not zero

## Scope honesty

Candidates artifact references only. Loop-report burden resolution is
deliberately out of scope — the existing reviewer-consumption layer owns
it, and duplicating it here would create two authorities.

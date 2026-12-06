# Solidity `tx.origin` authentication evidence

## Scope

Externally callable state-mutating Solidity functions that use a direct
`tx.origin` equality guard are now reported as tx-origin authentication
evidence. The same narrow guard shape suppresses the older "no access-control
guard" diagnostic because a guard is present; the defect is that the guard
uses the wrong identity primitive.

Recognized shapes are deliberately lexical and narrow:

- `require(tx.origin == ...)`
- `require((owner|owner()) == tx.origin)`
- `if (tx.origin != ...) revert` or the reversed owner comparison, including a
  braced reverting body

String literals (double- or single-quoted) and comments are stripped before recognition. Non-reverting
`if` uses, direct-call checks such as `tx.origin == msg.sender`, and unrelated `tx.origin` mentions do not suppress the generic
missing-guard diagnostic. Increment/decrement state writes are included in the existing mutating-function scan, with simple typed local declarations excluded.

## Boundaries

This is direct static evidence of an authentication weakness shape, not proof
of exploitability in a deployment and not a correctness or adequacy claim.
Modifier bodies, indirect helper calls, nested parenthesized comparisons, and
other authorization designs remain outside the model. The detector does not
treat `tx.origin` itself as secret or print source values beyond the fixed
`tx.origin`/`msg.sender` primitive names.

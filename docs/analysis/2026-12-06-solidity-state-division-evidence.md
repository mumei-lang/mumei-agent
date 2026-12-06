# Solidity mutable-state division evidence

This change adds narrow Solidity evidence for division or modulo by a mutable integer state variable when no preceding non-zero guard is visible in the same function body.

## Scope

The detector reports only same-file state variables declared with integer primitive types. It suppresses rows when the denominator is shadowed by a parameter or local variable, when the state variable is `constant` or `immutable`, or when a preceding `require`/`assert` positive guard or an immediately reverting/returning zero branch is visible.

The specimen-shaped rows include division by mutable `totalShares` and `totalSupply` state variables. The rows are active defect evidence rows, not coverage rows.

## Exclusions and unreachable cases

The implementation deliberately does not report:

- division by constants, immutable values, literals, parameters, or local variables;
- denominators inherited from base contracts or imported contracts, including same-name variables in other contracts;
- arithmetic or function-call denominator expressions such as `(totalShares + 1)` or `totalAssets()`;
- non-zero invariants established in other functions, constructors, or cross-contract invariants;
- division inside strings or comments;
- cases where tree-sitter Solidity extraction is unavailable.

Those cases are outside the exact lexical model rather than proven safe.

## Validation boundary

Unit coverage includes positive mutable-state division evidence and negative controls for `require` guards, zero-branch guards, parameter shadowing, and constant denominators. The specimen-shaped `sharePrice` and `rewardPerToken` rows were checked locally.

This is finite static evidence about the exact visible shape only. It is not a correctness, adequacy, precision, recall, false-alarm-zero, exploitability, or defect-absence claim.

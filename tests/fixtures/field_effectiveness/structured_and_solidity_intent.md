# Calendar and held-out Solidity scalar intent

The calendar pair and its frozen domain and contract come from [Lane D's
CPython calendar case at 02c1495a](https://github.com/mumei-lang/mumei-demo/tree/02c1495a269d413148e6575a51d2ed0ce467d15e/lane_d/cases/cpython-calendar).
The projection selects the full-name table if the requested width fits all
seven localized weekday names, and the abbreviated table otherwise. It does
not model strings, locale lookup, or formatting.

The remaining cases are synthetic, held apart from the pilot corpus. Their
frozen policies describe Solidity-style decisions over scalar inputs:

- **Owner or approved:** An owner may act without approval; another caller may
  act only when approved. Nonnegative integer IDs model equality of identities
  only, and the approval is an input, not a storage lookup.
- **Spend within limits:** Permit a nonnegative amount only when it does not
  exceed either the balance or the allowance, with equality permitted.
- **Fee within cap:** A nonnegative fee is allowed up to and including the cap.

The policies and contracts are hand-authored fixtures, not live LLM outputs or
proofs of Solidity code. The Solidity cases do not model addresses, `uint256`
arithmetic, storage, transactions, or external calls. The gate ignores the
body in each contract artifact and applies its clauses to both manifest bodies.

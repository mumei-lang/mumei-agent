# Transparent-body extraction assessment (2026-12-06)

## Scope

This note evaluates the remaining `underspecified_intent` candidate: whether a
transparent Python function body can honestly supply missing contract intent.
It is a feasibility and suppression-risk record, not manual adjudication and
not a correctness or adequacy claim.

## Inventory of already-covered transparent shapes

The existing extraction/lowering path already handles several narrow transparent
return shapes when the result expression is directly representable in the input
contract language, including simple input arithmetic/comparison forms and some
boolean identity/literal forms. Batch-7 boolean work additionally prevented
assigned or rebound locals from being copied into contracts when doing so would
fabricate a free variable or capture the wrong dataflow moment.

Therefore the remaining transparent-body opportunity is not “copy any simple
return expression.” That rule is already known to be unsafe for local mutation
and rebound inputs.

## Candidate families

| Family | Example | Feasibility assessment |
|---|---|---|
| direct input identity | `return x` | already covered where type lowering supports it; no additional semantic reduction needed |
| constant result | `return 0` / `return True` | mechanically transparent, but often already representable; extracting it as intent is safe only as behavior description, not API rationale |
| direct accessor | `return self._x` | not currently safe as a contract because `self._x` is mutable receiver state, not an input snapshot; requires receiver-state/old-value semantics |
| direct delegation | `return helper(x)` | body behavior is transparent, but the callee contract and call graph resolution are prerequisites; propagating `result == helper(x)` is not a Mumei scalar clause unless the callee is in scope as a spec function |
| simple predicate | `return x >= 0` | already within boolean lowering only when the expression is directly representable and not mediated by mutation |
| multi-return constant/protocol shape | `__len__`, `__contains__` | protocol membership does not prove exact intent; auto-completion would fabricate API semantics |

## Suppression-risk assessment

The primary risk is confusing behavior description with intended contract. A
transparent body does show what the current implementation does on the modeled
path, but `underspecified_intent` asks what the API author intended consumers to
rely on. Those are different evidence classes.

Unsafe examples:

- `return self._x` after prior mutation: equality at return time requires
  old/current receiver-state semantics;
- `return cache[key]`: key presence and mutation windows dominate the result;
- `return helper(x)`: exact behavior depends on callee resolution, recursion,
  monkeypatching, exceptions and dynamic dispatch;
- `return x` after `x = normalize(x)`: copying the tail expression into a
  contract can bind the wrong input-time value, the same violation class fixed
  for boolean locals in batch 7.

Using transparent-body extraction to suppress underspecified rows would be
coverage-only suppression unless the emitted clause is mechanically justified
and the evidence boundary remains visible.

## Decision

No new clause emitter is implemented in this slice. The incremental safe space
over the existing direct-expression extraction is small, while the two larger
families (accessor and delegation) depend respectively on receiver-state and
call-graph/lifecycle prerequisites that are not yet established. Implementing
them now as string templates would create the same fabrication class that the
boolean residual fix removed.

## Recommended admission rule for a future implementation

A transparent-body clause may be emitted only when all conditions hold:

1. the return expression is directly representable in the existing contract
   fragment;
2. every free name is an input or `result` at the correct dataflow point;
3. no assignment, rebinding, mutation, aliasing, receiver-state dependency or
   exceptional path can change the meaning between input and return;
4. the extraction row is marked as behavior-derived evidence, never as proof
   of API intent;
5. the corresponding underspecified subject remains visible unless a separate
   reviewed semantic-reduction rule establishes that the row is fully covered.

Until accessor receiver-state and resolved-callee evidence exist, docs-first is
the honest boundary.

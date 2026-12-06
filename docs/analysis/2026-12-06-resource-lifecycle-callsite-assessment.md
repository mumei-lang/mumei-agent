# Resource lifecycle / call-site propagation assessment (2026-12-06)

## Scope

This note evaluates the two remaining semantic-reduction candidates from the
`underspecified_intent` inventory: resource lifecycle effect modeling and
call-site constraint propagation. It is an implementation-feasibility record,
not semantic completion, not manual adjudication, and not a correctness or
adequacy claim.

## Candidate 1: resource lifecycle effect modeling

### Attractive narrow shape

A first shape would be methods or functions named `close`, `flush`, `read`,
`write`, or `send`, with contracts such as state transitions (`open -> closed`)
or effect constraints. This appears promising because the contract is often
lifecycle-shaped rather than numeric.

### Blocking semantic gap

The current foreign-code extraction path has no intraprocedural resource-state
lattice for Python objects. A lifecycle clause cannot be emitted honestly from
the method name alone:

- `close` may be idempotent, non-idempotent, asynchronous, delegated, or a
  domain-specific unrelated operation;
- `flush` may commit buffered bytes, discard bytes, or only forward a call;
- `read`/`write` may mutate cursor position, buffer state, sockets, files, or
  no resource at all;
- context-manager use, exception paths, ownership transfer, and aliasing decide
  whether the transition is valid;
- Python type annotations do not prove a file-like protocol implementation or
  its exact lifecycle semantics.

Emitting `effect` text from a name template would therefore fabricate intent.
Suppressing or deprioritizing rows on the same basis would be recall-loss
noise hiding.

### Implementable subproblem, but not in this slice

A sound first implementation requires at least:

1. a receiver-state lattice comparable in rigor to the new Mapping receiver
   model, but with lifecycle states rather than key presence;
2. exact receiver identity and aliasing invalidation;
3. exception-path control-flow join;
4. protocol implementation evidence stronger than a method name;
5. additive evidence rows for every state transition used to suppress or
   reclassify a defect.

Those prerequisites are larger than a single noise-reduction PR and overlap the
designed receiver-state work. **Decision: do not implement lifecycle clauses
yet.** The honest boundary is a design prerequisite, not a template emitter.

## Candidate 2: call-site constraint propagation

### Attractive narrow shape

Private helpers often have trivial extracted contracts even when every call
site passes a constrained value. In principle, a dominating call-site fact such
as a constant or length relation could refine review routing.

### Blocking semantic gap

The repository already has narrow Go call-site evaluation for specific constant
counterexample elimination, but that machinery is not general interprocedural
evidence and does not apply to Python underspecified-intent subjects. Extending
it honestly requires solving:

- dynamic dispatch, aliasing, decorators, partial application and re-exported
  functions;
- multiple call sites with incompatible or unknown contexts;
- conditional reachability and exception paths;
- mutation between constraint establishment and helper invocation;
- whether propagated facts may refine a callee contract at all, since a helper
  can be part of a future/public API even when currently private.

Using call sites to strengthen a callee contract can also invert the evidence
direction: current usage is not proof of intended API constraints. Treating it
as such would fabricate design intent.

### Implementable subproblem, but only as routing evidence

A safe implementation could emit additive context such as “all mechanically
resolved call sites currently pass literal constants” while leaving the
underspecified subject intact. That may help review ordering, but it does not
semantically reduce the contract noise pool and therefore does not satisfy the
implementation goal of this candidate.

**Decision: do not implement call-site propagation as clause completion.**
Future work may implement additive call-site context after a mechanical
call-graph experiment establishes precision and invalidation rules.

## Recommended next implementation order

1. Finish receiver-state machinery and reuse its invalidation-first design
   patterns for resource-state experiments.
2. Prototype lifecycle state tracking on concrete owner types only, with no
   suppression and additive evidence rows.
3. Independently prototype a Python call-graph inventory that records resolved,
   unresolved, dynamic, and conditional call sites without changing contracts.
4. Only after those measurements exist, evaluate whether any lifecycle or
   call-site clause family has enough evidence for a limited semantic
   implementation.

## Conclusion

Neither candidate is implementable as honest semantic noise reduction in the
current narrow slice. Name-based lifecycle templates would fabricate effects;
usage-based call-site contracts would confuse current usage with intended API
semantics. The correct outcome is an explicit boundary and prerequisite plan,
not a low-quality implementation that creates recall-loss suppression.

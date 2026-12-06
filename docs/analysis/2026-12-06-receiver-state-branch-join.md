# Receiver-state exact branch join (2026-12-06)

## Scope

This note records the first narrow lattice-join extension to the Python simple-name mapping receiver-state model. It is evidence bookkeeping for visible classification only, never proof of general Mapping semantics, correctness, adequacy, or defect absence.

## Implemented shape

The receiver-state tracker already recognized dominating straight-line writes such as `cache[key] = value` for concrete simple-name `dict` receivers, while invalidating all facts across control flow. This change adds one exact join point:

```python
if condition:
    cache[key] = value1
else:
    cache[key] = value2
return cache[key]
```

Both branches must consist of exactly one subscript write to the same simple receiver/key pair, and the whole `if` statement must contain no call or walrus binding. The receiver must not already be poisoned by aliasing evidence. In that shape there is no branch-local rebinding, deletion, opaque intervening statement, nested control flow, or aliasing window that could make the syntactic key mean different runtime values. The join therefore records fresh key presence after the `if/else`.

The control-flow condition is still treated as opaque: pre-existing facts are cleared across the branch boundary and are never preserved by this rule. Exception joins, partial branches, loops, `try`/`except`, and multi-statement branches remain unknown.

## Honest evidence wording

Receiver-state coverage messages now say the fact was established by a “dominating write or exact branch join” because a joined fact is not a single write that executes on both paths. The line is the end of the exact branch join, not a claim that one particular branch line dominates the other.

## Boundary

This is not a general resource-state lattice. It does not implement aliasing lattice values, exception-path joins, ownership transfer, interprocedural mutation, custom Mapping behavior, concurrency, monkeypatching, or mutable-key semantics. It is one finite join rule whose result remains visible coverage evidence rather than suppression or proof.

## Negative controls and unreachable cases

Tests cover the positive exact `if/else` join and negative controls for missing `else`, missing else write, mismatched key/receiver, extra branch statements, post-join key rebinding, post-join clearing, unannotated receivers, and non-preservation of pre-branch facts.

Cases intentionally not reached:

- exception joins or `try`/`except` state merging;
- loops and widening;
- branches with multiple safe statements;
- branch-local rebinding analysis;
- interprocedural or attribute-path receiver state;
- proving the joined key remains present after opaque post-join effects.

## Five-pass self-review record

Five separate reviews were performed before opening the PR:

1. join correctness: exact one-write branches establish the same lexical key fact on both paths;
2. invalidation discipline: pre-branch facts remain invalidated and post-join mutation/rebinding still wins;
3. wording honesty: branch joins are not mislabeled as one dominating write;
4. scope discipline: exception, loop, aliasing and interprocedural joins remain unclaimed;
5. regression coverage: targeted join tests and the surrounding foreign-code suite pass locally.

CI and Devin Review remain authoritative.

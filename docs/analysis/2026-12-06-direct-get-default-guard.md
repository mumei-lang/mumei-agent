# Direct `.get(key, default)` guard modeling (2026-12-06)

## Scope

This note records a narrow Mapping key-absence deepening for Python no-LLM audit noise reduction. It does not claim general Mapping semantics, correctness, adequacy, or defect absence beyond the exact lexical guard shape.

## Implemented shape

The existing assignment-mediated sentinel shape requires:

```python
value = mapping.get(key, default)
if value is default:
    raise KeyError(key)
return mapping[key]
```

This change additionally recognizes the direct comparison shape:

```python
if mapping.get(key, default) is default:
    raise KeyError(key)
return mapping[key]
```

The direct shape is mechanically stronger than the assignment-mediated shape because no statement can intervene between `.get` and the sentinel comparison. The guard still must be a top-level no-`else` exit guard whose final body statement is `return` or `raise`.

Equality (`==`) is accepted only when the default is a builtin constant. Identity (`is`) is accepted only when both sides are the same simple name; constructor/call expressions such as `object()` are rejected because repeated evaluation creates distinct objects. Attribute containers such as `obj.cache` remain outside the model because invalidation tracking does not model attribute-path rebinding or mutation.

## Boundary

This is key-presence evidence for the exact fallthrough path only. It does not model custom Mapping implementations, concurrency, monkeypatching, aliasing, general equality semantics, optional-value intent, or mutation outside the tracked simple-name window. Existing invalidation filters still apply: rebinding the key or mutating the container after the guard leaves the lookup visible.

## Negative controls and unreachable cases

Tests cover positive identity, builtin-constant equality and keyword-default shapes, plus negative controls for wrong key/container/default, inverted comparison, missing default, variable equality, `else` clauses, attribute containers, post-guard container mutation and post-guard key rebinding.

Cases intentionally not reached:

- direct attribute-path receivers;
- `.get` calls hidden behind helper functions or temporaries with intervening statements;
- custom equality semantics;
- branch join or exception-path key presence;
- proof that storing the sentinel as a legitimate value is intended or unintended — exiting in that case is fail-safe, not a defect claim.

## Five-pass self-review record

Five separate reviews were performed before opening the PR:

1. semantic validity: fallthrough after a direct sentinel exit implies `.get` returned a non-default value, hence key presence for ordinary dict-like `.get` behavior;
2. equality boundary: user-defined equality remains excluded unless the default is a builtin constant;
3. invalidation discipline: existing key/container mutation windows still keep the finding visible;
4. scope discipline: attribute containers and custom/interprocedural Mapping behavior remain unclaimed;
5. regression coverage: targeted direct-guard tests plus the surrounding foreign-code suite pass locally.

CI and Devin Review remain authoritative.

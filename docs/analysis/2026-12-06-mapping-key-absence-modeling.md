# Mapping key-absence modeling boundary (2026-12-06)

## Scope

This note records the limited modeling extension for the boundary left open in
`2026-12-06-mapping-integer-index-encoding-gap-analysis.md`: Mapping key absence
and `KeyError` semantics. It does not claim general dictionary semantics,
correctness, adequacy, or recall preservation beyond the tested negative
controls.

## Existing mechanical shapes

Two key-absence shapes were already visible before this PR:

1. **Membership guards**: `if key in mapping: return mapping[key]`, exact
   negative exit guards such as `if key not in mapping: raise ...`, and the
   narrow populate-on-miss shape suppress the otherwise unguarded lookup only
   when container/key lexical identity, domination, and invalidation windows
   are conservative.
2. **Narrow EAFP handlers**: a lookup lexically inside `try` with
   `except KeyError`/`IndexError`/`AttributeError` is reclassified as
   handled-pattern coverage evidence rather than a defect finding. Wide/bare
   handlers remain outside that rule under the separate recall-loss design.

## Added `.get(key, default)` sentinel/default shape

This PR adds one narrow `.get` shape:

```python
value = mapping.get(key, default)
if value is default:
    raise KeyError(key)
return mapping[key]
```

The guard must immediately follow the assignment. When the exit is taken exactly
while the `.get` result is still identical to the default, the fallthrough path
means the lookup returned a non-default value, so the key was present. Only simple-name containers are recognized. Attribute containers such as
`self.cache` deliberately remain visible because this guard can dominate later
statements and the current invalidation tracker does not model attribute-path
rebinding or mutation precisely enough.

Equality comparison (`value == default`) is accepted only when the default is a
builtin constant. Identity (`is`) is sound for any object; equality is not,
because user-defined equality can make even self-comparison false. This is a
deliberately conservative boundary.

## Negative controls intentionally preserved

The following remain visible as findings:

- mismatched key, container, or default expression;
- `value is not default` as the exit condition;
- `.get(key)` without an explicit default;
- an `else` clause that leaves non-dominating control flow;
- key reassignment or container mutation after the guard;
- general `.get(key, default)` use that does not feed a dominating sentinel
  exit guard.

Unannotated and integer-annotated sequence indexes keep their existing recall
behavior; this PR only adds mapping-key presence evidence for exact lexical
pairs and does not introduce numeric bounds for string keys.

## Remaining limitations

- No general value/None model: storing `None` or the sentinel as a legitimate
  value is outside the model, though those cases fail safe because they exit
  before the lookup.
- No aliasing, mutation-through-another-reference, concurrency, custom mapping
  implementation, or monkeypatching model.
- Attribute-path containers are not implemented for this guard shape.
- Direct expressions such as `if mapping.get(key, default) is default` are not
  implemented; only the immediate simple assignment shape is recognized.
- Intervening statements between assignment and guard are not implemented:
  they would require dataflow invalidation tracking this PR deliberately does
  not claim.
- General EAFP exception semantics remain coverage evidence, not proof of
  runtime safety.

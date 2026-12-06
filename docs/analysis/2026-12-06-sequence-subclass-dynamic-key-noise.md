# Sequence subclass dynamic-key noise refinement (2026-12-06)

## Scope

`python_mapping_dynamic_keys` rows deliberately over-approximate Mapping and sequence subscripts when the receiver cannot be lexically distinguished. This change narrows only one exact shape: `self[dynamic_index]` reads inside direct instance methods of a class whose single direct base is builtin `list` or `tuple` and which does not bind its own `__getitem__`.

In that shape the receiver is nominal sequence syntax, not a Mapping/sequence-indistinguishable access. The dynamic index remains visible to the ordinary index-defect lane; the removed row is only the redundant mapping-key absence limitation.

## Conservative boundary

The row remains for:

- classes without a single direct builtin `list`/`tuple` base;
- `dict` subclasses and multiple inheritance;
- classes defining `__getitem__`;
- static/class methods, nested functions, and methods whose first positional parameter is not `self`;
- `self` rebinding before the subscript, including capture patterns;
- subscript writes and deletes (only `Load` reads are narrowed);
- lexically shadowed `list`/`tuple` names;
- all non-`self` receivers, including locally constructed lists and instances inferred from constructors.

Subclass polymorphism, monkeypatching, custom sequence behavior, aliasing, concurrency, and interprocedural mutation remain outside this lexical classification. This is a report-row refinement only: it suppresses no defect finding, weakens no specification, and does not claim correctness, adequacy, recall, precision, or defect absence.

## Expected measurement effect

The expected controlled-measurement effect is small because the shape is narrow. Any row-count change is row-presence evidence only, not a correctness or false-alarm measurement.

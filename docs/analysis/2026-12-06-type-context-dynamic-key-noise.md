# Type-context dynamic-key noise reduction (2026-12-06)

## Scope and evidence boundary

This note records a semantic correction to the `python_mapping_dynamic_keys`
coverage scanner. The scanner previously treated every AST `Subscript` with a
non-constant slice as a runtime Mapping/sequence access, including subscripts
whose grammatical role is type annotation or generic type parameterization.
Those type expressions are not runtime container lookups, so rows emitted for
them were noise rather than honest coverage evidence.

This change does not prove correctness, adequacy, recall, defect absence, or
type safety. It only narrows the coverage row to runtime subscript syntax.

## Implemented boundary

The scanner now excludes subscript nodes inside these type contexts:

- function argument and return annotations;
- annotated assignment annotations;
- PEP 613 explicit type-alias values when the annotation is exactly
  `TypeAlias`, `typing.TypeAlias`, or `typing_extensions.TypeAlias`;
- Python 3.12 `type` alias values when the running AST exposes `ast.TypeAlias`;
- class-base parameterization only when the receiver is a recognized typing,
  `collections.abc`, or builtin generic receiver such as `Generic`, `Protocol`,
  `Mapping`, `MutableMapping`, `dict`, `list`, `tuple`, `set`, or `type`.

The class-base receiver restriction is deliberate. An arbitrary expression such
as `class Local(registry[key])` can perform a real runtime lookup and remains
visible. User-defined generic base receivers outside the recognized list also
remain visible rather than being optimistically classified.

Runtime lookups in executable function bodies remain unchanged even when the
container or key has a type annotation. `Annotated` metadata operands are also
runtime expressions: only its first type operand is treated as type context,
so a dynamic validator-registry lookup in metadata remains visible. The
emitted detail text is intentionally unchanged so remaining runtime rows keep
stable fingerprints across this noise correction.

## Negative controls

Tests cover:

- runtime `d[key]` in an annotated function still emits exactly one row;
- a later runtime lookup is not hidden merely because annotations were present;
- non-type-alias assignment subscripts remain visible;
- non-generic class-base subscripts remain visible;
- ordinary computed-key rows remain visible;
- unannotated/mismatched typing contexts do not affect EAFP, count/maxsplit,
  negative-index, or sequence-protocol rows.

Unreachable in the current model: implicit type aliases without `TypeAlias`,
type comments not represented in the AST, user-defined generic base receivers,
stringified annotations that were never parsed as expressions, and semantic
confirmation that an annotation is actually a valid runtime type. These remain
outside scope rather than being claimed as modeled.

## Real-OSS scan effect observation

A local syntax-only scan of the pinned adoption-target worktrees counted these
`python_mapping_dynamic_keys` rows before and after the context distinction:

| target | before rows | after rows |
|---|---:|---:|
| packaging | 655 | 103 |
| requests | 292 | 45 |
| click | 618 | 69 |
| urllib3 | 294 | 90 |
| dateutil | 243 | 243 |

This is a scanner-count observation over syntax, not the controlled audit
comparison and not a precision/recall measurement. The large reduction in
annotated repositories is consistent with the previous annotation-noise
hypothesis; dateutil is comparatively unannotated and therefore unchanged.

## Interpretation ceiling

Removing these rows is not coverage suppression: the removed observations were
not runtime key/index behavior in the first place. Runtime Mapping and sequence
key-dependent behavior remains explicitly visible as unsupported coverage
evidence. No defect finding, verification verdict, extraction status, tier, or
specification is rewritten by this change.

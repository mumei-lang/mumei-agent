# Mapping/dictionary integer-index encoding gap analysis (2026-12-06)

## Scope and evidence boundary

This note analyzes the controlled real-OSS rows in packaging `26.4` and requests `v2.34.2` where a Mapping/dictionary key lookup was encoded as integer sequence indexing. It does not claim correctness, adequacy, or complete mapping support.

## Observed rows

- packaging `markers.py::_lookup_environment`: `key >= 0 && key < len_environment` failed lowering with `Expected int`; `key` is annotated `str` and `environment` is a `Mapping[...]`.
- packaging `dependency_groups.py::_resolve`: `group >= 0 && group < len__resolve_cache` failed lowering with `Expected int`; `group` is annotated `str` and the lookup is a cache/dictionary lookup.
- requests `structures.py::__getattr__`: `key >= 0 && key < len___dict__` failed lowering with `Expected int`; `key` is annotated `str` and the container is `self.__dict__`.

The common shape is not a missing bounds proof. The extractor generated an integer-index safety contract for a statically string-typed key. Mumei correctly rejected comparing the string key with integer bounds, and the row was an extraction encoding gap.

## Modeling assessment

A limited mechanical improvement is possible without suppressing sequence-index recall: when the index expression is a parameter whose extracted Mumei type is `Str`, numeric sequence-bounds requirements are type-incorrect and must not be emitted. Unannotated or integer-annotated indexes keep the existing bounds requirements, so ordinary sequence-index checking is not weakened.

This does not model mapping key presence, key type correctness, mutation, or `KeyError` intent. It only removes a contract that was already impossible to lower because its types were contradictory.

## Implementation in this branch

`_infer_python_contracts` now passes statically string-typed parameter names into safety-requirements generation as `non_integer_indices`. `_generic_safety_requires_for_expression` skips numeric bounds only for those names.

Post-change extraction probes on the pinned files produced `requires: true` for the three observed functions. Negative controls keep existing behavior:

- `index: int` in `values[index]` still produces `index >= 0 && index < len_values`
- unannotated `index` still produces the same requirement for recall preservation

## Remaining boundaries

- Mapping key absence (`KeyError`) is not proven or refuted by this change.
- `self.__dict__` is treated only through the key-type boundary; no receiver-state model was added.
- EAFP `try/except KeyError` classification remains governed by the separate narrow/wide-handler design.
- This is a limited extraction-boundary fix, not general dictionary semantics support.

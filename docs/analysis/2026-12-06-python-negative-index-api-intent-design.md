# Python negative-index / API-intent noise separation design (2026-12-06)

## Scope

Design-only note for remaining dateutil rows such as `rrule.py::__getitem__` and `tz/_tzfile.py::_find_trans`. This does not manually adjudicate those rows as true or false positives, does not suppress them, and makes no correctness or adequacy claim.

## Observed machine shapes

The controlled adoption output reports indexed access with solver counterexamples whose index is negative or whose container length is zero, for example:

- `self._cache[item]` with `item=-1, len_self._cache=0`
- `self._ttinfos[idx]` with `idx=-1, len_self._ttinfos=0`
- `cls._DAYS_BEFORE_MONTH[month]` with `month=-1, len_cls._DAYS_BEFORE_MONTH=0`

These rows share one encoding question: Python negative indexing is valid when the container is non-empty, while the current safety finding treats a negative counterexample as if it were equivalent to an out-of-range positive index.

## Semantic distinction

Python sequence indexing has at least three different states:

1. **Valid negative indexing**: `seq[-1]` means `seq[len(seq) - 1]` when `len(seq) > 0`.
2. **Invalid negative indexing**: `seq[-1]` raises `IndexError` when `len(seq) == 0`, and more generally `index < -len(seq)` is out of range.
3. **Intentional sequence-protocol failure**: an API may intentionally expose `IndexError` as part of its sequence semantics, especially `__getitem__` implementations whose callers iterate until `IndexError`.

A finding that only exhibits `index=-1` therefore does not by itself establish a defect. It may describe valid negative indexing, an empty-container defect, or intentional API control flow. Conversely, suppressing every negative-index counterexample would hide real empty-container and below-negative-bound defects.

## Design recommendation

Keep the current defect finding until the extractor can separate these states. Do not reclassify negative-index rows solely because the counterexample index is negative: that would be a recall-loss suppression recipe.

Instead, split future evidence into three additive mechanical shapes:

### 1. `python_negative_index_empty_container`

Emit when the counterexample or contract state proves the container length can be zero and the expression depends on negative indexing. This remains a defect-review finding because `seq[-1]` on an empty sequence raises unless the API intentionally exposes that raise.

Required evidence:

- negative index or negative-capable index expression
- container length can be zero
- no dominating non-empty guard

### 2. `python_negative_index_below_negative_bound`

Emit when the index can be less than `-len(seq)`. This is a defect finding independent of API intent unless the API deliberately exposes `IndexError`.

Required evidence:

- index lower bound relation, or a concrete counterexample satisfying `index < -len(seq)`

### 3. `python_sequence_protocol_index_error_intent`

Emit only as an additive coverage/context row when the function is a sequence-protocol method (for example `__getitem__`) or directly documents/raises `IndexError` as part of iteration behavior. This row must never suppress shape 1 or 2. It tells the reviewer that an exception may be intentional API semantics rather than accidental failure.

Required evidence, all mechanical:

- function name or protocol context is sequence-like, or an explicit `IndexError` raise/catch exists in the same API path
- no manual judgment of whether the API author intended the behavior

## Why not coverage-only reclassification

Moving negative-index rows wholesale to coverage limitations would erase real defects such as empty-container indexing and below-negative-bound indexing. The correct boundary is:

- defect finding remains when the mechanical safety violation is representable
- additive API-intent/context row may explain why the violation could be intentional
- coverage limitation only when the current encoding cannot represent the relevant sequence/API semantics

## Implementation order

1. Teach the index-safety model to normalize negative indexes against `len(seq)` where the length relation is known.
2. Add negative-control fixtures for valid `seq[-1]` under a non-empty guard, invalid empty-container access, and below-negative-bound access.
3. Only after those distinctions are precise, add the additive sequence-protocol context row.
4. Re-measure the pinned dateutil rows mechanically; do not manually adjudicate them.

No implementation is included in this design PR.

# Boolean equality residual shape analysis (2026-12-06)

## Shape-by-shape classification

1. click `core.py::__exit__` — `result == exit_result`: mutable/rebound local.
   `exit_result` is initialized and conditionally rebound before return. The
   contract cannot reference that local, and `bool | None` includes a None case
   outside the scalar bool fragment. Classification: honest vacuous boundary;
   implemented by generalizing assigned-local return exclusion beyond bool.
2. click `termui.py::confirm` — `result == rv`: retry-loop accumulator. The
   value depends on interactive input and control flow. Classification:
   unencodable without relational dataflow/effect modeling; same vacuous
   boundary implementation.
3. click `types.py::convert` — `result == normalized`: locally computed
   normalization result. Classification: mutable/computed local boundary; same
   vacuous boundary implementation.
4. urllib3 `connectionpool.py::__exit__` — `typing.Literal[False]` returning
   `False`: mechanically modelable annotation. Classification: implemented by
   accepting the explicit `typing.Literal[...]` spelling in the type mapper.
5. urllib3 `poolmanager.py::__exit__` — same `typing.Literal[False]` shape.
   Classification: implemented by the same mechanical type mapping.
6. urllib3 `ssl_.py::_is_has_never_check_common_name_reliable` —
   `result == is_openssl`: local boolean derived by a string method call. Even
   though the shape is boolean, the string prefix operation is outside the
   contract fragment. Classification: honest vacuous boundary via the
   assigned-local exclusion; no semantics are invented.

## Implementation boundary

Two narrow changes are implemented:

- `typing.Literal[True/False]` is recognized in the same way as
  `t.Literal[True/False]` / bare `Literal[...]` already were;
- any single return expression that references a name assigned or rebound in
  the function body is not copied into `ensures`. This is broader than the
  previous bool-only rule but not a suppression change: copying such a name
  either fabricates a free contract variable or rebinds an input name to the
  wrong point in the dataflow. The emitted vacuous `true` is an explicit lack
  of postcondition coverage, never a correctness claim.

## Negative controls

- unassigned input identity returns keep exact `result == input` equality;
- boolean singleton literals keep exact `result == true/false` when the
  annotation is mechanically boolean;
- no defect finding is suppressed;
- no mutable host dataflow is claimed as verified.

## Validation

Targeted tests cover the click/urllib3-shaped local names, non-bool assigned
locals, reassigned parameters, unassigned input identity, and both literal
spellings. Full CI is authoritative.

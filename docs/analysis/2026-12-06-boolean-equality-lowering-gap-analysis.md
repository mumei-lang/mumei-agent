# Boolean equality lowering gap analysis (2026-12-06)

## Scope and evidence boundary

This note analyzes two concrete boolean-equality lowering gaps observed in the controlled real-OSS re-measurement rows for click `8.5.1` and urllib3 `2.8.0`. It does not claim correctness, adequacy, or complete coverage of boolean contract extraction. The implementation in this branch only removes two mechanically identified extraction mistakes and keeps unsupported dataflow at the honest vacuous boundary.

## Case 1: click `_winconsole.py` boolean singleton annotations

Observed rows in the pre-fix controlled output:

- `isatty`: `failed to lower ensures clause 'result == true': Expected bool for ==`
- `readable`: same shape
- `writable`: same shape

The source functions are annotated as `t.Literal[True]` and return `True`. Extraction mapped the annotation to the unknown-type fallback `i64`, while the exact return translator still emitted the canonical boolean literal clause `result == true`. The generated atom therefore compared an `i64` result with a bool literal and predictably failed lowering.

Modeling assessment: mechanically modelable. `Literal[True]` and `Literal[False]` are boolean singleton annotations, so the signature type mapper can preserve them as Mumei `bool` without inferring runtime behavior. This branch implements that mapping in both return-type mapping lanes used by Python extraction.

Post-change deterministic probe of the pinned file extracted:

- `isatty` / `readable` / `writable` as `bool` with `ensures: result == true` for the singleton implementations
- the separate `ConsoleStream.isatty` implementation as `bool` with vacuous `ensures: true`, because its receiver-state expression is outside the encodable fragment

## Case 2: urllib3 `connection.py::_has_ipv6` mutable local boolean

Observed row in the pre-fix controlled output:

- `_has_ipv6`: `failed to lower ensures clause 'result == has_ipv6': Expected bool for ==`

The source initializes local `has_ipv6 = False`, conditionally mutates it to `True`, closes the socket, and returns the local. The function is annotated `-> bool`, but `has_ipv6` is neither an input parameter nor a contract-visible receiver field. Copying the tail expression into `ensures` fabricated a free contract variable. The lowering failure was therefore an extraction-boundary failure, not evidence about the host function.

Modeling assessment: full dataflow modeling is not currently honest in the existing extraction fragment. The function's result depends on mutable local state, exception control flow, socket binding, and runtime platform capability. A precise postcondition would require relational dataflow/effect modeling well beyond boolean equality lowering. The honest available implementation is narrower: when a boolean return expression references a locally assigned/mutated name, do not fabricate an input equality; emit vacuous `ensures: true` until dataflow extraction exists.

Post-change deterministic probe of the pinned file extracted `_has_ipv6` as `bool` with `ensures: true`.

## Mechanical after-check

No-LLM `--fail-on never` single-file probes on the pinned files completed with exit code 0. Neither probe emitted an `Expected bool for ==` row for the analyzed functions. This is only a row-classification/absence check for the two target shapes, not a whole-repository noise-reduction claim.

## Remaining boolean equality rows intentionally not claimed here

The controlled pre-fix output also contains related but distinct shapes, including:

- click `core.py::__exit__` / `_close_with_exception_info`: `result == exit_result`
- click `termui.py::confirm`: `result == rv`
- click `types.py::convert`: `result == normalized`
- urllib3 `connectionpool.py` / `poolmanager.py::__exit__`: `result == false` with non-bool inferred return type
- urllib3 `ssl_.py::_is_has_never_check_common_name_reliable`: `result == is_openssl`

These require separate shape-by-shape analysis. Some are mutable-local instances, some involve annotation inference or context-manager protocol returns, and some may be unencodable without additional type/dataflow evidence. They remain explicit encoding-gap rows rather than being silently suppressed by this branch.

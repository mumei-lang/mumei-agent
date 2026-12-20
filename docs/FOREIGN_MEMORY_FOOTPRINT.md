# Extracting foreign memory footprints

Add one annotation per parameter to the function's doc comment (or to its
docstring in Python). For example, a function that fills a buffer and reports
the written length through a separate output parameter can declare:

```text
@footprint dst: write count=bounded_by_param:capacity unit=bytes nullability=non_null overlap=disjoint partial_write=prefix_by_out_param:written
@footprint written: write count=fixed:1 unit=elements partial_write=none
@return-borrow none
```

Names must match the signature exactly, including case. Parameters without
a name of their own use a zero-based position such as `arg0`. If that name
is already in use, underscores are added at the end until it is unique.
Access is `read`, `write`, `update`, `retain`, or `unknown`. The options
after it are optional:

- `count`: `fixed:<integer>`, `param:<name>`,
  `bounded_by_param:<name>`, `null_terminated`, or `unknown`.
- `unit`: `bytes`, `elements`, or `unknown`.
- `nullability`: `non_null`, `nullable`, or `unknown`.
- `overlap`: `disjoint`, `may_alias`, `same_object`, or `unknown`.
- `partial_write`: `none`, `prefix_by_return`,
  `prefix_by_out_param:<name>`, `arbitrary`, or `unknown`.

For a borrowed result, use
`@return-borrow borrows_param source_param=buf lifetime="during the call"`.
The lifetime is optional. Other return kinds are `none`, `owned`, `static`,
and `unknown`; they do not take a `source_param`.

Without a marker, extraction infers access for a Rust slice of primitive
elements or a shared string slice when the borrow has no explicit lifetime
and the function returns a scalar or nothing. A mutable slice permits
reads and writes and has an exclusive borrow over its storage. Read-only
types alone do not rule out retention: Python `bytes`, TypeScript
`ReadonlyArray`, and Rust `&'static [T]` remain `unknown` without a
marker. Raw pointers and other mutable buffers are also `unknown`.
Malformed or repeated markers for a parameter or return borrow likewise
leave it unknown.

`export_memory_footprints(specs)` emits the v1 declaration document with
the conservative policy. `summarize_memory_footprint(spec)` separates
known access from unknown access. Unknown is never a no-op: it allows
for reads, writes, retention, and aliasing.

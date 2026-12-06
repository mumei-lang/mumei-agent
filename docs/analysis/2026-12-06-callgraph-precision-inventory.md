# Call-graph precision inventory for lifecycle modeling (2026-12-06)

## Scope

This note inventories the current call-graph / interprocedural resolution
precision relevant to future resource lifecycle modeling. It uses source
inspection plus small direct probes of the summary APIs. It is not a precision
benchmark, not proof of soundness, and not a lifecycle implementation.

## High-level inventory

| Language / layer | Current resolution substrate | Mechanical precision observations | Lifecycle suitability |
|---|---|---|---|
| Python foreign-code audit | no general Python call-graph builder found in `agent/`; analysis is primarily intraprocedural AST/regex plus narrow lexical dataflow | no `agent/python_interprocedural.py` or equivalent summary consumer was found; grep-visible callsite machinery is Go-specific | insufficient for lifecycle propagation beyond simple-name receiver facts |
| Go | `agent/go_interprocedural.py` consumes compiler/type snapshots and builds scalar dependency summaries | explicit gaps include `recursive_call_graph` and `analysis_limit`; imported/direct calls can remain opaque unless declared summaries are supplied | strongest existing substrate, but lifecycle states/effects are not the same as scalar parameter dependencies |
| Rust | `agent/rust_interprocedural.py` summarizes scalar params and intra-file calls, with optional module resolver | direct same-file probe resolved `outer(a) -> id(a)` with return dependencies `{0}` and a recorded call to `id` | useful dependency evidence, but module resolution and opaque paths must be inventoried per crate before lifecycle use |
| TypeScript/JavaScript | `agent/ts_interprocedural.py` uses syntactic declarations, optional resolver and declared summaries | direct same-unit probe resolved `outer(a) -> id(a)`; a dynamic `this[n](a)` probe was unavailable with gap `binding_unavailable` | dynamic member lookup is correctly closed but blocks common resource-owner shapes |
| Solidity | `agent/sol_interprocedural.py` resolves same-contract scalar calls and optional imports | direct probe resolved `C.outer(a) -> C.id(a)` with call/result dependencies `{0}` | same-contract lifecycle ordering may be feasible, but inheritance/member/external dispatch remains outside |

## Direct probe evidence

The following synthetic probes were run through the local APIs on 2026-12-06.
They are included as mechanical examples, not coverage measurements.

### TypeScript

Input shape:

```ts
function id(x){ return x; }
function outer(a){ return id(a); }
function dyn(a,n){ return this[n](a); }
```

Observed summary facts:

- `id`: available, parameter `x`, return dependencies `{0}`;
- `outer`: available, call callee `id`, argument/result dependencies `{0}`;
- `dyn`: unavailable, gap `binding_unavailable` at the dynamic receiver/member
  lookup.

Reading: static same-unit name resolution is precise enough for a narrow direct
call chain. Dynamic property dispatch fails closed instead of inventing a
callee.

### Rust

Input shape:

```rust
fn id(x: i64) -> i64 { x }
fn outer(a: i64) -> i64 { id(a) }
```

Observed summary facts:

- both functions available;
- `outer` records a call to `id` and composes return dependencies `{0}`;
- no gaps in this deliberately in-fragment example.

Reading: direct intra-file scalar resolution exists. This does not inventory
trait dispatch, macros, crates, or opaque module paths.

### Solidity

Input shape:

```solidity
contract C {
  function id(uint x) public pure returns (uint) { return x; }
  function outer(uint a) public pure returns (uint) { return id(a); }
}
```

Observed summary facts:

- `C.id` and `C.outer` available;
- `C.outer` records a `SolCall` to `id` and composes dependencies `{0}`;
- no gaps in this deliberately in-fragment example.

Reading: same-contract direct scalar calls are resolved. Inheritance,
libraries, interfaces, external contracts and state effects need separate
inventory before lifecycle claims.

## Python-specific gap

No production-quality Python call graph was found in the current agent. This
is the central blocker for lifecycle modeling in the real-OSS Python adoption
lane. Python-specific resolution problems include:

- instance/class attribute receivers (`self.close`, `self._file.write`);
- dynamic dispatch and monkeypatching;
- decorators and descriptors;
- re-exported or aliased functions;
- conditional imports and dependency injection;
- generators/context managers and exception paths;
- receiver aliasing and ownership transfer.

The new Mapping receiver-state implementation is deliberately intraprocedural
and does not solve these problems.

## Consequences for lifecycle modeling

A lifecycle model must not treat scalar dependency summaries as resource-state
proof. The missing evidence dimensions are:

1. receiver identity / aliasing;
2. effectful operation ordering;
3. exception and control-flow joins;
4. ownership transfer and escape analysis;
5. exact callee resolution for lifecycle methods;
6. additive evidence linking every transition to a dominating operation.

## Recommended next measurement

Before implementing lifecycle clauses, build a Python call-resolution inventory
that classifies call sites as:

- direct module-level function;
- same-class method candidate;
- attribute receiver with statically known owner;
- imported symbol with resolver evidence;
- dynamic/unknown/decorated/monkeypatchable;
- unresolved due to control flow or aliasing.

That inventory should report counts and examples without changing extraction
or suppressing underspecified rows. Until then, lifecycle state propagation is
not sufficiently grounded for implementation.

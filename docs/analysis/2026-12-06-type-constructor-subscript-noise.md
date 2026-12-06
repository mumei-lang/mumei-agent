# Type-constructor subscript noise inventory

Date: 2026-12-06
Repository: mumei-agent
Related: mumei-agent#1677, mumei-agent#1680

## Scope

This note covers a follow-up noise slice in `python_mapping_dynamic_keys` coverage rows: type-constructor subscripts such as `tuple[str, str]`, `typing.Mapping[str, str]`, `typing.cast(dict[str, int], value)`, and aliased `t.Generic[T]` class bases are not runtime Mapping/sequence lookups. Treating those expressions as dynamic container rows overstates the coverage-limitation surface.

This is only row-presence evidence. It is not a correctness, adequacy, precision, recall, false-alarm, or defect-absence measurement.

## Mechanical rule

A dynamic-key coverage row is not emitted for a subscript whose receiver is mechanically resolved to one of these type-constructor namespaces or builtins:

- builtin parameterized type receivers: `dict`, `frozenset`, `list`, `set`, `tuple`, `type`;
- `typing`, `typing_extensions`, or `collections.abc` receivers, including direct module aliases such as `import typing as t` and imported members such as `from collections.abc import Mapping`.

The exclusion is fail-closed for rebinding: if the receiver name is lexically bound in an enclosing module, function, class, lambda, or comprehension scope as a function, class, argument, non-canonical import, assignment target, comprehension target, exception binding, or deletion target, the subscript remains visible as a dynamic-key row. Canonical `typing`/`typing_extensions`/`collections.abc`/`builtins`/`collections` imports establish the type namespace rather than rebinding it. Scope resolution is deliberately conservative for class scopes and control-flow ordering. It does not prove that every remaining row is a real defect, and it does not suppress defect findings.

## Scanner projection over pinned real-OSS trees

Raw artifact: `/home/ubuntu/typector-measure/scan-counts.json`

- sha256: `ab4fd399b0d271303ff60b4dd4ccfa580688b78548c11d1503f3316a09bd8c8b`
- bytes: `825`

The same pinned source trees were scanned with the pre-change scanner and the post-change scanner. Counts are scanner rows, not audit verdicts.

| repo | rows before | rows after | dynamic-key rows before | dynamic-key rows after | dynamic-key row delta |
|---|---:|---:|---:|---:|---:|
| packaging | 218 | 188 | 103 | 73 | 30 |
| requests | 134 | 134 | 45 | 45 | 0 |
| click | 195 | 175 | 80 | 60 | 20 |
| urllib3 | 210 | 166 | 90 | 46 | 44 |
| dateutil | 328 | 328 | 243 | 243 | 0 |

## Boundary

The change affects additive coverage-limitation rows only. It does not alter extraction, verification, finding fingerprints, SARIF, gate behavior, or evidence lanes. Runtime lookups such as `registry[key]` remain visible, including when passed as the value operand to `typing.cast`. `Annotated` metadata operands also remain visible.

The remaining dynamic-key rows are not confirmed defects. Conversely, absence of a row for a type-constructor expression only means that expression is not a runtime container lookup in the intended type-constructor role; it never means the surrounding implementation is correct or adequate.

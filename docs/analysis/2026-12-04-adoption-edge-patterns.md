# Recurring real-OSS adoption edge patterns — modeling and bounding (mumei-agent#1601)

## Problem

Real-OSS adoption evidence is noisy because recurring host-language patterns are neither honestly
modeled nor explicitly bounded: EAFP exception flow, Mapping-style dynamic keys, count/maxsplit
semantics, TYPE_CHECKING-only imports, and negative indexing/slicing can otherwise be misread as
defects, unsupported extraction, or false specification coverage.

## Classification decisions

| pattern | classification | rationale |
|---|---|---|
| python_eafp_exception_flow | coverage_limitation | exception-type-dependent control flow has no bounded contract representation; modeling only the happy path would be silent narrowing, so the gap is explicit |
| python_mapping_dynamic_keys | coverage_limitation | data-dependent keys have no finite enumerable universe; statically, mapping vs sequence access is indistinguishable, so detection honestly over-approximates both |
| python_count_maxsplit_semantics | coverage_limitation | neither the count-bounded nor the unbounded operation is modeled by extraction — there is no unbounded model to narrow toward, so this is an honest coverage limitation, reclassified from the initial draft after review |
| python_type_checking_only_imports | coverage_limitation | TYPE_CHECKING names never exist at runtime; annotation-only constraints are not runtime coverage |
| python_negative_index_slicing | deliberate_domain_narrowing | wraparound indexing diverges from the contract integer model, mirroring the documented `//`/`%` narrowing |

`modelable` is reserved for patterns honestly representable in bounded contract semantics (none of
the fixture-matrix patterns qualify yet); `environment_limitation` is reserved for host-environment
gaps (missing toolchains/stubs), which these are not. `unsupported_extraction` remains the
extraction pipeline's own vocabulary for syntactic constructs it cannot read — distinct from these
semantic coverage rows.

## What changed and what did not

- `agent/adoption_edge_patterns.py` catalogs the patterns and scans Python source statically,
  emitting machine-readable `mumei-agent.adoption-coverage-limitation/v0` rows.
- `validate_foreign_code` carries them additively on `coverage_limitations`. Verdicts, issues,
  warnings, atom inference and Z3 checking are untouched — rows never suppress or rewrite findings.
- No specification was weakened: nothing about these rows changes what a contract claims.
- Integration boundary with mumei-agent#1600: the tier vocabulary is owned by that slice; these
  rows carry only classification + finite-static-observation evidence class, no approval or
  correctness score, so the tier layer can adopt them without this slice anticipating its output.

## Before/after noise consequences

Before: an EAFP-heavy file produced extraction output indistinguishable from fully-covered code —
the exception path silently vanished, and a reader could misread the absence of findings as
absence of defects. After: every cataloged pattern instance carries an explicit row stating what is
not_established, so "no defect reported" can no longer be conflated with "no defect possible in the
unmodeled region". Negative controls (tests/test_adoption_edge_patterns.py) show verdicts and issue
lanes are unchanged by pattern density, so genuine defects outside the unmodeled region remain
detected, and defects inside it are explicitly not_established rather than absent.

## Boundaries

Rows are finite static observations of syntax. They never claim runtime behavior, never claim
acceptance, never claim zero coverage. Planted-defect sensitivity inside the unmodeled regions is
itself not_established — closing that requires modeling, not more scanning.

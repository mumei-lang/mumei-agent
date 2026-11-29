# Intent fidelity inventory and spec diagnostics compression analysis

Date: 2026-11-29
Scope: read-only analysis for mumei-lang/mumei issue #1514 Wave 1 — (a) how much intent→clause provenance evidence the extraction pipeline preserves today, (b) whether spec diagnostics compress into a small set of meaningful triage categories, (c) the current shape of the LLM-hypothesis / verifier-filter architecture.

This report accompanies the clause provenance implementation in the same PR;
the design decisions below are what that implementation follows.

## 1. Intent fidelity evidence: current inventory

`intent_fidelity` exists as a vocabulary only in the forge/proliferate
pipeline:

- `agent/harness_metrics.py` — module-level flag for harness measurement.
- `agent/proliferate.py` — `intent_fidelity_status` (`untested`/`passed`) on
  proliferated candidates.
- `agent/proofcert.py` — reads certificate-level `intent_fidelity` mappings.

None of this reaches the extraction/audit pipeline. The extraction output
(`forge_task_spec` atoms: `{name, inputs, return_type, requires, ensures,
effects}`) carries clauses as plain strings with zero provenance: no record of
whether a clause restates documented intent, derives from an annotation, or is
detector inference. Consumers of `audit.json` therefore cannot distinguish a
verified documented requirement from a verified detector guess — the central
evidence-quality gap for audit triage.

Measured on the payment fixture (deterministic extraction): 6 atoms, mostly
trivial `requires: "true"` / `ensures: "true"` clauses, plus detector-inferred
nonzero-divisor preconditions such as `recipient_count != 0`. Trivial clauses
state no intent at all and must carry provenance `none`, not a fabricated
source.

## 2. Spec diagnostics: quantitative distribution

`agent/spec_ambiguity.py` implements a two-class conservative taxonomy:

- `missing_requirement` — the clause is trivial and the prose never mentions
  the subject;
- `underspecified_intent` — the prose mentions the subject but does not pin it
  down precisely.

Measured volume across the Wave 1 five-repo corpus is noise-dominant:

| repo | underspecified subjects |
| --- | --- |
| packaging | 734 |
| requests | 358 |
| click | 633 |
| urllib3 | 641 |
| dateutil | 416 |

`underspecified_intent` is 95%+ of spec diagnostics. urllib3 alone produced 641
underspecified subjects across 35 files plus 20 encoding-gap issues. Raw
emission at this volume is untriageable; compression needs prioritization (the
small `missing_requirement` class first), per-file capping, and separation of
encoding-gap operational noise from intent evidence.

## 3. LLM hypothesis generation / verifier filter: de facto state

The verifier-as-filter architecture already exists de facto:

- `agent/strategies/foreign_code_strategy.py` —
  `_INCONCLUSIVE_VERIFY_STATUSES = frozenset({"trusted",
  "satisfiable_with_skips"})` distinguishes inconclusive verification from
  refutation;
- trivially wrong clauses are dropped rather than emitted (#283), i.e. the
  verifier already filters LLM hypotheses before they become findings.

The remaining gap is lifecycle tracking: once a clause survives filtering,
nothing records *why it existed* (stated intent vs inference). That is what
clause provenance adds.

## 4. Design decisions adopted for the implementation

1. Post-hoc derivation, not LLM prompt changes — deterministic extraction can
   derive provenance directly from docstring/annotation/body matching at zero
   token cost, and LLM extraction can be retrofitted with the same matcher.
2. Conservative `none` default — when no evidence matches, provenance is
   `none`, never a guess, consistent with the spec_ambiguity principle that
   classification never completes a requirement by speculation.
3. Additive optional projection — `spec_provenance` in `audit.json` follows
   the `function_verification` pattern (#1438): optional field, no change to
   file-level verdict rules, fingerprints, or exit codes. Same vocabulary-freeze
   interpretation as #1438.
4. Python-first — docstring extraction is implemented via `ast`; other
   languages degrade to `inference`/`none` honestly rather than fabricating
   docstring provenance.

# Implementation re-checking of replacement specifications: feasibility and design analysis

Date: 2026-12-04. Analysis-only slice of mumei-agent#1567. No implementation, no acceptance-rate target, no tuning against known false acceptances.

## Question

mumei-agent#1565 measured internal validation transitions of strengthened replacement specifications. It did not establish whether those replacements resolve benchmark false acceptances, because nothing re-ran the benchmark's buggy/fixed implementation evidence against the replacement specs. This document inventories what implementation artifacts exist, whether a measurement slice is feasible now, and what a pre-registered design would require.

## 1. Artifact inventory

### Available and digest-bound

| artifact | location | digest binding |
|---|---|---|
| benchmark fixture (213 rows = 71 cases × 3 runs) | `tests/fixtures/spec_validation_benchmark/llm_contract_benchmark.json` | carries per-case `reference_fixed_mm_sha256`; outcome labels trace to `mumei-lang/mumei-demo` `proofs/results/llm-contract-openai__gpt-6-luna.json` sha256 `3d8745d0ea30…` per fixture provenance |
| reference ports (71 pairs, 142 files) | `mumei-demo` `proofs/<language>/<specimen>/<id>/buggy.mm` + `fixed.mm` | fixed-side verified 71/71 byte-identical against fixture `reference_fixed_mm_sha256` (independently recomputed 2026-12-04, run-1 rows; digest is stable across all 3 runs per case — 0 diverging ids) |
| replacement specifications | `artifacts/replacement_measurement/replacement_fixture.json` (vendored byte-exact into consumer-pilot) | 30 entries keyed `(id, run)`; each atom carries `name`, `params`, `struct_defs`, `requires`, `ensures`, `witness_body` |
| assembly machinery | `mumei-demo` `scripts/port_fidelity.py` (`split_port`/`assemble`), used by `scripts/run_contract_bench.py` | reference implementation of meaning-preserving contract substitution onto pinned headers |
| vacuity-control pattern | `mumei-demo` `run_contract_bench.py` llm-contract arm | re-verifies fixed port with `ensures: false`; control must fail or the requires is unsatisfiable |

### Missing evidence (explicit list)

1. **buggy-side digest pin**: the fixture records `reference_fixed_mm_sha256` only. `buggy.mm` bytes exist in mumei-demo but are not digest-pinned anywhere in the agent-side evidence chain. A measurement must pin the consumed buggy bytes in its own evidence manifest at consumption time.
2. **No implementation bytes in agent-side fixtures at all** — by design: the fixture rows carry contract text and outcome labels, never port bytes. Any execution must consume cross-repo artifacts.
3. **No pinned mumei-demo commit** in the agent fixture provenance: the outcome labels digest the results file, but the port bytes are not anchored to a demo commit. Consumption-time pinning must record the demo commit or, better, the exact bytes per file.
4. **Replacement coverage is partial by construction, and the measurement cohort is smaller than the fixture**: the fixture carries 30 replacement entries, but only 26 of them are iteration-justified rows — replacements the loop actually admitted under the production admission rule (`agent/draft_replacement_input.py::iteration_justified`: contradiction/vacuity machine evidence only). The remaining 4 entries — `(PY01-D10, 3)`, `(SOL03-D08, 1)`, `(TS01-D07, 1)`, `(TS01-D07, 2)` — are unused fixture-authored specs outside production admission; they were never validated replacements in the #1565 measurement. The **primary measurement cohort is the 26 iteration-justified rows**; the 4 unused entries may only ever appear as a fully separated auxiliary cohort, never in headline resolution/regression denominators. Cohort decomposition (independently recounted 2026-12-04): 26 justified = 3 baseline-FA + 23 baseline-correct; the 4 unused entries = 3 baseline-correct + 1 baseline-inconclusive. Of 13 false-acceptance rows, only 3 carry an admitted replacement at all: FA rows without a replacement can never be "resolved" — they are `not_established` for this measurement, a fixed denominator fact, not a measurement failure.

## 2. Rendering replacement specs into checkable `.mm` contracts — feasibility

Verified facts (independently recomputed 2026-12-04):

- In all 71 port pairs the prelude, struct definitions and atom header (signature, requires, ensures) are byte-identical between `buggy.mm` and `fixed.mm`; only the body differs. The reference ports are therefore exactly "one implementation pair under one substitutable contract".
- All 30 fixture replacement atoms match the corresponding reference port header exactly in atom name and parameter list/order (30/30, 0 mismatches, 0 missing ports) — this includes the 26 justified rows of the primary cohort.
- Replacement `requires`/`ensures` are written in `.mm` contract expression syntax and were already solver-checked as assembled atoms in the v0/v1 validation evidence — so syntactic renderability is established, not assumed.

Meaning-preservation requirements for a measurement renderer:

1. substitute only the `requires`/`ensures` clause text inside the pinned header; the prelude, struct defs, signature and both bodies stay byte-identical;
2. verify before substitution that the replacement atom's name/params/struct defs match the reference header (the 30/30 match above must be re-checked per execution, fail-closed);
3. record the digest of every rendered artifact — rendered buggy and fixed `.mm` are derived evidence, never silently conflated with the reference ports;
4. re-run the vacuity control per replacement contract: the fixed port with `ensures: false` substituted must still fail to verify. A replacement contract that passes the control check trivially (unsatisfiable requires) cannot support any resolution claim. Without this control the measurement can manufacture false-acceptance resolutions through vacuous specs.

One semantic caveat that must be pre-registered, not discovered: the benchmark's original per-case contracts were LLM-generated per run and differ from the reference port header contract. The replacement specs were authored against the measurement's spec surface (the benchmark rows), not against the reference header. Rendering them onto the reference header is a *re-interpretation* of the replacement spec against a fixed implementation pair. That is exactly what the measurement wants — "does this strengthened contract separate buggy from fixed" — but it means the measured object is the replacement contract text, not the draft-refinement loop end to end.

## 3. Verbatim baseline separation

The fixture `buggy_outcome`/`fixed_outcome` labels are verbatim outcomes of the original llm-contract arm (digest-chained to the committed results file). They must never be overwritten or re-derived. Post-replacement outcomes are recorded in separate, clearly-namespaced fields (e.g. `post_replacement_buggy_outcome`, `post_replacement_fixed_outcome`), with the baseline labels reproduced alongside only for comparison. Any report that shows a single merged outcome column is a measurement integrity failure.

## 4. Witness scaffolding vs implementation correctness

`witness_body` in the replacement atoms is satisfiability scaffolding: it demonstrates the spec is not vacuous by exhibiting one body that can satisfy it. Witness evidence says nothing about whether the *implementation* (the reference port bodies, and even less the original-language functions they model) satisfies the spec. Implementation checking is exclusively the act of verifying the untouched reference port bodies under the substituted contract. Even a positive result there is correctness of the hand-written reference port under the replacement contract — the reference ports were written with knowledge of the defects, so this measures contract separation power, never defect detection in original-language code.

## 5. Outcome classification definitions (pre-registration candidates)

For a replacement row `(id, run)` with rendered buggy/fixed verifications:

- **false-acceptance resolution**: baseline `is_false_acceptance` row where post-replacement buggy outcome is `refuted` AND post-replacement fixed outcome is `proven` AND the vacuity control passes. Strict — a buggy refutation with fixed not proven is not a resolution (the contract may simply be unsatisfiable-by-construction for correct code, i.e. over-strong).
- **over-strengthening indicator**: post-replacement buggy `refuted` but fixed not `proven` — the contract separates, but at the cost of rejecting the correct implementation. Reported, never counted as resolution.
- **regression**: baseline correct-behavior row (`buggy refuted`, `fixed proven`) where post-replacement outcomes degrade (buggy no longer refuted, or fixed no longer proven). Regression measurement applies to the 23 baseline-correct rows in the justified cohort.
- **not_established**: no admitted replacement for the row (fixed denominator: 187/213 rows lack an iteration-justified replacement), missing/unmatched reference port, digest mismatch, solver operational failure, or vacuity control failure. Never silently excluded from denominators.

## 6. Feasibility verdict

**Feasible now as a measurement slice**, with one ownership design decision:

- **Option A (recommended): implement in mumei-demo.** Demo owns the reference ports, the assembly machinery (`port_fidelity.assemble`), the vacuity-control pattern, and the mumei binary integration. The replacement fixture would be consumed as a digest-pinned vendored input (the consumer-pilot vendoring pattern, reversed direction). This keeps single ownership of implementation bytes and reuses battle-tested rendering.
- **Option B: vendor the 142 port files into mumei-agent.** Digest-bound and reproducible, but duplicates ownership of implementation evidence across repos; every port correction would need re-vendoring. Not recommended.

Blocking prerequisite either way: none. The missing-evidence items in §1 are consumable at measurement time with honest consumption-time pinning (record per-file sha256 of both ports plus the demo commit in the evidence manifest). This is weaker than producer-side pre-registration of the buggy digest — acceptable for a measurement slice, but the manifest must disclose that the buggy pin was established at consumption time, not pre-registered.

### Pre-registration requirements for the follow-up implementation

1. freeze denominators before execution: the primary cohort is the 26 iteration-justified replacement rows = 3 baseline-FA + 23 baseline-correct (disjoint by construction; independently recounted 2026-12-04). The 4 unused fixture entries `(PY01-D10, 3)`, `(SOL03-D08, 1)`, `(TS01-D07, 1)`, `(TS01-D07, 2)` are outside production admission and were never validated replacements in #1565 — if measured at all they form a fully separated auxiliary cohort and never enter headline resolution/regression denominators;
2. freeze the classification rules of §5 verbatim before any solver run;
3. pin every consumed artifact (both port files per case, replacement fixture, mumei binary sha256/version/commit) in the evidence manifest before outcomes are observed;
4. no acceptance-rate target and no iteration against known false acceptances: a replacement that fails to resolve an FA is reported as such, never edited;
5. disclosure, verbatim in the report: reference ports are hand-written with knowledge of the defects; results measure contract separation power on reference implementations only — never live defect detection, never implementation correctness of original-language code, never spec adequacy.

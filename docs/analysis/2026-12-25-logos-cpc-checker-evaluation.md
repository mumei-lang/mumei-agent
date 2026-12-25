# Logos consumer-side CPC checker evaluation (2026-12-25)

- **Issue**: `mumei-lang/mumei-agent#1775`
- **Prerequisite baseline**: `mumei-lang/mumei-agent#1774` (`docs/analysis/2026-12-25-cvc5-cpc-coverage-matrix.md`)
- **Harness**: `agent/logos_cpc_evaluation.py` / `scripts/run_logos_cpc_evaluation.py`
- **Report schema**: `schema/logos-cpc-evaluation-report-v1.schema.json` (`mumei.logos-cpc-evaluation-report/v1`)
- **Pinned evidence**: `docs/evidence/2026-12-25-logos-cpc-checker-evaluation/evaluation-report.json`
- **Recommendation**: **`keep_as_research_lane`** (do not proceed to adoption-review evidence yet; track **Kairos** and **Pathos**)

## 1. Scope and boundary

This evaluation compares **Logos** (`https://github.com/cvc5/logos`) against
the pinned **Ethos** baseline as a consumer-side checker candidate for the
exact cvc5 1.5.0 CPC artifacts established in `#1774`.

This evaluation is **strictly a pilot / comparison exercise**:

- No default routing, Seal Grade, Proof Certificate, or Core acceptance changes.
- No solver or backend adoption, and no production CI trust decision.
- No claim of organizational independence: Logos, Ethos, CPC, and cvc5 are all
  maintained by the `cvc5` organization.
- Checker identity, signature identity, and input/reference binding remain
  consumer-owned.

## 2. Pinned identities

| Component | Identity | SHA-256 |
| --- | --- | --- |
| **cvc5** | `1.5.0` static Linux archive | Archive: `1627d6a1debbb64d1f7ae3659233d8e14e1ac53db22c1f4e5663da8972ddd6a6`<br>Executable: `f8ddc08a292b0d21ff0ec68371c742c14abe09df3a118ba913ec7e47459b602c` |
| **CPC signatures (Ethos `--include`)** | cvc5 `1.5.0` `proofs/eo/cpc` (55 files) | Source archive: `3a3b2de68c7600acafa5cb11af441f0055c6d338c97ac1266a48fd4e7da9b57f`<br>Manifest: `83fbac5fd47cd4ec6726e54d76457ece0327d42614a3294cdb3dae9b476faaf0` |
| **Ethos (baseline)** | commit `74756fb0c4a8be42e0867c4fb718c012172d5507` (`ethos_linux_x86_64.zip`) | Archive: `b275223b2823b30117c9ad8a8080470634d48920c13d5b807f338c919242dcf8`<br>Executable: `9aa25970c7a894a6fe9a6c0696c6d4c646e82bafd43548992e726a21bafffe63` |
| **Logos (candidate)** | commit `0f9411822731b9e258bee7462826597af6ec798d`, Lean `leanprover/lean4:v4.36.0` | Archive: `59dfb409d6d578154b75b8cac6d6c22f577c2057525c3026f6f04e7af13e2641`<br>Executable: `8c07816db3b144501ce8335076b50da9ae4d4443efbb9cbe3a932c3e0c0189c3` |
| **Logos embedded CPC / `eoc`** | `ethos/eoc` commit `ea487f3da6424b92acd068e5611fc6e10c732962` | `Cpc.cached.eo`: `254236f1b29d3bd88df93d0047269b44486975fe1a5b2ed405a262ad9fe6b987`<br>`Cpc.eos`: `e5d8892b12475ad39c4c7d2b03d5e984453e7e6bc226123d726ece2f2f94ef46`<br>`smt.eos`: `c4490cd86d4bc40e8e9a92303d774b4bd0f6bb7e25e978698699cd51975064ff` |

Fixed cvc5 arguments (unchanged from `#1774`):

```text
--produce-proofs --no-proof-allow-trust --dump-proofs --proof-format-mode=cpc --proof-print-reference
```

Every raw `.cpc.out` artifact produced during this evaluation matches the
corresponding `#1774` artifact SHA-256 byte-for-byte.

## 3. Compatibility with existing `#1774` CPC artifacts and signature layout

Three concrete incompatibilities were observed immediately:

1. **Direct `--proof-print-reference` incompatibility (`0/8` base rows on raw Logos)**:
   `cvc5 --proof-print-reference` emits `(reference ...)` and omits original
   `declare-const` / `declare-fun` / `declare-sort` commands from the proof body.
   Logos's parser (`docs/parser.md`) explicitly ignores `include` and `reference`
   commands, so raw Logos fails with `Error: unknown identifier ...` on all 8/8
   base `QF_LIA` and `QF_BV` proof bodies (and on 5/6 non-stress smoke rows;
   only `smoke_lia_quantifier_dual`, which has zero top-level declarations, parses
   directly).
2. **No native `--reference` / input-problem binding**:
   Logos does not compare proof `(assume ...)` formulas against an original
   SMT-LIB input problem. On `neg_wrong_reference_input`, raw Logos accepted a
   valid proof even when paired with a completely different SMT-LIB problem.
   Restoring consumer-owned input binding requires an explicit consumer adaptation
   layer (`bind_and_adapt_proof_for_logos` in `agent/logos_cpc_evaluation.py`)
   that parses the consumer SMT-LIB input, expands nullary `(define @tN () ...)`
   aliases under strict depth/node/size budgets, canonicalizes CPC term syntax
   (e.g. `(_ bv5 8)`, `#x...`, `(- 5)`, `(@var "x" S)`), verifies every proof
   `(assume ...)` against the consumer input's `(assert ...)` set, and prepends
   the consumer declarations before invoking Logos.
3. **Embedded compile-time signature vs. runtime `--include`**:
   Ethos loads the consumer-pinned 55-file `proofs/eo/cpc` signature tree at
   runtime (`--include`). Logos embeds its CPC rules and definitions at Lean
   build time (`install/defs/Cpc.cached.eo`, `Cpc.eos`, `smt.eos`, generated via
   pinned `ethos/eoc` commit `ea487f3da6424b92acd068e5611fc6e10c732962`).
   Consumer-side signature pinning for Logos therefore pins the Logos source
   commit, build definitions, and executable SHA-256 rather than a runtime
   signature directory.

## 4. Covered / unsupported fragment matrix

| Fragment | Tier | Rows (unsat) | Ethos rechecked | Raw Logos rechecked | Consumer-bound Logos rechecked | Ethos median (ms) | Bound Logos median (ms) | Logos status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `QF_LIA` | base | 5 (4) | 4/4 | 0/4 | 4/4 | 91.1 | 96.8 | `covered_with_consumer_binding` |
| `QF_BV` | base | 5 (4) | 4/4 | 0/4 | 4/4 | 114.5 | 108.7 | `covered_with_consumer_binding` |
| `QF_NIA` | smoke | 2 (2) | 2/2 | 0/2 | 2/2 | 76.0 | 90.0 | `smoke_only_with_consumer_binding` |
| `LIA` (quantifiers) | smoke | 2 (2) | 2/2 | 1/2 | 2/2 | 94.8 | 64.7 | `smoke_only_with_consumer_binding` |
| `QF_AUFLIA` | smoke | 2 (2) | 2/2 | 0/2 | 2/2 | 146.8 | 93.8 | `smoke_only_with_consumer_binding` |
| `QF_BV_DIV_STRESS` | smoke | 1 (1) | 0/1 (`crash` / OOM at 512 MiB, 13.4 s) | 0/1 (`parse_error`, 0.7 s) | 0/1 (`timeout` at 30.1 s, 4096 MiB; binding rejected > 2 MiB budget) | — | — | `unsupported` |
| `UNSUPPORTED_SHAPE` | unsupported | 3 (0) | not run | not run | not run | — | — | `unsupported` |

All 20/20 rows agree between Ethos and consumer-bound Logos (`all_rows_ethos_logos_bound_agree: true`).

## 5. Runtime, memory floor, artifact-size limits, and diagnosability

- **Runtime on small proofs (base + non-stress smoke)**:
  Consumer-bound Logos is comparable to or slightly faster than Ethos (62–136 ms
  per fixture vs. 74–161 ms for Ethos), because Logos's CPC rules are compiled
  into the Lean binary rather than parsed from 55 `.eo` files on every
  invocation.
- **Memory floor (`RLIMIT_AS`)**:
  Measured on `qf_lia_contradiction`:
  - At Ethos's `512 MiB` pilot ceiling: Logos aborts immediately with exit `-6`
    (`libc++abi: terminating due to uncaught exception of type lean::exception: failed to create thread: Resource temporarily unavailable`).
  - At `4096 MiB`: Logos succeeds with `correct` (exit `0`, `64.0 ms`).
  Lean 4's virtual-address reservation therefore requires an 8x higher
  `RLIMIT_AS` ceiling than Ethos in isolated subprocess execution.
- **Artifact-size limit**:
  On `smoke_qf_bv_udiv_rem_8` (`12,425,325` bytes), consumer assumption binding
  fails closed at the `2 MiB` binding budget (`proof_exceeds_binding_budget`),
  and running Logos with prepended declarations times out at `30,072.8 ms`
  (Ethos crashes with OOM at `13,401.5 ms` under `512 MiB`). This matches
  Logos's own documentation that it is a reference checker, not intended for
  proof checking at scale.
- **Diagnosability**:
  Logos provides strong diagnostics:
  - Semantic rejection (`incorrect`, exit `1`) names the exact stuck step and
    AST command (e.g. `Error: the checker became stuck at step @p2 (proof command 1): Eo.CCmd.step (Eo.CRule.contra) ...`).
  - Out-of-fragment proofs (`incomplete`, exit `2`) explicitly state why the
    correctness theorem does not cover the proof (e.g. `Error: assumption 0 has no SMT-LIB translation, so this proof is outside the fragment the correctness theorem covers`).
  - Parser errors name the exact command, identifier, rule, or byte offset.

## 6. Negative-control comparison (8/8 passed)

| Control | Description | Ethos | Raw Logos | Consumer-bound Logos | Pass |
| --- | --- | --- | --- | --- | --- |
| `neg_corrupted_proof` | Corrupt first `:rule` name | `rejected` | `parse_error` | `parse_error` | yes |
| `neg_semantic_incorrect_step` | Valid CPC syntax, invalid `:rule contra` | `rejected` | `rejected` (`incorrect`, names `@p2`) | `rejected` (`incorrect`, names `@p2`) | yes |
| `neg_wrong_reference_input` | Valid proof paired with different SMT-LIB problem | `rejected` | **`rechecked` (ignores reference)** | `input_binding_rejected` | yes |
| `neg_truncated_proof_body` | Truncated proof body | `rejected` | `parse_error` | `parse_error` | yes |
| `neg_logos_pin_drift` | Mismatched Logos executable SHA-256 | `not_run` | `pin_mismatch` | `pin_mismatch` | yes |
| `neg_trust_step` | Proof containing `:rule trust` | `not_run` | `parse_error` | `rejected` | yes |
| `neg_logos_incomplete_lambda` | Valid CPC derivation with `lambda` (outside Logos SMT-LIB model) | `not_run` | `incomplete` (exit 2) | `incomplete` (exit 2, not treated as rechecked) | yes |
| `neg_assume_after_step` | `(assume ...)` after first proof step | `not_run` | `parse_error` | `parse_error` | yes |

## 7. Trusted-base comparison against Ethos

### Reduced relative to Ethos
- **Proof-rule checking core**: Logos's CPC rule-checking core is formally
  verified in Lean 4 (`correct___logos_check_proof` in `Cpc/ApiCorrect.lean`),
  replacing Ethos's unverified C++ Eunoia rule interpreter.
- **In-theorem SMT-LIB translation checks**: Logos's verified core enforces
  translation side conditions and returns `incomplete` (exit `2`) when an
  assumption falls outside the formalized SMT-LIB fragment, rather than
  silently accepting unmodeled constructs.

### Unchanged relative to Ethos
- **Organizational independence**: None gained — Logos, Ethos, CPC, and cvc5
  are all developed by the `cvc5` organization.
- **Unverified parser**: Logos's s-expression reader and CPC parser sit outside
  `correct___logos_check_proof` (`docs/parser.md`), analogous to Ethos's parser.
- **Semantic correspondence & transport boundary**: External proof checking
  still does not establish Mumei-to-SMT semantic correspondence, does not
  expand Core acceptance authority, and does not change Seal Grade or Proof
  Certificate semantics.

### Enlarged or shifted relative to Ethos
- **Unverified consumer input-binding layer**: Because Logos intentionally
  ignores `reference` and `include`, Mumei must own and trust a Python
  SMT-LIB/CPC parser, alias expander, term canonicalizer, and declaration
  injector to bind proof assumptions back to the consumer's SMT-LIB input.
- **Lean 4 kernel, compiler, and runtime**: Replaces the C++ Ethos binary with
  the Lean 4 kernel (`v4.36.0`), Lake build pipeline, and Lean C++ runtime
  (including an 8x higher `RLIMIT_AS` floor of `4096 MiB`).
- **Formalized SMT semantics conformance**: Trust shifts to Logos's Lean
  formalization of SMT-LIB semantics (`docs/smt-lib-conformance.md`), which
  documents known divergences from SMT-LIB (e.g. almost-constant arrays,
  uninterpreted-sort cardinality restrictions, regular-language restrictions,
  intensional/higher-order function semantics).
- **Compile-time embedded signature**: Trust shifts from a runtime-auditable
  `proofs/eo/cpc` directory to compile-time generated Lean definitions
  (`install/defs/Cpc.cached.eo`, `Cpc.eos`, `smt.eos`, built via `ethos/eoc`).

## 8. Recommendation: `keep_as_research_lane`

**Decision**: Keep Logos as a **research / reference-checker lane** rather than
proceeding to adoption-review evidence or deferring indefinitely.

**Why not `proceed_to_adoption_review` now**:
1. Direct incompatibility with `#1774` `--proof-print-reference` artifacts
   (`0/8` raw base rows) and no native `--reference` binding, forcing an
   unverified consumer binding layer into the TCB.
2. `4096 MiB` `RLIMIT_AS` floor for Lean 4 (aborts at Ethos's `512 MiB` ceiling).
3. Reference checker rather than scale checker (`12.4 MiB` BV division proof
   times out at `30 s`) and no organizational independence from cvc5/Ethos.

**Why `keep_as_research_lane` rather than `defer`**:
- Consumer-bound Logos achieved `8/8` base `QF_LIA`/`QF_BV` agreement and
  `6/6` non-stress smoke agreement with Ethos at ~60–136 ms per proof, passed
  `8/8` negative controls, and demonstrated real TCB reduction on the
  proof-rule checking core plus clean `incomplete` / stuck-step diagnostics.
- Logos's README explicitly points to **Kairos** and **Pathos** as faster
  verified checkers inheriting Logos's soundness theorem; keeping this
  reproducible harness in the research lane lets Mumei re-evaluate Kairos or
  Pathos against the same `#1774` corpus once they ship native reference
  checking and lower runtime overhead.

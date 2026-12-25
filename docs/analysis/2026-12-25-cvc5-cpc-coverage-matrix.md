# cvc5 1.5.0 CPC proof-production coverage matrix

Scope: reproducible empirical measurement for `mumei-lang/mumei-agent#1774`,
measuring where pinned cvc5 1.5.0 emits Cooperating Proof Calculus (CPC) proofs
that the pinned Ethos checker validates offline with `--require-proof-of-false`
and `--reference`.

Machine-readable report and exact pinned inputs:
[`docs/evidence/2026-12-25-cvc5-cpc-coverage-matrix/matrix-report.json`](../evidence/2026-12-25-cvc5-cpc-coverage-matrix/matrix-report.json)
(corpus manifest SHA-256 `1b834fb7beada4ef86f2b091b37c644e6201232e34370b8b865a16316241332d`).

## Verdict and next-checker recommendation

**Proceed to evaluate Logos as a stronger consumer-side reference checker
candidate over the pinned `QF_LIA` and linear/comparison/bitwise `QF_BV`
artifacts.**

- **Pilot base fragments (`pilot_base_verified`)**: `QF_LIA` (5/5) and linear /
  comparison / bitwise / algebraic-rewrite `QF_BV` (5/5). Every positive fixture
  produced a deterministic CPC proof rechecked as `correct\n` (exit 0, empty
  stderr) by pinned Ethos in ~95–130 ms, and both satisfiable negative fixtures
  returned `sat` with no proof.
- **Pilot-only smoke fragments (`pilot_only_smoke`)**: `QF_NIA` (2/2), `LIA`
  quantifiers (2/2), and `QF_AUFLIA` arrays (2/2). Controlled smoke rows passed
  offline recheck, but coverage is smoke-only and does not establish general
  proof production for these theories.
- **Unsupported fragments and shapes (`unsupported`)**:
  - `QF_BV_DIV_STRESS` (8-bit unsigned `bvudiv`/`bvurem` identity): cvc5 1.5.0
    bitblasted a **12,425,325-byte (12.4 MiB)** proof in 2.19 s, and Ethos
    aborted with signal `-6` (`crash`, OOM under the 512 MiB `RLIMIT_AS`
    ceiling) after ~20.7 s. Nonlinear bitblasted BV division/remainder remains
    unsupported under the pilot resource budget.
  - `UNSUPPORTED_SHAPE`: incremental `push`/`pop`, recursive `define-fun-rec`,
    and multiple `check-sat` queries are rejected fail-closed before solver
    dispatch by the Ethos reference-input contract (3/3).
- **Negative controls (7/7 passed)**: `corrupted_proof`,
  `wrong_reference_input`, `truncated_artifact`, `truncated_proof_body`,
  `checker_version_drift`, `signature_manifest_drift`, and `trust_step` all
  failed closed with distinct failure classes.

This measurement is not backend adoption, default routing, proof-grade
promotion, semantic-correspondence expansion, a production CI trust decision,
or a claim that the CPC calculus or Ethos implementation is sound.

## Pinned tool identities

| Component | Version / commit | Pin digest (SHA-256) | Notes |
| --- | --- | --- | --- |
| cvc5 | `1.5.0` | zip `1627d6a1debbb64d1f7ae3659233d8e14e1ac53db22c1f4e5663da8972ddd6a6`<br>bin `f8ddc08a292b0d21ff0ec68371c742c14abe09df3a118ba913ec7e47459b602c` | fixed args: `--produce-proofs --no-proof-allow-trust --dump-proofs --proof-format-mode=cpc --proof-print-reference` |
| CPC signatures | cvc5 `1.5.0` `proofs/eo/cpc` | archive `3a3b2de68c7600acafa5cb11af441f0055c6d338c97ac1266a48fd4e7da9b57f`<br>manifest `83fbac5fd47cd4ec6726e54d76457ece0327d42614a3294cdb3dae9b476faaf0` | 55 regular files; matches 2026-12-24 probe manifest |
| Ethos checker | `74756fb0c4a8be42e0867c4fb718c012172d5507` | archive `9ff5152284bee1a9900e1de1c896d1ea77ce191e2e2b525aa84fc3e8d665f1bd`<br>bin `d4335983c6717dd94ab1fc92eba66a81eb23dc35cceefbc6ae33ce6abc007b97` | `ethos-cpc-reference/v1`; `AttemptRunner` with 30 s timeout, 512 MiB `RLIMIT_AS`, network/FS isolation, zero core files |

## Coverage matrix results (raw digest pins)

| Fixture | Fragment | Tier | Input SHA-256 | Artifact SHA-256 | Bytes | Solver ms | Checker | Failure class | Unsupported shapes |
| --- | --- | --- | --- | --- | ---: | ---: | --- | --- | --- |
| `qf_lia_contradiction` | `QF_LIA` | `base` | `c25083cd314aa837d2776816d3b398632044a984ff1779224aa3d9242816ca0e` | `ad5298f76b9f1dfb863eb2388c21333db64f4ce9583b4ce65adbedcc4e2e8665` | 1,976 | 15.8 | `rechecked` | `ok` | — |
| `qf_lia_linear_combination` | `QF_LIA` | `base` | `42c23f74b631bad9df1a72764540ba14c4843743001a630f24cd1644441ea7b7` | `f6c02b080d581ff9b4d77d17d7768575c4bd644ff39e39fa966c91fa425e5b58` | 3,911 | 14.5 | `rechecked` | `ok` | — |
| `qf_lia_ite_clamp` | `QF_LIA` | `base` | `c8d467d9a037b217b39248bbf1603e97d1adcc96e9b1a446302e404269553593` | `d63b21ea7692001141f83f28342724c262dafe003235b91cf9738c180319c044` | 1,653 | 17.5 | `rechecked` | `ok` | — |
| `qf_lia_div_mod` | `QF_LIA` | `base` | `bf0b684fa55faba0bc196b782d1b7b8bfad468060ce4d3d47189b787682ba03f` | `b3f8feecdb6cb218d7cd95aa2fb3ba4fada6d66e34bfd8ee15f2d63d95c66f32` | 4,383 | 20.4 | `rechecked` | `ok` | — |
| `qf_lia_negative_sat` | `QF_LIA` | `base` | `8512755f22a616002c4266b9bc8f86839bee97d84153fb89f46cc6cc005d309e` | `d9dbf94b05b8314af9ca7f2034e92685c33447917605a7243b1099c693a12e5e` | 4 | 22.5 | `not_run` | `sat` | — |
| `qf_bv_add_identity` | `QF_BV` | `base` | `ac76c9c7e8a499c27e6896844035990b83d1a03f7fe4546ec4af14e1dc6428f7` | `c48a33959dba5cdfd811be991324e5c0536ea99c5e09d340f13b7abb20ebf189` | 54,367 | 26.2 | `rechecked` | `ok` | — |
| `qf_bv_clamp_nonnegative` | `QF_BV` | `base` | `56068775f635fbdcc020b5ec7541a927fd7ce28bcdeb4d52db175545eee509b2` | `e7669c00f1fb7716cb535f0ad74d9a9ce18a57e4966e6839d09a603cf9cd078b` | 86,306 | 35.9 | `rechecked` | `ok` | — |
| `qf_bv_shift_mask` | `QF_BV` | `base` | `e5c21706e80d501fa4da814ebfc4c5ee61dfc0422dcd41521794403a560334e4` | `0d82ea6abb7bedecfc1f268dd6536a22445d4d1c7fbf5df848ef737950bcabb9` | 1,288 | 12.6 | `rechecked` | `ok` | — |
| `qf_bv_mul_commutativity_16` | `QF_BV` | `base` | `c4752d8bf5a3087b0eb4827be06ccd4d612d542cf267e2ab5ca96fa4d9d175ac` | `47345f249706adc4941f58409b97b1312527f1c480dcfda66a45c8156ef58b97` | 509 | 11.7 | `rechecked` | `ok` | — |
| `qf_bv_negative_sat` | `QF_BV` | `base` | `d14c3f54ba491af8d6a24f44eec090db4b94e9dce20584e3ef222691416c00e7` | `d9dbf94b05b8314af9ca7f2034e92685c33447917605a7243b1099c693a12e5e` | 4 | 17.0 | `not_run` | `sat` | — |
| `smoke_qf_bv_udiv_rem_8` | `QF_BV_DIV_STRESS` | `smoke` | `0ab1e481e359569800c76ef09252af3007fd5f4acb4d196bda8536c54175812d` | `093908733cf3aa284e9104f5a36a189638d85ef1398b2cbe63b65c1073b652e7` | 12,425,325 | 2,192.7 | `crash` | `crash` | — |
| `smoke_qf_nia_square_nonneg` | `QF_NIA` | `smoke` | `5e9a7a790ed7142830e9dc19ca1de3705ae12824e72521bbb576839dd10450a2` | `04a82ac60e33a4f72f2be54dd48fb72fbc9d01b83d4d95bb9f163e18bd2379b4` | 6,766 | 14.6 | `rechecked` | `ok` | — |
| `smoke_qf_nia_product_bounds` | `QF_NIA` | `smoke` | `3966c547c92086675d3682c756579ce0fda01589862a854229885b19a69cdce5` | `f392c6eaaa8c62f11e28f3659c3b86bded11af285c8073b39e6970ce79666b03` | 10,335 | 20.5 | `rechecked` | `ok` | — |
| `smoke_lia_quantifier_dual` | `LIA` | `smoke` | `adb80cf85fe413331aadf10561bb18d851b1e929fe832fcc0c9b4364db3b90b9` | `3547695d3debff385fae5075f27ed7a0d0d929a9f08a8cd2412b87b56dc7e1e1` | 2,313 | 13.1 | `rechecked` | `ok` | — |
| `smoke_lia_quantifier_instantiation` | `LIA` | `smoke` | `d4a4842188c435bdaacee5bb1612b371af9e73433c341afd2ace1afedbccb9ca` | `fd4974faabe2a7c543679203b1828ebeeacd9c69d5ec87f958625bf8d23b7520` | 1,911 | 14.4 | `rechecked` | `ok` | — |
| `smoke_qf_auflia_store_select` | `QF_AUFLIA` | `smoke` | `7f5410361d5d1fa3c934b1d3891f9b8fd1dad5fa2a169cfe39c661d074877d44` | `a4337e901b309ac880b5daaec8a1ba9f0b421055561b554c6991fedeb9a456d2` | 867 | 12.6 | `rechecked` | `ok` | — |
| `smoke_qf_auflia_read_over_write_diff` | `QF_AUFLIA` | `smoke` | `cd53c6da6c9971d13d5a9ff5ccc93df878ab5208643bbabff649630fb2b3c8d0` | `d43e6bbb8e42666c4f1e02c88b43820ad2ad22d2a6ce1d8c5df5a44ba62b8f99` | 308 | 12.8 | `rechecked` | `ok` | — |
| `unsupported_incremental_push_pop` | `UNSUPPORTED_SHAPE` | `unsupported_boundary` | `ecc4ff9760765e1195a0e186aa9ac25e67b1cd41c28e496eed03db460d6b09fe` | `null` | — | — | `not_run` | `unsupported` | `incremental_push_pop` |
| `unsupported_define_fun_rec` | `UNSUPPORTED_SHAPE` | `unsupported_boundary` | `245483362c111775e400970f59bb52e52dde8e7f7ca6fa0f0d3e0c80d5f58920` | `null` | — | — | `not_run` | `unsupported` | `recursive_define_fun` |
| `unsupported_multiple_check_sat` | `UNSUPPORTED_SHAPE` | `unsupported_boundary` | `faf2eac8300d18013530b5a554891d7334086e7835ffbfc6b1e05ddadd14af83` | `null` | — | — | `not_run` | `unsupported` | `multiple_check_sat` |

All five overlapping probes (`qf_lia_contradiction`, `qf_bv_add_identity`,
`smoke_qf_nia_square_nonneg`, `smoke_lia_quantifier_dual`,
`smoke_qf_auflia_store_select`) reproduced their exact 2026-12-24 raw artifact
SHA-256 digests and byte sizes.

## Negative controls

All seven negative controls ran against the real `qf_lia_contradiction` proof
artifact (`ad5298f76b9f1dfb863eb2388c21333db64f4ce9583b4ce65adbedcc4e2e8665`):

| Control | Kind | Artifact SHA-256 | Checker result | Failure class | Passed |
| --- | --- | --- | --- | --- | --- |
| `neg_corrupted_proof` | `corrupted_proof` | `5df92f80e6a68a9eced2603e6a2e6fed34b9d28420b7cb501fa1a85088d57fd3` | `rejected` (exit `-6`) | `checker_rejected` | `true` |
| `neg_wrong_reference_input` | `wrong_reference_input` | `ad5298f76b9f1dfb863eb2388c21333db64f4ce9583b4ce65adbedcc4e2e8665` | `rejected` (exit `-6`) | `checker_rejected` | `true` |
| `neg_truncated_artifact` | `truncated_artifact` | `d47d92a06974567c6cdea876acf0b2af1cf2ad5af666a9ac19498be64ff8a1a7` | `not_run` | `envelope_invalid` | `true` |
| `neg_truncated_proof_body` | `truncated_proof_body` | `f44119d376c8e1e1ddd56539f194110ad5235d02fdb7fc1acc09f0121971ce58` | `rejected` (exit `-6`) | `checker_rejected` | `true` |
| `neg_checker_version_drift` | `checker_version_drift` | `ad5298f76b9f1dfb863eb2388c21333db64f4ce9583b4ce65adbedcc4e2e8665` | `pin_mismatch` | `checker_pin_mismatch` | `true` |
| `neg_signature_manifest_drift` | `signature_manifest_drift` | `ad5298f76b9f1dfb863eb2388c21333db64f4ce9583b4ce65adbedcc4e2e8665` | `pin_mismatch` | `signature_pin_mismatch` | `true` |
| `neg_trust_step_proof` | `trust_step` | `52d7fc99c0051a316da20819393d012e6ecb156051ccfc631b4349860946d0c1` | `not_run` | `trust_step` | `true` |

## Fragment status summary

| Fragment | Status | Rationale |
| --- | --- | --- |
| `QF_LIA` | `pilot_base_verified` | All 4 positive unsat fixtures rechecked cleanly (~1.6–4.4 KiB, ~100 ms); negative sat fixture emitted no proof. |
| `QF_BV` | `pilot_base_verified` | Linear, comparison, bitwise, and rewrite fixtures rechecked cleanly (0.5–86 KiB, ~97–128 ms); negative sat fixture emitted no proof. |
| `QF_NIA` | `pilot_only_smoke` | 2 controlled smoke rows passed; insufficient for general nonlinear proof-production claims. |
| `LIA` | `pilot_only_smoke` | 2 controlled quantifier smoke rows passed; insufficient for general quantified proof-production claims. |
| `QF_AUFLIA` | `pilot_only_smoke` | 2 controlled array smoke rows passed; insufficient for general array proof-production claims. |
| `QF_BV_DIV_STRESS` | `unsupported` | 8-bit unsigned `bvudiv`/`bvurem` exploded to a 12.4 MiB CPC proof and OOM-aborted Ethos under 512 MiB `RLIMIT_AS`. |
| `UNSUPPORTED_SHAPE` | `unsupported` | Incremental `push`/`pop`, recursive `define-fun-rec`, and multi-`check-sat` inputs fail closed at the reference-input contract. |

# Offline-recheckable external verifier candidates

Scope: reassess the deferred independent-verifier chain from [2026-12-02-independent-verifier-scoping.md](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/analysis/2026-12-02-independent-verifier-scoping.md) against the current cvc5 1.5.0 proof infrastructure. The question is narrow: which candidate can produce an artifact whose bytes a consumer can bind and re-check offline, without rerunning the producer solver as the acceptance evidence. This is not an adoption decision, not semantic-correspondence validation, and not Core proof-authority integration.

## Verdict

**Proceed with a narrow cvc5 CPC + Ethos artifact-transport feasibility pilot.** cvc5 1.5.0 emits Cooperating Proof Calculus (CPC) proofs, and the pinned Ethos checker re-checked every positive probe offline as `correct` while binding proof assumptions to the original SMT-LIB input through `--reference`. This is a material change from the 2026-12-02 Alethe/Carcara negative result.

The verdict remains narrow:

- the pilot tests whether artifact production, digest binding, transport and checker-separated validation can work end to end;
- it does not validate a translation from `.mm` semantics to SMT-LIB;
- it does not make an adapter success proof-grade Evidence;
- it does not justify a default route or Core acceptance authority;
- artifact transport is the next blocker, not solver selection.

## Empirical probe, 2026-12-24

Probe components:

| Component | Version or pin | Notes |
| --- | --- | --- |
| cvc5 | 1.5.0, upstream `cvc5-Linux-x86_64-static.zip` | local zip SHA-256 `1627d6a1debbb64d1f7ae3659233d8e14e1ac53db22c1f4e5663da8972ddd6a6`; modified BSD license, with linked-library distribution terms still requiring adoption review |
| CPC signatures | cvc5 1.5.0 source tree `proofs/eo/cpc` | source archive SHA-256 `3a3b2de68c7600acafa5cb11af441f0055c6d338c97ac1266a48fd4e7da9b57f`; 55-file manifest digest `83fbac5fd47cd4ec6726e54d76457ece0327d42614a3294cdb3dae9b476faaf0`, computed as SHA-256 over the output of `find . -type f -print0 | sort -z | xargs -0 sha256sum` in that directory |
| Ethos | commit `74756fb0c4a8be42e0867c4fb718c012172d5507`, the commit pinned by cvc5 1.5.0 `contrib/get-ethos-checker` | source archive SHA-256 `9ff5152284bee1a9900e1de1c896d1ea77ce191e2e2b525aa84fc3e8d665f1bd`; BSD-style license; built locally with CMake/GCC |
| Carcara | 1.2.0 | used only for the negative Alethe control |

The cvc5 invocation shape was:

```sh
cvc5 \
  --produce-proofs \
  --no-proof-allow-trust \
  --dump-proofs \
  --proof-format-mode=cpc \
  --proof-print-reference \
  INPUT.smt2
```

The complete stdout bytes, including the leading `unsat` and outer parentheses, are the artifact bytes to pin. Consumer-side extraction must be strict and local; producer output must not be regex-patched before digest pinning. For checking, the proof body was extracted by removing only the first response line and the outer parentheses, then checked as:

```sh
ethos \
  --require-proof-of-false \
  --include=proofs/eo/cpc/Cpc.eo \
  --reference=INPUT.smt2 \
  PROOF_BODY.cpc
```

`--proof-print-reference` is load-bearing: without it cvc5 redeclares input symbols inside the proof, and the duplicate declarations prevent Ethos reference validation from identifying those symbols with the declarations already read from the reference input. With the flag, cvc5 prints assumptions without redeclarations and Ethos validates them against the original input.

Positive probes:

| Fragment smoke test | Input SHA-256 | cvc5 stdout artifact SHA-256 | Bytes | Ethos result |
| --- | --- | --- | ---: | --- |
| Boolean contradiction | `c322f3f58827d72eb4a4711250e4954002b40ba08c691f93bfd11b138994aec8` | `e64802c214bf85eb81c39d057f295849f13df52a882ad89b389db36e04dc1959` | 96 | `correct` |
| QF_LIA contradiction | `c25083cd314aa837d2776816d3b398632044a984ff1779224aa3d9242816ca0e` | `ad5298f76b9f1dfb863eb2388c21333db64f4ce9583b4ce65adbedcc4e2e8665` | 1,976 | `correct` |
| QF_BV bitvector contradiction | `ac76c9c7e8a499c27e6896844035990b83d1a03f7fe4546ec4af14e1dc6428f7` | `c48a33959dba5cdfd811be991324e5c0536ea99c5e09d340f13b7abb20ebf189` | 54,367 | `correct` |
| small nonlinear integer contradiction | `5e9a7a790ed7142830e9dc19ca1de3705ae12824e72521bbb576839dd10450a2` | `04a82ac60e33a4f72f2be54dd48fb72fbc9d01b83d4d95bb9f163e18bd2379b4` | 6,766 | `correct` |
| small quantified integer contradiction | `adb80cf85fe413331aadf10561bb18d851b1e929fe832fcc0c9b4364db3b90b9` | `3547695d3debff385fae5075f27ed7a0d0d929a9f08a8cd2412b87b56dc7e1e1` | 2,313 | `correct` |
| small array/store contradiction | `7f5410361d5d1fa3c934b1d3891f9b8fd1dad5fa2a169cfe39c661d074877d44` | `a4337e901b309ac880b5daaec8a1ba9f0b421055561b554c6991fedeb9a456d2` | 867 | `correct` |

The nonlinear, quantifier and array rows are smoke evidence only. They do not establish complete proof production for those theories. Initial pilot fixtures should stay at QF_LIA and QF_BV until a coverage matrix exists.

Probe inputs, each with one trailing newline:

Boolean contradiction, SHA-256 `c322f3f58827d72eb4a4711250e4954002b40ba08c691f93bfd11b138994aec8`:

```smt2
(set-logic QF_UF)
(declare-const p Bool)
(assert p)
(assert (not p))
(check-sat)
```

QF_LIA contradiction, SHA-256 `c25083cd314aa837d2776816d3b398632044a984ff1779224aa3d9242816ca0e`:

```smt2
(set-logic QF_LIA)
(declare-fun x () Int)
(assert (> x 5))
(assert (< x 3))
(check-sat)
```

QF_BV contradiction, SHA-256 `ac76c9c7e8a499c27e6896844035990b83d1a03f7fe4546ec4af14e1dc6428f7`:

```smt2
(set-logic QF_BV)
(declare-fun x () (_ BitVec 64))
(assert (= (bvadd x x) x))
(assert (not (= x (_ bv0 64))))
(check-sat)
```

nonlinear smoke input, SHA-256 `5e9a7a790ed7142830e9dc19ca1de3705ae12824e72521bbb576839dd10450a2`:

```smt2
(set-logic QF_NIA)
(declare-fun x () Int)
(assert (< (* x x) 0))
(check-sat)
```

quantifier smoke input, SHA-256 `adb80cf85fe413331aadf10561bb18d851b1e929fe832fcc0c9b4364db3b90b9`:

```smt2
(set-logic LIA)
(assert (forall ((x Int)) (> x 0)))
(assert (exists ((x Int)) (<= x 0)))
(check-sat)
```

array smoke input, SHA-256 `7f5410361d5d1fa3c934b1d3891f9b8fd1dad5fa2a169cfe39c661d074877d44`:

```smt2
(set-logic QF_AUFLIA)
(declare-fun a () (Array Int Int))
(declare-fun i () Int)
(declare-fun v () Int)
(assert (= (store a i v) a))
(assert (not (= (select a i) v)))
(check-sat)
```

Negative controls:

| Control | Observed outcome |
| --- | --- |
| valid simple proof checked against a changed input | Ethos rejected it: the assumption was not part of the referenced assertions |
| one constant corrupted in the proof | Ethos rejected the step as failed to check |
| final proof step removed | `--require-proof-of-false` rejected the input because the last proof step did not prove false |
| Alethe QF_LIA proof, Carcara 1.2.0 | `invalid`: the RARE rewrite `arith-elim-lt` was not found |
| Alethe QF_BV proof, Carcara 1.2.0 | `invalid`: unknown rule `bv_bitblast_step_var` |

Ethos failure currently terminates through a fatal-error abort path in these probes rather than a clean nonzero diagnostic exit. That is acceptable only if the consumer treats anything other than exit 0 with exact stdout bytes `correct\n` as failure, disables core-file creation and applies resource limits. A crash, `incomplete`, warning, empty output or timeout is never acceptance.

## Candidate matrix

| Candidate | Offline-recheckable artifact? | Assessment |
| --- | --- | --- |
| cvc5 CPC + Ethos | Yes for the probes above | Best pilot candidate. Different solver implementation from Z3, machine-checkable CPC artifact, a distinct small checker executable, input-reference binding and BSD-style licenses. Ethos is not organizationally independent of the cvc5 ecosystem, does not prove the CPC calculus sound, and remains trusted checker infrastructure; treat it as feasibility evidence, not final high-assurance authority. |
| cvc5 CPC + Logos | Yes in design | Stronger future checker lane: Logos is a Lean-written checker whose soundness is proven against an SMT-LIB semantics for its covered fragment. It is explicitly a reference checker rather than a scale checker and was not built in this probe. Evaluate after the artifact transport exists; do not block the first pilot on it. |
| cvc5 Alethe + Carcara | Not yet | The 2026-12-02 defer rationale still holds for current Carcara 1.2.0: cvc5 1.5.0 Alethe output uses rules Carcara cannot check in even the small QF_LIA/QF_BV probes. |
| cvc5 LFSC + lfscc | No current path | cvc5 removed LFSC proof output in 1.4.1; cvc5 1.5.0 offers `none`, `dot`, `alethe` and `cpc` proof-format modes. |
| Dafny `.doo` | No | A `.doo` artifact is not re-verified when consumed, so it is distribution packaging rather than an independently checkable proof artifact. |
| Verus | No independent offline proof object found | Verus adds encoding/kernel diversity but uses an SMT solver such as Z3 for verification conditions; no pinned consumer-checkable proof artifact was identified. |
| Kani | No proof-artifact checker path | The located artifact work reruns Kani verification over artifacts and is version-sensitive; it is not an independent proof-object checker, and Kani results remain bounded-model-checking evidence. |
| Why3 + Coq/Isabelle | Possible but heavy | Interactive-prover scripts can be kernel-checked, but the WhyML/Why3 transformation adds a large semantic-correspondence burden. Keep as demand-led future work, not the first artifact pilot. |

## Integration constraints found

The existing z3cli lane is reusable but insufficient for this pilot:

1. **No artifact transport exists.** The schedule lane captures bounded stdout and exports only `requirement-list.json`, `evidence.json` and `acceptance.json`. It has no consumer-owned artifact bundle or per-attempt artifact directory.
2. **Stdout is the wrong artifact channel.** `MAX_STDOUT_BYTES` is 64 KiB. The tiny QF_BV probe artifact is already 54,367 bytes before any Evidence JSON, so realistic proofs will exceed the capture bound quickly.
3. **Filesystem writes are not artifact collection.** An adapter can be granted filesystem permissions, but the runner has no controlled writable scratch area, no post-exit artifact enumeration, no digest manifest and no no-symlink bounded artifact reads.
4. **Evidence can already bind artifact digests, but acceptance does not pin them.** `external_witnesses` can carry a witness type and SHA-256 statement digest, while `artifact_paths` can name ordered paths. Neither field causes Core or the consumer gate to inspect artifact bytes. The current requirement shape pins the record subject but not the specification/input digest or witness digest, so the artifact policy must bind those digests itself; plain Evidence acceptance is insufficient.
5. **Input binding must use Ethos reference checking.** Checking a proof body alone only proves the assumptions inside that proof body. `--reference` ties those assumptions to the exact consumer-selected SMT-LIB input; the wrong-input negative control failed as required. The artifact bundle therefore needs either the exact input bytes or a deterministic consumer-side re-extraction whose digest is pinned.
6. **Signature and checker identity are consumer inputs.** `Cpc.eo`, the cvc5 version, Ethos version/commit, command-line flags and any normalization/extraction code must be pinned. They cannot be producer-supplied without degenerating to producer self-report. The base signature was sufficient for these probes; expert-signature rules are outside the initial pilot.
7. **The reference-input subset is narrower than SMT-LIB.** Ethos reference checking requires exactly one query and does not support incremental input, `push`/`pop`, recursive function definitions or unrelated solver-specific commands. The pilot input contract must reject those shapes before solver dispatch.
8. **Proof sizes need a separate bound.** The existing 65,536-byte Evidence/trust-document bounds are not a general proof-artifact size policy. The pilot needs an explicit maximum artifact size, streaming/bounded reads and resource limits for Ethos.

## Required pilot shape

The feasibility pilot should implement only this chain:

1. extract the same kind of embedded SMT-LIB block used by the z3cli pilot;
2. hash the exact input bytes and record that digest as the specification/input identity;
3. run pinned cvc5 with proof production, CPC format, trust-step emission disabled as a producer-side request and `--proof-print-reference`;
4. capture the complete cvc5 stdout as a digest-pinned artifact through a host-controlled artifact channel;
5. describe it in Evidence with a narrow external-witness type such as `cvc5.cpc-proof/v1` and the artifact digest;
6. consumer-side, recompute input/artifact/signature/checker digest pins, strictly extract the proof body, and run pinned Ethos with `--require-proof-of-false` and `--reference`. Strict extraction means the first line is exactly `unsat`, the second line exactly `(`, the final line exactly `)`, there is no other output outside that wrapper, and the body is nonempty; every other shape is rejected before checker invocation;
7. accept the artifact check only for exit 0 plus exact stdout bytes `correct\n`, with no warning, trust step, timeout, missing file, digest mismatch or oversized artifact;
8. treat cvc5's `unsat` line and process exit status only as dispatch observations; artifact selection requires the consumer-side Ethos result, never the producer self-report alone;
9. keep Evidence `correspondence.status` at `assumed` because the embedded block is still foreign input, not a validated translation of `.mm` semantics.

Negative controls must cover self-report-only success, missing artifact, truncated artifact, corrupted proof step, proof for a different input, input/reference mismatch, missing or stale CPC signature, checker version drift, trust/incomplete proof, empty proof, nonzero checker exit, timeout, oversized artifact, symlinked artifact and stdout-capture truncation. A valid artifact must not rescue an Evidence or requirement mismatch.

## Decision

Select **cvc5 CPC + Ethos** for the offline-recheckable artifact feasibility pilot. Defer Alethe/Carcara, LFSC, Dafny, Verus, Kani and Why3-based lanes for the reasons above. The next design task is artifact transport and consumer checker policy in mumei-agent, now specified in [artifact transport and consumer checker design](2026-12-24-artifact-transport-consumer-checker-design.md); semantic-correspondence validation remains the following roadmap item and must not be silently coupled to artifact validity. Before any proof-authority adoption review, the trusted-base question also needs an explicit answer: Ethos plus the CPC signature is enough for a feasibility pilot, while Logos or another kernel-checked lane is the stronger candidate for high-assurance consumer verification.

References:

- cvc5 CPC proof format: https://cvc5.github.io/docs/latest/proofs/output_cpc.html
- cvc5 Alethe proof format: https://cvc5.github.io/docs/latest/proofs/output_alethe.html
- cvc5 proof formats: https://cvc5.github.io/docs/latest/proofs/proofs.html
- cvc5 release notes: https://github.com/cvc5/cvc5/blob/main/NEWS.md
- Ethos: https://github.com/cvc5/ethos
- Logos: https://github.com/cvc5/logos
- Carcara: https://ufmg-smite.github.io/carcara/
- Dafny `.doo` documentation: https://github.com/dafny-lang/dafny/blob/master/docs/DafnyRef/UserGuide.md
- Kani artifact tracking: https://github.com/model-checking/kani/pull/4600
- prior Mumei scoping memo: https://github.com/mumei-lang/mumei-agent/blob/develop/docs/analysis/2026-12-02-independent-verifier-scoping.md

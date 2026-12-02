# Independent verifier diversity scoping (draft, in-progress 2026-12-02)

Follow-up to mumei#1648. Question: which candidate brings genuinely independent
evidence beyond z3cli's same-family execution isolation?

## Key structural insight (initial)

Verus and Dafny do NOT provide solver-family independence: both use z3 (or in
Dafny's case optionally cvc5) as their backend solver. What they add is
kernel/encoding diversity — the verification condition generation is their own,
so a soundness bug in mumei's encoding would not be replicated. But a z3 solver
bug or z3-version-dependent verdict WOULD be shared. For the strictest
independence claim, only a different solver implementation counts.

CVC5 is the only candidate that is both (a) a genuinely different solver
implementation and (b) capable of emitting machine-checkable proof certificates
(Alethe format; LFSC signatures for internal rules). A consumer can re-verify
the certificate offline with an independent proof checker — the evidence is
then more than re-execution: it is a machine-checkable derivation.

## Open scoping questions (to investigate)

1. Alethe checker availability/maturity: is there a maintained standalone
   checker, and how large is the trusted base? (cvc5 itself can check its own
   proofs — but that is the same-family problem one level down.)
2. Logic coverage: does the mumei bv64/int fragment map to logics where cvc5
   proof production is complete? (Proof production is incomplete for some
   logics — e.g. nonlinear arithmetic, quantifiers.)
3. Cost/licensing: cvc5 is BSD-3, binary distribution available.
4. Adapter shape: cvc5 --produce-proofs --proof-format=alethe piping through
   the same schedule lane as z3cli; the acceptance story changes because the
   artifact (proof certificate) is consumer-verifiable — correspondence status
   could honestly reach "validated" if the checker runs consumer-side.
5. The real independence budget: is encoding diversity (Verus/Dafny-style)
   worth anything given both share z3? Probably not worth the adapter cost
   compared to cvc5.

## Empirical probe 1 (2026-12-02, pycvc5 1.4.2 via pip)

- `pip install cvc5` works out of the box (manylinux wheel, no build)
- QF_LIA unsat input (same shape as the z3cli pilot) produces a real
  structured proof object: `ProofRule.SCOPE` root with a rule/children tree —
  proof production is LIVE for this fragment, not a stub
- `proof-format-mode=alethe` accepted as an option
- python API exposes rule/children/arguments but no direct Alethe text
  serializer — CLI binary (`--dump-proofs`) or deeper API needed for the
  offline-checkable artifact; cvc5 static binary available from upstream
  releases (licensing BSD-3)
- QF_BV probe also positive: bitvector unsat (x+x=x / x!=0) produces a
  structured SCOPE-rooted proof — the mumei bv64 fragment is covered by cvc5
  proof production, at least for simple bitblasting-level lemmas
- RESOLVED (the load-bearing question): **Carcara** — an independent Alethe
  proof checker and elaborator implemented in Rust (UFMG-SMITE group, CAV
  2023 paper, https://ufmg-smite.github.io/carcara/). Independent team,
  independent implementation, independent language from both cvc5 and z3.
  The full independence chain exists: mumei encoding -> cvc5 solving ->
  Alethe certificate -> Carcara offline re-check, no shared code with the
  z3 solver family at any step. Alethe is also reconstructible in
  Isabelle/HOL and Coq — a future kernel-checked lane
- REMAINING OPEN: Carcara rule coverage vs cvc5's emitted rules for the
  QF_BV/QF_LIA pilot fragment (cvc5 sometimes emits rules Carcara cannot
  yet elaborate — empirical test needed); nonlinear arithmetic proof
  production known-incomplete upstream; trusted-base size of Carcara itself

## Probe 2: end-to-end chain test, NEGATIVE-leaning (2026-12-02)

Empirical test with real binaries: cvc5 1.4.2 static (upstream release) +
Carcara 1.1.0. Findings, all decisive:

1. **Bitvectors unsupported in Carcara**: parser rejects indexed sort syntax
   `(_ BitVec 64)` outright — the bv64 fragment, mumei's most valuable
   independent-evidence target, is uncovered upstream. Not a shim-able gap.
2. **Even trivial QF_LIA does not check out-of-the-box**. Default proof
   granularity emits `:rule hole` steps ("untranslated rewrite") — unverifiable
   gaps by design. `--proof-granularity=dsl-rewrite` eliminates holes
   (real rules: rare_rewrite, poly_simp).
3. **cvc5's Alethe output deviates from what Carcara parses**: the proof is
   wrapped in an outer list (printing artifact, must be stripped), and
   negative integer literals print as `-1` instead of the conforming `(- 1)`.
   A regex-level shim for the literals immediately hit fragility (`/1`
   corruption) — and a trust artifact must never be regex-patched anyway.
4. Trusted-base honesty: each shim is a mechanical transformation, but every
   transformation of a proof artifact is itself trust-relevant code. The chain
   as it exists upstream is not a push-button independence story.

## Verdict: DEFER, with precise re-entry conditions

The independence chain is real in principle (cvc5 solver + Carcara checker,
no z3-family code anywhere) but immature in practice: bitvector coverage
absent in the checker, and even integer-fragment conformance needs upstream
fixes in cvc5's Alethe printing (outer-wrap artifact, negative literals) or a
trusted normalization layer that does not yet exist. Adapter cost is high,
benefit covers only the integer fragment partially.

Re-entry conditions, any one sufficient:
- Carcara (or another independent Alethe checker) gains bitvector support —
  track upstream; the mumei bv64 lane is the evidence that matters
- cvc5 Alethe printing conforms closely enough that zero proof-text
  transformation is needed (track cvc5 releases; the dsl-rewrite granularity
  already fixed the hole problem upstream, so upstream does move)
- A consumer pilot needs independent assurance badly enough to justify
  funding upstream conformance work — a real option: both projects are
  open-source and the gaps are small in lines-of-code terms

Cheaper interim independence already exists and should not be forgotten in
this analysis: the Lean dual-check lane (bv64) is genuinely independent
infrastructure (mathlib kernel, no z3), and the machine-TV differential lanes
execute on real hardware semantics. The marginal value of cvc5-Carcara over
those lanes is specifically *solver* independence for non-bv64 fragments —
narrower than it first appears.

## Status

Scoping COMPLETE. Recommendation recorded. No adapter work started — none
warranted until a re-entry condition fires. Probe artifacts in /tmp (cvc5 +
carcara binaries, proof files) — reproducible in minutes per the commands in
session history.

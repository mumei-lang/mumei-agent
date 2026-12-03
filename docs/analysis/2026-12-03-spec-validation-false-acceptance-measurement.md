# Specification validation vs LLM-written contract false acceptance — measurement (mumei-agent#1517)

Measurement date: 2026-12-03. Report-only slice: no exit codes, audit keys, gates, generator heuristics or benchmark acceptance criteria were changed. Regenerate with `python3 scripts/measure_spec_validation_false_acceptance.py <output.json>`; inputs are the digest-pinned fixture `tests/fixtures/spec_validation_benchmark/llm_contract_benchmark.json` (verbatim copies of the committed mumei-demo `proofs/results/llm-contract-openai__gpt-6-luna.json` outcome labels, sha256-bound, plus param/struct context parsed verbatim from the digest-pinned committed reference `fixed.mm` headers).


> Update after mumei-agent#1524: the committed JSON report is now the post-struct-aware-rendering re-measurement. Sections 1–5 preserve the original baseline measurement and its conclusions; section 6 records what changed when struct context was carried into extraction rendering.

## 1. What was measured

The committed contract benchmark's `mumei + LLM contract` arm: an LLM writes one contract per specimen defect (3 runs × 71 cases = 213 case-runs); reference buggy/fixed ports are checked against it. False acceptance = buggy body proven under the LLM-written contract (13 case-runs across 5 distinct cases: PY03-D05, PY04-D10, SOL03-D02, TS03-D05, TS03-D09). Each contract was rendered through `agent.spec_validation`'s solver-backed validation path exactly as extraction output would be, and validation status/check-level findings were tabulated against the verbatim benchmark outcome labels. Outcome labels were never recomputed or re-judged.

Because the benchmark contracts reference struct fields (`result.ok`, `result.value`) and prelude helpers (`pick`, `slice_to`) that the minimal extraction-render cannot represent, an independent compile-reachability probe classified every case-run: whether the rendered artifact's spec lowering succeeds and a proof attempt is reached at all. Pipeline readings on non-lowering renders are evidence-parsing artifacts, not solver evidence (see finding F1), so all tables use the corrected status. `unknown` (inconclusive evidence) and `not_checkable` (check could not be performed: render failure, type error, or verifier capability limitation) are kept distinct throughout; capability-limited `unverifiable` verifier outputs are mapped to `not_checkable` with the distinction recorded, since no evidence either way exists for those inputs.

## 2. Headline numbers

| outcome bucket | n | solver checks reached proof attempt | false acceptances detected by any solver signal |
|---|---:|---:|---:|
| false acceptance (buggy proven) | 13 | 4/13 | **0/13** (solver checks flag 0 case-runs in *any* bucket) |
| both right (buggy refuted, fixed proven) | 150 | 73/150 | — |
| false positive (fixed refuted) | 34 | 8/34 | — |

- **Solver-backed validation detects zero false acceptances.** Every one of the 4 false-acceptance case-runs whose contract even reached a proof attempt passed both solver checks (`precondition_satisfiability`, `postcondition_vacuity`) as fully `valid`. This is structural, not incidental: a contract too weak to catch the defect is still internally consistent — weakness-by-omission is invisible to internal-consistency validation by construction.
- **Only 87/213 case-runs (41%) render into artifacts that reach a proof attempt at all.** 91 fail spec lowering (type-invalid renders, mostly struct-field accesses like `result.ok` on the inferred `i64` return), 11 produce syntactically unparseable renders (`input_error` — clause operators outside the renderable fragment), 11 are capability-limited (`unverifiable` — unsupported clauses such as uninterpreted helper calls), 12 fail to render, 1 hit a measurement error. The extraction-render boundary, not contract quality, dominates what validation can see at all.
- **Adoption noise anti-correlates with detection.** The deterministic `clause_informativeness` heuristic (`requires: true is non-informative`) fires on 42/73 (58%) of proof-reached accepted-good contracts but 0/4 of proof-reached false-acceptance contracts. Surfaced as a gate it would penalize good contracts and wave through the false acceptances — worse than noiseless, actively misleading.
- **Requirement roll-up: not measured (not_established).** The benchmark fixture carries no requirement-traceability links; every atom is `not_linked`. Narrowest instrumentation: emit traceability rows linking benchmark requirement ids to contract clauses in the fixture extraction (small, mechanical).
- **Mutation survival: not measured (not_established).** The committed `mutation.json` covers reference contracts only, never LLM-written contracts. Narrowest instrumentation: parameterize the existing mumei-demo mutation harness by contract source so the 341-mutant sensitivity run applies to LLM-written contracts — this is the missing evidence class that plausibly *can* separate false acceptances, because survival of defect-mutants under a contract is exactly weakness-by-omission made observable.

## 3. Finding F1 — evidence-parsing integrity bug in spec_validation (independently reproducible checks are not what they seem)

When the rendered artifact fails spec lowering (`failure_type: spec_lowering_failed` — a type error, no proof attempt reached), `_solver_evidence_by_atom` still parses the output into a per-atom entry with `requires_unsat=False` and empty vacuity findings, and both solver checks report **`valid`**. Before this measurement's correction, 8/13 false-acceptance case-runs read `valid` purely through this artifact — no solver evidence existed at all. In production extraction use, contracts referencing struct fields (the common case for real code) silently validate as clean without any independent check having run. This is the single most important finding of the measurement: the evidence class that looks most independent (solver-backed `valid`) is currently a producer-side parse artifact for exactly the contract shapes that matter most. A minimal correct fix is fail-closed: `spec_lowering_failed` outputs must yield `not_checkable` solver checks with the lowering failure as the finding, never `valid`. The fix is intentionally **not** in this PR (report-only scope); it is the recommended next implementation slice.

## 4. Evidence classification

| evidence class | nature in this measurement |
|---|---|
| `precondition_satisfiability` / `postcondition_vacuity` solver checks | independently reproducible **only when** the render lowers and the proof attempt is reached (41% of case-runs); otherwise currently misreported (F1) |
| `clause_informativeness`, `duplicate_clauses`, `disconnected_clauses` | deterministic structural heuristics — reproducible but hypothesis-grade for contract quality; the informativeness heuristic is anti-correlated with false acceptance here |
| requirement roll-up | absent input (not_established) — no links exist to roll up |
| mutation survival | absent input (not_established) — never run against LLM-written contracts |

## 5. Go / no-go

**No-go** for specification validation as a false-acceptance reduction mechanism in its current form, on two independent grounds: (1) even where solver evidence genuinely exists it structurally cannot see weakness-by-omission (0/13 detection, and no plausible threshold change fixes that — there is no signal to threshold); (2) for 59% of case-runs the evidence does not exist at all, and the pipeline currently reports it as existing (F1). Overfitting risk note: no threshold was tuned in this measurement; the zero-detection result is threshold-free because the solver checks literally never fire on false-acceptance contracts.

**Recommended next slice (in order):**
1. **Fix F1** (small, correctness-critical): fail-closed mapping of `spec_lowering_failed` to `not_checkable` in `_solver_evidence_by_atom`/`_solver_checks`, with regression tests pinning that type-invalid renders can never read `valid`.
2. **Struct-aware extraction rendering**: carry struct definitions (already digest-pinned in this measurement's fixture) into rendered atoms so real contracts reach proof attempts; re-run this measurement — the detection question becomes meaningful only once most contracts are actually checked. Even then, expectation set by this measurement: internal consistency will still not detect weakness-by-omission.
3. **Contract-sensitivity mutation evidence for LLM-written contracts** (the evidence class that can actually separate false acceptances): parameterize the existing mutation harness by contract source, measure survival separation between false-acceptance and both-right contracts, then re-evaluate any gate proposal.

None of this measurement bears on business adequacy, host semantic equivalence, or approval; validation status is internal-consistency evidence about the specification as written, nothing more.

## 6. Post-struct-aware-rendering re-measurement (mumei-agent#1524)

After carrying the fixture's digest-pinned scalar struct definitions into extraction rendering, the same digest-pinned 213 case-runs were re-measured without changing benchmark outcome labels, verdicts, gates, or acceptance criteria.

| measurement | original baseline | post-#1524 |
|---|---:|---:|
| proof-attempt reachable case-runs | 87/213 | **163/213** |
| `spec_lowering_failed` | 91 | 26 |
| capability-limited (`unverifiable`) | 11 | 0 as a separate lowering class |
| digest-pinned struct-context lowering failures converted to proof attempts | — | **65/69** |

The remaining non-reached cases are 26 `spec_lowering_failed` (4 still have struct context but fail for other clause/render reasons; 22 never had struct context), 12 render failures, 11 syntactically unparseable/unknown-output cases, and 1 measurement error. This is a measurability improvement only: it does not make internal-consistency validation a correctness oracle.

Corrected post-#1524 outcome tables:

| outcome bucket | n | proof-attempt reachable | solver-warning/invalid | deterministic-warning/invalid |
|---|---:|---:|---:|---:|
| false acceptance | 13 | 13 | 3 | 4 |
| both right | 150 | 126 | 23 | 102 |
| false positive | 34 | 22 | 0 | 28 |

Interpretation stays conservative:

- Solver evidence now exists for all 13 false-acceptance case-runs, but the solver warning/invalid signal is not a clean false-acceptance discriminator: it fires on 3/13 false acceptances and also on 23/126 proof-reached accepted-good contracts.
- Deterministic heuristic adoption noise remains anti-correlated: deterministic warnings fire on 4/13 false acceptances but 102/150 accepted-good contracts.
- The dominant structural conclusion from the original measurement is unchanged: internal consistency cannot reliably detect weakness-by-omission. Requirement traceability and contract-sensitivity mutation evidence remain the missing evidence classes needed before any gate proposal is meaningful.
- The improvement is in evidence reachability, not approval, business adequacy, extraction fidelity, host semantic equivalence, or benchmark acceptance.

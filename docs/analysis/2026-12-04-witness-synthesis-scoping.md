# Witness synthesis scoping analysis

Date: 2026-12-04. Analysis-only slice of mumei-agent#1575. No implementation in this slice. This document bounds where verifier-checked witness synthesis can mean anything, given the #1571 deferral conclusion (engineering-heavy, does not close the semantic gap, template shaping is witness shaping by another name) and the #1571/#1577 framing that spec-only escape analysis is the foundation while witness-assisted mutation is heuristic evidence.

## Binding boundary, verbatim

A satisfying witness **never** proves implementation correctness, intent fidelity, specification adequacy, approval, or semantic equivalence. A witness demonstrates that one body exists which satisfies the contract — satisfiability evidence about the specification, nothing more. Nothing in this analysis or in any future implementation may read witness existence as evidence about any production implementation.

## 1. What synthesis would add — the actual gap

Current validation architecture (`agent/spec_validation.py`): the atom under validation is rendered with a body that is either a trivial stub (`0` / struct stub) or an optional author-supplied `witness_body`. The vacuity mutation analysis cannot execute on the stub: a trivially-unsatisfying body aborts verification before mutation evidence exists. The fixture measurement (#1565) showed the consequence concretely — witness scaffolding had to be hand-authored for 26 admitted replacement rows, and `TS01-D07` run 3 stayed honestly unmeasurable because no satisfying witness was expressible in the renderable subset.

So synthesis would add exactly one thing: **automation of the witness-authoring step** for specs whose satisfying bodies are small and structurally simple. It adds nothing semantic: a synthesized witness is the same kind of evidence as a hand-written one, because the evidence content (requires-satisfiability, vacuity) never depends on where the body came from. This is why the semantic gap is uncloseable by construction — the gap is not "we lack bodies", it is "bodies are not implementations", and synthesis cannot change that.

## 2. Template design space — and why template shaping is witness shaping

Any synthesizer must pick a template space. The plausible ladder, in increasing cost:

1. **constant/identity constructors**: `result` struct fields filled from constants or direct parameter copies. Covers trivially satisfiable arithmetic contracts; already covers much of what hand-authored witnesses do.
2. **small arithmetic expressions**: linear combinations of parameters with small coefficients, bounded depth. Requires search or solver-guided synthesis (counterexample-guided inductive synthesis — CEGIS).
3. **conditional selection**: if/else over clause-guard predicates. This is exactly what `TS01-D07` run 3 needed and the renderable expression subset could not express.
4. **structurally recursive constructions**: anything beyond depth-2 expression trees. Synthesis cost explodes superlinearly; not realistic within validation timeouts.

The #1571 observation holds at every rung: **choosing the template space is choosing which witnesses exist**. A synthesizer over rung-1 templates "succeeds" exactly where a human shaping a simple witness would succeed, and "fails" exactly where the human would have needed conditionals. Template shaping is witness shaping by another name — the synthesis does not escape the expressiveness boundary, it relocates it from the author to the template designer. The honesty consequence: synthesis failure is never evidence of anything about the specification (see §5).

## 3. Decidability and incompleteness boundaries

The contracts live in integer arithmetic with arrays/structs — satisfiability of the witness-existence problem is undecidable in general (nonlinear integer arithmetic with unbounded variables; even linear integer arithmetic with quantifier alternation is beyond practical solver timeouts at validation scale). Practical boundaries:

- **rung 1 (constant/identity)**: decidable by construction — the search space is small and finite; effectively a template instantiation check, not synthesis. Cost is one solver verification per candidate.
- **rung 2 (linear arithmetic, bounded depth)**: CEGIS is the standard approach; each iteration is a solver call, and termination is not guaranteed. In practice, bounded CEGIS with an iteration cap is the only honest design: the cap must be pre-registered in provenance, and hitting it is `not_established`, never failure-of-spec.
- **rung 3 (conditionals)**: the search space grows with the guard predicate space; realistic only when guards are literally extracted from the requires/ensures clause structure — which again is template shaping, now shaped by the spec text itself.

Incompleteness is therefore intrinsic: the synthesizer is a semi-procedure over a shaped space. This must be represented in output vocabulary from day one — `witness_synthesis: not_established` is a state, not an error.

## 4. Solver cost and timeout behavior

Validation today is one verification per atom. Synthesis multiplies solver cost: rung-1 instantiation costs one verification per template candidate (order 10¹ per atom); bounded CEGIS costs iterations × verification (order 10¹–10² per atom). Against the fixture-scale cohort this is affordable; against a live draft-replacement loop validating every candidate spec, it multiplies the validation latency that the loop already pays. Pre-registered resource bounds are mandatory: per-atom solver time cap, CEGIS iteration cap, and total witness-synthesis budget per validation run — all recorded in the evidence manifest, all producing `not_established` (not failure) on exhaustion.

## 5. Can synthesis failure be distinguished from specification defects?

No — and this is the central overclaim trap. Synthesis failure has at least four disjoint causes:

1. the spec is genuinely unsatisfiable (a real vacuity/defect signal);
2. the spec is satisfiable but the witness lies outside the template space (shaping artifact);
3. the spec is satisfiable within the template space but the solver hit a resource bound (budget artifact);
4. the renderer cannot express the witness even though it exists in the template space (expressiveness artifact — the `TS01-D07` case).

Because causes 2–4 are artifacts of the synthesis machinery, synthesis failure carries **zero** discriminating evidence about cause 1 without an independent solver-level unsatisfiability check of the spec itself. That independent check — requires-satisfiability and vacuity analysis over the specification, requiring no body at all — is exactly the spec-only escape analysis that #1571/#1577 identify as the foundation. The correct architecture is therefore layered: spec-only analysis is the semantic foundation and runs first; witness-assisted mutation analysis is heuristic additional evidence layered on top; synthesis is merely an automation convenience for supplying the heuristic layer's input. Any implementation that surfaces synthesis failure as a spec finding is an overclaim and must fail review.

## 6. Template identity pinning in provenance

If synthesis is ever implemented, the template space is measurement-relevant input and must be pinned like one: template set identifier + version, per-candidate template id, CEGIS iteration count and cap, solver binary sha256/version/commit (same provenance contract as the implementation re-check lane), and the synthesized witness body itself in the evidence. A witness synthesized under template set v1 and one hand-authored are different evidence-lineage classes and must never be conflated in aggregation. Provenance must also record the fail-closed states distinctly: `no_witness_in_template_space` vs `budget_exhausted` vs `render_inexpressible` — because only the first is even weakly informative, and none is a spec defect signal.

## 7. When is synthesis worth implementing?

Compared against the alternatives:

- **spec-only escape analysis** (foundation): strictly more valuable per engineering cost — it needs no bodies at all, has no template-shaping artifact, and its results are semantic (unsatisfiability really is a spec property). This should be implemented first regardless.
- **caller-supplied quarantined witnesses** (what the fixture measurement already does): honest, cheap, and sufficient wherever a human or upstream process can supply the witness; the quarantine boundary (witness evidence is never body-correctness evidence) is already enforced in `spec_validation.py`.
- **synthesis**: worth implementing only when both of the above exist and the residual pain is specifically "humans must hand-write trivially simple witnesses at scale". The measurement evidence suggests this pain is real but small: of the 26 admitted replacement rows, hand-authoring was feasible for all but one — the bottleneck was one expressiveness limitation (conditional selection), not volume. Volume pain in a live loop is speculative until the loop exists.

## Recommendation and non-goals

**Recommendation: do not implement witness synthesis now.** Implement spec-only vacuity/escape analysis first (it is the foundation and subsumes most of the semantic value); keep caller-supplied quarantined witnesses as the witness input path. Re-examine synthesis only after the live draft-replacement loop exists and produces volume evidence that hand-authoring is the bottleneck. If synthesis is implemented then, the minimal safe scope is rung-1 constant/identity template instantiation plus clause-derived conditional selection (rung 3 restricted to guards extracted verbatim from the spec text), with pre-registered resource bounds, the four-valued fail-closed outcome vocabulary of §6, and full template provenance pinning. Rung-2 CEGIS is out of scope for the minimal implementation — its cost/termination properties do not fit validation latency budgets.

Non-goals for any future implementation: never ranking or filtering specs by synthesis success (shaping artifact would be laundered into a quality signal); never presenting synthesized witnesses as implementations or implementation evidence; never letting synthesis failure suppress or downweight the spec-only analysis results; never measuring or tuning synthesis templates against known false acceptances.

Follow-up implementation issues: none proposed from this slice — the recommendation is deferral. The spec-only escape analysis track is already implied by #1571's conclusions and does not need this document to justify it.

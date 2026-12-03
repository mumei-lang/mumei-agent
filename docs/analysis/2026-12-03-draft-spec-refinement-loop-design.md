# Bounded draft-spec refinement loop design (mumei-agent#1537)

Date: 2026-12-03. Design-only assessment; no loop implementation is included here.

## Recommendation

**Go, but only for a narrow pre-adoption draft-iteration slice, and only after the stable-path binding repair in #1536 lands.** The first implementation should orchestrate artifacts that already exist — validation, failure classification, refinement candidates, validation transitions — around LLM-written draft contracts. It should not yet attempt semantic repair, automatic clause synthesis, or benchmark-driven prompt tuning.

The recommended first slice is:

1. take an unapproved LLM-written draft contract and its extraction/requirement context;
2. run spec validation and failure classification;
3. if the result is contradiction or vacuity evidence, generate one bounded replacement-draft prompt/input for the LLM that quotes the machine evidence and explicitly forbids weakening-to-pass;
4. validate the replacement draft independently;
5. record both versions, digest-bound inputs, refinement candidates, validation transitions, and explicit `unreviewed` approval state;
6. stop after a small fixed bound with `no_progress`, `human_decision_required`, `solver_limitation`, or `draft_candidate_for_review` as the terminal state.

No resulting contract is adopted automatically. The loop produces a better-reviewable draft package, not an approved specification.

## Why the draft/adoption boundary is the load-bearing distinction

An LLM-written contract begins as an **unapproved draft**. Replacing or discarding that draft before adoption is not a specification weakening event in the hazardous sense, because there is no trusted prior specification to weaken. The hazard begins only after a reviewer or downstream consumer treats a draft as adopted.

Therefore the loop must maintain two disjoint regimes. The machine representation must be fail-closed: the loop may run only when the input draft carries an explicit machine-readable `unreviewed`/draft state in the traceability or refinement-review vocabulary. Absence of that marker, an unknown state, or any reviewed/adopted state is not a draft and must refuse to run. Slice 2 must reuse the existing refinement-review approval vocabulary rather than inventing a parallel state machine:

| regime | permissible automation | required evidence |
|---|---|---|
| pre-adoption draft | bounded regeneration, replacement, or abandonment of the whole draft | every draft version, validation evidence, refinement candidates, transitions, terminal state |
| adopted/reviewed specification | no automatic rewrite; only reviewer-driven refinement | diff, rationale, evidence refs, impact, explicit approval actor/state |

This boundary must be structural, not documentary. If an input artifact is marked reviewed/adopted, the loop must refuse to run rather than infer that a rerun is another draft.

## What the current evidence chain can and cannot support

Already present:

- requirement mining and reviewer-controlled traceability (`SPEC_DISCOVERY.md`)
- internal-consistency and vacuity validation (`SPEC_VALIDATION.md`)
- failure classification (`FAILURE_CLASSIFICATION.md`)
- report-only refinement candidates (#1534/#1535)
- validation transitions and failure-classification linkage in refinement review (`SPEC_REFINEMENT_REVIEW.md`)
- audit-output consumption of validation/classification evidence (#1532/#1533)

Important negative evidence:

- Internal consistency cannot reliably detect weakness-by-omission. The #1517/#1524 measurement still shows solver warnings on only 3/13 false-acceptance case-runs, with warnings also present in accepted-good contracts.
- Deterministic heuristics are adoption noise and anti-correlate with false acceptance; they must not become acceptance gates.
- The first bounded LLM-contract mutation measurement in mumei-demo#512/#513 observed no survival separation: every measured first-order mutant was killed in every bucket. Mutation evidence is useful sensitivity evidence, but not yet a discriminator.
- Struct-aware rendering improved proof-attempt reachability, but reachability is measurability only.

Consequence: the loop must not claim that iterating until validation is clean establishes intent fidelity or correctness. Its honest purpose is narrower: remove detectable internal defects, surface unresolved weakness explicitly, and package the remaining uncertainty for human review.

## Trigger matrix

| validation / classification signal | draft-loop action | why |
|---|---|---|
| requires contradiction (`invalid`) | one bounded replacement-draft iteration may be requested | internal inconsistency is machine evidence against the current draft as written |
| postcondition vacuity warning | one bounded replacement-draft iteration may be requested | near-vacuity is machine evidence that the draft may not pin behavior, though not proof of wrong intent |
| missing-assumption candidate | `human_decision_required` unless concrete requirement evidence already exists | missing assumptions are domain/specification decisions, not text completion |
| counterexample / implementation-defect candidate | `human_decision_required` | the counterexample does not distinguish implementation defect from specification defect |
| solver limitation / not_checkable | `solver_limitation_no_candidate`; no rewrite | inability to check is not evidence against the draft |
| unknown / incomplete evidence | explicit no-progress or human review, not churn | missing evidence must not cause speculative edits |
| deterministic informativeness warning | review note only; never a rewrite trigger, sole or contributing | benchmark evidence shows anti-correlated adoption noise; it may be surfaced for review but must not influence iteration control flow |
| clean internal validation | stop as `draft_candidate_for_review` | internal consistency only; still no adoption or adequacy |

A signal may trigger at most one iteration per draft version. Repeating the same signal class with no new external evidence must terminate as `no_progress`, not loop until the verifier is appeased.

## LLM role and trust boundary

The LLM may propose replacement draft text, but that text is untrusted input of exactly the same class as the original draft. The machine evidence may constrain what is asked; it must not be rewritten to fit the model's explanation.

Prompt/input requirements:

- quote only digest-bound machine findings and relevant requirement text;
- forbid deletion of requirements, weakening of existing clauses, and changing unrelated clauses;
- require explicit rationale for every changed clause;
- require unresolved business/domain questions to remain explicit rather than be resolved by invention;
- never include secrets, environment dumps, unrelated source files, or reviewer approval claims.

The LLM output is never evidence. Only the resulting validation/classification artifacts are machine-checkable evidence about the new draft as written.

## Artifact flow

The first implementation should compose existing artifact types rather than invent a parallel truth store:

```text
draft v0 + requirements/context
  -> spec-validation v0
  -> failure-classification v0 (optional when verification input exists)
  -> refinement-candidates v0
  -> replacement-draft input (report-only prompt/input artifact or equivalent)
  -> draft v1
  -> spec-validation v1
  -> failure-classification v1
  -> validation transitions v0 -> v1
  -> terminal loop report
```

Required integrity properties:

1. every input and output artifact is path+sha256 bound using stable published paths (#1536 is therefore a prerequisite);
2. draft versions are content-addressed or digest-pinned and never overwritten in place;
3. approval state is always `unreviewed` unless a human actor explicitly records review outside the loop;
4. atomic publication is all-or-nothing for a loop step, while prior complete steps remain available;
5. terminal states are explicit machine-readable vocabulary, not implicit absence;
6. no verdict, audit key, baseline, gate, or exit-code semantics change.

## Terminal-state vocabulary (proposed)

- `draft_candidate_for_review`: bounded iteration ended with internally valid/warning-free evidence or an operator-selected draft; still unreviewed and unadopted
- `human_decision_required`: evidence requires a domain/specification decision the loop cannot make
- `solver_limitation`: the needed check cannot be performed; no spec edit is justified
- `no_progress`: repeated signal class or no defensible replacement draft; explicit stop
- `input_not_established`: malformed/missing inputs prevent honest iteration
- `loop_bound_exhausted`: iteration bound reached without a reviewable candidate

None of these is acceptance, approval, correctness, adequacy, or semantic equivalence.

## Measurement plan

Measurement must be pre-registered and separated from implementation tuning.

1. **Harness correctness first**: synthetic fixtures with contradiction, vacuity, solver limitation, malformed input, repeated no-progress, and attempted approval laundering.
2. **Benchmark observational measurement second**: run the bounded loop over the digest-pinned LLM-contract benchmark as an offline measurement. Report false acceptance, false positive, both-right, proof-attempt reachability, warning distribution, iteration count, terminal states, and draft rejection rate. Do not tune prompts, mutation operators, thresholds, or iteration policy against known false acceptances.
3. **Negative result is acceptable**: if false acceptance does not improve, that is evidence about the loop's limit, not a reason to mutate harder or threshold-tune.
4. **Reviewer burden is a first-class metric**: number of versions, changed clauses, human-decision items, and unresolved requirements matter because a loop that hides noise behind more review work is not necessarily better.

The benchmark target from the roadmap remains directional (`<=1/71` false acceptance without materially reducing both-right), but this design does not claim the first slice reaches it.

## Non-goals for the first implementation

- no automatic adoption or merge of a refined contract
- no automatic weakening of an adopted specification
- no semantic repair or clause synthesis by deterministic guesswork
- no defect-directed mutation generation
- no benchmark-specific prompt or threshold tuning
- no treatment of solver limitation as a specification defect
- no claim of business adequacy, intent fidelity, extraction fidelity, host semantic equivalence, or implementation correctness

## Implementation slices after this design

1. **Prerequisite:** land #1536 so digest-bound input paths remain resolvable after atomic publication.
2. **Draft-version store and terminal report:** additive loop artifact/schema, versioning, stable paths, terminal vocabulary, fail-closed input handling, no LLM integration yet.
3. **Single-iteration deterministic harness:** feed pre-existing replacement drafts manually and verify transition/evidence packaging.
4. **Bounded LLM-assisted replacement input:** generate reviewable prompt/input artifacts and optionally call the configured LLM backend behind explicit opt-in; output remains untrusted draft text.
5. **Offline benchmark measurement:** pre-registered observational measurement, report-only.
6. **Reviewer consumption integration:** connect terminal draft packages to refinement-review artifacts and audit output without turning them into gates.

## Go decision rationale

This is a go because the draft/adoption boundary makes bounded pre-adoption iteration legitimate and because the current infrastructure already exposes machine-checkable signals that should not be left as passive reports. It is a narrow go because the evidence also shows what the loop cannot do: internal consistency does not detect weakness-by-omission, mutation survival does not yet discriminate false acceptance, and adequacy remains external/human. The loop must therefore optimize for explicit, reviewable uncertainty rather than for making validation green.

# Witness synthesis and vacuity evidence — design analysis for #1566

**Status: design analysis, not an implementation.** Nothing in this document is committed implementation direction until the follow-up issues it proposes are accepted. Probes referenced below were run against `mumei` `addc323d` (debug build) on 2026-12-04; probe sources are embedded inline so the claims are reproducible.

## 1. What body-relative vacuity mutation analysis actually measures

The mumei verifier's vacuity analysis (`mumei-core/src/verification/vacuity.rs`) generates mutants **of the implementation body** (MIR-level mutation operators: constant tweaks, operator replacements) and re-verifies each mutated body against the *unchanged* specification. A surviving mutant is a small implementation variation the specification fails to catch. The verdict is therefore, precisely:

> **local tightness**: does the specification discriminate among implementations in the mutational neighborhood of *this particular body*?

This is not the same question as "is the specification vacuous" in any global sense, and the gap is the entire design problem. Three probe-verified consequences:

### 1a. The verdict depends on the body's position in the satisfaction region

Spec `ensures: result.ok => (value > 0 && result.value == value)` — the canonical weak one-sided implication — with witness `Parsed { ok: value > 0, value: value }`:

```
vacuous: surviving mutants [constant:0->1@1]; tested 2, killed 1
```

The surviving mutant strengthens `value > 0` to `value > 1`. Any mutation that *strengthens* the body-side condition still satisfies a one-sided implication — so this weakness class is reliably caught, **but only incidentally**: detection depends on the mutation operator set happening to include a strengthening mutant near the weakness, not on any semantic understanding of the never-success escape.

### 1b. The never-success escape — the dominant vacuity class in the benchmark — is structurally invisible to small-mutation analysis

Every vacuity finding in the #1558 benchmark measurement was the same shape: one-sided implications admitting implementations that never return success. Escaping to never-success is a *wholesale* body replacement, not a small mutation of a satisfying witness. A body-relative analysis over a satisfying witness's neighborhood **cannot express the escape class that matters most**. Detection of it in practice (probe 1a) is a side effect of operator coverage, never a guarantee.

### 1c. Mutation sensitivity scales with body richness — witness choice changes the test itself

The stub body `Parsed { ok: false, value: 0 }` exposes one constant mutation site (`tested 1`); the witness `Parsed { ok: value > 0, value: value }` exposes two (`tested 2`). A richer body is a *stronger test harness* — and therefore the choice of witness directly shapes the sensitivity of the evidence produced. Meanwhile the range spec `result >= 0 && result <= 100` with constant body `50` correctly shows mutants `50->0`, `50->1` surviving: the analysis does carry real signal about specs too weak to pin behavior. The signal is real but body-shaped.

### 1d. A failing body aborts the analysis entirely

When the rendered body violates the specification (the trivially-unsatisfying stub against any success-requiring spec — the #1565 blind spot), verification fails at `postcondition_violated` before the vacuity analysis runs. No verdict exists at all — neither vacuous nor non-vacuous. This is the gap `witness_body` scaffolding filled in the fixture measurement.

**Summary of what the evidence means**: a "non-vacuous" verdict from mutation analysis is evidence that the specification constrains the neighborhood of the analyzed body — nothing more; and even this local claim is witness-shaped. A vacuous verdict is evidence that some small mutation of the analyzed body escapes detection — meaningful weakness signal, but its absence proves little. Neither verdict, with any witness, is evidence of implementation correctness, intent fidelity, or specification adequacy.

## 2. Options compared

### Option A — spec-only vacuity analysis, independent of any body

Solver-level queries over the specification text with no implementation involved:

- **universal triviality**: ∀ inputs ∈ requires. ∀ result. ensures(inputs, result) — if valid, the spec constrains nothing at all
- **domain-shaped escape analysis**: for result structs with success flags (the `ok: bool` pattern dominant in extraction-shaped atoms), test whether the never-success assignment satisfies ensures for all inputs — the exact vacuity class the benchmark actually exhibited
- **degenerate-input triviality**: whether the spec is satisfied by a constant output (the probe-1c weakness class) — ∃ constant c. ∀ inputs. ensures(inputs, c)

**Strengths**: no witness needed at all, so no witness threat surface; body-independent, so the blind spot disappears by construction; solver-only, deterministic, no LLM class input. **Ceiling, stated here because everything else builds on it**: these queries can only *exclude the escape classes someone cataloged* — they establish `no_cataloged_escape_detected`, never `non_vacuous` in any global sense, and they remain internal-consistency evidence throughout.
**Weaknesses**: the ceiling is the weakness made structural — only covers vacuity classes someone enumerates — escape shapes beyond the catalog (e.g. success-flag-free atoms, multi-field degenerate regions) need new queries, and an incomplete catalog means vacuity classes escape silently unless absence-of-coverage is itself reported; universal triviality is almost never the interesting question (specs are rarely *that* weak); does not leverage the existing verifier mutation machinery — new solver-query infrastructure in mumei-core or the harness.

### Option B — verifier-checked witness synthesis

Synthesize a satisfying witness by asking the solver for a model of the specification itself (the spec as a constraint system over a small implementation-language template), then run mutation analysis with that witness.

**Strengths**: automates what the fixture did by hand; the witness is solver-derived rather than caller-shaped, removing the most direct adversarial-supply channel; restores mutation analysis for strengthened specs.
**Weaknesses**: synthesis is implementation search — undecidable in general, template-bounded in practice, and the template choice itself shapes the analysis exactly as a hand-written witness would (mutation-site richness is a property of the synthesized body); a synthesized witness cannot be assumed to exist even for implementable specs (template incompleteness) — synthesis failure must never read as spec defect; significant new verifier infrastructure; **and it does not fix the semantic gap** — the verdict is still local tightness around whatever body was synthesized, still blind to the never-success escape class.

### Option C — caller/LLM-supplied witnesses under explicit untrusted-input semantics

What the fixture measurement did: the replacement draft carries (or is accompanied by) a witness body, treated as untrusted input of exactly the same class as the draft itself.

**Strengths**: zero new verifier infrastructure; matches the production dataflow — a live replacement loop plausibly produces implementation-shaped material alongside spec text anyway; witness availability is natural in the loop context.
**Weaknesses**: the adversarial surface is maximal — a witness is evidence-shaping input supplied by the very entity whose output is being evaluated; sensitivity manufacturing (§3) becomes a first-class threat; provenance requirements are heaviest here.

### Option D — witness-assisted analysis as heuristic signal, `not_established` for stronger claims

Run witness-assisted mutation analysis when a witness exists, but report the verdict as a heuristic sensitivity signal with explicit provenance — never as vacuity evidence in the strong sense, and keep `not_established` for any claim the signal cannot support.

**Strengths**: honest about what the measurement is; cheap; composes with any witness source.
**Weaknesses**: heuristic signals drift toward evidence in consumers' minds — vocabulary discipline is doing all the work, and the history of this codebase's review rounds shows exactly how often vocabulary needs machine enforcement rather than care; does not by itself answer where witnesses come from.

## 3. Threat model — how a witness shapes, fakes, or hides sensitivity

A witness participates in evidence production. Treating it as neutral scaffolding is the central mistake this design must prevent.

**T1 — sensitivity manufacturing (non-vacuity theater).** A witness shaped so that the mutation operators produce only mutants the spec catches: the spec appears discriminating regardless of its global weakness. Concrete shape: a body dense in constructs the mutation operators cover heavily (many constants, arithmetic operators) arranged so every mutation locally violates the spec — while the spec's actual escape class (never-success, degenerate regions the operators can't reach) goes untested. Feasibility is bounded but real: mutation coverage is finite, operator blind spots are enumerable by the adversary, and the escape classes that matter are exactly the ones small mutations cannot express.

**T2 — sensitivity suppression (vacuity theater).** A degenerate witness close to the stub — few mutation sites, interior-of-region positioning — inflates surviving mutants, making a strong spec look vacuous. Motivation: a lazy or adversarial loop that wants replacement iterations rejected, or wants to manufacture `no_progress` termination. Cheap to execute, hard to distinguish from honest scarcity of expressible witnesses (the `TS01-D07` run-3 class).

**T3 — confidence laundering through provenance loss.** The verdict inherits the witness's trust class. If the artifact does not record which witness produced the analysis, a caller-supplied witness verdict is indistinguishable from a solver-synthesized one — the weakest link silently defines the evidence grade. This is the same failure shape as the absolute-path/digest-drift class of findings from the #1565 review rounds: evidence binding that is decorative rather than real.

**T4 — the semantic substitution.** The deepest threat is not adversarial at all: consumers reading "non-vacuous (mutation analysis)" as "the specification is strong". Probe 1c shows the verdict is body-shaped; a spec can be locally tight around one body and globally weak everywhere else. Honest witnesses produce dishonest conclusions when the vocabulary overclaims.

**Mitigations that follow**:

- witness provenance is mandatory artifact content: source class (`solver_synthesized` / `caller_supplied` / `llm_supplied` / `fixture`), exact bytes digest, synthesis template identity where applicable
- verdict vocabulary must carry the body-relativity in the field name or schema — e.g. `mutation_sensitivity_around_witness`, never bare `vacuity` — because schema names outlive documentation
- never-success escape analysis (Option A's domain-shaped query) is body-independent and therefore immune to T1/T2 entirely for the dominant vacuity class — the strongest single mitigation available; note it still only excludes that cataloged class, which is exactly why the strongest honest vocabulary anywhere is `no_cataloged_escape_detected`
- witness absence, synthesis failure, and analysis abort are three distinct explicit states, never collapsed

## 4. What remains internal-consistency evidence — the adequacy boundary

Everything in this design space is **internal-consistency evidence**: properties of the specification as written, checkable without any knowledge of intent. Specifically never established by any variant of this machinery:

- implementation correctness — the witness is scaffolding for spec analysis; whether any real implementation satisfies the spec is a separate question, and a satisfying witness proves nothing about any other implementation
- intent fidelity — a non-vacuous spec can be confidently, discriminatingly *wrong*
- business/domain adequacy — the rounding-policy class of decision (`TS03-D09` in the fixture) is invisible to all of this
- sufficiency of the specification for any adoption decision

The fixture measurement's `draft_candidate_for_review` terminal state already encodes the correct ceiling: internal validation clean means candidate for human review, nothing more. Witness machinery must inherit exactly this ceiling and no more.

## 5. Recommendation

**Adopt Option A as the evidence foundation, with Option D as a strictly-separated heuristic layer, witness sources restricted to solver-synthesized or explicitly-quarantined caller-supplied. Reject pure Option C as evidence and defer Option B's synthesis machinery.**

Concretely, in order:

1. **Spec-only escape analysis first** (Option A, narrowed): implement never-success escape detection for success-flagged result shapes, plus constant-output degeneracy, as solver-only body-independent queries. These cover the empirically dominant vacuity classes (every #1558 finding was one of them), carry no witness threat surface, and their coverage limits are honestly enumerable. Where the catalog does not cover a spec shape, the result is `not_established` — never silent.
2. **Witness-assisted mutation analysis demoted to heuristic** (Option D): when a witness exists, the mutation verdict is reported as `mutation_sensitivity_around_witness` with mandatory witness provenance — a sensitivity signal consumers may read as *supporting* evidence, never as vacuity establishment. The strongest claim available anywhere in this design is `no_cataloged_escape_detected` from the spec-only layer — itself internal-consistency evidence, never `non_vacuous`: the catalog is enumerably incomplete, and an uncataloged escape shape is indistinguishable from strength.
3. **Witness provenance mandatory** regardless of source: bytes digest, source class, and — for synthesized witnesses — template identity, recorded in the artifact schema. Absence of provenance fails closed.
4. **Defer verifier-checked synthesis** (Option B) to its own follow-up: it is the most engineering-heavy option, fixes only witness availability, not the semantic gap, and its template-shaping problem means it does not even remove the threat model — it just changes who shapes it.

### Rejected alternatives and why

- **Pure Option C (caller-supplied witnesses as evidence)**: adversarial-supply channel directly into evidence production with no compensating control; the fixture measurement's use was legitimate because the fixture measured harness plumbing, not because the pattern is production-safe.
- **Pure Option B (synthesis-first)**: highest cost, does not close the semantic gap, template shaping is witness shaping by another name.
- **Mutation-analysis-as-primary-evidence (status quo extended)**: the blind spot makes it structurally unable to evaluate exactly the specs the replacement loop produces; extending it without the spec-only layer institutionalizes local tightness as if it were global non-vacuity.

### Explicit non-goals

- no claim that any satisfying witness proves implementation correctness, intent fidelity, or semantic adequacy
- no attempt at complete vacuity detection — the escape catalog is enumerably incomplete and says so
- no mutation-operator redesign inside mumei-core in this path (a legitimate separate question, not this one)
- no witness synthesis implementation in the first follow-up — synthesis is deferred by design

## 6. Implementation follow-up split (proposed issues, no implementation in this slice)

1. **spec-only escape analysis — never-success and constant-output queries**: new solver-query path in the validation harness (possibly leveraging existing mumei rendering of spec-only probes), coverage catalog explicit, uncovered shapes `not_established`. The positive outcome vocabulary is `no_cataloged_escape_detected` — internal-consistency evidence only, never `non_vacuous` — and the schema must make overclaiming structurally difficult, not merely documented-against. Test plan: adversarial cases (specs evading each catalog entry — these must still report `no_cataloged_escape_detected` honestly, which is exactly why the vocabulary cannot claim more), escape-positive cases mirroring the #1558 benchmark findings, coverage-honesty cases.
2. **heuristic witness-sensitivity layer**: schema field `mutation_sensitivity_around_witness` with mandatory witness provenance (source class, bytes digest, template identity), fail-closed on missing provenance. Test plan: adversarial witness shapes (T1 manufacturing attempts), degenerate witnesses (T2), provenance-stripped artifacts (T3, must fail closed), missing witness, stub-body regression, abort-vs-absence distinction.
3. **witness synthesis scoping** (analysis only): template design space, decidability boundaries, cost — before any synthesis implementation is committed.
4. **documentation of the internal-consistency ceiling** in consumer-facing vocabulary: schema review for any field a consumer could read as strength/adequacy evidence — including a grep-level audit that the token `non_vacuous` never appears as a verdict value anywhere in the produced artifacts; the strongest honest verdict string is `no_cataloged_escape_detected`.

## 7. Validation of this document's empirical claims

Every probe in §1 is reproduced in full in the appendix: complete `.mm` inputs, the exact command, and exact stdout embedded verbatim, against the pinned binary (`addc323d`, debug build — same-environment reproduction, not a portable-reproducibility claim). stderr carries metrics noise and is disclosed but not embedded. The fixture measurement report (`artifacts/replacement_measurement/measurement_report.json`, merged in #1565) is the primary evidence for the blind-spot framing: 23/26 rows `input_not_established` under stub rendering, 25/26 `draft_candidate_for_review` under witness rendering — the analysis abortion of §1d measured at benchmark scale.


## Appendix — complete probe reproduction

All probes run 2026-12-04 against `/home/ubuntu/repos/mumei/target/debug/mumei` built from mumei commit `addc323d` (debug build — probe outputs are build-sensitive and this is not a portable-reproducibility claim; see the reproducibility discussion in #1565's provenance design). Command for every probe: `mumei verify <file>.mm --json --enable-vacuity-check`. Each probe's **exact stdout** is embedded below — the JSON object verbatim, nothing extracted or re-composed. stderr additionally carries `[metrics]` phase-timing lines (operational noise, not part of the verdict); it exists and is not reproduced here.

### Probe A — weak one-sided spec, satisfying witness

```mm
struct Parsed {
    ok: bool,
    value: i64,
}

atom parse_amount(value: i64) -> Parsed
    requires: value >= (0 - 2147483648) && value <= 2147483647;
    ensures: result.ok => (value > 0 && result.value == value);
    body: Parsed { ok: value > 0, value: value };
```

Exact stdout:

```json
{
  "diagnostics": [
    {
      "atom": "parse_amount",
      "code": "failed",
      "message": "Verification Error: Specification is vacuous: surviving mutants [constant:0->1@1]; tested 2, killed 1, unanalyzable 0.",
      "severity": "error",
      "tags": [
        "failed",
        "z3_sat"
      ]
    }
  ],
  "escalation_candidates": 0,
  "exit_code": 1,
  "failed": 1,
  "inferred_invariants": {},
  "infra_errors": 0,
  "skipped": 0,
  "skipped_clauses": 0,
  "status": "failed",
  "unverifiable": 0,
  "verified": 0,
  "warnings": [],
  "z3_version": "4.14.1.0"
}
```

### Probe B — same weak spec, never-ok stub body

```mm
struct Parsed {
    ok: bool,
    value: i64,
}

atom parse_amount(value: i64) -> Parsed
    requires: value >= (0 - 2147483648) && value <= 2147483647;
    ensures: result.ok => (value > 0 && result.value == value);
    body: Parsed { ok: false, value: 0 };
```

Exact stdout:

```json
{
  "diagnostics": [
    {
      "atom": "parse_amount",
      "code": "failed",
      "message": "Verification Error: Specification is vacuous: surviving mutants [constant:0->1@0]; tested 1, killed 0, unanalyzable 0.",
      "severity": "error",
      "tags": [
        "failed",
        "z3_sat"
      ]
    }
  ],
  "escalation_candidates": 0,
  "exit_code": 1,
  "failed": 1,
  "inferred_invariants": {},
  "infra_errors": 0,
  "skipped": 0,
  "skipped_clauses": 0,
  "status": "failed",
  "unverifiable": 0,
  "verified": 0,
  "warnings": [],
  "z3_version": "4.14.1.0"
}
```

One mutation site tested vs two in probe A — witness richness changes the test itself.

### Probe C — interior constant body, range spec

```mm
atom clamp(x: i64) -> i64
    requires: x >= 0 && x <= 100;
    ensures: result >= 0 && result <= 100;
    body: 50;
```

Exact stdout:

```json
{
  "diagnostics": [
    {
      "atom": "clamp",
      "code": "failed",
      "message": "Verification Error: Specification is vacuous: surviving mutants [constant:50->0@0, constant:50->1@0]; tested 2, killed 0, unanalyzable 0.",
      "severity": "error",
      "tags": [
        "failed",
        "z3_sat"
      ]
    }
  ],
  "escalation_candidates": 0,
  "exit_code": 1,
  "failed": 1,
  "inferred_invariants": {},
  "infra_errors": 0,
  "skipped": 0,
  "skipped_clauses": 0,
  "status": "failed",
  "unverifiable": 0,
  "verified": 0,
  "warnings": [],
  "z3_version": "4.14.1.0"
}
```

Both mutants land inside [0,100] — correct weakness signal about a spec too weak to pin behavior.

### Probe D — strengthened spec, trivially-unsatisfying stub (the blind spot)

```mm
struct Parsed {
    ok: bool,
    value: i64,
}

atom parse_amount(value: i64) -> Parsed
    requires: value >= (0 - 2147483648) && value <= 2147483647;
    ensures: result.ok => (value > 0 && result.value == value) && (value > 0 => (result.ok && result.value == value));
    body: Parsed { ok: false, value: 0 };

```

Exact stdout:

```json
{
  "atom": "parse_amount",
  "context_reachability": "reachable",
  "counterexample": {
    "value": "1"
  },
  "counterexample_fidelity": "approximate",
  "counterexample_provenance": {
    "complete": true,
    "omitted_solver_symbols": [
      "__mumei_struct_Parsed_1_ok",
      "__mumei_struct_Parsed_1_value",
      "__struct_Parsed_ok",
      "__struct_Parsed_value",
      "__struct___mumei_struct_Parsed_1_ok",
      "__struct___mumei_struct_Parsed_1_value",
      "__struct_result_ok",
      "__struct_result_value",
      "len#value",
      "result_ok",
      "result_value"
    ],
    "values": {
      "result": {
        "lowering": "struct",
        "source_type": "Parsed",
        "status": "raised"
      },
      "value": {
        "lowering": "int",
        "source_type": "i64",
        "status": "raised"
      }
    }
  },
  "diagnostics": [
    {
      "atom": "parse_amount",
      "code": "failed",
      "failure_type": "postcondition_violated",
      "message": "Verification Error: Postcondition (ensures) is not satisfied.",
      "severity": "error",
      "tags": [
        "failed",
        "z3_sat"
      ]
    }
  ],
  "ensures_outcomes": [
    {
      "clause": "result.ok =>(value > 0 && result.value == value)",
      "outcome": "proved"
    },
    {
      "clause": "value > 0 =>(result.ok && result.value == value)",
      "outcome": "fails_on_some_inputs"
    }
  ],
  "exit_code": 1,
  "failed_clause": "value > 0 =>(result.ok && result.value == value)",
  "failure_type": "postcondition_violated",
  "inferred_invariants": [],
  "input_a": "1",
  "input_b": "N/A",
  "reason": "Postcondition violated. The postcondition holds for some inputs but not all.",
  "semantic_feedback": {
    "context": {
      "body_expr": "Parsed { ok: false, value: 0}",
      "ensures": "result.ok =>(value > 0 && result.value == value) &&(value > 0 =>(result.ok && result.value == value))",
      "requires": "value >=(0 - 2147483648) && value <= 2147483647"
    },
    "counterexample_validation_status": "unvalidated",
    "reconstruction_loss": {
      "counter_example": {
        "result": "Parsed { ok: false, value: 0 }",
        "value": 1
      },
      "formalization": {
        "implementation_space": {
          "definition": "The verified implementation space induced by the atom body and path constraints.",
          "symbol": "V"
        },
        "metric": "L_recon(S,V,c) = ||eval_S(c) - eval_V(c)|| over the Z3 counterexample c.",
        "specification_space": {
          "definition": "The contract/specification space induced by requires/ensures clauses.",
          "symbol": "S"
        },
        "zero_loss_condition": "L_recon = ∅ iff the verifier finds no counterexamples."
      },
      "is_zero_loss": false,
      "loss_components": [
        {
          "magnitude": 1.0,
          "observed": "Parsed { ok: false, value: 0 }",
          "variable": "result"
        },
        {
          "magnitude": 1.0,
          "observed": 1,
          "variable": "value"
        }
      ],
      "loss_set_size": 1,
      "loss_vector": [
        {
          "components": [
            {
              "magnitude": 1.0,
              "observed": "Parsed { ok: false, value: 0 }",
              "variable": "result"
            },
            {
              "magnitude": 1.0,
              "observed": 1,
              "variable": "value"
            }
          ],
          "counter_example": {
            "result": "Parsed { ok: false, value: 0 }",
            "value": 1
          },
          "magnitude": 2.0,
          "violated_property": "result.ok =>(value > 0 && result.value == value) &&(value > 0 =>(result.ok && result.value == value))"
        }
      ],
      "schema_version": "p9-de/v1",
      "violated_property": "result.ok =>(value > 0 && result.value == value) &&(value > 0 =>(result.ok && result.value == value))"
    },
    "violated_constraints": []
  },
  "skipped_clauses": 0,
  "span": {
    "col": 1,
    "file": "probe_d.mm",
    "len": 4,
    "line": 6
  },
  "status": "failed",
  "structured_feedback": {
    "error_type": "postcondition_violated",
    "feedback_instruction": "The `ensures` clause is not satisfied for inputs: value=\"1\". Fix the body to satisfy `ensures`, or adjust `ensures` to match actual behaviour.\nVerifier suggestion (contextual): The ensures clause is not satisfied when value = 1. Adjust the body or relax ensures (value = 1 のとき ensures 句が満たされません。本体を修正するか ensures を緩和してください)",
    "location": {
      "file": "probe_d.mm",
      "line": 6
    },
    "reconstruction_loss": {
      "counter_example": {
        "result": "Parsed { ok: false, value: 0 }",
        "value": 1
      },
      "formalization": {
        "implementation_space": {
          "definition": "The verified implementation space induced by the atom body and path constraints.",
          "symbol": "V"
        },
        "metric": "L_recon(S,V,c) = ||eval_S(c) - eval_V(c)|| over the Z3 counterexample c.",
        "specification_space": {
          "definition": "The contract/specification space induced by requires/ensures clauses.",
          "symbol": "S"
        },
        "zero_loss_condition": "L_recon = ∅ iff the verifier finds no counterexamples."
      },
      "is_zero_loss": false,
      "loss_components": [
        {
          "magnitude": 1.0,
          "observed": "Parsed { ok: false, value: 0 }",
          "variable": "result"
        },
        {
          "magnitude": 1.0,
          "observed": 1,
          "variable": "value"
        }
      ],
      "loss_set_size": 1,
      "loss_vector": [
        {
          "components": [
            {
              "magnitude": 1.0,
              "observed": "Parsed { ok: false, value: 0 }",
              "variable": "result"
            },
            {
              "magnitude": 1.0,
              "observed": 1,
              "variable": "value"
            }
          ],
          "counter_example": {
            "result": "Parsed { ok: false, value: 0 }",
            "value": 1
          },
          "magnitude": 2.0,
          "violated_property": "result.ok =>(value > 0 && result.value == value) &&(value > 0 =>(result.ok && result.value == value))"
        }
      ],
      "schema_version": "p9-de/v1",
      "violated_property": "result.ok =>(value > 0 && result.value == value) &&(value > 0 =>(result.ok && result.value == value))"
    },
    "status": "verification_failed"
  },
  "suggestion": "The ensures clause is not satisfied when value = 1. Adjust the body or relax ensures (value = 1 のとき ensures 句が満たされません。本体を修正するか ensures を緩和してください)",
  "timeout_ms": 10000,
  "warnings": [],
  "z3_version": "4.14.1.0"
}
```

No vacuity diagnostics anywhere in the output — `postcondition_violated` aborts verification before the analysis runs. This is §1d at probe scale; the benchmark-scale measurement is the 23/26 `input_not_established` figure from #1565.

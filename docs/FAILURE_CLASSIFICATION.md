# Failure classification evidence artifact

`mumei-agent.failure-classification/v1` (mumei-agent#1520) is a report-only taxonomy and evidence-binding artifact recording classification evidence for a verification/validation outcome. It is **not an automated oracle and not approval**.

```bash
python -m agent classify-failure --validation spec-validation.json \
    [--verification verify-output.json] [--atom NAME] --output failure-classification.json
```

## Categories (pinned vocabulary)

- `implementation_defect_candidate` — requires a machine-checkable `verification_counterexample` evidence reference plus solver-backed internal validity of the specification; the rationale always states the specification-as-oracle boundary
- `specification_defect_candidate` — requires `validation_contradiction` evidence reference (solver-backed internal unsatisfiability, which is independent of any implementation)
- `missing_assumption_candidate` — requires an explicit `missing_assumption_evidence` reference; cannot be fabricated from free text
- `weak_or_vacuous_specification` — requires `vacuity_or_weakness_evidence`; classified separately from implementation defect candidates
- `solver_limitation` — verifier capability limitation; checkability evidence only, never a defect signal
- `inconclusive` — the honest default whenever evidence cannot distinguish candidates
- `not_established` — malformed, missing, or unreachable evidence

## Trust boundaries

- solver unavailable/timeout/error and `spec_lowering_failed` renders remain **checkability** evidence and never become specification defects; `unknown` (inconclusive) and `not_checkable` (check not performable) stay distinct throughout
- a verification counterexample means the implementation as written does not satisfy the specification as written — it does **not** by itself prove whether implementation or specification is wrong; per the #1517 measurement, validation signals alone cannot separate false acceptance, so this slice prefers `inconclusive`/`not_established` over heuristic certainty
- classification improvement is not approval and cannot repair a weak specification silently; no category is evidence of business adequacy, host semantic equivalence, or implementation correctness; finite observations never prove unbounded behavior

## Binding

Inputs are bound by path + sha256 digest in the artifact's `inputs` block. Categories requiring evidence references fail structural validation without them — free-text claims alone are never sufficient. Approval-state fields and overclaim vocabulary are structural validation failures.

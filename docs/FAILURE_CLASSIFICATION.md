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

## Solver-unknown triage

When verification evidence contains solver `unknown`, timeout, or resource-limit outcomes, an inconclusive classification can embed `unknown_triage` (`mumei-agent.unknown-triage/v1`). The triage artifact is semantic routing evidence only: it recommends actions such as fragment narrowing or Lean escalation without treating solver timeout, process exit status, finite execution, or LLM output as proof evidence. See `docs/UNKNOWN_TRIAGE.md`.

## Multi-atom verification inputs (#1530)

Verification input parsing supports the verifier's real multi-atom `mumei verify --json` shape, atom-scoped and fail-closed:

- per-atom evidence lives **only** in diagnostics keyed by the exact atom name. Verified atoms emit no diagnostics, so absence of diagnostics is ambiguous (verified vs skipped vs unreported) and never treated as evidence
- top-level `failure_type`/`status` merely echo the first failure in a multi-atom file; they are attributed to the target atom only when no diagnostics name other atoms — preserving single-atom-file backward compatibility without ever mixing evidence across atoms
- file-level diagnostics (`atom: ""`) establish nothing per-atom
- duplicate diagnostics for the same atom with conflicting failure types are ambiguous and fail closed (no counterexample evidence)
- `spec_lowering_failed` diagnostics mean no proof attempt was reached → `not_established`, never counterexample evidence
- malformed/non-dict input degrades to absence, never crashes, never guesses

## Audit-output integration (#1532)

`assess_spec_quality` consumes `failure-classification.json` as an additive report-only layer: categories surface verbatim (never reinterpreted or invented), the layer binds exact artifact bytes (`artifact_sha256`), and embedded input digests are re-verified against the referenced input files — a mismatch is provable staleness and unresolvable input bytes mean the evidence cannot be independently re-verified; both degrade the layer to `not_established` because producer self-report is never trusted. Tier semantics: missing/malformed/invalid/stale → `not_established`; all inconclusive → `unsupported`; partial evidence → `weak`; all atoms evidence-backed → `established` (meaning classification evidence is established — never implementation correctness or approval). No verdict, exit-code, baseline, or gate change.

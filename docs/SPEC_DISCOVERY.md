# Specification Discovery pipeline

`python -m agent discover-spec` chains the deterministic miner (#1486)
with spec acquisition and traceability emission (#1477/#1484) behind one
additive command:

```bash
python -m agent discover-spec --input requirements.md --output-dir out/ \
  [--spec-file spec.json] [--reviewed-requirements overlay.json] \
  [--validate-spec] [--no-solver]
```

Outputs in `--output-dir`: `requirements.json` (mined candidates),
`spec.json` (the spec used), `traceability.json`
(`mumei-agent.requirement-traceability/v1`). With `--validate-spec`, the
pipeline also emits `spec-validation.json`
(`mumei-agent.spec-validation/v1`) after traceability emission so the
validation artifact carries the per-requirement roll-up.

## Why a wrapper, not a single extraction CLI

Mining is lexical and deterministic, extraction is LLM-dependent, and
traceability validation is structural. Folding all three into one CLI
would conflate distinct failure domains: a mining failure (no modal
markers), an extraction failure (LLM/backend) and a validation failure
(dangling clause link) need unambiguous attribution. The wrapper stages
each step and names the failing stage in its error.

## Trust boundary

The chain produces **discovery/refinement evidence, not approved
specification evidence**:

- mined candidates stay `needs_review`/`assumed`; nothing is
  auto-approved (`approval.state` is `unreviewed` throughout unless a
  reviewer explicitly records otherwise)
- the only path to `formalized` is the reviewer-controlled overlay
  (`--reviewed-requirements`) supplying clause links — and the emitter
  still validates each link verbatim against the spec
- reviewer-supplied links supersede the mined status (the emitter
  derives `formalized`); a reviewer can also set `status` explicitly,
  e.g. `unformalized` for a recognized-but-not-yet-formalized candidate
- overlay entries cannot change identity fields (id, source, extracted
  text); unknown ids are an error, so a typo never silently drops a link

## Fail-closed pipeline

All stages run in a temporary staging directory. Outputs move into
`--output-dir` only after the final artifact passes `validate_artifact`.
Any stage failure exits 1 and leaves no partial artifacts:

- mining failure: input has no modal markers or is unreadable
- overlay failure: unknown id or malformed file
- extraction failure: LLM/backend error (in-process `extract-spec` path)
- validation failure: dangling clause link or invalid artifact
- specification-validation input failure: non-object extraction atoms or a
  structurally invalid validation artifact. Malformed field shapes inside an
  atom are preserved as `input_shape` invalid evidence rather than crashing
  or becoming positive evidence

`--validate-spec` is additive and report-only. An `invalid` atom in
`spec-validation.json` is specification-quality evidence, not approval,
rejection, business adequacy, or a rewrite of the specification; it does
not change the discovery pipeline's exit semantics in this slice. CI that
wants a hard gate can run `validate-spec-artifact` separately. Solver-backed
checks run by default when validation is enabled. `--no-solver`
disables them explicitly, and they remain visible as `not_checkable` rather
than being dropped or reported valid. Deterministic `--spec-file` input is
marked `deterministic`; the LLM extraction path is marked `llm` and keeps
the LLM fidelity limitation explicit.

The deterministic path (`--spec-file`) skips LLM extraction entirely and
is what the end-to-end fixture uses.

## Refinement reruns

`--refine-against <prior traceability.json>` turns a rerun into explicit
refinement evidence: the new artifact carries a revision chain
(`number`/`parent_revision`/`change_reason`) and the pipeline diffs
prior → new with the `refine-review` logic (#1497 — composed, not
duplicated), writing `refinement-review.json` alongside the other
outputs. When validation artifacts exist for both revisions, the refinement
artifact also carries additive `validation_transitions`; missing or malformed
validation input degrades that comparison to explicit `not_established`
without invalidating traceability refinement evidence.

- `--refine-rationales` / `--refine-approvals` are reviewer-controlled
  JSON inputs; both require `--refine-against`
- **rerun success is never approval**: entries stay `unreviewed` unless
  the reviewer explicitly supplies `human_reviewed` with an actor
- weakening refinements without rationale fail the pipeline before any
  output is published — the #1497 validator semantics apply unchanged,
  so silent requirement dropping, silent clause weakening and linkage
  typos remain invalid
- refinement validation failure leaves no partial artifacts: everything
  is staged and only moved into place after all validations pass

## Failure classification evidence (additive, report-only)

`--classify-failures` (requires `--validate-spec`) emits `failure-classification.json` — a `mumei-agent.failure-classification/v1` artifact classifying each validated atom into the pinned taxonomy (#1523). `--verification-input` optionally feeds a `mumei verify --json` output as counterexample evidence.

Trust boundaries, exactly as the standalone artifact: taxonomy and evidence binding only — not an oracle, not approval, never a gate. Inputs are digest-bound (path + sha256) to the emitted `spec-validation.json`; classification runs inside the staging directory and is validated before publish, so a failure leaves no partial artifacts behind. Solver unavailability or lowering failure remains checkability evidence and never becomes a specification defect; `unknown` and `not_checkable` stay distinct. Note that with stub-body rendering, solver-all-valid is only reachable when a specification pins behavior the constant stub satisfies — so `implementation_defect_candidate` is deliberately hard to reach and `inconclusive` honestly dominates for real contracts, consistent with the #1517 measurement.

## Refinement candidates (additive, report-only)

With `--validate-spec` the pipeline also emits `spec-refinement-candidates.json` — deterministic reviewable proposals derived from validation/classification evidence. Contradictions and vacuity yield `resolve_contradiction`/`resolve_vacuity` candidates locating atom and clause without guessed text; solver limitations yield `solver_limitation_no_candidate` (never a spec edit); counterexamples yield `human_decision_required` since they never distinguish implementation from specification defects. Approval state is always `unreviewed` — fabrication is a structural validation failure. No automatic application, no weakening-as-fix.

## Bounded draft-refinement loop report (opt-in, report-only)

`--draft-loop` (requires `--validate-spec`) emits `loop-report.json` plus content-addressed draft versions under `drafts/` — the first slice of the bounded pre-adoption refinement loop design. Admission is fail-closed: every requirement entry must carry explicit `unreviewed` state in the traceability vocabulary; absent/unknown/reviewed/adopted states refuse to run and the refusal itself is recorded as machine-readable evidence. Terminal states are pinned: `draft_candidate_for_review`, `human_decision_required`, `solver_limitation`, `no_progress`, `input_not_established`, `loop_bound_exhausted` — none is acceptance. No LLM calls, no semantic repair, no automatic clause synthesis, no adoption, approval always `unreviewed`.

## Deterministic single-step harness (`--replacement-draft`)

With `--draft-loop --replacement-draft <spec.json>` the loop performs one deterministic step: the operator-supplied replacement draft is validated independently with the same validation machinery (solver/deterministic/unknown/not_checkable semantics preserved), both versions are stored content-addressed, before/after validation transitions are composed with the existing refinement-review comparison logic, and `spec-validation-v1.json` is published atomically with stable output-relative binding. The replacement is an unapproved draft of exactly the same class as the original — never synthesized, never adopted, no LLM is involved. `--replacement-draft` is deliberately distinct from `--refine-against` (reviewed traceability refinement); missing or malformed replacement input fails closed before publication.

## Bounded LLM-assisted replacement input (`--generate-replacement-input` / `--llm-replacement`)

Explicit opt-in slice (#1551). `--generate-replacement-input` emits a
machine-readable `replacement-input.json` artifact (schema
`mumei-agent.replacement-input/v1`) quoting digest-bound machine evidence
verbatim — validation findings, refinement candidates — plus the pinned
prohibitions (no weakening-to-pass, no approval/adoption/correctness or
semantic-equivalence claims, no benchmark tuning, per-clause rationale,
unresolved questions stay explicit). Generation is deterministic and never
touches the network. Iteration is justified only by contradiction/vacuity
machine evidence; clean drafts are never rewritten speculatively.

`--llm-replacement` additionally calls the configured LLM backend — only
when iteration is justified. The prompt is exactly the full
replacement-input artifact: no environment variables or credentials are
intentionally included, but the draft text itself is transmitted to the
configured endpoint — never use this flow on secret-bearing drafts. The
generation outcome (configured / backend failure / malformed output / not
justified, never secret values) is recorded machine-readably in the loop
report, and an opted-in-but-failed generation terminates as
`input_not_established`, never as silent v0 fallback. LLM
output is untrusted draft bytes only: parsed and schema-checked as JSON,
never executed, never adopted, never merged into the original spec. Valid
bytes flow through exactly the same deterministic harness path as an
operator-supplied replacement (independent validation, v1 candidates
packaging, transitions, content-addressed versions, terminal report).
Absent configuration, backend failure, malformed output, or schema-invalid
atoms all fail closed — no replacement bytes are used, never fabricated.
Both flags require `--draft-loop` and are mutually exclusive with
`--replacement-draft` (alternative replacement sources).

## Reviewer-consumption integration (audit evidence surface)

Terminal draft packages are consumable through the audit evidence surface
(#1553): `assess_spec_quality` carries an additive report-only
`draft_refinement_loop` layer consuming `loop-report.json`. The layer
surfaces terminal state/reason, iterations, draft versions, reviewer-burden
dimensions (versions detail, per-version source provenance), v0/v1 evidence
scoping (separate keys, never mixed), input binding re-verification, and
replacement-generation outcomes — verbatim, never reinterpreted.

Review evidence exists only through externally inspectable references: the
layer binds exact artifact bytes and re-verifies embedded input digests
against the referenced files. Unresolvable or stale bindings degrade the
layer to `not_established`; producer self-report is never trusted.
`established` means the review evidence package is inspectable — never
acceptance, approval, correctness, adequacy, intent fidelity, extraction
fidelity, or semantic equivalence. No gate, verdict, or exit-code semantics
change; approval remains exactly `{"state": "unreviewed"}`.

What reviewers can inspect: terminal state and reason, iteration counts
against the bound, per-version provenance and digests, v0/v1 validation and
candidates artifacts by stable output-relative digest-bound reference, and
generation outcomes. What remains outside machine evidence: whether any
draft matches intent, whether a replacement should be adopted, and every
business/domain adequacy question — those are human decisions the evidence
package supports but never makes.

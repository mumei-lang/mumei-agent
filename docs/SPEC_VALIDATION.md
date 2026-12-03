# Specification validation artifact

`mumei-agent validate-spec-artifact` emits the additive `mumei-agent.spec-validation/v1` artifact ([mumei-agent#1483](https://github.com/mumei-lang/mumei-agent/issues/1483)): a classification of whether a candidate specification is internally useful *before* implementation verification is treated as adoption evidence.

```bash
uv run python -m agent validate-spec-artifact --spec-file contracts.mm
uv run python -m agent validate-spec-artifact --extraction-json extracted.json --extraction-provenance llm
```

## What it checks

Per atom, with statuses drawn from `valid` / `warning` / `invalid` / `unknown` / `not_checkable`:

| Check | Basis | Meaning |
|---|---|---|
| `precondition_satisfiability` | solver | `invalid` when the requires clause is unsatisfiable (solver `requires_unsat`); `not_checkable` when verifier execution evidence is unavailable; `unknown` when a completed verifier run lacks per-atom evidence — never a silent pass |
| `postcondition_vacuity` | solver | `warning` when the verifier's vacuity mutation analysis reports surviving mutants; `unknown` when the analysis never ran; `not_checkable` when verifier execution evidence is unavailable |
| `input_shape` | deterministic | extraction atoms with malformed clause/parameter shapes or duplicate names are invalid; malformed input never crashes validation or becomes silent positive evidence |
| `clause_informativeness` | deterministic | literal `requires: true` (non-informative) and `ensures: true` (vacuous) are warnings; literal `requires: false` is invalid |
| `duplicate_clauses` | deterministic | exact duplicates after whitespace normalization |
| `disconnected_clauses` | deterministic | conservative: an ensures clause referencing neither `result` nor any parameter — only the clear case is flagged |

Solver-backed checks run `mumei verify --json --enable-vacuity-check` once per file and map diagnostics back per atom. Only evidence *about the specification* is extracted — a failing body is not a spec defect. If verifier execution itself is unavailable, malformed, times out, or fails spec lowering/input validation before proof attempts, solver checks are `not_checkable`. Atom-named type or lowering diagnostics are operational evidence absence, never positive per-atom solver evidence. When a requires contradiction aborts the proof attempt, vacuity is honestly `unknown` because the mutation analysis never ran. When the verifier completes with overall success and no diagnostic for an atom, that is positive evidence (the run includes requires-unsat detection and vacuity analysis), not absence of evidence.

## Trust boundary

- The artifact classifies the specification **as written**. It never rewrites, weakens or strengthens the specification.
- `adequacy` is always explicit `not_checkable`: host-domain adequacy — whether the specification says the *right* thing — requires human/domain evidence. Mathematical verification can only establish internal coherence.
- An LLM-extracted specification is never promoted to adequacy because a solver accepts it; solver acceptance covers internal coherence of the extracted model only. Extraction provenance (`deterministic`/`llm`) is recorded in the artifact.
- Fail closed: missing or inconclusive solver evidence is `unknown`/`not_checkable`, never `valid`; unavailable verifier execution and extraction inputs that cannot be rendered to `.mm` carry solver checks as explicit `not_checkable` rather than omitting them.
- Atom status is conservative: an atom is `valid` only when every check produced positive evidence. `unknown` (evidence missing) and `not_checkable` (structurally not runnable in this lane) both cap the atom at `unknown` — missing evidence never collapses into `valid`.
- Additive only: no audit keys, proof verdicts, fingerprints, gate order or exit-code semantics of existing surfaces change. The process exits 1 when any atom is `invalid` (evidence against the specification), 2 for operational input errors; warnings are review items and do not fail the process.

## Per-requirement roll-up

With `--traceability-json` (a `mumei-agent.requirement-traceability/v1` artifact), the validation artifact additively gains a `requirements` array: worst-status aggregation across each requirement's linked atoms, with the same conservative cap — `unknown`/`not_checkable` never collapse into `valid`. Linked atoms gain `requirement_ids` in their traceability block.

Roll-up statuses extend the atom vocabulary with `not_established`:

- requirement with no linked clauses → `not_established` (the roll-up is not meaningful; unformalized intent must not silently pass)
- links pointing at atoms absent from the validation input → `invalid`, naming the missing atoms. A silent link typo must never read as a satisfied requirement; consumers validating an atom subset should pass a matching traceability subset
- no traceability input → nothing changes: first-slice per-atom/artifact semantics are preserved verbatim

## Extraction limitations

Extraction-input artifacts carry a typed `extraction_limitations` list so consumers never have to guess whether a missing capability means "checked and fine" or "never evaluated":

- `extraction_gap` — evidence the lane structurally cannot produce (solver checks without `.mm` rendering; LLM extraction fidelity, which is itself unverified)
- `unsupported_assumption` — assumptions the consumer must accept for deterministic findings to mean anything (clauses analyzed as text, not host-language semantics; textual rather than semantic duplicate detection)
- `missing_traceability` — requirement links absent; findings report per atom only

## Extraction rendering boundary

Extraction atoms are rendered to minimal `.mm` specifications with stub bodies solely so solver checks can evaluate the specification as written. Scalar results preserve the original rendering. When ensures clauses reference direct result fields and the input carries `struct_defs`, the renderer conservatively reconstructs simple scalar-field structs and uses the uniquely matching struct as the result type. Missing, malformed, ambiguous, nested, or non-scalar struct context is a render limitation and fails closed as `not_checkable`; the renderer never guesses field semantics. Reaching a proof attempt only increases measurability. It does not establish extraction fidelity, business adequacy, implementation correctness, or false-acceptance detection.

## Non-goals for this slice

- General host-language type inference or semantic struct recovery beyond pinned scalar fields
- Automatic specification repair of any kind

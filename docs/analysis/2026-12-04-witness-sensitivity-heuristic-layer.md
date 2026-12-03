# Witness-sensitivity heuristic evidence layer — implementation notes (#1574)

Implementation of the demoted-heuristic half of the witness-synthesis design
(`2026-12-04-witness-synthesis-vacuity-design.md`, accepted in #1571). The
spec-only escape-analysis layer (#1573/#1577) remains the evidence foundation;
this layer is report-only heuristic signal and never overrides it.

## What the layer measures

`agent/witness_sensitivity.py` renders the atom with the supplied witness
body (through the existing `render_atom_to_mm` witness boundary), verifies
with `--enable-vacuity-check`, and parses the mutation-analysis diagnostics
(`surviving mutants [...]; tested N, killed M, unanalyzable U`). The signal is
named exactly `mutation_sensitivity_around_witness` — a body-relative local
tightness measurement around one specific witness. Bare `vacuity` /
`non_vacuous` never describe it, and the module/test suite pin that
vocabulary mechanically.

## Schema and artifact compatibility

Artifact schema `mumei-agent.witness-sensitivity/v1`:

- `ceiling` — the interpretation ceiling, embedded in every artifact so the
  honesty contract travels with the data rather than living only in docs.
- `vocabulary` — the single permitted signal name.
- `atoms[]` entries carry `state` as one of four explicit states:
  - `witness_absent` — no witness supplied; absence is not analysis failure
  - `provenance_rejected` — mandatory provenance missing, malformed, or
    digest-mismatched (provenance stripping fails closed)
  - `analysis_aborted` — render failure, solver/operational failure, proof
    attempt blocked, or witness body itself violating the spec
  - `completed` — mutation evidence measured; counts plus witness identity

Compatibility notes: the schema is new and additive — no existing artifact
schema changes. The layer does not share the spec-escape artifact schema
(`mumei-agent.spec-escape-analysis/v1`); the two layers are independent by
design and neither imports the other's verdicts. Consumers must never merge
the two into a single verdict: escape evidence is proof-class for cataloged
escapes; sensitivity is heuristic-class around a witness.

## Witness provenance

Mandatory and *verified*, not merely declared:

- `source_class` — closed vocabulary: `solver_synthesized` / `caller_supplied`
  / `llm_supplied` / `fixture`
- `bytes_sha256` — exact digest of the witness body, recomputed and compared;
  mismatch is provenance stripping and fails closed
- `synthesis_template` — required iff `solver_synthesized`

The digest verification exists because T3 of the design threat model —
confidence laundering through provenance loss — is exactly the failure where
a manufactured witness travels as if caller-supplied. A provenance record
that cannot even match its own bytes is stripped or corrupted metadata, and
the layer refuses to measure rather than measuring unattributably.

## Migration notes for existing `witness_body` fixture use

The fixture measurement of #1565 (`artifacts/replacement_measurement/`) uses
`witness_body` as *render scaffolding* inside spec-validation — its purpose
there is reaching the solver at all, not sensitivity measurement. That use is
unchanged and remains valid. What changes going forward:

1. Any *new* use of witness bodies for sensitivity-flavored claims must go
   through this layer's provenance gate — the bare `witness_body` string
   field carries no provenance and must never be cited as sensitivity
   evidence.
2. The #1565 fixtures are `fixture`-class witnesses by the closed vocabulary
   (agent-authored, frozen after remediation, disclosed in the fixture
   provenance). If they are ever re-used for sensitivity measurement, their
   provenance records must state `source_class: fixture` with the exact bytes
   digest — the remediation history stays attached, not laundered into
   "caller-supplied".
3. No migration of existing artifacts is required: this slice adds a layer,
   it does not reinterpret committed measurement rows.

## Residual semantic limits — stated honestly

- **Witness dependence is irreducible.** Mutation sensitivity scales with
  body richness (stub exposes 1 mutation site, the satisfying witness 2 — the
  witness choice changes the test itself). The artifact carries the witness
  digest precisely so the test identity is visible; nothing in the layer can
  make the signal witness-independent.
- **Sensitivity manufacturing remains possible.** An adversary choosing a
  rich witness maximizes measured sensitivity; one choosing a thin witness
  minimizes it. Provenance makes the choice *attributable*, not honest. The
  layer detects neither manufacturing nor suppression — it discloses the
  surface on which they operate.
- **Clean-run absence is ambiguous — verified against the verifier.**
  Empirical probe (strong spec + satisfying witness, `mumei verify --json
  --enable-vacuity-check`, verifier at commit addc323d): the output contains
  no mutation-related keys whatsoever — `mutant`/`vacuity`/`killed`/`tested`
  all absent, zero diagnostics. The verifier therefore cannot distinguish
  all-mutants-killed from no analyzable mutation sites or mutation analysis
  not reached. The layer reports this as the machine-readable
  `evidence_absence_ambiguity` field rather than a measured sensitivity
  level — absence of surviving-mutant diagnostics is absence of evidence,
  never evidence of sensitivity.
- **The signal never escalates.** It is not vacuity evidence, not non-vacuity,
  not correctness, not intent fidelity, not adequacy, not approval, not
  semantic equivalence. It never overrides spec-only escape evidence — the
  composition order is fixed: escape analysis first, sensitivity as heuristic
  color at most.
- **Not wired anywhere.** No consumer exists in this slice. Routing, terminal
  states, and adoption semantics are untouched; wiring this signal into any
  decision layer requires its own pre-registered slice.

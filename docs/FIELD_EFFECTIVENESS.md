# Field-effectiveness gate

Run the gate on generated or migrated `.mm` contracts, after extraction with
[`--target-signature`](CLI_REFERENCE.md). This is opt-in: it does not change the
ordinary extraction, verification, certificate, or heal verdicts.

```sh
python -m agent.field_effectiveness tests/fixtures/field_effectiveness/corpus.json \
  --mumei-bin /absolute/path/to/mumei --output-dir field-evidence
```

Use a trusted Core binary, a trusted corpus, and a new output directory. Exit
codes: **0** all in-profile cases discriminate (at least one required), **1**
measurement completed but the gate did not pass, **2** invalid input or I/O.
Do not include secrets or local paths in corpus inputs, including case IDs,
which are repeated in the summary. Core inherits only the allowlisted
`SystemRoot`, `LD_LIBRARY_PATH`, and `DYLD_LIBRARY_PATH` variables if set.
Core artifacts containing known local paths are withheld, not rewritten or
used as evidence. Do not publish a bundle without reviewing its raw inputs.

## Corpus selection

Freeze paired known-bad and known-good projections, their shared signature and
domain, and independent pre-fix intent **before** inspecting generated results.
If there is no defensible pair, record the exclusion and why. Use practical
deterministic arithmetic, validators, and decision guards. The gate admits
one pure `i64`/`bool` atom per case; the generated body is never run.
Each frozen projection body can be a scalar expression or a single braced block
with sequential immutable `let` bindings, then a final scalar expression
without a semicolon (for example, `{ let n = x + 1; let allowed = n <= cap; allowed }`).
The inferred scalar bindings may refer only to parameters and earlier locals;
names cannot shadow parameters or previous locals, or be `result` or a keyword.
Scalar `if`/`else` expressions are allowed in bodies with braced branches and
optional `else if` chains, without nested statements.
The domain, generated `requires` and `ensures`, and any reviewed `ensures`
remain expression-only, without blocks, conditional expressions, or statements.
The gate checks syntax and scope, limits each input expression or body to 4,096
ASCII characters and bounds nesting. Core checks inferred types and verifies
the resulting atoms.
Imports, calls, assignments, mutable state, storage, FFI, UI, aliasing,
loops, returns, comments in projection bodies, and dynamic dispatch are out of profile.
Generated headers may include `//` comments, repeated conditions (conjoined),
and an empty `effects: [];` declaration anywhere before `body:`.

The checked-in pilot uses generated, intent-origin contracts and three
expression-only pairs from [Lane D at 02c1495a](https://github.com/mumei-lang/mumei-demo/tree/02c1495a269d413148e6575a51d2ed0ce467d15e/lane_d/cases).
The original pilot manifest is unchanged: it still excludes Go slices clone,
Python dedent, and Python calendar. This is a small pilot, not statistical
evidence, coverage of all five audit languages, an evaluation of LLM generation
cost, or proof of the original host-language implementations. Projection
correspondence is unchecked.

The separate [Rust held-out corpus](../tests/fixtures/field_effectiveness/rust_heldout_corpus.json)
uses two synthetic scalar guard pairs and saved weak candidates. A reviewed policy
strengthens the withdrawal contract; no reviewed clause is supplied for the paging
contract. These cases test refinement and attribution, not live extraction quality.

The separate [structured and Solidity corpus](../tests/fixtures/field_effectiveness/structured_and_solidity_corpus.json)
admits the original Lane D `cpython-calendar` pair with a `let` block in its
fixed projection. It also includes three held-out synthetic Solidity-style
scalar pairs (authorization, balance and allowance, and a fee cap). The
[intent notes](../tests/fixtures/field_effectiveness/structured_and_solidity_intent.md)
describe the scope and provenance of the frozen cases and saved contracts.

```sh
python -m agent.field_effectiveness tests/fixtures/field_effectiveness/structured_and_solidity_corpus.json \
  --mumei-bin /absolute/path/to/mumei --output-dir structured-field-evidence
```

### Opt-in controls during live extraction

Use `extract-spec --generate --target-signature 'increment(x: i64) -> i64'
--strengthen-with-controls` with the usual input and output options.
`--target-signature-file` also works. Core checks vacuity and runs negative
controls on the generated target. If Core reports vacuity or no mutants are
killed and at least one survives, the model can propose an additional scalar
postcondition. The model sees the target signature and structured feedback
only, not the generated body, a reference implementation, or raw diagnostics.
Surviving mutants are identified by kind and site; the original literals
and operators from the generated body are omitted.
The agent preserves the generated body and existing clauses and keeps an
addition only if the candidate passes both checks.

`--max-strengthening-attempts` accepts 1–3 proposals (default 1). The spec JSON
adds a `generation_controls` object with `generation_wall_seconds` (code
generation and ordinary refinement), `strengthening_wall_seconds` (proposals
and their rechecks, excluding the initial controls), `strengthening_attempts`,
and `initial` and `final` vacuity/mutation results. The final results describe
the emitted code, not a discarded candidate. If the opt-in checks do not pass,
the command exits nonzero; an already-generated artifact may still be written.
Empty or invalid proposals are discarded. A proposal timeout ends strengthening,
retains the previously generated code and report, and leaves the controls unmet.
If combined with `--forge`, forge is not run when generation or controls fail.
Without the flag, neither the probes nor the output fields are added. This
feedback is not independent intent evidence, paired bug discrimination, or
host/projection correspondence.

## Manifest and refinement

The manifest has `schema: "mumei-agent.field-corpus/v1"` and a `cases` array.
An excluded row contains only `id` and `exclusion`. An admitted row has
`id`, `target_signature`, `domain`, `buggy_body`, `fixed_body` and
`generated` (relative path or null for missing output). Optional fields are
`human_edit_count` (observed manual edits, null if unmeasured) and `review`
(relative JSON path). A review contains `source` (independent intent reference)
and `ensures` (one explicitly reviewed clause); the runner cannot verify that
the source really is independent. Keep these references inside the corpus
directory. No LLM is required to replay saved extraction artifacts.

First prove that the frozen domain implies the extracted requirements. A
refuted implication is overstrict, not permission to test on a narrower domain.
Then check the same postcondition and domain against both bodies. Core's
certificates must report the same integer encoding for the domain check and
both bodies to establish discrimination. A refutation of the fixed body can
establish postcondition overstrictness when its encoding matches the domain
check, even if the buggy body is not comparable. A bitwise operator can
select `bv64` instead of `int`.

Core's vacuity check and negative controls run separately on the fixed projection:
running the health check as part of the paired verdict could mask a genuine
refutation when a mutant of the buggy body satisfies the contract.

- `discriminating`: fixed proof, buggy refutation, no detected vacuity, and
  completed controls (a zero-mutant result does not count as a killed mutant).
- `vacuous_or_weak`: the fixed proof has a vacuity signal or only surviving
  controls where the contract also proves the known-bad pair.
- `non_discriminating`: both bodies prove and the available evidence does not
  establish vacuity; the contract may still reject some other mutants.
- `overstrict`: the generated requirements exclude some frozen-domain inputs,
  or the fixed body's postcondition is refuted.
- `unsupported`: excluded, unsupported, or incompatible with the gate.
- `inconclusive`: missing or indeterminate proof/control evidence.

On a weak or non-discriminating attempt, conjoin the reviewed clause (or replace
literal `true`) and rerun both bodies and controls once. Without a useful
reviewed clause, emit `underspecified_intent` for human review rather than
inferring intent from the fixed body. The original and refined attempts are
preserved independently.

## Report and next steps

`report.json` contains admission, initial and final paired verdict distributions
(proof, refutation, unknown, timeout, unsupported, out-of-profile, and not run),
classifications, per-case/run wall time, provided human-edit totals and their
coverage, and SHA-256 pins for exact input and Core output artifacts. Shape and
generation status are reported separately from solver verdicts. Rates give
numerators and denominators: checked signatures; determined non-vacuity;
classifiable in-profile cases for overstrictness; and analyzed final mutants
for mutation discrimination. Unknown denominators produce null rates.

Each row adds a `failure_stage` for the final outcome, in precedence order:
`none` (discriminating), `out_of_profile`, `generation` (missing, mismatched or
unsupported candidate/projection), `domain_overstrict`, `postcondition_overstrict`,
`underspecified_intent`, `contract_weak`, or `inconclusive`. The summary counts
all stages (including zero counts) and lists sorted `underspecified_intent_cases`
from the refinement candidates. Every row has `correspondence_status: "unchecked"`:
the gate does not prove correspondence to the host source. These fields do not
change verdicts or acceptance.

A proof or refutation requires agreeing live Core process, structured report,
and solver certificate; proofs must come from fresh Z3 evidence. An empty
clause-result list is accepted only for a literal `true` postcondition. An
unknown, timeout, unsupported fragment, skipped
clause, or missing certificate is not a proof. Pinning is for replay and
integrity, not an independent certificate acceptance decision.

Follow-ups:
1. Measure scalar pairs sourced from real Rust and Solidity projects with independently sourced intent.
2. Validate host/projection correspondence separately and blind intent authoring
   to the fixed implementation; test controls on a larger held-out corpus.
3. Capture generation latency and editing events directly in a live extraction
   run, and wire reviewed intent proposals and paired results into the existing
   interactive refinement workflow. Do not automatically use fixed-body details
   as intent.

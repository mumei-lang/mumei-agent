# External verifier pilot: Z3 CLI

Candidate: Z3 CLI, exercised only as an external process through the C11 verifier-adapter schedule.

Assessment summary:

| criterion | pilot result |
|---|---|
| license | MIT; redistribution/CI use is compatible in principle |
| maintenance | actively maintained upstream; local version must be pinned explicitly |
| CI/toolchain | available as a binary, but not guaranteed on every host; absence must stay fail-closed |
| runtime cost | subprocess startup and solver runtime; bounded by host timeout and memory policy |
| independence | weak for Mumei assurance because Core already uses Z3; useful as an execution-boundary pilot, not as independent semantic evidence |
| verdict trust | stdout markers are adapter self-reports only; they are not Evidence acceptance |

The regression pilot in `tests/test_fixture_adapter_schedule.py` covers both boundaries:

1. **Input-contract fail-closed** (`test_z3cli_pilot_fails_closed_without_source_input_contract`): a request declaring the raw solver format `smtlib2/v1` is rejected before dispatch — the host feeds only the declared mumei source-text input contract, and adapters must consume that.
2. **Execution boundary, closed 2026-12-02** (`test_z3cli_pilot_executes_real_solver_*`): the schedule lane drives the real Z3 binary as a grandchild process end-to-end — declared stdin feed of the source bytes, adapter-side extraction of the embedded smtlib2 block (`tests/fixtures/z3cli_adapter.py`), real solver stdout matched by declared verdict markers, correct selection on `unsat` and correct non-selection on `sat` and on input-contract violation (exit 65, never vacuous). One environment note: the attempt runner's process-spawn enforcement requires the manifest to also declare `filesystem.read`; a spawn-only permission set fails closed in the sandbox (exit 2) — both permissions are legitimately needed anyway since the solver binary must be read to be executed.

What this closes and what it does not: argv execution, stdin feeding, timeout enforcement, exit-code selection and marker normalization are now claimed — for the execution boundary only. Nothing is promoted to proof, Evidence acceptance or grade, and the promotion question is answered negatively by design, with the gap list:

- **Independence**: Z3 CLI shares the solver family with Mumei Core; even a perfect pipe adds execution isolation, not independent semantic evidence.
- **Self-report shape**: stdout markers are adapter-visible solver text, not machine-checkable proof artifacts; there is nothing for a consumer to re-verify beyond rerunning the same solver.
- **Input correspondence**: the embedded-block extraction is a pilot fixture, not a translation of mumei semantics; `correspondence_status` stays `assumed`.

Adoption recommendation: keep Z3 CLI as a non-promotable pilot only. A future candidate that changes this verdict must bring (a) independent semantics or proof infrastructure and (b) an artifact a consumer can re-verify offline, so the evidence path is more than re-execution of the same solver family. The execution-boundary lane closed here is the reusable substrate for that candidate: manifest, argv/stdin feed, markers, sandbox enforcement and negative controls all carry over unchanged. The 2026-12-24 candidate reassessment recommends cvc5 CPC + Ethos for a narrow artifact-transport feasibility pilot and explains why Alethe/Carcara, LFSC, Dafny, Verus and Kani do not currently satisfy this boundary: [offline-recheckable verifier candidates](analysis/2026-12-24-offline-recheckable-verifier-candidates.md).

## Evidence-acceptance probe, closed 2026-12-02 (mumei#1648)

`tests/test_z3cli_evidence_acceptance_probe.py` shapes a **live** z3cli adapter execution (real z3 child, real `unsat`) as a `mumei.verification-evidence/v1` record with the honest correspondence status `assumed` and presents it to real Core's `mumei evidence accept`. The pinned boundary of self-reported solver evidence:

| scenario | pinned verdict |
|---|---|
| proof-grade floor, consumer trusts only validated correspondence | **inconclusive** — never accepted; the claim is undecidable for the consumer, not affirmatively false |
| same floor, consumer explicitly opts into `assumed` correspondence | **accepted** — the trust path is consumer-declared, not producer-claimed; the producer cannot force it |
| correspondence declared `unsupported` | **rejected** — affirmative failure regardless of other pins |
| requirement pinning a wrong subject digest | **rejected** — negative control on the pin machinery |

Two representation-level discoveries the format itself enforces: `unsupported` correspondence must be declared in both relation and status (one-sided declarations are representation errors), and it requires a degraded `result` — a record cannot claim both "cannot map" and "established". The schema makes inconsistent self-reports unrepresentable, which is exactly the load-bearing property for non-independent producers.

This closes the issue's acceptance path: z3cli evidence flows through the documented trust path and lands exactly where the independence analysis says it must — consumer-opt-in acceptance at best, never implicit proof-grade. The follow-up candidate question is assessed separately in [offline-recheckable verifier candidates](analysis/2026-12-24-offline-recheckable-verifier-candidates.md); the lanes closed here (execution boundary + evidence acceptance) are the reusable substrate.

## Artifact capture transport lane, implemented 2026-12-24

The schedule lane now implements the first transport slice of the [artifact transport and consumer checker design](analysis/2026-12-24-artifact-transport-consumer-checker-design.md). A host-owned argv-map entry may declare exactly one artifact stream:

```json
{
  "cvc5cli-pilot": {
    "argv": ["/absolute/cvc5cli_adapter.py", "/absolute/cvc5"],
    "stdin": "source",
    "artifact_stream": "fd-append-argv/v1"
  }
}
```

`fd-append-argv/v1` is valid only with `"stdin": "source"`. At dispatch the host creates a pipe, appends the decimal write descriptor as the final target argv element, passes only that descriptor to the child and drains it concurrently with stdout/stderr. Capture is host-bounded at 16 MiB and records retained bytes, SHA-256, completeness and oversize only. Artifact bytes never enter the `mumei.attempt-schedule/v1` document, diagnostics or logs.

`verify-schedule --export-artifact-capture DIR` exports only the selected attempt as the fixed bundle:

```text
capture-manifest.json
source.mm
evidence.json
artifact.bin
```

The manifest schema is `mumei.artifact-capture/v1`. The capture directory must be distinct from the evidence-acceptance export directory, must not overwrite declared inputs or outputs, and is cleared before dispatch under fixed-name/no-symlink ownership rules so a failed run cannot inherit a prior successful bundle. Because `source.mm` contains exact source bytes, treat the directory with the same confidentiality as the source input.

This lane is byte transport evidence only. It is not artifact validation, Evidence acceptance, semantic-correspondence validation, proof-grade authority or adapter adoption. Consumer-side policy validation and offline rechecking are the separate `external-artifact-recheck` lane documented below.

## External artifact consumer recheck lane, implemented 2026-12-24

`python -m agent external-artifact-recheck` implements the consumer side of the artifact design for the cvc5 CPC pilot shape:

```text
python -m agent external-artifact-recheck \
  --bundle /path/to/capture \
  --policy /path/to/policy.json \
  --checker /path/to/ethos \
  --checker-signature-root /path/to/cpc-signature \
  --output /path/to/report.json
```

The consumer-owned policy schema is `mumei.external-artifact-consumer-policy/v1`; the report schema is `mumei.external-artifact-recheck-report/v1`. The lane validates fixed capture members and digest pins, decodes bounded duplicate-free Evidence JSON, binds adapter/source/specification/witness digests, extracts the line-delimited SMT-LIB block, validates the narrow non-incremental input contract and validates the complete-stdout CPC envelope before any checker execution. The checker input file is the strict proof body with only the leading `unsat` line and outer parentheses removed; digest pinning always covers the complete stdout artifact before that extraction. Checker execution is fixed to `--require-proof-of-false`, `--include=<signature-root>/Cpc.eo` and `--reference=<tempdir>/input.smt2`; there is no policy-supplied argv tail.

The checker runs through `AttemptRunner` with the declared timeout and memory ceiling, empty environment, closed stdin, network isolation, filesystem-write isolation, Landlock read isolation extended to the signature root and temporary input directory, and a zero core-file limit. Acceptance requires exit 0, stdout exactly `correct\n`, empty stderr and untruncated collectors. Checker diagnostics never enter the report.

The recursive signature manifest digest is SHA-256 over `<file sha256>  ./<portable relative path>\n` records in byte-wise path order, bounded at 256 regular files, 1 MiB per file and 4 MiB total. Symlinks, hard-linked files, special files, non-portable names and missing `Cpc.eo` fail closed. The executable digest pins that file only; dynamic loader and runtime libraries remain host TCB, as the design states.

The command writes a report whenever the consumer policy and CLI input paths are well formed, including `not_rechecked` outcomes. Digest, terminal-state and exit-code fields are explicit JSON nulls when the corresponding member or checker stage was unavailable; they are never zero-filled synthetic evidence. `--output` must not overwrite declared inputs and must not be placed inside the capture bundle or signature root. Process exit status is 0 only for `outcome: "rechecked"` and 1 otherwise or for static input errors. A successful report means only that the pinned complete cvc5 stdout artifact, strict input bytes, Evidence specification digest and pinned Ethos/CPC check are consistent. It does not validate `.mm` semantic correspondence, producer authenticity, freshness, Evidence acceptance, proof grade, Core acceptance authority, CPC calculus soundness, organizational checker independence or runtime-library pinning; those remain in `checks_not_performed`.

## cvc5 CPC pilot adapter and live feasibility lane, implemented 2026-12-24

The pilot is two-stage: semantic correspondence is validated first, and `established` Evidence is assembled only afterwards. Both fixtures are test/pilot infrastructure, not an adopted production backend. The marker-block carrier that the first version of this adapter used is retired; the `mumei.external-artifact-consumer-policy/v1` recheck of v1 captures is unchanged.

`tests/fixtures/cvc5cpc_two_stage.py` is the producer wrapper:

```text
cvc5cpc_two_stage.py --bundle DIR --cvc5 PATH --core PATH --requirement PATH --output DIR
```

It reads the Core-exported correspondence bundle once and runs the independent validator on those bytes. Unless the outcome is `validated`, it writes only `validation-report.json`, runs no solver and emits no Evidence. Otherwise the same solver input bytes go to cvc5's stdin and into the capture. `tests/fixtures/cvc5cpc_adapter.py` runs cvc5 with fixed arguments and emits no Evidence itself:

```text
--produce-proofs
--no-proof-allow-trust
--dump-proofs
--proof-format-mode=cpc
--proof-print-reference
```

A solver nonzero exit, `sat`/`unknown` output or a malformed proof envelope leaves no Evidence and no capture. The output directory, which must be absent or empty and outside the bundle, is the consumer package:

```text
correspondence/          the four validated bundle members
validation-report.json
capture/                 mumei.artifact-capture/v2
acceptance/              requirement.json, evidence.json, acceptance.json
```

The Evidence identifies the `.mm` source as subject and the semantic contract's `specification_sha256` as specification, uses `integer_model: wrapping_i64`, declares `correspondence.status: validated` with edge value `validated_by_independent_structural_reencoding`, and carries two external witnesses: `cvc5.cpc-proof/v1` (artifact digest) and `mumei.semantic-correspondence-report/v1` (report digest). The wrapper feeds Core `evidence accept --stdin` the exact Evidence bytes, with an empty environment. The exit status is 0 only when Core exits 0 with an evaluated `mumei.evidence-acceptance/v1` descriptor whose verdict is `accepted` and whose `evidence_fingerprint` is the digest of those bytes; otherwise the package stays for inspection.

`mumei.artifact-capture/v2` adds a `solver-input.smt2` member and its `solver_input` manifest digest. Recheck it with a `mumei.external-artifact-consumer-policy/v2` policy, which has `"input_extraction": {"kind": "solver-input-capture-member/v1"}` and no markers and is otherwise the v1 shape. The report is `mumei.external-artifact-recheck-report/v2`, which adds `capture.solver_input_sha256`. The v2 recheck binds the solver input to the capture manifest instead of the Evidence specification digest, and requires exactly one proof witness and one correspondence-report witness. It checks only the shape of the report witness: `semantic_correspondence` stays in `checks_not_performed`, so a consumer must still rerun the validator and compare digests. The composite gate below does that.

`tests/test_cvc5cpc_adapter.py` and `tests/test_cvc5cpc_two_stage.py` pin the contract with fake cvc5, Core and checker executables. `tests/test_cvc5cpc_feasibility.py` is the opt-in live lane: real cvc5, real Core acceptance and real Ethos, with corrupted-proof and mismatched-source controls. It needs `--cvc5-bin`, `--ethos-bin` and `--cpc-signature-root`; CI does not implicitly install or trust those binaries. It was last run with cvc5 1.5.0 and Ethos `74756fb0c4a8be42e0867c4fb718c012172d5507`.

This result does not justify backend adoption, default routing, proof-grade promotion, organizational checker independence or runtime-library pinning. Those remain separate adoption-gate questions.

## Independent semantic-correspondence validator

`python -m agent semantic-correspondence-recheck` checks a bundle written by `mumei evidence export-smt-correspondence` ([format](https://github.com/mumei-lang/mumei/blob/develop/docs/SEMANTIC_CORRESPONDENCE_FORMAT.md)):

```bash
python -m agent semantic-correspondence-recheck \
  --bundle /path/to/correspondence \
  --output /path/to/report.json
```

It re-parses `source.mm` with its own bounded parser for the profile named by the manifest's `source_profile` (`mumei.pure-i64-comparison-bitvector/v1` or `mumei.pure-i64-arithmetic-bitvector/v1`), recomputes the specification, implementation and obligation identities, re-encodes the counterexample script and requires the parsed `solver-input.smt2` to equal it. Only comments and whitespace are normalized. It calls neither the Core parser or encoder nor a solver. The report is `mumei.semantic-correspondence-report/v1` ([schema](../schema/semantic-correspondence-report-v1.schema.json)); exit status is 0 only for `outcome: "validated"`.

The arithmetic profile adds binary `+ - * / %` to body integer expressions (`/` and `%` not inside `if` conditions) and a boolean `requires` with the same grammar as `ensures`, without `result` or arithmetic. Operators map to `bvadd`, `bvsub`, `bvmul`, `bvsdiv` and `bvsrem`. Every `/` and `%` in the body adds a definedness obligation (divisor non-zero and not `MIN / -1`), guarded by its `if` path, which is conjoined with the postcondition before negation. A prefix `-` must be adjacent to its digits; unary `-` on anything else is rejected. `requires` is a trusted caller precondition. Only a literal `false` is rejected structurally (`vacuity_control_unsupported`); whether another `requires` is unsatisfiable remains the Core verifier's vacuity check. The profile encodes wrapping machine arithmetic, so it can legitimately disagree with the Core verifier's `Int` semantics (for example on `+` overflow). It is pilot-only like the comparison profile and promotes nothing.

`validated` says only that this validator's re-encoding matches the bundled solver input. The command does not change Evidence `correspondence.status`, and it does not establish claim truth, proof-artifact validity, Evidence acceptance, producer authenticity, freshness, proof grade, Core acceptance authority, correctness of the compiler encoder or of this validator, or organizational independence. The report's `validator.implementation_sha256` covers the validator module file only.

## Composite consumer gate

`python -m agent external-evidence-composite-gate` takes the consumer package the two-stage pilot writes and the consumer's own `--policy`, `--artifact-policy` (v2), `--requirement`, `--core`, `--checker` and `--checker-signature-root`. Those six inputs must lie outside the package. It reports `established` only when all of these hold over one set of bytes, each member read once:

- the package layout is exact, with no missing, extra or symlinked member;
- the pinned validator, rerun by the consumer, returns `validated` and reproduces `validation-report.json` byte for byte;
- the capture's `source.mm` and `solver-input.smt2` are the validated bytes, and the v2 artifact recheck returns `rechecked`;
- the Evidence subject, specification, obligation, semantics, correspondence status, assumptions, exclusions, adapter and tool match the semantic contract and the consumer policy;
- the Evidence witnesses are exactly the proof artifact and the rerun report;
- the recorded acceptance answers these Evidence bytes, the consumer requirement lists only `validated` in `correspondence_status`, and the consumer's Core accepts the Evidence.

The composite policy has schema `mumei.semantic-correspondence-composite-policy/v1`:

```json
{
  "schema_version": "mumei.semantic-correspondence-composite-policy/v1",
  "source_profile": "mumei.pure-i64-comparison-bitvector/v1",
  "validation_method": "independent-structural-reencoding/v1",
  "validation_report_schema": "mumei.semantic-correspondence-report/v1",
  "edge_correspondence": "validated_by_independent_structural_reencoding",
  "validator": {"id": "mumei-agent.semantic-correspondence-recheck", "version": "<version>", "implementation_sha256": "<64 hex>"},
  "witness_types": {"proof_artifact": "cvc5.cpc-proof/v1", "correspondence_report": "mumei.semantic-correspondence-report/v1"},
  "adapter": {"id": "cvc5cpc", "version": "<version>", "protocol_version": "1"},
  "tool": {"name": "cvc5", "version": "<version>"}
}
```

`source_profile` is either validator profile and must equal the rechecked bundle's profile. For the arithmetic profile the Evidence `assumptions` must also include `requires_clause_is_a_trusted_caller_precondition`.

The report is `mumei.semantic-correspondence-composite-report/v1` (`schema/semantic-correspondence-composite-report-v1.schema.json`). The exit status is 0 only for `established`. `semantic_correspondence` leaves `checks_not_performed` because the validation method succeeded, not because the solver answered `unsat` or the proof checked. `core_role` is `evidence_representation_acceptance_only`: Core does not check the foreign proof, and the result grants no proof grade or acceptance authority.

Consumers may also opt into fail-closed producer signature and key revocation checks over `capture/evidence.json` using `--producer-key` and `--producer-signature` (plus optional `--expected-producer-key`, `--key-registry` / `--registry-signature` / `--registry-key`, `--revocation-list` / `--revocation-signature` / `--revocation-key` / `--min-revocation-version`, `--reference-time`, and `--max-age-seconds`). `--revocation-list` and `--key-registry` require `--expected-producer-key` so the consumer-pinned raw `--producer-key` is bound out-of-band to its key id before revocation or registry lookup. Consumer trust-anchor files (`--revocation-list`, `--revocation-signature`, `--key-registry`, `--registry-signature`) must lie outside `--package`. When omitted, default behavior is unchanged and `producer_authenticity` and `freshness` remain in `checks_not_performed`. When opted in, missing or invalid signatures, unpinned/unregistered/expired keys, revoked keys, tampered/malformed/stale revocation lists, or stale envelopes fail closed (`not_established`, exit 1); `key_authenticity` and `key_revocation` remain listed in `checks_not_performed` unless their corresponding trust anchors are verified.

## cvc5 CPC proof-production coverage matrix, measured 2026-12-25 (#1774)

`agent/cvc5_cpc_coverage_matrix.py` and `scripts/run_cvc5_cpc_coverage_matrix.py` provide a reproducible coverage-matrix harness (`mumei.cvc5-cpc-coverage-matrix-report/v1`, schema [`schema/cvc5-cpc-coverage-matrix-report-v1.schema.json`](../schema/cvc5-cpc-coverage-matrix-report-v1.schema.json)) pinning cvc5, CPC signature manifest, and Ethos checker identities.

The 2026-12-25 measurement ([analysis](analysis/2026-12-25-cvc5-cpc-coverage-matrix.md), [pinned evidence](evidence/2026-12-25-cvc5-cpc-coverage-matrix/matrix-report.json)) verified base `QF_LIA` (5/5) and linear/comparison/bitwise `QF_BV` (5/5) fixtures plus all seven negative controls (`corrupted_proof`, `wrong_reference_input`, `truncated_artifact`, `truncated_proof_body`, `checker_version_drift`, `signature_manifest_drift`, `trust_step`), kept `QF_NIA`, `LIA` quantifiers, and `QF_AUFLIA` as `pilot_only_smoke`, and recorded bitblasted 8-bit `bvudiv`/`bvurem` (`12.4 MiB` proof, Ethos OOM at `512 MiB`) and incremental/recursive/multi-query SMT-LIB shapes as `unsupported`. This unblocks evaluating Logos as a stronger consumer-side reference checker candidate over the same pinned base artifacts; it does not adopt a backend or promote proof grade.

## Logos consumer-side CPC checker evaluation, measured 2026-12-25 (#1775)

`agent/logos_cpc_evaluation.py` and `scripts/run_logos_cpc_evaluation.py` compare **Logos** (`cvc5/logos`, Lean 4 formally verified CPC proof-rule core) against the pinned Ethos baseline over the `#1774` corpus (`mumei.logos-cpc-evaluation-report/v1`, schema [`schema/logos-cpc-evaluation-report-v1.schema.json`](../schema/logos-cpc-evaluation-report-v1.schema.json)).

The 2026-12-25 measurement ([analysis](analysis/2026-12-25-logos-cpc-checker-evaluation.md), [pinned evidence](evidence/2026-12-25-logos-cpc-checker-evaluation/evaluation-report.json)) found that raw Logos rejects `8/8` base `--proof-print-reference` artifacts (`parse_error`, because Logos ignores `reference`/`include` and omits external declarations), while consumer-bound Logos agrees with Ethos on `20/20` rows (`8/8` base `QF_LIA`/`QF_BV`, `6/6` non-stress smoke rows, `12.4 MiB` `QF_BV_DIV_STRESS` timeout at `30 s`) and passes `8/8` negative controls (including `incomplete` exit `2` on `lambda`). Because Logos lacks native `--reference` binding, requires a `4096 MiB` `RLIMIT_AS` floor (crashing at Ethos's `512 MiB` ceiling), and shares the `cvc5` organization, the recommendation is **`keep_as_research_lane`** while tracking Kairos and Pathos. No default routing, Seal Grade, Proof Certificate, or Core acceptance changes are made.

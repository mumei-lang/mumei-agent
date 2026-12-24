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

This lane is byte transport evidence only. It is not artifact validation, Evidence acceptance, semantic-correspondence validation, proof-grade authority or adapter adoption. Consumer-side policy validation and offline rechecking remain the separate `external-artifact-recheck` implementation slice.

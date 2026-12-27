# Audit Contract Reference

## Cross-project harness vocabulary

`mumei-lang/mumei/docs/CROSS_PROJECT_ROADMAP.md` is the single top-level roadmap. Agent docs and MCP contracts use the same canonical field names: `harness_contract`, `intent_fidelity`, `artifact_paths`, `budget_policy_fingerprint`, and `lean_verified`. Audit/spec tooling additionally uses the stable audit keys `spec_health_issues`, `verification_violations`, `verification_status`, `cross_validation_gaps`, `next_steps`, `migration_hints`, `healed_files`, `heal_errors`, and `trusted_atoms`, plus `contradiction_type` values `spec_internal`, `spec_overconstraint`, `spec_vacuity`, and `spec_vs_code`; do not introduce aliases in README, CLI help, or MCP tool descriptions.

`uv run mumei-agent audit --code-file ... --auto-migrate --auto-heal` and MCP `scan_and_fix` are the same no-`.mm` contract: `audit` emits `spec_health_issues` / `verification_violations` / `verification_status` / `cross_validation_gaps` / `next_steps`, `migrate-suggest` emits `migration_hints`, and `heal` records `healed_files` / `heal_errors`.

## No-.mm entry: one audit contract

`uv run mumei-agent audit --code-file ... --auto-migrate --auto-heal` and MCP `scan_and_fix` are the same contract. They both run the same three-stage path:

1. `audit`: accept existing code only, extract candidate specs, and classify findings.
2. `migrate-suggest` / `--auto-migrate`: emit `.mm` skeleton guidance only for findings that need migration.
3. `heal` / `--auto-heal`: run self-healing on those generated skeletons and report the outcome.

Canonical result keys are fixed as follows:

Language support is split into two layers:

| Layer | Scope | Supported languages |
|-------|-------|---------------------|
| Layer A (spec extraction) | `extract-spec --code-file`, `extract_spec_from_code` MCP, LLM/regex-based NL spec extraction | `rust`, `c`, `cpp`, `go`, `python`, `javascript`, `typescript`, `java`, `solidity` |
| Layer B (Z3 strict verification) | `validate-code`, `validate-spec-to-code`, `validate-code-to-spec`, `audit`, `scan_and_fix` MCP | `python`, `rust`, `typescript`, `go`, `solidity` |

Layer A uses LLM and regex heuristics to extract natural-language specifications from code. Layer B uses Z3 SMT solver and deterministic foreign-code parsers for strict contract verification. Languages supported only by Layer A (c, cpp, java, javascript) can be used for spec extraction but will receive an informative error if passed to Layer B tools.

`audit`, `validate-code`, `validate-spec-to-code`, `validate-code-to-spec`, and MCP `scan_and_fix` use the same fixed keys for all five Layer B languages; Rust overflow/bounds findings, TypeScript null/undefined findings, Go bounds/nil/overflow findings, and Solidity `uint256`/`int256` overflow and array-bounds findings appear in `verification_violations` with Z3 counterexamples when the deterministic parser can prove an unsafe path. Solidity support covers function-level pre/postconditions and 256-bit overflow/bounds; Layer B also emits advisory heuristic warnings for reentrancy / Checks-Effects-Interactions and missing access control, backed by a guard-state-machine trace and suppressed when `nonReentrant`/manual-lock guards are present. The missing-access-control warning is also skipped for a function that only acts for the caller — it indexes state by `msg.sender`, passes `msg.sender` as an argument, pays `msg.sender`, or uses `msg.value` (an `emit` argument does not count). The guard-trace certificate's access-control obligations stay `unknown` for verification purposes by default; `audit --enable-lean-bridge --mumei-lean-repo <path>` runs the optional mumei-lean bridge (`run_lean_bridge_and_merge_proof_cert`) that merges `lean_verified` results into the emitted proof certificate. The flag only applies to Solidity audits and is a no-op without `--mumei-lean-repo`; it is CLI-only today — MCP `scan_and_fix` does not expose it. LLM credentials are optional: when no key is configured, the deterministic parser still extracts signatures, safety preconditions, and postcondition candidates.

By default Layer B checks each extracted contract against a `trusted` atom with an empty body, so the function body itself is never verified. `audit --enable-body-port` adds that check: the LLM translates each function body to Mumei as written, and mumei verifies the translation against the extracted contract, with the file's other atoms as trusted callees. Each atom gets a `body_ports` entry with `function`, `outcome` (`proven`, `refuted`, `inconclusive` or `not_ported`), `reason`, `body` and any `counterexample`. A `refuted` port adds a `body-port:` line to `verification_violations` and sets the status to `refuted`. Treat it as evidence to check against the native code, because the translation can differ from the original. The LLM sees only the function's source, its pinned signature and contract, and the other atoms. Its reply may supply only the body: replies that declare atoms, import modules or restate a contract are recorded as `not_ported`. Go and Rust ports are verified with `mumei verify --check-i64-overflow`, because their native integers are 64-bit: a body `+`, `-` or `*` that can leave the range of its integer type refutes the port, while the contract keeps unbounded arithmetic. Unsigned parameters (`u8`…`usize`, `uint`…`uintptr`, `byte`) are pinned as `u64`, and mumei checks an operation on them against the `u64` range instead, so `x - 1` on a `uint` refutes at `0` and a function that mixes `x: i64` and `tag: u8` still checks `x + 1` against `i64`. A Rust function with a 128-bit integer (`u128`, `i128`) in its signature is verified unbounded. Python, TypeScript and Solidity ports keep unbounded integers. The entry's `integer_semantics` is `i64` or `unbounded`; a mumei that does not know the flag is retried without it and records `unbounded`. Without LLM credentials every file records a single `not_ported` entry. The flag is CLI-only; MCP `scan_and_fix` does not expose it. Before the source goes to the LLM, and before the returned body, diagnostics and counterexamples are written to `body_ports`, `agent/secret_redaction.py` replaces the values of environment variables registered as sensitive, provider token formats (AWS, GitHub, OpenAI-style `sk-`, Slack, Google API keys, JWTs, private-key blocks) and string literals assigned to credential-like names (`password`, `secret`, `token`, `api_key`, ...) with `<redacted>`. The redaction is pattern-based, so a credential that matches none of these shapes still goes through; review such code before enabling the flag.

`audit --enable-native-replay` checks findings against the native code. For each extracted atom whose parameters are integers, booleans or integer arrays and whose result is an integer or a boolean, it calls the real Python, TypeScript, Go or Rust function on the body-port and foreign-verifier counterexamples, then fills up to twelve inputs in all with boundary inputs (each parameter at 0, 1, -1, 2, 7, 100 and -100 with the others at zero); counterexamples come first, so a function with twelve of them gets no boundary inputs. It then pins the inputs and the native result into an atom with the extracted contract and asks mumei whether the result meets it. Each run gets a `native_replays` entry with `function`, `input`, `source` (`body_port`, `counterexample` or `boundary`), `native`, `verdict` and `reason`. A `violates` verdict adds a `native-replay:` line to `verification_violations` and is counted in `finding_counts["confirmed"]`, a subset of `code`. A refuted body port whose counterexample the native code meets is marked `native_replay: not_reproduced` and its `body-port:` finding is dropped; a proven port whose function violates the contract natively is marked `port_mismatch`. `raised` means the native code threw on an input the contract admits, and is reported without failing the audit. Boundary inputs outside `requires` are left out. The harnesses are fixed templates run on a temporary copy of the file (Python and TypeScript), the Go module or the Cargo crate; Rust runs in release mode, so integer overflow wraps as in a shipped binary. Methods, generics and other parameter types are recorded as `unsupported`. Sensitive environment values are redacted from `native_replays` and the findings, numbers included, and a native exception is recorded by its type name only. The flag executes the audited code on the local machine, so only enable it for code you would run. It is CLI-only.

`audit --enable-summaries` runs each declared `*-summaries` produce route on the collected source units and records its declared manifest metadata under `summary_audits`: one entry per unit with `route`, `unit` (the package directory for Go — one manifest per directory — or the single source file for TypeScript/Rust/Solidity), `status` (`emitted`, `skipped_no_helper`, or `failed`), and for emitted entries the manifest's `context_key` and `function_count`. Manifest bytes are never stored. Go units record `skipped_no_helper` unless `--go-types <path>` names a provisioned `tools/go-types` binary. Entries are advisory: a failed or skipped unit never lands in `errors` and never flips `success`. The flag is CLI-only; MCP `scan_and_fix` does not expose it.

| Key | Meaning |
| --- | --- |
| `spec_health_issues` | Spec-only contradictions, overconstraints, vacuity, or ambiguity in extracted/provided specs; these do not require existing-code execution to be meaningful. |
| `verification_violations` | Existing-code bugs or unsafe paths found before `.mm` migration by checking inferred/extracted contracts against the source. |
| `verification_status` | Machine-readable code-safety verdict for the audited source: `verified`, `refuted`, `unverifiable`, or `no_runtime_atoms`. `no_runtime_atoms` means the module exposes no runtime function implementations to atomize; it is absence of verification input, never successful verification coverage. |
| `cross_validation_gaps` | Spec↔code mismatches: missing constraints, stronger/weaker behavior, or cross-spec drift that still needs migration or review. |
| `next_steps` | The human-review entrypoint: prioritized actions and commands reviewers should run before accepting migration or healing evidence. |
| `migration_hints` | `.mm` skeleton advice produced by `migrate-suggest` / `--auto-migrate` for functions attached to violations or gaps. |
| `healed_files` | Generated `.mm` skeleton files that the self-healing loop rewrote or accepted successfully. |
| `heal_errors` | Per-skeleton self-healing failures and diagnostics; these never change the meaning of the audit findings. |
| `trusted_atoms` | Advisory findings (severity `warning`, each with `file`/`atom`/`line`) for every `trusted atom` declaration found in `.mm` sources under the audited path — trusted atoms bypass Z3 verification, so an audit must surface them instead of passing silently. They never land in `errors` and never flip `success` or `files_with_issues` on their own. |
| `summary_audits` | Directory audits with `--enable-summaries`: per-unit declared summary metadata (`route`, `unit`, `status`, `context_key`, `function_count`) from each `*-summaries` produce route. Advisory — statuses never flip `success` and manifest bytes are not stored. |

```mermaid
flowchart TD
    input["Existing code only"] --> entry["audit --code-file ...<br/>MCP scan_and_fix"]
    entry --> classify["Classify findings<br/>spec_health_issues<br/>verification_violations<br/>cross_validation_gaps<br/>next_steps"]
    classify --> clean["No findings"]
    clean --> done["Done: no .mm migration required"]
    classify --> findings["Findings require migration or review"]
    findings --> review_gate["Human review starts at next_steps"]
    review_gate --> migrate["migrate-suggest<br/>--auto-migrate"]
    migrate --> hints["migration_hints + .mm skeletons"]
    hints --> heal["heal<br/>--auto-heal"]
    heal --> healed["healed_files"]
    heal --> errors["heal_errors"]
    healed --> final_review["Review/verify generated .mm"]
    errors --> final_review
```

Use the one-command CLI form when you want audit, skeleton generation, and healing evidence together:

```bash
uv run mumei-agent audit --code-file src/ --auto-migrate --auto-heal --heal-output-dir out/
```

MCP clients call the same contract with `scan_and_fix`:

```json
{
  "code_file": "src/",
  "language": "python",
  "auto_heal": true,
  "heal_output_dir": "out/"
}
```

`next_steps` is the only handoff into human review. Do not add aliases for `spec_health_issues`, `verification_violations`, `cross_validation_gaps`, `next_steps`, `migration_hints`, `healed_files`, `heal_errors`, or `trusted_atoms`; downstream docs, MCP responses, and demo JSON should consume those names exactly.

Within `spec_health_issues`, entries prefixed `domain-completeness:` come from the domain checklist that runs when `audit --domain-hint <d>` (or `validate-spec --domain`/`--domain-hint`) is used — e.g. `domain-completeness: financial spec lacks balance conservation (…; expected in ensures)`. They follow the same prefix convention as `contradiction:` / `over-constrained:` / `vacuous:` / `encoding-gap:` and are findings, not a new output key. Similarly, `validate-code` issues carry a `fix_suggestion` field inside each existing violation object — a heuristic text hint per finding kind, never an applied edit. When the violation has a usable `source_line` and the message names the offending expression, the hint appends a `Suggested diff` fenced block showing the contract/guard line to add above the flagged signature (`requires: <condition>` contract comments for bounds/division/overflow/dereference kinds, `nonReentrant` / `require(msg.sender == owner, …)` edits for the Solidity advisory kinds); otherwise the field holds the text hint alone. The domain completeness check also runs for `extract-spec --domain <d>` (warnings on stderr) and MCP `extract_spec_from_code` with `domain_hint` (appended to the file-mode `warnings` list) — no new output keys in either path.

Language-pattern advisories (V1-B-2, `agent/language_patterns.py`) add heuristic "common problem" findings — e.g. Python mutable default arguments, Rust unguarded `unwrap()`, Go `defer` inside loops, TypeScript floating promises, Solidity `tx.origin`/`selfdestruct`/unchecked low-level `call`/`delegatecall`/`send`/`staticcall`. They surface only on the warnings side: `verify` reports them inside `warnings`, and `validate-code` emits them as `severity="warning"` `verification` issues (demoted to `warnings` on `verified` results, with phrase-routed `fix_suggestion` hints). They never land in `errors`, so they cannot flip `success` on their own. `audit` does not emit them today — its output vocabulary is fixed.

`audit` separates findings about the code from findings about the extracted spec. `finding_counts` counts each level: `code` (`verification_violations`), `spec` (`spec_health_issues` other than `encoding-gap:` entries, plus `cross_validation_gaps`), `model_limitations` (`encoding-gap:` entries, spec clauses mumei could not encode) and `errors`. Only code findings, errors and `malformed-extraction:` entries (the code was never checked) set `success` to false and count toward `files_with_issues`. Spec diagnostics are still listed in full, but they show up as "passed with N spec diagnostics to review" and in `files_with_spec_diagnostics`, because an LLM-extracted spec that disagrees with the code is not evidence that the code is wrong.

## CI artifact and exit-code contract

The `python -m agent audit` process classifies completion independently of the selected human output format:

| Exit code | Meaning |
|---|---|
| `0` | no failing code findings; spec-only diagnostics and `unverifiable` remain review items |
| `1` | failing evidence against the audited code exists under the selected `--fail-on` policy (by default, verified defect evidence rather than hypotheses or diagnostics) |
| `2` | argument validation failed, extraction/operational errors occurred, or malformed extraction meant the code was never checked |

`--sarif-output <PATH>` writes a SARIF 2.1.0 artifact alongside `--format`/`--output`; it does not replace the stable JSON audit keys. SARIF results are derived only from those keys: `verification_violations` map to `mumei.audit/verification-violation` errors, spec health and cross-validation diagnostics map to warnings, trusted atoms map to review warnings, and operational errors map to `mumei.audit/audit-error`. Locations use repo-relative artifact URIs when the audited file is under the current working directory; files outside it use opaque `external/<hash>` artifact URIs, and machine-local absolute paths in messages are redacted or relativized. Findings are file-level unless the audit key carries a source line (currently trusted atoms), malformed-extraction entries map to audit errors, and each result has a deterministic `mumeiAuditFinding/v1` partial fingerprint. When `--baseline` is used, SARIF rows also carry `baselineState` (`new` or `unchanged`) derived from the finding-level baseline annotation. Every result carries a `mumei:evidence_tier` property classifying the evidence machinery (`verified_defect_evidence`, `llm_hypothesis`, `spec_quality`, `unsupported_extraction`, `environment`, or reserved `spec_refinement_candidate`) with the same conservative mapping as the findings projection — deterministic and native-replay rows are verified defect evidence in either lane, while solver-backed rows in an LLM-extraction lane are `llm_hypothesis`, never verified evidence. Because one rule (`mumei.audit/verification-violation`) spans tiers depending on the extraction lane, the tier rides on each result's property bag rather than in rule metadata, and the run carries aggregated `mumei:evidence_tier_counts` so a consumer can weight a review queue — defect evidence first, hypotheses and diagnostics visibly separate — without re-walking every result. Tier metadata is additive: it does not enter the partial fingerprints, levels, or baseline semantics.

### Baseline and fail-on policy

`--write-baseline <PATH>` writes a deterministic `mumei.audit-baseline/v1` JSON file containing the sorted fingerprints of the current `findings` when the audit has no operational errors; operational-error audits still exit `2` and do not refresh the baseline. `--baseline <PATH>` reads that schema, annotates each matching finding as `baseline: "suppressed"` (others are `baseline: "new"`), and excludes suppressed code findings from exit-code failure evaluation. The fixed audit keys are not rewritten: baseline suppression is a CI policy overlay, not evidence removal. Operational errors and malformed extraction still exit `2`, even when their rows match a baseline, because the code was not checked normally.

`--fail-on` selects the finding-driven exit-1 policy after baseline suppression:

| Policy | Exit `1` when |
| --- | --- |
| `refuted` (default) | any non-suppressed `verified_defect_evidence` code finding exists, or a deterministic-extraction refuted file has no finding row that a baseline could suppress. Hypothesis, spec-quality, extraction-limitation and environment rows are report-only; missing/unknown tiers fail closed conservatively. |
| `error` | any non-suppressed error-severity finding exists after the same tier eligibility filter (operational errors still exit `2`) |
| `high-confidence` | a non-suppressed tier-eligible code finding has `confidence: "high"`; an unbaselinable deterministic-extraction refuted verdict also fails because its confidence cannot be established |
| `never` | findings never cause exit `1`; operational/extraction errors still exit `2` |
| `legacy` | pre-tier compatibility behavior: tier metadata is ignored and any non-suppressed code/refuted evidence can fail as before |

A typical rollout writes the baseline once, reviews it into the repository, then fails only on newly introduced findings:

```bash
uv run mumei-agent audit --code-file src/ --write-baseline audit-baseline.json --sarif-output reports/audit.sarif
uv run mumei-agent audit --code-file src/ --baseline audit-baseline.json --fail-on high-confidence --sarif-output reports/audit.sarif
```

`--migration-readiness-output <PATH>` writes the additive `mumei.migration-readiness/v1` artifact. It requires `--auto-migrate`, because its input is the existing `migration_hints` contract. The artifact turns those hints into a prioritized migration plan rather than a flat file list: each entry carries the audit finding priority, extracted-contract health, heuristic external-effect/dependency signals, verification feasibility, readiness blockers, and a rank. The highest-ranked candidate is the critical function for the report; mumei-agent writes its generated skeleton beside the report, runs `mumei verify --json --emit sarif --proof-cert`, and records the verification status, diagnostics, proof-certificate path, SARIF path, and the next `heal` command in the same artifact. It also adds one summary item to the fixed `next_steps` handoff. This is migration evidence, not semantic-equivalence proof: a verified generated skeleton proves only the skeleton contract as written, and weak or `true` contracts remain explicit readiness blockers for human review.

`--migration-execution-output <PATH>` writes the additive `mumei.migration-execution/v1` acceptance artifact. It requires `--auto-migrate` and intentionally runs the existing `--auto-heal` flow as part of migration execution; the fixed audit keys (`migration_hints`, `healed_files`, `heal_errors`, and the other audit keys) keep their existing names and meanings. `--migration-function <NAME>` may be repeated to select a subset for execution evidence, while the fixed `migration_hints` key still contains every generated hint. For each selected function the artifact records source path/hash, generated or healed `.mm` path/hash, original/final extracted requires/ensures clauses and hashes, exact normalized-conjunct `requires_delta`/`ensures_delta` added/removed lists, verifier status and diagnostics, proof-certificate path/hash, optional SARIF path/hash, heal attempts/errors, available native-replay/body-port unbound host-audit diagnostics, evidence blockers, operational errors, `review_required`, and an execution state. When the generated/healed contract text changed, migration execution also performs a Core `erosion` recheck against the original skeleton and records additive `contract_erosion` tool-execution provenance: pass/fail/inconclusive/unavailable/malformed/no-change/not-checked status, a small summary, atom names/statuses and counts only. That provenance is not a formal verdict or semantic-equivalence claim, does not copy full erosion reports or counterexample values, does not parse human-oriented healer stdout, and does not change execution-state, exit-code or CI failure semantics. Unavailable or malformed erosion results remain explicit not-checked evidence rather than success. Older consumers can ignore these additive keys; the artifact schema/version and all pre-existing keys are unchanged. Credential-like comparison/assignment literals, known token formats, and environment secret values are redacted in recorded contract clauses; migration skeletons containing those sensitive literals are blocked rather than copied into generated evidence. Non-secret string literals remain in clauses and do not block migration execution. Existing `.mm` files are never overwritten: new migration outputs use deterministic key filenames, healing runs in a fresh keyed output, byte-identical healed results are reused without modifying prior files, and divergent healed results receive a numeric suffix, and the artifact binds those filenames back to source/skeleton provenance. The artifact is written incrementally so a verifier or artifact-generation failure still leaves partial evidence; verifier transport/construction failures are operational errors, while weak contracts, trusted atoms, missing proof certificates, and failed generated-`.mm` verification remain evidence/acceptance blockers.

The audit process exit code still reflects the fixed audit result contract, not migration-execution acceptance. CI that gates migration execution must parse the artifact `summary` / per-candidate `execution_state` fields in addition to checking the audit exit code.

Migration execution does not change the formal verdict boundary. A verified generated skeleton proves only that generated `.mm` contract as written; it is not proof that the original host-language function is semantically equivalent. Native replay and body-port rows are recorded as `unbound_audit_diagnostics`: host-audit diagnostic evidence explicitly not bound to execution of the generated/healed `.mm` artifact, never semantic-equivalence proof or formal verdicts, and never an input to the ready/blocked execution state. They are copied into the execution artifact when the caller explicitly enabled those audit lanes (for example `--enable-native-replay` or `--enable-body-port`); otherwise the artifact records `not_available` rather than silently executing host code. Weak/`true` contracts and trusted atom declarations remain blockers for human review even when `mumei verify` succeeds. `next_steps` remains the sole human-action handoff and receives one summary row pointing at the execution artifact. The MCP `scan_and_fix` surface is unchanged. See `schema/migration-execution.schema.json` for the machine-readable shape.

### Producer-declared edge classification metadata

The artifact carries an additive optional `edge_classification` block (mumei-agent#1510, contract: mumei `docs/analysis/2026-12-03-producer-edge-metadata-contract.md`). It classifies only the edges the artifact already describes: source digest binding (`content_identity`), extraction linkage and migration-output linkage (`assumed_correspondence` — joined by function name/span and producer-generated by construction, never proven), and the skeleton verification verdict (`producer_declared`). Every value is `producer_declared` input whose entire value is semantic drift detection: it never upgrades or replaces consumer-pinned edge classifications, never promotes suitability-triage candidates, and never reclassifies blocked/weak `true`/`true` provenance, extraction confidence, or fidelity status. The vocabulary strings are owned by the consumer taxonomy (`mumei-demo/scripts/evidence_edges.py`) and tracked here as a dependency — renaming or splitting a class is a consumer taxonomy-version event, not a producer decision. Compatibility: the field is additive and optional with no schema-version bump; absence means `not_established` and consumers that implement no metadata cross-check see bit-identical verdicts. Unknown vocabulary fails closed consumer-side; `unsupported`/`not_established` are terminal absence classes and never valid positive claims; malformed metadata is never partially creditworthy. Since mumei-agent#1514 the block also emits `taxonomy_version` — a content digest over the emitted vocabulary in the exact shape the consumer cross-check derives from its own pinned vocabulary (`consumer-taxonomy-sha256:<first 16 hex of sha256 over sorted pipe-joined class strings>`), so vocabulary agreement is pin-checkable and any change on either side degrades consumer-side checking to structural-only rather than silently misreading classes. The version is a compatibility/drift-detection pin only — not evidence, not approval, and nothing about host semantic equivalence.

Downloaded evidence-artifact verification may optionally add independent generated-`.mm` re-verification with `verify_audit_evidence_artifact.py --reverify-z3 --mumei-bin <trusted-binary>`. This mode copies the generated companion tree to a temporary directory and runs `mumei verify <copied.mm> --json` there because the verifier writes cache/report files beside its input or in its working directory. The copy preserves relative paths and import closure, never mutates the downloaded artifact, and is fail-closed for execution failure, timeout, malformed JSON, non-zero exit, or non-success status. Re-verification is bounded to 2048 files and 256 MiB of generated companion files; those caps are operational resource limits, not evidence boundaries, and exceeding them is failure rather than a skipped check. This evidence is independent Z3 verification of the generated `.mm` as written. It is not host semantic-equivalence proof, not a contract-vacuity assessment, and not replaced by certificate/source correspondence verification; certificate correspondence and independent re-verification are separate evidence lanes.

## Human audit evidence scope

Human/Markdown audit output includes an `Audit evidence scope` section. It is presentation-only and does not change the fixed machine keys: `Passed` means passed within the recorded audit scope, never whole-host-function verification. The section separates deterministic verified defect evidence from LLM hypotheses, states the trusted/empty-body projection boundary, summarizes per-function projection, optional body-port and native-replay evidence, unverifiable causes, directory extraction provenance (including mixed LLM/deterministic lanes), and field-effectiveness measurements when present. Host/projection semantic correspondence remains unchecked unless independently established elsewhere. A standalone `mumei-agent.field-effectiveness/v1` report renders only its measurement scope; audit-only boundaries are not implied by that report.

## Finding metadata and triage projection

`findings` is an additive machine-readable projection (`mumei.audit-findings/v1`) derived from the fixed keys above; it does not replace them. Each row carries `category` (`code`, `spec`, `model_limitation`, `error`, or `advisory`), `severity`, `confidence` (`high` or `medium` today), `verification_basis` (`z3`, `body-port`, `native-replay`, `deterministic-static-analysis`, `z3-spec-health`, `mumei-encoding`, `cross-validation`, `trusted-atom`, `deterministic-extraction-check`, or `operational`), the original `message`, `source_file`, optional `line`, a CI-oriented `triage_bucket`, and a deterministic fingerprint over those stable inputs. Git-backed files use the outermost checkout-relative path so fingerprints survive invocation-directory and checkout-directory changes. A baseline is repository-local CI policy: do not reuse one baseline file across independent repositories. Confidence describes confidence in the finding mechanism, not in the LLM-extracted intent: `native-replay` is high-confidence confirmed code evidence, Z3 counterexamples are high-confidence within the extracted contract, and body-port or heuristic evidence stays medium because translation fidelity still needs review.

### Evidence tiers

Every finding row also carries an additive `evidence_tier` classifying the evidence machinery behind it, so consumers can separate verified defect evidence from hypotheses, spec-quality signals and operational noise without re-implementing the classification:

| Tier | Meaning |
|---|---|
| `verified_defect_evidence` | Deterministic source-direct analysis, native replay on the real code, or solver-backed evidence whose extraction chain is deterministic (no LLM in the loop). |
| `llm_hypothesis` | Solver-backed evidence about an LLM-influenced extraction: the solver verified a model whose fidelity to the audited code is itself unverified, so the row is a strong but unverified hypothesis about the code. Reserved also for future pure-LLM findings. |
| `spec_quality` | Weak-spec and intent-alignment signals: spec health issues, spec-vs-code cross-check gaps, trusted-atom assurance warnings. |
| `unsupported_extraction` | Extraction/translation coverage limitations (encoding gaps) — the tooling could not represent the input. |
| `environment` | Operational failures: malformed extraction, tool startup failures, timeouts. Nothing about the code was learned. |
| `spec_refinement_candidate` | Reserved for the spec-refinement workflow (counterexample/vacuity-derived improvement candidates); no current emitter. |

The deciding rule is conservative: nothing whose evidence chain passed through an unverified model escalates to `verified_defect_evidence`. Native replay executes the real audited code and deterministic static analysis reads the source directly, so both stay verified in either lane. Solver-backed rows (`z3`, `body-port`) are evidence about the extracted model — verified defect evidence in the deterministic lane, but `llm_hypothesis` when an LLM contributed to extraction (`spec_extraction_llm` on the result records that provenance; it is a run-level approximation, since a spec-cache entry written by an earlier LLM run can be served in a no-key run). The tier is additive metadata and is not part of the fingerprint: reclassification never disturbs baseline suppression. One inherited limitation: the violations channel historically also carries raw verifier exception text (without the `mumei verify failed to start` prefix), which the basis classifier cannot distinguish from detector output — such rare rows tier as their basis suggests rather than as `environment`, until the channel is cleaned up separately.

`finding_summary.by_tier` aggregates all six tiers (zero counts included) per file and per directory, and the human report prints the non-zero counts as an `evidence_tiers:` line.

Default CI policy is tier-aware: `--fail-on` (`refuted` by default) allows only `verified_defect_evidence` rows and deterministic-extraction unprojected refuted evidence to fail. LLM hypotheses, spec-quality diagnostics, extraction limitations, environment rows and reserved refinement candidates remain visibly report-only rather than default CI failures; rows with missing or unknown tier metadata fail closed conservatively because silently dropping them would weaken the gate. `legacy` is the explicitly named compatibility mode for pre-tier behavior. Tier metadata itself remains additive: it does not rewrite verdict keys, finding fingerprints, baseline suppression, or the fixed audit schema. What must not happen is presenting a hypothesis as verified evidence, which is the confusion this projection exists to prevent.

`triage` is the matching file/directory projection (`mumei.audit-triage/v1`). It groups file paths by audit verdict into `refuted`, `verified`, and `unverifiable` causes (`skipped_rate_limited`, `timeout`, `encoding_gap`, `no_function_declarations`, `other`) plus counts. This is the stable CI form of the dogfood triage policy: the `refuted` list is machine-readable input for review automation, while `next_steps` remains the only human-action handoff; unverifiable causes stay visible as operational or model-capability noise instead of being mistaken for evidence against code.

For manual review, run the same stages separately:

```bash
uv run mumei-agent audit --code-file src/foo.py --language python
uv run mumei-agent migrate-suggest --code-file src/foo.py --language python --output generated/mm
uv run mumei-agent heal generated/mm/foo.mm
```

Demo wording for no-`.mm` user-facing material is fixed to these three phrases:

1. 既存コードを渡すだけでバグ箇所を指摘
2. 仕様から既存コードとの差分を指摘
3. 仕様単独でおかしい場合を指摘

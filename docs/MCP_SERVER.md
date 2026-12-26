# MCP Server Reference

> Canonical cross-server contract: [mumei `docs/MCP_TOOL_CONTRACT.md`](https://github.com/mumei-lang/mumei/blob/develop/docs/MCP_TOOL_CONTRACT.md) is authoritative for both MCP servers. This document is subordinate to that contract and provides the agent-server detail.

## Relationship with MCP Server / Other AI Agents

**mumei-agent** is a turnkey solution — it integrates LLM calls, `mumei verify`, and retry logic into a single autonomous fix loop. It invokes the mumei CLI directly via subprocess (no MCP required).

The [mumei](https://github.com/mumei-lang/mumei) compiler repository also ships an **MCP Server** (`mcp_server.py`, implemented as FastMCP("Mumei-Forge")), which allows any MCP-compatible AI agent (Claude Code, Devin, Codex, Qwen, etc.) to access mumei's verification capabilities directly over the Model Context Protocol. The agent MCP server complements that with proof-friendly specification guidance so clients can request decidable-fragment hints before generating contracts.

```mermaid
graph TD
    subgraph "Turnkey Solution"
        MA["mumei-agent"] -->|"subprocess (default)"| CLI["mumei CLI"]
        MA -->|"OpenAI-compatible API"| LLM["LLM (Ollama/OpenAI/etc.)"]
        MA -.->|"USE_MCP_CLIENT=true (opt-in)"| MCPF["mcp_server.py (Mumei-Forge)"]
    end
    subgraph "MCP Integration"
        D1["Claude Code"] -->|"MCP"| MCPF
        D2["Devin"] -->|"MCP"| MCPF
        D3["Other MCP Agents"] -->|"MCP"| MCPF
        D1 -.->|"MCP"| MCPA["agent/mcp_server.py (Mumei-Agent)"]
        D2 -.->|"MCP"| MCPA
        D3 -.->|"MCP"| MCPA
        MCPA -.->|"USE_MCP_SAMPLING=true (sampling)"| D2
        MCPF -->|"subprocess"| CLI2["mumei CLI"]
        MCPA -->|"forge / heal / health"| MA
    end
```

By default, `agent/mcp_server.py` uses the same OpenAI-compatible LLM endpoint
as the CLI — this is the **primary, specification-endorsed path**. Set
`USE_MCP_SAMPLING=true` to make all LLM-backed MCP tools request completion
through standard MCP sampling from the connected client instead, so Devin or
another MCP client supplies the LLM role without `LLM_API_KEY` being configured
in mumei-agent. If the client does not support sampling, or sampling fails, the
agent falls back to the OpenAI-compatible path.

**MCP sampling is a legacy-only capability.** SEP-2577 deprecated sampling as
of spec revision 2026-07-28 — new implementations should not adopt it, the
specification's own migration path is *integrate directly with LLM provider
APIs* (exactly what the OpenAI-compatible path already does), and the feature
becomes eligible for removal in the first revision on or after **2027-07-28**.
Sessions negotiated at 2026-07-28 or later have no back-channel: the agent
detects the negotiated revision and never attempts sampling on them, degrading
directly to the OpenAI-compatible path instead of sending a request the
transport guarantees to refuse. The resolver-based `Sample` migration offered
by the MCP Python SDK v2 is deliberately **not** adopted: it is a transition
mechanism for the same deprecated feature, and the agent's LLM usage is
data-dependent iteration (heal loops of shape sample → verify → feed errors
back) which the resolver's static dependency-DAG model cannot express — see
[`docs/analysis/2026-12-02-mcp-sampling-legacy-positioning.md`](analysis/2026-12-02-mcp-sampling-legacy-positioning.md)
for the full assessment.

See [`docs/AGENT_HARNESS_SPEC.md`](./AGENT_HARNESS_SPEC.md) § *MCP sampling
provider* for the sampling-capable tool list, the MCP 2025-11-25 spec mapping,
and capability-detection details. The `mumei/mcp_server.py` **Mumei-Forge**
server remains verification-only; sampling is implemented only in `mumei-agent`
so the forge/heal loop is not duplicated in the compiler repository.

### When to Use Which

- **mumei-agent**: Run `uv run mumei-agent file.mm` for a fully automated fix loop. LLM provider is configured via `.env` (Ollama, OpenAI, DashScope, etc.). Best when you want a single-command experience.
- **MCP Server**: Start `python mcp_server.py` in the [mumei repository](https://github.com/mumei-lang/mumei) and connect from any MCP-compatible agent. The agent calls tools like `validate_logic`, `forge_blade`, and `get_inferred_effects`, and uses its own LLM to decide how to fix issues. Best when you already use an MCP-capable agent and want to integrate mumei verification into your existing workflow.

Both approaches are **complementary** — choose based on your use case, or combine them as needed.

## MCP Server

`uv run mumei-agent mcp-server` runs mumei-agent as a `MCPServer("Mumei-Agent")`
server over stdio.  Any MCP-compatible client (Claude Code, Devin,
Codex, ...) can drive the same forge loop that the CLI exposes.

`extract_spec_from_code` can extract a source-derived specification from a single
supported file without an LLM. Natural-language extraction, directory spec
merging, and code generation require an LLM API key or usable MCP sampling.

Exported tools:

| Tool | Description |
|---|---|
| `approve_review(atom_name, reviewer, notes)` | Record human approval for one atom in the active review queue; requires `get_review_queue` first, fails if the atom is `REJECTED` or `ESCALATED_TO_LEAN` |
| `async_send_latent_message(message, context='{}', verify=true)` | Asynchronously send a single latent message through one protocol instance |
| `audit_code(source_code, language, domain_hint='')` | Audit existing code: extract spec, verify contracts, detect cross-validation gaps |
| `check_cross_spec_consistency(spec_files)` | Run cross-spec verification for a JSON array or comma-separated list of `.mm` files and return cross-validation evidence |
| `check_spec_contradiction(natural_language, domain_hint='')` | Extract a natural-language spec and return `contradiction_type=spec_internal` for direct contradictions without code generation |
| `check_spec_health(source_code, mumei_repo='')` | Check a Mumei spec for contradictions, over-constraints, and vacuity |
| `cross_validate(spec_file, impl_file, language='')` | Cross-validate a Mumei spec (.mm) against its implementation code |
| `escalate_to_lean(atom_name)` | Run `mumei verify --escalate-lean` and mark an atom as escalated; requires `get_review_queue` first, fails if the atom is `APPROVED` or `REJECTED` |
| `extract_spec(natural_language, domain_hint='', generate=false, mumei_repo='', check_contradiction_only=false)` | Extract a forge spec, optionally generate code, or run contradiction-only validation |
| `extract_spec_from_code(code_file, language='', domain_hint='', generate=false, mumei_repo='', target_signature=null)` | Extract a specification from existing code and optionally generate code with a required atom signature |
| `forge_task(task_json, mumei_repo, dry_run=true)` | Run a single forge spec (drop-in `MumeiForge.forge_one`) |
| `evidence_check_accept(sequence_json, check_json)` | Restore a declared attempt-sequence snapshot and evidence-check record from inline JSON and emit the `mumei.evidence-check-acceptance/v1` descriptor — `accepted` only when the record binds the sequence's current candidate and is `"valid"`; no Core run, representation-level only |
| `evidence_acceptance_eval(descriptor_path, expected_fingerprint=None)` | Fold a declared Core acceptance descriptor; representation-level evaluation only, no Core run, and `checks_not_performed` is returned unchanged |
| `evidence_accept_list(core_path, list_path, requirement_path='', requirement_list_path='', attempt_timeout_ms=30000)` | Run Core's declared-requirement normalization over a saved Evidence list and exactly one single or conjunctive requirement; reports only the aggregate descriptor and selects only an accepted exit with unchanged inputs |
| `evidence_compare(evidence_a_path, evidence_b_path, dual_checker_report_path=None)` | Compare two declared `mumei.verification-evidence/v1` records' claim surfaces and emit `mumei.evidence-comparison/v1` (`subject_match`/`specification_match`/`claims_match`); optionally display a declared Core Claim Book's dual-checker release report, without rerunning Core |
| `evidence_identity_check(evidence_path, source_path)` | Compare a declared `mumei.verification-evidence/v1` record's bound `subject.sha256` to the current source bytes and emit `mumei.evidence-file-identity/v1` (`match`/`mismatch`); byte-level file identity only, no Core run |
| `evidence_producer_check(evidence_path, tool, adapter_id, tool_version='', adapter_version='')` | Compare a declared `mumei.verification-evidence/v1` record's `provenance` block to declared producer expectations and emit `mumei.evidence-producer-identity/v1` (`match`/`mismatch` + `mismatched` fields); representation-level producer pinning only, no Core run |
| `freshness_eval(record_path, reference_time, max_age_seconds)` | Fold a declared record's optional `produced_at` claim against a declared clock; representation-level evaluation only, no Core run, and `checks_not_performed` is returned unchanged |
| `binding_eval(record_path, evidence_path)` | Recompute the record-byte digest and compare it with a declared evidence subject; representation-level binding only, no Core run, and `checks_not_performed` is returned unchanged |
| `recovery_eval(record_path, evidence_paths)` | Fold declared evaluation documents over a record's unperformed checks (MCP requests accept at most 64 evidence paths); representation-level only, no Core run, and `checks_not_performed` is returned unchanged |
| `signature_eval(envelope_path, expected_subject=None, expected_producer_key=None, revocation_list_path=None, key_registry_path=None, registry_signature_path=None, revocation_signature_path=None, reference_time=None, max_age_seconds=None, min_revocation_version=None)` | Fold a declared producer-signature envelope and caller-declared pins; representation-level only, no Core run, and `checks_not_performed` is returned unchanged |
| `signature_verify(envelope_path, producer_key, expected_subject=None, expected_producer_key=None, revocation_list_path=None, key_registry_path=None, registry_signature_path=None, revocation_signature_path=None, reference_time=None, max_age_seconds=None, min_revocation_version=None, registry_key=None, revocation_key=None)` | Verify a declared producer-signature envelope under caller-declared Ed25519 public keys (same descriptor as `signature-verify`); no Core run, and `checks_not_performed` is returned unchanged |
| `evidence_check(core_path, evidence_path, attempt_timeout_ms=30000, expected_adapter=None)` | Feed a declared `mumei.verification-evidence/v1` record's bytes to `evidence check --stdin --json` as one declared attempt (same wiring as the `evidence-check` route) and return `mumei.evidence-check-report/v1` — `representation` is claimed only on the recognised v1 diagnostic; with `expected_adapter` the gated diagnostic's `checks_performed` names `declared_producer_identity` (declared identity only, never producer authenticity) |
| `evidence_check_schedule(core_path, schedule_path, attempt_timeout_ms=30000)` | Feed a declared `mumei.attempt-schedule/v1` document's bytes to `evidence check-schedule --stdin --json` as one declared attempt and return `mumei.evidence-check-schedule-report/v1` — schedule representation and consistency only; a `selected` outcome means only a manifest-declared-success exit, never Evidence acceptance or grade promotion |
| `evidence_check_attempt_acceptance(core_path, acceptance_path, attempt_timeout_ms=30000)` | Feed a declared `mumei.evidence-check-acceptance/v1` document's bytes to `evidence check-attempt-acceptance --stdin --json` as one declared attempt and return `mumei.evidence-check-attempt-acceptance-report/v1` — static representation and producer consistency only; producer `accepted` is not Core Evidence acceptance, `candidate_match` is not rechecked, and selection makes no claim about acceptance, truth, authenticity, freshness, or grade promotion |
| `evidence_check_adapter(core_path, manifest_path, attempt_timeout_ms=30000)` | Feed a declared `mumei.verifier-adapter/v1` manifest's exact bytes to `evidence check-adapter --stdin --json` as one declared attempt and return `mumei.evidence-check-adapter-report/v1` only when Core's closed diagnostic agrees with local `AdapterDescriptor.from_manifest` — static representation and manifest consistency only; declared argv/stdin stay inert; no adapter execution, command safety, host policy, resource enforcement, producer authenticity, Evidence acceptance, or grade promotion |
| `evidence_check_list(core_path, evidence_path, attempt_timeout_ms=30000, expected_adapter=None)` | Feed a declared `mumei.verification-evidence-list/v1` envelope's bytes to `evidence check-list --stdin --json` as one declared attempt (same wiring as the `evidence-check-list` route) and return `mumei.evidence-check-list-report/v1` — `representation` + `record_count` claimed only on the recognised list-family diagnostic; `cross_record_consistency` stays in `checks_not_performed`; with `expected_adapter` the gated diagnostic names `declared_producer_identity` in `checks_performed` |
| `evidence_check_consistency(core_path, evidence_path, attempt_timeout_ms=30000, expected_adapter=None)` | Feed a declared `mumei.verification-evidence-list/v1` envelope's bytes to `evidence check-consistency --stdin --json` as one declared attempt (same wiring as the `evidence-check-consistency` route) and return `mumei.evidence-check-consistency-report/v1` — both `consistent` outcomes select; `pin_correctness` stays in `checks_not_performed`; with `expected_adapter` the gated diagnostic names `declared_producer_identity` in `checks_performed` |
| `verify_attempt(core_path, source_path, solver_timeout_ms=5000, solver_resource_limit=1000000, attempt_timeout_ms=30000)` | Run `evidence verify-source` as one declared attempt (same wiring as the `verify-attempt` route) and return `mumei.verify-attempt-report/v1` — including `candidate`, `evidence_check` and `acceptance` when a result is selected; a selected run reports `claim_truth` + `file_identity` + `freshness` + `producer_authenticity` + `semantic_correspondence` in `discharged_checks`; representation-level acceptance only |
| `verify_recheck(core_path, evidence_path, source_path, solver_timeout_ms=5000, solver_resource_limit=1000000, attempt_timeout_ms=30000)` | Run `evidence recheck-source` as one declared attempt (same wiring as `verify-recheck`); `recheck` is claimed only for uniquely-mapped exit codes and mid-run drift reports `inputs_changed`; a `consistent` recheck reports `claim_truth` + `freshness` + `semantic_correspondence` in `discharged_checks` |
| `verify_accept(core_path, evidence_path, source_path, solver_timeout_ms=5000, solver_resource_limit=1000000, attempt_timeout_ms=30000)` | Run `evidence accept-source` as one declared attempt (same wiring as `verify-accept`); `acceptance` is claimed only for uniquely-mapped exit codes (0 `accepted`, 3 `inconclusive`) and mid-run drift reports `inputs_changed`; an `accepted` run reports `claim_truth` + `freshness` + `semantic_correspondence` in `discharged_checks` |
| `verify_schedule(request_path, adapters_path, argv_map_path, policy_path, source_path, observations_path=None, max_attempts=8, memory_bound_mb=None, core_path=None, core_requirement_path=None, core_requirement_list_path=None)` | Run the declared plan/dispatch/observe/fallback schedule over declared adapter manifests (same wiring as `verify-schedule`) and return `mumei.attempt-schedule/v1` — a dispatch record only; a `selected` outcome names which adapter produced a declared-success exit without a declared `failed`/`inconclusive` self-report marker, never an Evidence acceptance. When `core_path` declares a Core executable, the selected attempt's captured output runs through the Core representation check and the record carries `evidence_check` / `evidence_acceptance` — both `null` when omitted. With `core_requirement_path` (requires `core_path`) declaring a `mumei.evidence-requirement/v1` document, the check instead runs `core evidence accept --stdin --json --requirement PATH` and records Core's declared verdict plus the `requirement_fingerprint` it emitted; `core_requirement_list_path` (requires `core_path`, conflicts with `core_requirement_path`) runs the conjunctive `core evidence accept --stdin --json --requirement-list PATH` against a declared `mumei.evidence-requirement-list/v1` instead |
| `verify_plan(request_path, adapters_path, policy_path, observations_path=None)` | Plan one declared route through the adapter registry (same wiring as `verify-plan`) and return `mumei.verification-plan/v1` — the selected adapter, its effective non-secret settings, per-candidate selection/exclusion reasons and the fallback origin; planning only, nothing is spawned, dispatched or accepted |
| `native_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=30000)` | Run `native-bundle recheck-llvm` as one declared attempt (same wiring as `native-recheck`) and return `mumei.native-recheck-report/v1`; an `equivalent` recheck reports `artifact_semantics` + `claim_truth` in `discharged_checks` |
| `native_attempt(core_path, source_path, bundle_dir, attempt_timeout_ms=60000)` | Run `native-bundle build` as one declared attempt (same wiring as `native-attempt`) and return `mumei.native-attempt-report/v1` — `build_id` + `candidate` only when the produced bundle holds the full declared member set |
| `native_accept(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle accept-artifact` as one declared attempt (same wiring as `native-accept`) and return `mumei.native-accept-report/v1` — `acceptance` claimed only for uniquely-mapped exit codes (0 `accepted`, 3 `inconclusive`); an `accepted` run reports `artifact_semantics` + `claim_truth` in `discharged_checks`; the produced descriptor is anonymous, so no `candidate` is emitted |
| `native_artifact_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-artifact` as one declared attempt (same wiring as `native-artifact-recheck`) and return `mumei.native-artifact-recheck-report/v1` — `artifact_recheck` claimed only for uniquely-mapped exit codes (0 `reproduced`, 3 `inconclusive`); a `reproduced` run reports `artifact_semantics` + `claim_truth` in `discharged_checks`; the stdout is a fixed diagnostic line, so no `candidate` is emitted |
| `native_exit_status_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-exit-status` as one declared attempt (same wiring as `native-exit-status-recheck`) and return `mumei.native-exit-status-recheck-report/v1` — `exit_status_recheck` claimed only for uniquely-mapped exit codes (0 `reproduced`, 3 `inconclusive`); a `reproduced` run reports `artifact_semantics` + `claim_truth` + `os_exit_status_observation` in `discharged_checks`; every outcome echoes `expected_build_id`; fixed diagnostic stdout makes recheck reports non-performers |
| `native_exit_status_accept(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle accept-exit-status` as one declared attempt (same wiring as `native-exit-status-accept`) and return `mumei.native-exit-status-accept-report/v1` — `acceptance` claimed only for uniquely-mapped exit codes (0 `accepted`, 3 `inconclusive`); an `accepted` run reports `artifact_semantics` + `claim_truth` + `os_exit_status_observation` in `discharged_checks`; every outcome echoes `expected_build_id`; accepted siblings sharing the Core-authenticated ID recover one another's channel checks through `recovery-eval` |
| `native_stdout_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-stdout` as one declared attempt (same wiring as `native-stdout-recheck`) and return `mumei.native-stdout-recheck-report/v1` — `stdout_recheck` claimed only for uniquely-mapped exit codes (0 `reproduced`, 3 `inconclusive`); a `reproduced` run reports `artifact_semantics` + `claim_truth` + `os_stdout_observation` in `discharged_checks`; every outcome echoes `expected_build_id`; fixed diagnostic stdout makes recheck reports non-performers |
| `native_stdout_accept(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle accept-stdout` as one declared attempt (same wiring as `native-stdout-accept`) and return `mumei.native-stdout-accept-report/v1` — `acceptance` claimed only for uniquely-mapped exit codes (0 `accepted`, 3 `inconclusive`); an `accepted` run reports `artifact_semantics` + `claim_truth` + `os_stdout_observation` in `discharged_checks`; every outcome echoes `expected_build_id`; accepted siblings sharing the Core-authenticated ID recover one another's channel checks through `recovery-eval` |
| `native_stderr_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-stderr` as one declared attempt (same wiring as `native-stderr-recheck`) and return `mumei.native-stderr-recheck-report/v1` — `stderr_recheck` claimed only for uniquely-mapped exit codes (0 `reproduced`, 3 `inconclusive`); a `reproduced` run reports `artifact_semantics` + `claim_truth` + `os_stderr_observation` in `discharged_checks`; every outcome echoes `expected_build_id`; fixed diagnostic stdout makes recheck reports non-performers |
| `native_stderr_accept(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle accept-stderr` as one declared attempt (same wiring as `native-stderr-accept`) and return `mumei.native-stderr-accept-report/v1` — `acceptance` claimed only for uniquely-mapped exit codes (0 `accepted`, 3 `inconclusive`); an `accepted` run reports `artifact_semantics` + `claim_truth` + `os_stderr_observation` in `discharged_checks`; every outcome echoes `expected_build_id`; accepted siblings sharing the Core-authenticated ID recover one another's channel checks through `recovery-eval` |
| `native_machine_tv_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-machine-tv --json` as one declared attempt and return `mumei.native-machine-tv-recheck-report/v1` — `machine_tv_recheck` is `checked` for exit 0 or `inconclusive` for exit 3; a checked run always reports `artifact_semantics` + `claim_truth` and only object checks listed in a matching `mumei.machine-code-tv/v1` descriptor; convention and input-domain strings are echoed only up to 256 characters, and function-outcome and callee-saved-preservation counts omit function names; bounded leaf straight-line, forward-branch, acyclic backward-branch, conditional-call and LOOP_BOUND=4 bounded-loop pure-i64 functions under an assumed, not validated, register convention; direct calls remain uninterpreted sites, including inside branching functions with per-path guarded call matching; Core #1227's `machine_code_bounded_loop_function_tv` is consumed only when listed in `checks_performed`, with `_and_loops_exiting_within_bound_4` in the input-domain string; Core #1229's `machine_code_callee_saved_register_preservation` is consumed only when listed in `checks_performed`, and applies only to Equivalent functions within the profile; Core #1230's `machine_code_entry_wrapper_tv` is consumed only when listed in `checks_performed`; when applicable, it checks one unconditional `main` call to `__mumei_user_main` returning the low 32 bits of its result, and requires both object symbols plus a supported user-main source signature; Core #1233's `machine_code_f64_scalar_function_tv` is consumed only when listed in `checks_performed`, under its scalar-f64 profile with XMM argument/result registers assumed, not validated; MXCSR RNE, masked exceptions, FTZ/DAZ-off assumptions and NaN payload bits remain unestablished and not performed, and direct-call f64 arguments are admitted only under Core's exact-bits obligation (NaN-aware match, then an exact-bit proof against the XMM argument); computed f64 arguments without provably identical bits and f64 tail calls fail closed; no IEEE-754 conformance, CRT, loader, OS exit-status, ABI or runtime claim is made, and `os_exit_status_observation` is a separate runtime-observation check that is not discharged; direct callees and the cancellation poll are assumed to preserve callee-saved registers, external callees remain an assumption and `machine_code_callee_saved_preservation_assumed_for_external_callees` remains not performed; the argument/result register convention remains assumed, not validated; executions beyond the bound, cancellation/runtime semantics and other cyclic control flow remain outside; not ABI-correctness, runtime or full object TV; `object_translation_correspondence` stays unperformed and the report is not a recovery performer |
| `native_object_accept(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle accept-object --expected-build-id <id> --json` as one declared attempt and return `mumei.native-object-accept-report/v1` — exit 0 is accepted only for a valid descriptor with unchanged inputs; exit 3 is inconclusive, exit 1 claims no outcome, invalid exit-0 descriptors are marked `descriptor_invalid`; Core's `object_source_machine_code_correspondence` maps to `object_translation_correspondence`, and other checks are discharged only when listed in the valid descriptor with scope-consistent object-link correspondence; reports scope, hashes, bounded convention/input-domain strings and function-outcome counts without names; bounded object-stage machine-code acceptance under an assumed, not validated, register convention and stated input domain, not universal object TV; Core's `machine_code_entry_wrapper_tv` is consumed only when listed in the valid descriptor's `checks_performed`; when applicable, it checks one unconditional `main` call to `__mumei_user_main` returning the low 32 bits of its result, and requires both object symbols plus a supported user-main source signature; Core's `machine_code_f64_scalar_function_tv` is consumed only when listed in `checks_performed`, under its scalar-f64 profile with XMM argument/result registers assumed, not validated; MXCSR RNE, masked exceptions, FTZ/DAZ-off assumptions and NaN payload bits remain unestablished and not performed, and the external-callee, MXCSR and NaN-payload assumption markers are never discharged even if listed as performed; direct-call f64 arguments are admitted only under Core's exact-bits obligation (NaN-aware match, then an exact-bit proof against the XMM argument); computed f64 arguments without provably identical bits and f64 tail calls fail closed; no IEEE-754 conformance, CRT, loader, OS exit-status, ABI, runtime or full object-TV claim is made, and `os_exit_status_observation` is a separate runtime-observation check that is not discharged; not reusable Evidence or a certificate, no grade promotion, no candidate and not a recovery performer; broader C entry-wrapper behavior, CRT, loader/libc, ABI/runtime, optimizer semantics, producer authenticity and historical execution remain outside; the object-translation acceptance scopes `native_bundle_object_translation_correspondence` and `native_bundle_object_translation_correspondence_without_object_link` are admitted ahead of Core's emit switch and require the full `object_translation.correspondence.checks` item set — `llvm_ir_object_equivalence`, `hir_llvm_model_correspondence`, `relocation_targets`, `relocation_bounds`, `relocation_resolved_values`, `relocation_applied_values`, `object_data_correspondence`, `object_symbol_attribute_correspondence`, `function_coverage`, `function_count` — in `checks_performed` |
| `native_object_acceptance_recheck(core_path, bundle_dir, source_path, descriptor_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-object-acceptance` as one declared attempt (same wiring as `native-object-acceptance-recheck`) and return `mumei.native-object-acceptance-recheck-report/v1` — the saved `accept-object --json` descriptor must be a regular file (not a symlink) within 1 MiB and pass the `native_object_accept` descriptor validation under an object-translation scope with a lowercase SHA-256 `evidence_fingerprint` before dispatch; `object_acceptance_recheck` is claimed only for uniquely-mapped exit codes (0 `consistent`, 3 `inconclusive`); Core exits 0 only when the saved descriptor equals a fresh `accept-object` of the pinned inputs with a recomputed `evidence_fingerprint`, and a `consistent` run then discharges the descriptor's checks as `native_object_accept` does; exit 1 (stale, tampered or foreign descriptor, or any static failure) and mid-run drift claim nothing; consistency does not authenticate the descriptor or its producer and makes no historical-execution, register-convention, ABI, runtime or final-artifact claim; no candidate, not a recovery performer, no grade promotion; every outcome echoes `expected_build_id` |
| `native_object_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-object --json` as one declared attempt (same wiring as `native-object-recheck`) and return `mumei.native-object-recheck-report/v1` — `object_recheck` claimed only for uniquely-mapped exit codes (0 `corresponds`, 3 `inconclusive`); a `corresponds` run always reports `artifact_semantics` and `claim_truth`, and reports only bounded object checks (`object_symbol_correspondence`, `object_call_edge_correspondence`, `object_link_correspondence`) listed in the matching descriptor's `checks_performed`; pre-#1197 Core descriptors do not list `object_link_correspondence`, which is never inferred from exit code 0; `object_correspondence_schema` is exposed only for the matching descriptor schema and build ID; `machine_code_leaf_function_tv`, `machine_code_direct_call_site_tv`, `machine_code_forward_branch_function_tv`, `machine_code_acyclic_branch_function_tv`, `machine_code_conditional_call_function_tv`, `machine_code_bounded_loop_function_tv`, `machine_code_callee_saved_register_preservation`, `machine_code_callee_saved_preservation_assumed_for_external_callees`, `machine_code_entry_wrapper_tv`, `machine_code_f64_scalar_function_tv`, `machine_code_tv_mxcsr_control_state`, `machine_code_tv_nan_payload_bits` and `object_translation_correspondence` stay unperformed because object recheck does not perform machine-code TV; the report is not a recovery performer; every outcome echoes `expected_build_id` |
| `native_observations_accept(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle accept-observations` as one declared attempt (same wiring as `native-observations-accept`) and return `mumei.native-observations-accept-report/v1` — `acceptance` claimed only for uniquely-mapped exit codes (0 `accepted`, 3 `inconclusive`); an `accepted` run reports `artifact_semantics` + `claim_truth` and all four runtime observation checks (`os_exit_status_observation`, `os_stdout_observation`, `os_stderr_observation`, `runtime_observation_semantics`) in `discharged_checks` from one bounded invocation, not ABI or general runtime/process semantics; every outcome echoes `expected_build_id` |
| `native_observations_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=60000)` | Run `native-bundle recheck-observations --json` as one declared attempt (same wiring as `native-observations-recheck`) and return `mumei.native-observations-recheck-report/v1` — `observations_recheck` claimed only for uniquely-mapped exit codes (0 `reproduced`, 3 `inconclusive`); a `reproduced` run reports all four runtime observation checks from one bounded invocation; `runtime_observation_schema` is exposed only for the matching Core descriptor; the recheck report is not a recovery performer; every outcome echoes `expected_build_id` |
| `native_check(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=30000)` | Run `native-bundle check` as one declared attempt (same wiring as `native-check`) and return `mumei.native-check-report/v1` — `bundle_check` claimed only for uniquely-mapped exit codes (0 `consistent`); a `consistent` run reports `file_identity` in `discharged_checks`; the stdout is a fixed diagnostic line, so no `candidate` is emitted |
| `native_source_recheck(core_path, bundle_dir, source_path, expected_build_id, attempt_timeout_ms=30000)` | Run `native-bundle recheck-source` as one declared attempt (same wiring as `native-source-recheck`) and return `mumei.native-source-recheck-report/v1` — `source_recheck` claimed only for uniquely-mapped exit codes (0 `rechecked`, 3 `inconclusive`); a `rechecked` run reports `claim_truth` + `file_identity` in `discharged_checks`; the stdout is a fixed diagnostic line, so no `candidate` is emitted |
| `native_evidence_recheck(core_path, bundle_dir, source_path, evidence_path, expected_build_id, attempt_timeout_ms=30000)` | Run `native-bundle recheck-evidence` as one declared attempt (same wiring as `native-evidence-recheck`) and return `mumei.native-evidence-recheck-report/v1` — `evidence_recheck` claimed only for uniquely-mapped exit codes (0 `consistent`, 3 `inconclusive`); a `consistent` run reports `artifact_semantics` + `claim_truth` in `discharged_checks`; consistency is not acceptance |
| `native_evidence_accept(core_path, bundle_dir, source_path, evidence_path, expected_build_id, attempt_timeout_ms=30000)` | Run `native-bundle accept-evidence --json` as one declared attempt (same wiring as `native-evidence-accept`) and return `mumei.native-evidence-accept-report/v1` — `acceptance` claimed only for uniquely-mapped exit codes (0 `accepted`, 3 `inconclusive`); an `accepted` run reports `artifact_semantics` + `claim_truth` in `discharged_checks`; the produced descriptor is anonymous, so no `candidate` is emitted |
| `summaries_plan(profile, stamp, tool_version='', histories_path='', rounds=1, max_parallel=1)` | Plan the summary route for a declared profile through the C11 probe boundary (same wiring as `summaries-plan`) and return the `mumei.summaries-plan/v1` document — a selected adapter is a routing decision, not an accepted manifest |
| `ts_summaries(source_path, resolve_modules=false)` | Emit the `mumei.ts-scalar-parameter-deps/v1` manifest for one declared source under the 64 KiB bound (same wiring as `ts-summaries`); optional relative-import resolution — a conservative report, not a proof |
| `rust_summaries(source_path, resolve_modules=false)` | Emit the `mumei.rust-scalar-parameter-deps/v1` manifest for one declared source under the 64 KiB bound (same wiring as `rust-summaries`); optional relative-import resolution — a conservative report, not a proof |
| `sol_summaries(source_path, resolve_modules=false)` | Emit the `mumei.sol-scalar-parameter-deps/v1` manifest for one declared source under the 256 KiB bound (same wiring as `sol-summaries`); optional relative-import resolution — a conservative report, not a proof |
| `ts_summaries_check(source_path, manifest_path, resolve_modules=false)` | Compare a declared `mumei.ts-scalar-parameter-deps/v1` manifest against a fresh derivation (same wiring as `ts-summaries-check`) and return `mumei.ts-summary-check/v1` (`context_match` + `reusable`/`stale`/`missing`); detection only |
| `rust_summaries_check(source_path, manifest_path, resolve_modules=false)` | Same wiring as `rust-summaries-check` — returns `mumei.rust-summary-check/v1` |
| `sol_summaries_check(source_path, manifest_path, resolve_modules=false)` | Same wiring as `sol-summaries-check` — returns `mumei.sol-summary-check/v1` |
| `ts_summaries_reuse(source_path, manifest_path, resolve_modules=false)` | Emit a merged `mumei.ts-scalar-parameter-deps/v1` manifest reusing the declared manifest's unchanged summaries (same wiring as `ts-summaries-reuse`) — the weaker per-function freshness merge, not the strict gate |
| `rust_summaries_reuse(source_path, manifest_path, resolve_modules=false)` | Same wiring as `rust-summaries-reuse` — returns the merged `mumei.rust-scalar-parameter-deps/v1` manifest |
| `sol_summaries_reuse(source_path, manifest_path, resolve_modules=false)` | Same wiring as `sol-summaries-reuse` — returns the merged `mumei.sol-scalar-parameter-deps/v1` manifest |
| `ts_summaries_accept(source_path, manifest_path, function, resolve_modules=false)` | Run the strict whole-context accept gate for one declared TS function (same wiring as `ts-summaries-accept`) — returns `mumei.ts-summary-accept/v1`; the freshly derived record, never the declared one |
| `rust_summaries_accept(source_path, manifest_path, function, resolve_modules=false)` | Same wiring as `rust-summaries-accept` — returns `mumei.rust-summary-accept/v1`; exact name or bare-member-name resolution |
| `sol_summaries_accept(source_path, manifest_path, function, resolve_modules=false)` | Same wiring as `sol-summaries-accept` — returns `mumei.sol-summary-accept/v1`; exact name or bare-member-name resolution |
| `ts_summaries_attempt(source_path, attempt_timeout_ms, memory_bound_mb=0)` | Run the `ts-summaries` produce route as one declared attempt (same wiring as `ts-summaries-attempt`) — returns `mumei.ts-summaries-attempt-report/v1`: canonical lineage, not an accepted manifest |
| `rust_summaries_attempt(source_path, attempt_timeout_ms, memory_bound_mb=0)` | Same wiring as `rust-summaries-attempt` — returns `mumei.rust-summaries-attempt-report/v1` |
| `sol_summaries_attempt(source_path, attempt_timeout_ms, memory_bound_mb=0)` | Same wiring as `sol-summaries-attempt` — returns `mumei.sol-summaries-attempt-report/v1` |
| `ts_summaries_reuse_attempt(source_path, manifest_path, attempt_timeout_ms, memory_bound_mb=0)` | Run the `ts-summaries-reuse` route as one declared attempt (same wiring as `ts-summaries-reuse-attempt`): the request fingerprint also binds the manifest's bytes — returns `mumei.ts-summaries-reuse-attempt-report/v1`: canonical lineage, not an accepted manifest |
| `rust_summaries_reuse_attempt(source_path, manifest_path, attempt_timeout_ms, memory_bound_mb=0)` | Same wiring as `rust-summaries-reuse-attempt` — returns `mumei.rust-summaries-reuse-attempt-report/v1` |
| `sol_summaries_reuse_attempt(source_path, manifest_path, attempt_timeout_ms, memory_bound_mb=0)` | Same wiring as `sol-summaries-reuse-attempt` — returns `mumei.sol-summaries-reuse-attempt-report/v1` |
| `get_agent_status(ctx)` | Report LLM provider, mumei binary, available subcommands, registered MCP tools, and connected MCP client capabilities |
| `get_review_queue(mumei_repo)` | Return the human review queue emitted by `mumei verify` for an existing `mumei_repo` directory that contains `human_review_queue.json`, and set the active tracker for `approve_review` / `reject_review` / `escalate_to_lean` |
| `get_spec_guide_summary()` | Return the agent-facing decidable-fragment guideline summary |
| `go_summaries(source_files, go_types, target_arch='amd64', imports_json='{}', timeout_s=30)` | Emit a declared `mumei.go-scalar-parameter-deps/v1` summary manifest via a provisioned go-types helper; every byte is declared by the caller (files, import units, helper binary) — a conservative report, not a proof |
| `go_summaries_attempt(source_files, go_types, attempt_timeout_ms, target_arch='amd64', imports_json='{}', timeout_s=30, memory_bound_mb=0)` | Run the `go-summaries` produce route as one declared attempt (same wiring as `go-summaries-attempt`) — returns `mumei.go-summaries-attempt-report/v1`: canonical lineage, not an accepted manifest |
| `go_summaries_check(source_files, go_types, manifest_path, target_arch='amd64', imports_json='{}', timeout_s=30)` | Run the manifest reuse check for declared Go summaries (same wiring as `go-summaries-check`) — returns `mumei.go-summary-check/v1`: `context_match` plus `reusable`/`stale`/`missing` |
| `go_summaries_reuse(source_files, go_types, manifest_path, target_arch='amd64', imports_json='{}', timeout_s=30)` | Emit a merged manifest reusing a declared manifest's unchanged Go summaries (same wiring as `go-summaries-reuse`) — per-function freshness merge, keyed to the fresh context |
| `go_summaries_reuse_attempt(source_files, go_types, manifest_path, attempt_timeout_ms, target_arch='amd64', imports_json='{}', timeout_s=30, memory_bound_mb=0)` | Run the `go-summaries-reuse` route as one declared attempt (same wiring as `go-summaries-reuse-attempt`): the request fingerprint also binds the manifest's bytes — returns `mumei.go-summaries-reuse-attempt-report/v1`: canonical lineage, not an accepted manifest |
| `go_summaries_accept(source_files, go_types, manifest_path, binding, target_arch='amd64', imports_json='{}', timeout_s=30)` | Accept one declared Go summary under the strict whole-set gate (same wiring as `go-summaries-accept`) — returns `mumei.go-summary-accept/v1` with the freshly derived record |
| `get_spec_guidelines()` | Return proof-friendly generation guidance for the Z3-stable decidable fragment and Lean escalation candidates |
| `triage_unknown(report_json, spec_text='')` | Classify solver-unknown evidence into semantic routing categories without proof promotion |
| `get_canonical_contract_input_interface()` | Return the future canonical-contract inspection consumer interface description |
| `heal_file(source_code='', error_report='', code_file='')` | Self-heal a `.mm` source via the existing fix-strategy pipeline |
| `list_forge_log(log_path='forge_log.json')` | Read `forge_log.json` |
| `measure_std_health(mumei_repo)` | Delegate to `agent.std_health.measure_health` |
| `propose_forge_tasks(mumei_repo, max_proposals=3)` | MCP-accessible `uv run mumei-agent propose --auto` |
| `reject_review(atom_name, reviewer, notes)` | Record human rejection for one atom in the active review queue; requires `get_review_queue` first, fails if the atom is `ESCALATED_TO_LEAN` |
| `run_nlae_pipeline(spec, mumei_lean_repo='', work_dir='', no_build=false)` | Run the P9-G NLAE pipeline: generate `.mm`, verify with `--emit loss-vector`, self-correct, then call the Lean Fidelity Checker |
| `scan_and_fix(code_file, language, spec='', auto_heal=false, heal_output_dir='', domain_hint='', output_format='json')` | Same contract as `audit --code-file ... --auto-migrate --auto-heal`: audit a file/directory, return `cross_validation_gaps`, emit `migration_hints`, optionally self-heal |
| `self_correct(code_file, max_iterations=10)` | Run the P9-F Loss Vector self-correction loop for a `.mm` file |
| `send_latent_message(message, context='{}', verify=true)` | Send a single latent message through one protocol instance |
| `send_latent_message_batch(messages, verify=false)` | Send multiple latent messages through one protocol instance |
| `suggest_mm_migration(code_file, language, issues_json='[]')` | Generate `.mm` migration skeleton for functions with verification issues |
| `validate_code(code, language, use_llm=true, run_mumei=true)` | Infer and verify contracts from existing code (Layer B: Python, Rust, TypeScript, Go) |
| `validate_code_to_spec(code_path, spec_path, language=None, use_llm=true, run_mumei=true)` | Detect spec drift by comparing changed code to spec |
| `validate_foreign_code(code, language, use_llm=true, run_mumei=true)` | Infer and verify contracts from foreign code (alias for `validate_code`) |
| `validate_nl_spec(spec_text, use_llm=true, run_mumei=true, domain_hint='')` | Validate a natural-language spec for contradictions, ambiguity, and over-constraint |
| `validate_nl_spec_multi(spec_texts_json, domain_hint='', use_llm=true)` | Validate multiple natural-language specs in one call |
| `validate_spec_to_code(spec, code_path, language=None, use_llm=true, run_mumei=true)` | Detect missing implementation constraints by comparing spec to code |
| `verify_code_spec_traceability(code_file, spec_text, language=None, use_llm=true, run_mumei=true)` | Return the V1-C/V1-D bidirectional traceability summary with `cross_validation_gaps`, `drift_score`, and `next_steps` |
| `verify_conformance(spec, code_path, language=None, use_llm=true, run_mumei=true)` | Return the V1-C conformance JSON with `next_steps` and no review aliases |
| `verify_foreign_code(source_code, language, use_llm=true, run_mumei=true)` | Z3 strict verification of foreign code contracts |

## Canonical contract table

This generated table is the agent-side view of the cross-server contract. The
mumei `docs/MCP_TOOL_CONTRACT.md` table remains canonical.

| Tool | Arguments | Documented return keys |
| --- | --- | --- |
| `get_spec_guide_summary` |  |  |
| `get_spec_guidelines` |  |  |
| `triage_unknown` | `report_json: str, spec_text: str = ''` | `triage` |
| `get_canonical_contract_input_interface` |  | `interface` |
| `forge_task` | `task_json: str, mumei_repo: str, dry_run: bool = True, ctx: Context \| None = None` | `task_id`, `status`, `target_file`, `error`, `code_length` |
| `heal_file` | `source_code: str = '', error_report: str = '', code_file: str = '', ctx: Context \| None = None` | `healed_code`, `attempts`, `success`, `error` |
| `self_correct` | `code_file: str, max_iterations: int = 10, ctx: Context \| None = None` |  |
| `run_nlae_pipeline` | `spec: str, mumei_lean_repo: str = '', work_dir: str = '', no_build: bool = False, multi_agent: bool = False` |  |
| `measure_std_health` | `mumei_repo: str` | `total_files`, `verified_files`, `failed_files`, `total_atoms`, `verified_atoms`, `trusted_atoms`, `health_score`, `todo_count`, `details` |
| `cross_validate` | `spec_file: str, impl_file: str, language: str = ''` | `spec_stronger_than_impl`, `impl_stronger_than_spec`, `uncovered_atoms`, `coverage_ratio`, `details` |
| `propose_forge_tasks` | `mumei_repo: str, max_proposals: int = 3` | `proposals`, `specs` |
| `list_forge_log` | `log_path: str = 'forge_log.json'` | `entries`, `count` |
| `get_review_queue` | `mumei_repo: str` |  |
| `approve_review` | `atom_name: str, reviewer: str, notes: str` |  |
| `escalate_to_lean` | `atom_name: str` |  |
| `reject_review` | `atom_name: str, reviewer: str, notes: str` |  |
| `get_agent_status` | `ctx: Context \| None = None` |  |
| `send_latent_message` | `message: str, context: str = '{}', verify: bool = True` |  |
| `send_latent_message_batch` | `messages: str, verify: bool = False` |  |
| `async_send_latent_message` | `message: str, context: str = '{}', verify: bool = True` |  |
| `extract_spec` | `natural_language: str, domain_hint: str = '', generate: bool = False, mumei_repo: str = '', check_contradiction_only: bool = False, ctx: Context \| None = None` | `spec`, `code`, `verified` |
| `check_spec_contradiction` | `natural_language: str, domain_hint: str = '', ctx: Context \| None = None` |  |
| `check_cross_spec_consistency` | `spec_files: str` |  |
| `check_spec_health` | `source_code: str, mumei_repo: str = ''` | `contradictions`, `over_constrained`, `vacuous`, `health_score` |
| `validate_nl_spec` | `spec_text: str, use_llm: bool = True, run_mumei: bool = True, domain_hint: str = '', ctx: Context \| None = None` |  |
| `validate_nl_spec_multi` | `spec_texts_json: str, domain_hint: str = '', use_llm: bool = True, ctx: Context \| None = None` |  |
| `validate_code` | `code: str, language: str, use_llm: bool = True, run_mumei: bool = True, ctx: Context \| None = None` |  |
| `validate_foreign_code` | `code: str, language: str, use_llm: bool = True, run_mumei: bool = True, ctx: Context \| None = None` |  |
| `validate_spec_to_code` | `spec: str, code_path: str, language: str \| None = None, use_llm: bool = True, run_mumei: bool = True, ctx: Context \| None = None` |  |
| `validate_code_to_spec` | `code_path: str, spec_path: str, language: str \| None = None, use_llm: bool = True, run_mumei: bool = True, ctx: Context \| None = None` |  |
| `verify_attempt` | `core_path: str, source_path: str, solver_timeout_ms: int = 5000, solver_resource_limit: int = 1000000, attempt_timeout_ms: int = 30000` | `report` |
| `verify_conformance` | `spec: str, code_path: str, language: str \| None = None, use_llm: bool = True, run_mumei: bool = True, ctx: Context \| None = None` |  |
| `verify_recheck` | `core_path: str, evidence_path: str, source_path: str, solver_timeout_ms: int = 5000, solver_resource_limit: int = 1000000, attempt_timeout_ms: int = 30000` | `report` |
| `verify_accept` | `core_path: str, evidence_path: str, source_path: str, solver_timeout_ms: int = 5000, solver_resource_limit: int = 1000000, attempt_timeout_ms: int = 30000` | `report` |
| `verify_schedule` | `request_path: str, adapters_path: str, argv_map_path: str, policy_path: str, source_path: str, observations_path: str \| None = None, max_attempts: int = 8, memory_bound_mb: int \| None = None, core_path: str \| None = None, core_requirement_path: str \| None = None, core_requirement_list_path: str \| None = None` | `report` |
| `verify_plan` | `request_path: str, adapters_path: str, policy_path: str, observations_path: str \| None = None` | `report` |
| `verify_code_spec_traceability` | `code_file: str, spec_text: str, language: str \| None = None, use_llm: bool = True, run_mumei: bool = True, ctx: Context \| None = None` |  |
| `verify_foreign_code` | `source_code: str, language: str, use_llm: bool = True, run_mumei: bool = True, ctx: Context \| None = None` |  |
| `audit_code` | `source_code: str, language: str, domain_hint: str = '', ctx: Context \| None = None` |  |
| `evidence_check` | `core_path: str, evidence_path: str, attempt_timeout_ms: int = 30000, expected_adapter: str \| None = None` | `report` |
| `evidence_check_schedule` | `core_path: str, schedule_path: str, attempt_timeout_ms: int = 30000` | `report` |
| `evidence_check_attempt_acceptance` | `core_path: str, acceptance_path: str, attempt_timeout_ms: int = 30000` | `report` |
| `evidence_check_adapter` | `core_path: str, manifest_path: str, attempt_timeout_ms: int = 30000` | `report` |
| `evidence_check_list` | `core_path: str, evidence_path: str, attempt_timeout_ms: int = 30000, expected_adapter: str \| None = None` | `report` |
| `evidence_accept_list` | `core_path: str, list_path: str, requirement_path: str = '', requirement_list_path: str = '', attempt_timeout_ms: int = 30000` | `report` |
| `evidence_check_consistency` | `core_path: str, evidence_path: str, attempt_timeout_ms: int = 30000, expected_adapter: str \| None = None` | `report` |
| `evidence_check_accept` | `sequence_json: str, check_json: str` | `acceptance` |
| `evidence_acceptance_eval` | `descriptor_path: str, expected_fingerprint: str \| None = None` | `evaluation` |
| `freshness_eval` | `record_path: str, reference_time: str, max_age_seconds: StrictInt` | `evaluation` |
| `binding_eval` | `record_path: str, evidence_path: str` | `binding` |
| `recovery_eval` | `record_path: str, evidence_paths: list[str]` | `recovery` |
| `signature_eval` | `envelope_path: str, expected_subject: str \| None = None, expected_producer_key: str \| None = None, revocation_list_path: str \| None = None, key_registry_path: str \| None = None, registry_signature_path: str \| None = None, revocation_signature_path: str \| None = None, reference_time: str \| None = None, max_age_seconds: StrictInt \| None = None, min_revocation_version: StrictInt \| None = None` | `evaluation` |
| `signature_verify` | `envelope_path: str, producer_key: str, expected_subject: str \| None = None, expected_producer_key: str \| None = None, revocation_list_path: str \| None = None, key_registry_path: str \| None = None, registry_signature_path: str \| None = None, revocation_signature_path: str \| None = None, reference_time: str \| None = None, max_age_seconds: StrictInt \| None = None, min_revocation_version: StrictInt \| None = None, registry_key: str \| None = None, revocation_key: str \| None = None` | `verification` |
| `evidence_compare` | `evidence_a_path: str, evidence_b_path: str, dual_checker_report_path: str \| None = None` | `comparison` |
| `evidence_identity_check` | `evidence_path: str, source_path: str` | `identity` |
| `evidence_producer_check` | `evidence_path: str, tool: str, adapter_id: str, tool_version: str = '', adapter_version: str = ''` | `identity` |
| `native_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 30000` | `report` |
| `native_attempt` | `core_path: str, source_path: str, bundle_dir: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_accept` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_artifact_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_exit_status_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_exit_status_accept` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_stdout_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_stdout_accept` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_stderr_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_stderr_accept` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_observations_accept` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_object_accept` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_object_acceptance_recheck` | `core_path: str, bundle_dir: str, source_path: str, descriptor_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_object_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_machine_tv_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_observations_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 60000` | `report` |
| `native_check` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 30000` | `report` |
| `native_source_recheck` | `core_path: str, bundle_dir: str, source_path: str, expected_build_id: str, attempt_timeout_ms: int = 30000` | `report` |
| `native_evidence_recheck` | `core_path: str, bundle_dir: str, source_path: str, evidence_path: str, expected_build_id: str, attempt_timeout_ms: int = 30000` | `report` |
| `native_evidence_accept` | `core_path: str, bundle_dir: str, source_path: str, evidence_path: str, expected_build_id: str, attempt_timeout_ms: int = 30000` | `report` |
| `summaries_plan` | `profile: str, stamp: int, tool_version: str = '', histories_path: str = '', rounds: int = 1, max_parallel: int = 1` | `plan`, `observations`, `histories` |
| `ts_summaries` | `source_path: str, resolve_modules: bool = False` | `manifest` |
| `rust_summaries` | `source_path: str, resolve_modules: bool = False` | `manifest` |
| `sol_summaries` | `source_path: str, resolve_modules: bool = False` | `manifest` |
| `ts_summaries_check` | `source_path: str, manifest_path: str, resolve_modules: bool = False` | `check` |
| `rust_summaries_check` | `source_path: str, manifest_path: str, resolve_modules: bool = False` | `check` |
| `sol_summaries_check` | `source_path: str, manifest_path: str, resolve_modules: bool = False` | `check` |
| `ts_summaries_reuse` | `source_path: str, manifest_path: str, resolve_modules: bool = False` | `manifest` |
| `rust_summaries_reuse` | `source_path: str, manifest_path: str, resolve_modules: bool = False` | `manifest` |
| `sol_summaries_reuse` | `source_path: str, manifest_path: str, resolve_modules: bool = False` | `manifest` |
| `ts_summaries_accept` | `source_path: str, manifest_path: str, function: str, resolve_modules: bool = False` | `accept` |
| `rust_summaries_accept` | `source_path: str, manifest_path: str, function: str, resolve_modules: bool = False` | `accept` |
| `sol_summaries_accept` | `source_path: str, manifest_path: str, function: str, resolve_modules: bool = False` | `accept` |
| `ts_summaries_attempt` | `source_path: str, attempt_timeout_ms: int, memory_bound_mb: int = 0` | `report` |
| `rust_summaries_attempt` | `source_path: str, attempt_timeout_ms: int, memory_bound_mb: int = 0` | `report` |
| `sol_summaries_attempt` | `source_path: str, attempt_timeout_ms: int, memory_bound_mb: int = 0` | `report` |
| `ts_summaries_reuse_attempt` | `source_path: str, manifest_path: str, attempt_timeout_ms: int, memory_bound_mb: int = 0` | `report` |
| `rust_summaries_reuse_attempt` | `source_path: str, manifest_path: str, attempt_timeout_ms: int, memory_bound_mb: int = 0` | `report` |
| `sol_summaries_reuse_attempt` | `source_path: str, manifest_path: str, attempt_timeout_ms: int, memory_bound_mb: int = 0` | `report` |
| `go_summaries` | `source_files: str, go_types: str, target_arch: str = 'amd64', imports_json: str = '{}', timeout_s: int = 30` | `manifest` |
| `go_summaries_attempt` | `source_files: str, go_types: str, attempt_timeout_ms: int, target_arch: str = 'amd64', imports_json: str = '{}', timeout_s: int = 30, memory_bound_mb: int = 0` | `report` |
| `go_summaries_check` | `source_files: str, go_types: str, manifest_path: str, target_arch: str = 'amd64', imports_json: str = '{}', timeout_s: int = 30` | `check` |
| `go_summaries_reuse` | `source_files: str, go_types: str, manifest_path: str, target_arch: str = 'amd64', imports_json: str = '{}', timeout_s: int = 30` | `manifest` |
| `go_summaries_reuse_attempt` | `source_files: str, go_types: str, manifest_path: str, attempt_timeout_ms: int, target_arch: str = 'amd64', imports_json: str = '{}', timeout_s: int = 30, memory_bound_mb: int = 0` | `report` |
| `go_summaries_accept` | `source_files: str, go_types: str, manifest_path: str, binding: str, target_arch: str = 'amd64', imports_json: str = '{}', timeout_s: int = 30` | `accept` |
| `suggest_mm_migration` | `code_file: str, language: str, issues_json: str = '[]'` | `migration_hints` |
| `scan_and_fix` | `code_file: str, language: str, spec: str = '', auto_heal: bool = False, heal_output_dir: str = '', domain_hint: str = '', output_format: str = 'json', ctx: Context \| None = None` | `spec_health_issues`, `verification_violations`, `verification_status`, `cross_validation_gaps`, `next_steps`, `migration_hints`, `healed_files`, `heal_errors` |
| `extract_spec_from_code` | `code_file: str, language: str = '', domain_hint: str = '', generate: bool = False, mumei_repo: str = '', ctx: Context \| None = None, target_signature: str \| None = None` | `spec`, `natural_language_spec`, `detected_language`, `warnings`, `code`, `final_spec`, `verified` |

With `generate=true`, pass `target_signature` (e.g. `identity(value: i64) -> i64`)
to require that atom signature. Omit it or use null to leave the signature unconstrained;
an empty string is invalid. If generation retries are exhausted without a match,
the tool returns `error: signature_mismatch` with `expected`, `found`, and `diffs`,
and does not return code.

### Composite register aggregate TV scope (Core #1241/#1242/#1243/#1244)

Core's `machine_code_composite_register_aggregate_tv` is consumed only when
listed in `checks_performed`. It covers one- through sixteen-leaf struct
parameters and direct-call struct arguments, and struct results of at most
four leaves (at most three integer leaves in rax/rdx/rcx and at most two f64
leaves in xmm0/xmm1), with integer and/or f64 leaves; an i128/u128 leaf
occupies two consecutive integer slots, low half first. Integer leaves take
the next register in rdi–r9 and f64 leaves the next in xmm0–xmm7; leaves
without a free register in their class are passed on the argument stack in
declaration order, as LLVM lowers scalar stack arguments. Four-integer-leaf
results (hidden sret) and three-f64-leaf results (x87) fail closed. One- and
two-leaf values use Core's existing assumed SysV eightbyte convention;
aggregates wider than two leaves assume LLVM first-class aggregate lowering,
not SysV C-ABI classification, and
`machine_code_tv_sysv_memory_class_aggregate_abi` stays not performed. This
makes no ABI, runtime or full object-TV claim.

`check_cross_spec_consistency` delegates to `mumei verify --cross-spec-files` and returns the parsed `cross_spec.json`, including contract consistency, global invariant conflicts, source file names, and dependency cycles. Session-type protocol violations (P22) are surfaced both raw (`session_protocol_violations[]`, `session_analysis_skips[]`) and as `missing_constraints[]` with the declared `contradiction_type` (`spec_vs_code`), following the report's own `agent_artifact_mapping[]`; a violation makes `consistent` false, and so does a non-empty `session_analysis_skips[]` — the compiler's bounded session analysis is fail-open, so a skipped effect leaves consistency unestablished rather than proven. If the report's declared mapping for `session_protocol_violations[]` stops matching the mapping the agent applies, the mismatch is reported in `artifact_mapping_divergences[]` instead of being followed silently.

Example `.mcp.json` snippet for Claude Code project MCP config:

```json
{
  "mcpServers": {
    "mumei-forge": {
      "command": "sh",
      "args": ["-lc", "cd ../mumei && exec python mcp_server.py"]
    },
    "mumei-agent": {
      "command": "sh",
      "args": ["-lc", "cd . && exec uv run mumei-agent mcp-server"]
    }
  }
}
```

The committed `.mcp.json` assumes the mumei compiler repository is checked out
as a sibling directory (`../mumei`).  Adjust that path if your workspace layout
differs.  The config intentionally uses `sh -lc "cd ... && exec ..."` instead
of a `cwd` field because Claude Code project MCP configs are most portable when
the working directory is set by the command itself.

### Proof-friendly specification guidance

`get_spec_guidelines()` exposes the same decidable-fragment guidance injected into generation prompts: prefer linear arithmetic, bounded array/sequence access, bounded quantifiers, and explicit finite temporal states. When a spec triggers `outside_decidable_fragment`, callers should simplify the contract, add explicit bounds or witnesses, or route the obligation to Lean.

P8-C metrics in `agent.metrics.Metrics` track how often new specifications fall outside the decidable fragment (`outside_decidable_fragment_warnings`, `z3_unknowns`, `first_pass_verification_success_rate`, and `by_logic_fragment`) so the guidance can be refreshed quarterly.

### Lean fallback diagnostics

Set `MUMEI_LEAN_REPO=/path/to/mumei-lean` to let `proliferate` escalate
`z3_check_result == "unknown"` atoms through the Lean bridge. The fallback contract matches `mumei-lean`: live-generated theorem path `Generated.Std.Math.Abs.abs_saturating_correct`, known-witness fallback `MumeiLean.StdMathAbs`, and stable failure classes `lake_missing`, `partial_translation`, and `stale_translator`. The fallback now
records retryability, per-error-code failure rates, proof-time distribution, and
partial-success status in the summary JSON. See
[`docs/LEAN_FALLBACK.md`](./LEAN_FALLBACK.md) for error-code meanings and
troubleshooting steps.

### MCP-backed verification (opt-in)

Set `USE_MCP_CLIENT=true` to make forge / heal / proliferate route their
verification through `agent.mcp_client.MumeiMCPClient` instead of the
raw `mumei verify --json` subprocess.  The MCP client returns the
richer semantic feedback the mumei MCP server formats (`semantic_feedback`,
`machine_readable`, `counter_example`, `effect_violation`).  Any failure
falls back to the subprocess client so the agent always works.

The client picks a transport automatically:

- **In-process** when the mumei repo is on `PYTHONPATH` (default in CI).
- **stdio subprocess** when `MUMEI_MCP_COMMAND` is set
  (e.g. `MUMEI_MCP_COMMAND="python /path/to/mumei/mcp_server.py"`).

### Unified gap analysis (`PREFER_MCP_GAPS`)

`agent/gap_rules.py` is the offline copy of the gap-rule logic from the
mumei MCP server's `analyze_std_gaps` tool.  Set `PREFER_MCP_GAPS=true`
(and put the mumei repo on `PYTHONPATH`) to make
`agent.proliferate.analyze_gaps` delegate to the authoritative
implementation in the mumei repo.  `proliferate.yml` already does this
in CI so the rule set is always in lockstep with whatever ships in
mumei.

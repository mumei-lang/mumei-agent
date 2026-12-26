---
layout: default
title: "Mumei Agent Documentation"
description: "Categorized guide to Mumei Agent workflows, references, evidence boundaries, and project records."
---

# Mumei Agent Documentation

This index assigns every top-level Markdown document in `docs/` to one category. The [analysis](https://github.com/mumei-lang/mumei-agent/tree/develop/docs/analysis) and [evidence](https://github.com/mumei-lang/mumei-agent/tree/develop/docs/evidence) directories contain dated investigations, measurements, and evidence records.

## Getting started

- [Documentation hub](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/README.md) — This categorized index of the Mumei Agent documentation.
- [CLI and E2E Guide](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CLI_GUIDE.md) — Command examples, generation mode, and end-to-end workflows.
- [Configuration Reference](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CONFIGURATION.md) — Runtime settings, provider setup, and retry budgets.
- [Natural-Language Specification Demo](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/NL_SPEC_DEMO.md) — Recorded flow for extracting specifications from natural-language requirements.

## Using the tools

- [Agent Harness Specification](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/AGENT_HARNESS_SPEC.md) — Control-loop stages, artifacts, verifier gates, and stop conditions.
- [Audit Contract](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/AUDIT_CONTRACT.md) — Stable audit vocabulary, layers, and review boundary.
- [CI Workflows](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CI_WORKFLOWS.md) — Reusable verification gate, audit action, and standalone CI usage.
- [Code-to-Spec Extraction](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CODE_TO_SPEC.md) — Convert supported source code into candidate specifications.
- [Lean Fallback](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/LEAN_FALLBACK.md) — Escalation stages and AI-written Lean proof flow.
- [Lean Fallback Troubleshooting](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/LEAN_FALLBACK_TROUBLESHOOTING.md) — Diagnose Lean bridge escalation outcomes.
- [MCP Server Reference](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/MCP_SERVER.md) — MCP tools, configuration, and server-specific behavior.
- [Meta-Architect](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/META_ARCHITECT.md) — Architectural analysis and refactoring-agent workflow.
- [NLAE Guide](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/NLAE_GUIDE.md) — Optional language-compression and inter-agent workflow features.
- [NLAE Integration](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/NLAE_INTEGRATION.md) — Experimental integration of natural-language autoencoder concepts.
- [Observability](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/OBSERVABILITY.md) — OpenTelemetry traces, metrics, and service-level alerts.
- [Ollama Tuning](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/OLLAMA_TUNING.md) — Local Ollama cache and context tuning.
- [Requirement Mining](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/REQUIREMENT_MINING.md) — Deterministic extraction of requirement candidates from text.
- [Specification Discovery](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/SPEC_DISCOVERY.md) — Chain requirement mining with acquisition and traceability.
- [Verification Workflow Guide](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/VERIFICATION_WORKFLOW_GUIDE.md) — Cross-project workflows and canonical evidence vocabulary.
- [Naming Convention](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/NAMING.md) — CLI flag and environment-variable naming rules.

## Reference (generated)

- [CLI Option Reference](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CLI_REFERENCE.md) — Generated commands, options, defaults, and accepted values.
- [Environment Variable Reference](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/ENV_REFERENCE.md) — Generated environment-variable and default reference.

## Audit and specification workflows

- [Contract Fidelity](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CONTRACT_FIDELITY.md) — Report-only assessment of whether a candidate contract represents intent.
- [Failure Classification](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/FAILURE_CLASSIFICATION.md) — Evidence-bound taxonomy for verification and validation outcomes.
- [Intent Tracking](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/INTENT_TRACKING.md) — Compare specifications before and after refinement.
- [Requirement Traceability](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/REQUIREMENT_TRACEABILITY.md) — Link requirements through discovery, validation, and refinement.
- [Specification Quality Evidence](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/SPEC_QUALITY_EVIDENCE.md) — Report-only specification-quality section in audit output.
- [Specification Refinement Review](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/SPEC_REFINEMENT_REVIEW.md) — Review artifact for before/after specification refinement.
- [Specification Validation](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/SPEC_VALIDATION.md) — Classify candidate specifications before implementation evidence is adopted.
- [Unknown Triage](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/UNKNOWN_TRIAGE.md) — Deterministic routing evidence for inconclusive solver outcomes.

## Evidence, trust & acceptance

- [Audit LLM Provenance](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/AUDIT_LLM_PROVENANCE.md) — Optional sidecar for OpenAI-compatible extraction provenance.
- [Evidence Generation Consumption](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/EVIDENCE_GENERATION_CONSUMPTION.md) — Consumer checks and pin semantics for certificate-generation metadata.
- [External Verifier Pilot](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/EXTERNAL_VERIFIER_PILOT.md) — Scope and limitations of the Z3 CLI adapter pilot.
- [Option Surface Mapping](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/OPTION_SURFACE_MAPPING.md) — Static mapping of declared options, not runtime configuration evidence.
- [Zero-Human Challenge](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/ZERO_HUMAN_CHALLENGE.md) — Recorded autonomous-generation challenge and evidence boundary.

## Native artifacts & correspondence

- [External Object TV Consumption](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/DESIGN_OBJECT_TV_CONSUMPTION.md) — Agent-side consumption design for object-code translation evidence.
- [Runtime and ABI Assurance](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/DESIGN_RUNTIME_ABI_ASSURANCE.md) — Design notes on runtime, ABI, and final-binary assurance.
- [Foreign Memory Footprints](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/FOREIGN_MEMORY_FOOTPRINT.md) — Extract annotations describing memory accessed by foreign functions.

## Design notes & studies

- [Audit Granularity Analysis](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/ANALYSIS_DIRECTORY_AUDIT_GRANULARITY.md) — Study of worst-of aggregation for directory audits.
- [Audit Backlog Review](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/AUDIT_BACKLOG_2026-11-21.md) — Investigation report on the non-deferred audit backlog.
- [Capability Demand Study](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CAPABILITY_DEMAND_STUDY.md) — Snapshot-based study of demand for capability delegation.
- [C06 Compiler-Backed Bindings](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/DESIGN_C06_COMPILER_BACKED_BINDINGS.md) — Design memo for compiler-backed lexical binding resolution.
- [C06 Rust Bindings](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/DESIGN_C06_RUST_BINDINGS.md) — Rust-specific compiler-backed binding design and implementation notes.
- [C06 TypeScript Bindings](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/DESIGN_C06_TS_BINDINGS.md) — TypeScript-specific compiler-backed binding design and implementation notes.

## Project (roadmap, changelog, release)

- [Roadmap](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/ROADMAP.md) — Project implementation checkpoints and priorities.
- [Changelog](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/CHANGELOG.md) — Unreleased and released changes.
- [Autonomous Delivery](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/AUTONOMOUS_DELIVERY.md) — Delivery pipeline that generates, verifies, and publishes changes.
- [Benchmark History](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/BENCHMARK_HISTORY.md) — Time-series history of LLM benchmark runs.
- [V1 Status Audit](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/V1_STATUS_AUDIT.md) — Dated gap report against cross-project V1 milestones.
- [vStd Phase 4 Validation](https://github.com/mumei-lang/mumei-agent/blob/develop/docs/VSTD_PHASE4_VALIDATION.md) — Validation checkpoint for the standard-library expansion phase.

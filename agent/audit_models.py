"""Audit result models and protocols."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from agent.code_to_spec import CodeToSpecResult, Language
from agent.cross_validation_models import ForeignCodeVerdict
from agent.strategies.cross_validation_strategy import CrossValidationReport, CrossValidator
from agent.strategies.foreign_code_strategy import ForeignCodeVerifier
from agent.strategies.spec_health_strategy import SpecHealthChecker


@dataclass
class AuditResult:
    success: bool
    source_file: str
    language: str
    spec_extracted: bool
    verification_status: ForeignCodeVerdict | None = field(default=None, kw_only=True)
    spec_health_issues: list[str] = field(default_factory=list)
    verification_violations: list[str] = field(default_factory=list)
    counterexample_values: list[dict] = field(default_factory=list)
    cross_validation_gaps: list[str] = field(default_factory=list)
    migration_hints: list[dict] = field(default_factory=list)
    healed_files: list[str] = field(default_factory=list)
    heal_errors: list[str] = field(default_factory=list)
    # ``trusted atom`` declarations found in .mm sources — advisory
    # findings (severity ``warning``) since they bypass Z3 verification.
    trusted_atoms: list[dict] = field(default_factory=list)
    next_steps: list[dict] = field(default_factory=list)
    # One entry per extracted atom when the audit ports bodies
    # (``enable_body_port``): function, outcome (proven / refuted /
    # inconclusive / not_ported), reason, body and any counterexample.
    body_ports: list[dict] = field(default_factory=list)
    # One entry per native run when the audit replays inputs natively
    # (``enable_native_replay``): function, input, source (body_port /
    # counterexample / boundary), native result, verdict (violates / meets /
    # outside_requires / raised / unexpressible / unsupported / inconclusive)
    # and reason. ``violates`` entries are the confirmed code findings.
    native_replays: list[dict] = field(default_factory=list)
    # ``mumei.attempt-schedule/v1`` descriptor from the opt-in
    # ``--enable-scheduled-verification`` lane: the unit's generated .mm spec
    # is dispatched through ``run_attempt_schedule`` against the host's
    # declared adapters/policy. A dispatch record — never a verdict or an
    # Evidence acceptance — so it does not alter ``verification_status`` or
    # ``success``.
    scheduled_verification: dict | None = None
    # Advisory Core schedule representation/consistency diagnostic only,
    # never a verdict or Evidence acceptance; it does not alter
    # ``verification_status`` or ``success``.
    scheduled_verification_check: dict | None = None
    # Findings per level: ``code`` (verification_violations: evidence against
    # the code), ``confirmed`` (the ``code`` findings reproduced on the native
    # code by native replay), ``spec`` (spec health and spec/code cross-check diagnostics:
    # evidence against the extracted spec), ``model_limitations`` (spec
    # clauses mumei could not encode) and ``errors``. Only ``code`` and
    # ``errors`` make ``success`` false.
    finding_counts: dict[str, int] = field(default_factory=dict)
    # Additive machine-readable projections derived from the fixed audit keys.
    findings: list[dict] = field(default_factory=list, kw_only=True)
    # additive report-only coverage limitation rows from adoption edge-pattern
    # scanning (#1601/#1604): finite static observations of source syntax —
    # never defects, never acceptance, never CI-failing evidence
    coverage_limitations: list[dict] = field(default_factory=list, kw_only=True)
    triage: dict = field(default_factory=dict, kw_only=True)
    # at the time this result finalized — additive observability for consumer
    # cost estimation. Token counts only, never prices: consumers multiply by
    # their provider's current rates. ``None`` when no LLM call reported usage
    # (MCP sampling usage is not reported by the protocol). In directory
    # audits the aggregate result carries the run total; per-file entries are
    # cumulative snapshots, not per-file attribution.
    llm_usage: dict[str, int] | None = field(default=None, kw_only=True)
    # Per-function verification status projection (additive, optional):
    # function/atom name -> verified/refuted/unverifiable/blocked. The
    # file-level ``verification_status`` rules are unchanged — a file with any
    # unchecked function still cannot be ``verified`` — but this mapping keeps
    # the per-atom evidence visible instead of collapsing it file-wide.
    # ``None`` when no foreign verification ran or no atoms were extracted.
    function_verification: dict[str, str] | None = field(default=None, kw_only=True)
    # Per-clause provenance projection (additive, optional): function name ->
    # {"requires": [...], "ensures": [...]}, each entry {"clause", "source",
    # "quote", "line"} recording whether the clause restates docstring intent,
    # annotation fact, detector inference, or has no provenance evidence
    # (``none``). Post-hoc derived by matching clause content against the
    # audited source; never guesses — unknown provenance is ``none``.
    # ``None`` when no atoms were extracted.
    spec_provenance: dict[str, dict[str, list[dict]]] | None = field(default=None, kw_only=True)
    # Additive machine-readable clause-level extraction gaps. A row records
    # exactly which clause was omitted because the extractor emitted garbled
    # comparison-operator text; it is evidence about extraction coverage, never
    # a defect verdict or an inferred replacement clause.
    spec_extraction_gaps: list[dict] = field(default_factory=list, kw_only=True)
    # Additive machine-readable extraction transformations. Unlike gap rows,
    # these clauses were recovered; the row records the narrow mechanical
    # normalization evidence so consumers can audit or reject the transform.
    spec_extraction_transformations: list[dict] = field(default_factory=list, kw_only=True)
    # Additive finding-triage summary projection: counts of ``findings``
    # rows by triage bucket plus actionable/non-actionable totals.
    # ``actionable`` rows (code_review, spec_review) are findings a
    # consumer can act on; model_limitation/operational rows are evidence
    # about the audit tooling itself, not the audited code. Derived
    # projection only — the ``findings`` rows and their fingerprints are
    # unchanged. ``None`` when no findings projection was built.
    finding_summary: dict | None = field(default=None, kw_only=True)
    # Structured mutation-analysis evidence captured from solver vacuity
    # diagnostics. Entries are report-only extraction of counts/operator
    # identities, never proof that the implementation or specification is
    # correct and never approval to rewrite a contract. ``None`` when no
    # parseable mutation diagnostic was present.
    mutation_evidence: list[dict] | None = field(default=None, kw_only=True)
    # Whether an LLM contributed to this file's spec extraction. Additive
    # provenance used only by the evidence-tier projection: solver-backed
    # violation rows are evidence about the extracted model, and when the
    # extraction itself is LLM-influenced the model's fidelity is unverified,
    # so those rows tier as ``llm_hypothesis`` rather than
    # ``verified_defect_evidence``. Run-level approximation: extraction is
    # uniform per audit run, except that a cache entry written by an earlier
    # LLM run can be served in a no-key run (documented limitation).
    spec_extraction_llm: bool = field(default=False, kw_only=True)
    # Additive per-file extraction completeness for multi-file consumers:
    # ``full`` when extraction produced no omitted atom/clause evidence,
    # ``partial`` when extraction succeeded but some extracted structure was
    # omitted/blocked, and ``failed`` when no usable forge spec was produced.
    # ``None`` only for manually constructed legacy test/in-memory results.
    extraction_status: str | None = field(default=None, kw_only=True)
    proof_certificate: dict[str, object] | None = None
    lean_bridge: dict[str, object] | None = None
    report: str = ""
    errors: list[str] = field(default_factory=list)
    skipped_rate_limited: bool = False
    specification_quality: dict | None = field(default=None, kw_only=True)

@dataclass
class AuditDirectoryResult:
    """Result of auditing a directory of source files."""

    success: bool
    source_dir: str
    language: str
    file_results: list[AuditResult] = field(default_factory=list)
    summary: str = ""
    total_files: int = 0
    files_with_issues: int = 0
    files_with_spec_diagnostics: int = 0
    # Fixed audit-contract keys aggregated across ``file_results`` so directory
    # audits expose the same top-level schema as single-file audits and the
    # MCP ``scan_and_fix`` tool.
    verification_status: ForeignCodeVerdict | None = field(default=None, kw_only=True)
    spec_health_issues: list[str] = field(default_factory=list)
    verification_violations: list[str] = field(default_factory=list)
    cross_validation_gaps: list[str] = field(default_factory=list)
    migration_hints: list[dict] = field(default_factory=list)
    healed_files: list[str] = field(default_factory=list)
    heal_errors: list[str] = field(default_factory=list)
    trusted_atoms: list[dict] = field(default_factory=list)
    # Declared summary-manifest metadata collected by
    # ``audit --enable-summaries`` (route, unit, status, context key,
    # function count) — advisory; manifest bytes are never stored.
    summary_audits: list[dict] = field(default_factory=list)
    # Advisory ``mumei.summaries-plan/v1`` documents recorded by
    # ``audit --enable-summary-plan`` (one per summary profile present
    # among the collected units) — routing only; a selected adapter is
    # not an accepted manifest.
    summary_plans: list[dict] = field(default_factory=list)
    next_steps: list[dict] = field(default_factory=list)
    finding_counts: dict[str, int] = field(default_factory=dict)
    findings: list[dict] = field(default_factory=list, kw_only=True)
    triage: dict = field(default_factory=dict, kw_only=True)
    # Additive finding-triage summary projection, same shape and
    # semantics as ``AuditResult.finding_summary``: counts by triage
    # bucket with actionable (code_review/spec_review) vs non-actionable
    # totals. Derived only — directory ``findings`` rows and fingerprints
    # are unchanged.
    finding_summary: dict | None = field(default=None, kw_only=True)
    # Cumulative process-wide LLM token usage (calls/prompt/completion/total)
    # at the time this result finalized — additive observability for consumer
    # cost estimation. Token counts only, never prices: consumers multiply by
    # their provider's current rates. ``None`` when no LLM call reported usage
    # (MCP sampling usage is not reported by the protocol). In directory
    # audits the aggregate result carries the run total; per-file entries are
    # cumulative snapshots, not per-file attribution.
    llm_usage: dict[str, int] | None = field(default=None, kw_only=True)
    # Additive per-file propagation of the per-function verification
    # projection: file label -> {function: status}. ``None`` when no file
    # carried a mapping. File-level semantics are unchanged; this only
    # exposes the per-file mappings at the aggregate level for directory
    # audit consumers.
    function_verification: dict[str, dict[str, str]] | None = field(default=None, kw_only=True)
    errors: list[str] = field(default_factory=list)
    skipped_rate_limited_files: list[str] = field(default_factory=list)
    # Additive machine-readable directory extraction summary. ``partial`` is
    # reporting metadata only: it never relaxes the all-files audit contract or
    # turns extraction failure into code evidence.
    extraction_summary: dict | None = field(default=None, kw_only=True)

class CodeToSpecExtractorLike(Protocol):
    def extract_from_file(
        self,
        code_path: Path,
        language: Language | None = None,
        *,
        domain_hint: str = "",
        mumei_client: object | None = None,
        max_retries: int = 3,
    ) -> CodeToSpecResult:
        ...

class MumeiVerifyClientLike(Protocol):
    def verify(
        self,
        source_path: str,
        report_dir: str | None = None,
        extra_args: list[str] | None = None,
        spec_code_mapping: list[dict] | None = None,
        collect_decidable_metrics: bool = False,
    ) -> dict[str, object]:
        ...

class ForeignCodeVerifierLike(Protocol):
    def verify(self, source_code: str, language: str) -> dict[str, object]:
        ...

class CrossValidatorLike(Protocol):
    def validate_spec_vs_impl(
        self,
        spec_path: str,
        impl_path: str,
        language: str,
    ) -> CrossValidationReport:
        ...

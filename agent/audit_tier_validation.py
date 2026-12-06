"""Consumer-side validation for audit evidence trust tiers (mumei-agent#1600).

The tier vocabulary separates mathematically verified defect evidence from
LLM hypotheses, spec-quality diagnostics, extraction limitations and
environment failures. This module is the fail-closed consumer boundary:
unknown tier, missing tier, contradictory tier/verification-basis metadata,
schema drift or malformed summary shapes are never consumed — they fail
closed. Absence of evidence is ``not_established``, never zero coverage.
"""
from __future__ import annotations

from agent.audit_findings import EVIDENCE_TIERS, FINDINGS_SCHEMA, SUMMARY_SCHEMA

TIER_VALIDATION_SCHEMA = "mumei.audit-tier-validation/v1"

# Pinned compatibility matrix: which verification_basis values may carry
# which evidence tier. A contradiction means the producer's metadata is
# internally inconsistent — never guess which field is right, fail closed.
#
# - verified_defect_evidence: deterministic chains only — native replay of
#   the real code, direct static analysis, or solver-backed evidence from a
#   deterministic extraction.
# - llm_hypothesis: solver-backed evidence about an LLM-influenced model;
#   the basis is still the solver/native machinery, so the same basis values
#   appear here — the tier distinction is the extraction chain, and the
#   matrix cannot separate them by basis alone. What it CAN exclude: pure
#   operational/spec bases laundered into defect tiers.
# - spec_quality: spec-health, cross-validation and trusted-atom bases.
#   ``z3-spec-health`` is the emitted basis for solver-backed spec-health
#   diagnostics; accepting it does not promote those rows beyond spec_quality.
# - unsupported_extraction: encoding-coverage bases.
# - environment: operational/extraction-check bases.
# - spec_refinement_candidate: refinement workflow bases (reserved).
SOLVER_OR_DIRECT_BASES = frozenset(
    {"native-replay", "deterministic-static-analysis", "z3", "body-port"}
)
TIER_BASIS_MATRIX: dict[str, frozenset[str]] = {
    "verified_defect_evidence": SOLVER_OR_DIRECT_BASES,
    "llm_hypothesis": SOLVER_OR_DIRECT_BASES,
    "spec_quality": frozenset(
        {"spec-health", "z3-spec-health", "cross-validation", "trusted-atom"}
    ),
    "unsupported_extraction": frozenset(
        # coverage-limitation rows (#1601/#1604) are finite static syntax
        # observations whose extraction coverage is limited — honestly
        # observed, never mumei-encoding artifacts
        {"mumei-encoding", "finite-static-observation"}
    ),
    "environment": frozenset(
        {"operational", "deterministic-extraction-check"}
    ),
    "spec_refinement_candidate": frozenset(
        {"refinement-counterexample", "refinement-vacuity"}
    ),
}

# Default CI policy, machine-readable: only verifier-backed defect evidence
# may fail CI by default. Hypotheses, spec-quality signals, extraction
# limitations and environment rows are report-only — they are evidence a
# reviewer should see, never an automatic gate. This is a default-policy
# statement, not a suppression mechanism: consumers may tighten, never
# silently loosen hypotheses into defect evidence.
DEFAULT_FAIL_TIERS = ("verified_defect_evidence",)
REPORT_ONLY_TIERS = tuple(t for t in EVIDENCE_TIERS if t not in DEFAULT_FAIL_TIERS)

TIER_POLICY = {
    "schema": "mumei.audit-tier-policy/v1",
    "default_fail_tiers": list(DEFAULT_FAIL_TIERS),
    "report_only_tiers": list(REPORT_ONLY_TIERS),
    "boundary": (
        "an llm_hypothesis is never verified evidence without independent "
        "verifier-backed proof; spec diagnostics are not defects; absence of "
        "evidence is not_established, never zero coverage; this policy is a "
        "consumer default, not an approval or correctness verdict"
    ),
}


def validate_finding_row(row: object) -> list[str]:
    """Fail-closed validation of one finding row's tier metadata."""
    problems: list[str] = []
    if not isinstance(row, dict):
        return ["finding row is not an object — malformed rows fail closed"]
    if row.get("schema") != FINDINGS_SCHEMA:
        problems.append(
            f"finding schema {row.get('schema')!r} — must be exactly {FINDINGS_SCHEMA!r}; schema drift fails closed"
        )
    tier = row.get("evidence_tier")
    if tier is None or tier == "":
        problems.append("evidence_tier missing — every emitted item must carry an explicit machine-readable tier")
        return problems
    if tier not in EVIDENCE_TIERS:
        problems.append(
            f"evidence_tier {tier!r} outside the pinned vocabulary — unknown tiers fail closed, taxonomy drift is never absorbed"
        )
        return problems
    basis = row.get("verification_basis")
    if not isinstance(basis, str) or not basis:
        problems.append("verification_basis missing — tier metadata cannot be consistency-checked without it")
        return problems
    allowed = TIER_BASIS_MATRIX.get(tier, frozenset())
    if basis not in allowed:
        problems.append(
            f"contradictory tier metadata: tier {tier!r} with verification_basis {basis!r} — the combination is outside the pinned compatibility matrix, fail closed"
        )
    return problems


def validate_finding_rows(rows: object) -> list[str]:
    problems: list[str] = []
    if not isinstance(rows, list):
        return ["findings payload is not a list — malformed shapes fail closed"]
    for index, row in enumerate(rows):
        for problem in validate_finding_row(row):
            problems.append(f"row {index}: {problem}")
    return problems


def validate_summary(summary: object) -> list[str]:
    """Validate the finding-summary projection: schema, per-tier count
    coverage and the machine-readable policy block."""
    problems: list[str] = []
    if not isinstance(summary, dict):
        return ["finding summary is not an object — malformed shapes fail closed"]
    if summary.get("schema") != SUMMARY_SCHEMA:
        problems.append(
            f"summary schema {summary.get('schema')!r} — must be exactly {SUMMARY_SCHEMA!r}; taxonomy drift fails closed"
        )
    by_tier = summary.get("by_tier")
    if not isinstance(by_tier, dict):
        problems.append("by_tier counts missing — consumers cannot separate verified findings from hypotheses")
    else:
        unknown = sorted(set(by_tier) - set(EVIDENCE_TIERS))
        if unknown:
            problems.append(f"by_tier carries unknown tier keys {unknown} — taxonomy drift fails closed")
        missing = sorted(set(EVIDENCE_TIERS) - set(by_tier))
        if missing:
            problems.append(f"by_tier omits tiers {missing} — zero-count tiers must be stated explicitly, absence is not zero")
        for tier, count in by_tier.items():
            if not isinstance(count, int) or count < 0:
                problems.append(f"by_tier[{tier!r}] is not a non-negative integer")
    policy = summary.get("tier_policy")
    if not isinstance(policy, dict):
        problems.append("tier_policy block missing — default CI behavior must be explicit and machine-readable")
    elif policy.get("schema") != TIER_POLICY["schema"]:
        problems.append(f"tier_policy schema {policy.get('schema')!r} — policy drift fails closed")
    elif policy.get("default_fail_tiers") != list(DEFAULT_FAIL_TIERS):
        problems.append("default_fail_tiers diverges from the pinned default — silent policy loosening fails closed")
    not_established = summary.get("not_established_files")
    if not isinstance(not_established, int) or not_established < 0:
        problems.append("not_established_files missing or malformed — absence of evidence must be counted, never zeroed")
    return problems


def validate_report(report: object) -> dict:
    """Validate a findings+summary pair and return a machine-readable verdict."""
    problems: list[str] = []
    rows = None
    summary = None
    if isinstance(report, dict):
        rows = report.get("findings")
        summary = report.get("summary")
    if rows is not None:
        problems.extend(validate_finding_rows(rows))
    else:
        problems.append("findings rows missing — nothing validated is never a pass")
    if summary is not None:
        problems.extend(validate_summary(summary))
    else:
        problems.append("summary missing — tier counts and policy cannot be verified")
    return {
        "schema": TIER_VALIDATION_SCHEMA,
        "status": "validated" if not problems else "not_established",
        "problems": problems,
        "boundary": (
            "validation verifies internal consistency of tier metadata only — "
            "never defect truth, never approval, never correctness; a "
            "consistent fabrication passes by design and is constrained only "
            "by independent re-derivation"
        ),
    }


def _validation_units(payload: object) -> tuple[list[tuple[str, object]], str | None]:
    """Return audit-shaped validation units or an input-shape error.

    Directory audits are validated per file and as an aggregate. A missing
    ``findings`` key inside an otherwise audit-shaped unit is a validation
    failure, but a payload with no audit-shape keys at all is an input-shape
    error instead of a vacuous validation result.
    """
    if not isinstance(payload, dict):
        return [], "input is not a JSON object"
    units: list[tuple[str, object]] = []
    file_results = payload.get("file_results")
    if file_results is not None:
        if not isinstance(file_results, list):
            return [], "file_results is not a list"
        for index, file_result in enumerate(file_results):
            if not isinstance(file_result, dict):
                return [], f"file_results[{index}] is not an object"
            label = file_result.get("source_file") or f"file_results[{index}]"
            units.append((str(label), file_result))
    if file_results is not None or "findings" in payload or "finding_summary" in payload:
        units.append(("aggregate" if file_results is not None else "report", payload))
    if not units:
        return [], "input is not identifiable as a mumei audit JSON report"
    return units, None


def validate_audit_payload(payload: object) -> dict:
    """Validate a production audit JSON payload, including directory recursion."""
    units, shape_error = _validation_units(payload)
    if shape_error is not None:
        return {
            "schema": TIER_VALIDATION_SCHEMA,
            "status": "input_shape_error",
            "problems": [shape_error],
            "report_count": 0,
            "boundary": (
                "input-shape errors are operational consumer errors, never validation passes; "
                "validation never repairs or infers missing tier metadata"
            ),
        }
    problems: list[str] = []
    for label, unit in units:
        if not isinstance(unit, dict):
            problems.append(f"{label}: validation unit is not an object")
            continue
        verdict = validate_report(
            {
                "findings": unit.get("findings"),
                "summary": unit.get("finding_summary"),
            }
        )
        problems.extend(f"{label}: {problem}" for problem in verdict["problems"])
    return {
        "schema": TIER_VALIDATION_SCHEMA,
        "status": "validated" if not problems else "not_established",
        "problems": problems,
        "report_count": len(units),
        "boundary": (
            "validation verifies internal consistency of tier metadata only — never defect truth, "
            "never approval, never correctness; partial or contradictory metadata fails closed"
        ),
    }

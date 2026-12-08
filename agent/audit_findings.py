"""Stable machine-readable finding and triage projection for audit results.

The projection is derived from the fixed audit keys; those keys remain the
source of truth. It adds category, confidence and verification-basis metadata
so CI consumers do not have to re-implement string-based dogfood triage.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from agent.audit_models import AuditDirectoryResult, AuditResult

FINDINGS_SCHEMA = "mumei.audit-findings/v1"
SUMMARY_SCHEMA = "mumei.audit-finding-summary/v1"
TRIAGE_SCHEMA = "mumei.audit-triage/v1"

# Evidence tiers for the additive ``evidence_tier`` finding field. The tier
# classifies the evidence machinery behind a finding, never its severity:
#
# - ``verified_defect_evidence``: deterministic source-direct analysis,
#   native replay on the real code, or solver-backed evidence whose
#   extraction chain is deterministic (no LLM in the loop).
# - ``llm_hypothesis``: solver-backed evidence about an LLM-influenced
#   extraction — the solver verified a model whose fidelity to the audited
#   code is itself unverified, so the row is a strong but unverified
#   hypothesis about the code. Reserved also for future pure-LLM findings.
# - ``spec_quality``: weak-spec / intent-alignment signals — spec health,
#   spec-vs-code cross-check gaps, trusted-atom assurance warnings.
# - ``unsupported_extraction``: extraction/translation coverage limitations
#   (encoding gaps) — the tooling could not represent the input.
# - ``environment``: operational failures — malformed extraction, tool
#   startup failures, timeouts. Nothing about the code was learned.
# - ``spec_refinement_candidate``: reserved for the spec-refinement workflow
#   (counterexample/vacuity-derived improvement candidates); no current
#   emitter — the tier exists so consumers can handle it before it appears.
EVIDENCE_TIERS = (
    "verified_defect_evidence",
    "llm_hypothesis",
    "spec_quality",
    "unsupported_extraction",
    "environment",
    "spec_refinement_candidate",
)
_TIMEOUT_MARKERS = ("timeout", "timed out", "deadline exceeded")
_RATE_LIMIT_MARKERS = (
    "error code: 429",
    "rate limit",
    "rate_limit",
    "tokens per min",
    "too many requests",
    "retry-after",
)


_COVERAGE_ROW_REQUIRED_KEYS = {
    "schema",
    "pattern",
    "classification",
    "evidence_class",
    "line",
    "detail",
    "not_established",
    "never",
}

_MUTATION_MESSAGE_RE = re.compile(
    r"surviving mutants \[([^\]]*)\];\s*tested (\d+), killed (\d+), unanalyzable (\d+)"
)
_MUTANT_TOKEN_RE = re.compile(
    r"^(?P<operator>[A-Za-z_][A-Za-z0-9_-]*):(?P<before>[^@\s]+)->(?P<after>[^@\s]+)@(?P<site>\d+)$"
)


def capture_mutation_evidence(messages: list[str]) -> list[dict] | None:
    """Capture structured mutation counts/operator identities from solver text.

    The solver currently exposes mutation evidence only inside diagnostic
    strings. Parsing is deliberately exact-shape and additive: malformed or
    absent text produces no row and never relaxes any spec-health finding.
    ``none`` is an explicit empty survivor list, not a mutant operator.
    """
    entries: list[dict] = []
    for message in messages:
        match = _MUTATION_MESSAGE_RE.search(message)
        if match is None:
            continue
        survivors: list[dict] = []
        unparsed: list[str] = []
        for token in (part.strip() for part in match.group(1).split(",")):
            if not token or token == "none":
                continue
            mutant = _MUTANT_TOKEN_RE.match(token)
            if mutant is None:
                unparsed.append(token)
                continue
            survivors.append(
                {
                    "token": token,
                    "operator": mutant.group("operator"),
                    "before": mutant.group("before"),
                    "after": mutant.group("after"),
                    "site": int(mutant.group("site")),
                }
            )
        entries.append(
            {
                "schema": "mumei-agent.mutation-evidence/v0",
                "source_message": message,
                "mutants_tested": int(match.group(2)),
                "mutants_killed": int(match.group(3)),
                "mutants_unanalyzable": int(match.group(4)),
                "surviving_mutants": survivors,
                "unparsed_survivor_tokens": unparsed,
                "interpretation_ceiling": (
                    "solver mutation diagnostic only: evidence about postcondition discrimination in the "
                    "rendered specification, never proof of implementation correctness or spec adequacy"
                ),
            }
        )
    return entries or None


_COVERAGE_ROW_SCHEMA = "mumei-agent.adoption-coverage-limitation/v0"
_COVERAGE_CLASSIFICATIONS = frozenset(
    {
        "modelable",
        "deliberate_domain_narrowing",
        "unsupported_extraction",
        "environment_limitation",
        "coverage_limitation",
    }
)


def _coverage_row_valid(cov: object) -> bool:
    """Shape validation boundary for coverage-limitation rows. Malformed rows
    are never valid coverage evidence — they surface as loud malformed-row
    findings instead of silently vanishing or silently passing."""
    if not isinstance(cov, dict):
        return False
    if set(cov.keys()) != _COVERAGE_ROW_REQUIRED_KEYS:
        return False
    if cov.get("schema") != _COVERAGE_ROW_SCHEMA:
        return False
    if cov.get("classification") not in _COVERAGE_CLASSIFICATIONS:
        return False
    if not isinstance(cov.get("pattern"), str) or not cov.get("pattern"):
        return False
    if cov.get("evidence_class") != "finite_static_observation":
        return False
    if cov.get("line") is not None and not isinstance(cov.get("line"), int):
        return False
    return (
        isinstance(cov.get("detail"), str)
        and isinstance(cov.get("not_established"), str)
        and isinstance(cov.get("never"), str)
    )


def build_file_findings(result: AuditResult) -> list[dict]:
    llm_extraction = getattr(result, "spec_extraction_llm", False)
    rows: list[dict] = []
    rows.extend(
        _finding(
            result.source_file,
            category="code",
            severity="error",
            confidence=_violation_confidence(message),
            verification_basis=_violation_basis(message),
            evidence_tier=_violation_tier(message, llm_extraction),
            message=message,
            triage_bucket="code_review",
        )
        for message in result.verification_violations
    )
    rows.extend(
        _finding(
            result.source_file,
            category=_spec_category(message),
            severity="error" if _is_malformed(message) else "warning",
            confidence="high",
            verification_basis=_spec_basis(message),
            evidence_tier=(
                "environment" if _is_malformed(message)
                else "unsupported_extraction" if _is_encoding_gap(message)
                else "spec_quality"
            ),
            message=message,
            triage_bucket=(
                "operational" if _is_malformed(message)
                else "model_limitation" if _is_encoding_gap(message)
                else "spec_review"
            ),
        )
        for message in result.spec_health_issues
    )
    rows.extend(
        _finding(
            result.source_file,
            category="spec",
            severity="warning",
            confidence="medium",
            verification_basis="cross-validation",
            # A cross-check gap is a divergence signal between the extracted
            # spec and the code — evidence about spec/intent alignment
            # quality, never solver-backed defect evidence, whichever lane
            # produced the extraction.
            evidence_tier="spec_quality",
            message=message,
            triage_bucket="spec_review",
        )
        for message in result.cross_validation_gaps
    )
    for atom in result.trusted_atoms:
        rows.append(_trusted_atom_finding(result.source_file, atom))
    rows.extend(
        _finding(
            result.source_file,
            category="error",
            severity="error",
            confidence="high",
            verification_basis="operational",
            evidence_tier="environment",
            message=message,
            triage_bucket="operational",
        )
        for message in result.errors
    )

    rows.extend(_spec_refinement_candidate_findings(result))

    # adoption edge-pattern coverage limitations (#1601/#1604): additive
    # report-only rows classified ``unsupported_extraction`` — static syntax
    # observation of an edge pattern means coverage there is limited, never
    # that a defect is present or absent. Category ``coverage`` keeps them out
    # of every code-finding lane; the tier keeps them report-only under every
    # fail_on mode. Rows never suppress, rewrite or downweight defect findings.
    for cov in getattr(result, "coverage_limitations", None) or []:
        valid = _coverage_row_valid(cov)
        rows.append(
            _finding(
                result.source_file,
                category="coverage",
                severity="info",
                confidence="high" if valid else "low",
                verification_basis="finite-static-observation",
                evidence_tier="unsupported_extraction",
                message=(
                    f"coverage limitation ({cov.get('pattern')}): {cov.get('detail')}"
                    if valid
                    else f"malformed coverage-limitation row fails closed at the validation boundary — shape invalid, never treated as coverage evidence: {str(cov)[:120]}"
                ) if isinstance(cov, dict) else "malformed coverage-limitation row fails closed at the validation boundary — non-object row, never treated as coverage evidence",
                triage_bucket="informational",
                line=(cov.get("line") if isinstance(cov, dict) and isinstance(cov.get("line"), int) else None),
            )
        )
    return rows


def _lexical_absolute_path(path: str) -> Path:
    """Return a cwd-independent path without collapsing symlinked audit inputs."""
    return Path(os.path.abspath(os.path.expanduser(path)))


def _root_relative_source_key(source_file: str, source_dir: str) -> str:
    root = _lexical_absolute_path(source_dir)
    if any((candidate / ".git").exists() for candidate in (root, *root.parents)):
        # In a git checkout the durable identity is the repository-relative
        # file path. This is independent of the checkout directory name and
        # also distinguishes src/x from other/x when the audit root changes.
        return _stable_source_key(source_file)
    try:
        # Outside a git checkout (for example a temporary multi-repository
        # scan root), keep the audit-root-relative prefix so independent
        # nested trees do not collapse onto the same key.
        return _lexical_absolute_path(source_file).relative_to(root).as_posix()
    except (OSError, ValueError):
        return _stable_source_key(source_file)


def _refingerprint_for_audit_root(row: dict, source_dir: str) -> None:
    row["fingerprint"] = _fingerprint(
        str(row["category"]),
        str(row["verification_basis"]),
        str(row["message"]),
        _root_relative_source_key(str(row["source_file"]), source_dir),
        row.get("line") if type(row.get("line")) is int else None,
    )


def build_directory_findings(result: AuditDirectoryResult) -> list[dict]:
    rows = [
        finding
        for file_result in result.file_results
        for finding in (file_result.findings or build_file_findings(file_result))
    ]
    for row in rows:
        # Directory baselines are keyed relative to the audited root. This keeps
        # identical diagnostics in independent nested checkouts distinct while
        # remaining stable across invocation subdirectories.
        _refingerprint_for_audit_root(row, result.source_dir)
    seen = {finding["fingerprint"] for finding in rows}
    for atom in result.trusted_atoms:
        source_file = (
            str(atom.get("file") or result.source_dir)
            if isinstance(atom, dict)
            else result.source_dir
        )
        if isinstance(atom, dict) and atom.get("file") and not os.path.isabs(source_file):
            source_file = str(Path(result.source_dir) / source_file)
        row = _trusted_atom_finding(source_file, atom)
        _refingerprint_for_audit_root(row, result.source_dir)
        if row["fingerprint"] not in seen:
            seen.add(row["fingerprint"])
            rows.append(row)
    rows.extend(
        _finding(
            result.source_dir,
            category="error",
            severity="error",
            confidence="high",
            verification_basis="operational",
            evidence_tier="environment",
            message=message,
            triage_bucket="operational",
        )
        for message in result.errors
    )
    return rows


_ACTIONABLE_BUCKETS = frozenset({"code_review", "spec_review"})


def build_finding_summary(rows: list[dict], *, not_established_files: int = 0) -> dict:
    """Aggregate findings rows into an actionable/non-actionable projection.

    ``actionable`` rows (``code_review``/``spec_review``) are evidence a
    consumer can act on in the audited code or its documented intent.
    ``model_limitation`` rows are evidence about the audit tooling's encoding
    coverage, ``operational`` rows about the audit run itself — neither is
    actionable in the consumer's code, so they are counted separately instead
    of padding the triage volume. Derived projection only: the rows and
    their fingerprints are unchanged.
    """
    by_bucket: dict[str, int] = {}
    for row in rows:
        bucket = str(row.get("triage_bucket") or "other")
        by_bucket[bucket] = by_bucket.get(bucket, 0) + 1
    actionable = sum(by_bucket.get(bucket, 0) for bucket in _ACTIONABLE_BUCKETS)
    by_tier: dict[str, int] = {}
    for row in rows:
        tier = str(row.get("evidence_tier") or "unknown")
        by_tier[tier] = by_tier.get(tier, 0) + 1
    return {
        "schema": SUMMARY_SCHEMA,
        "total": len(rows),
        "actionable": actionable,
        "non_actionable": len(rows) - actionable,
        "by_bucket": dict(sorted(by_bucket.items())),
        # Tier counts let consumers separate verified defect evidence from
        # hypotheses, spec-quality signals and operational noise without
        # re-implementing the classification. Same derived-projection
        # discipline as by_bucket: rows and fingerprints are unchanged.
        "by_tier": {
            tier: by_tier.get(tier, 0)
            for tier in sorted(set(EVIDENCE_TIERS) | set(by_tier))
        },
        # Files where extraction or environment failures prevented evidence
        # production. Absence of evidence is not_established, never zero
        # coverage — consumers must see the count explicitly.
        "not_established_files": not_established_files,
        # Machine-readable default CI policy: only verifier-backed defect
        # evidence may fail CI by default; hypotheses, spec-quality signals,
        # extraction limitations and environment rows are report-only. This
        # is a default-policy statement, never an approval verdict.
        "tier_policy": {
            "schema": "mumei.audit-tier-policy/v1",
            "default_fail_tiers": ["verified_defect_evidence"],
            "report_only_tiers": [
                tier for tier in EVIDENCE_TIERS if tier != "verified_defect_evidence"
            ],
            "boundary": (
                "an llm_hypothesis is never verified evidence without independent "
                "verifier-backed proof; spec diagnostics are not defects; absence of "
                "evidence is not_established, never zero coverage; this policy is a "
                "consumer default, not an approval or correctness verdict"
            ),
        },
    }


def build_file_triage(result: AuditResult) -> dict:
    category = _unverifiable_category(result)
    refuted = (
        [result.source_file] if result.verification_status == "refuted" else []
    )
    verified = [result.source_file] if result.verification_status == "verified" else []
    unverifiable = {key: [] for key in _unverifiable_keys()}
    if result.verification_status not in {"refuted", "verified"}:
        unverifiable[category].append(result.source_file)
    return _triage_dict(refuted, verified, unverifiable)


def build_directory_triage(result: AuditDirectoryResult) -> dict:
    refuted: list[str] = []
    verified: list[str] = []
    unverifiable = {key: [] for key in _unverifiable_keys()}
    for file_result in result.file_results:
        if file_result.verification_status == "refuted":
            refuted.append(file_result.source_file)
        elif file_result.verification_status == "verified":
            verified.append(file_result.source_file)
        else:
            unverifiable[_unverifiable_category(file_result, result)].append(
                file_result.source_file
            )
    return _triage_dict(refuted, verified, unverifiable)


def _is_spec_vacuity_signal(message: str) -> bool:
    lowered = message.lower()
    return (
        "vacuity" in lowered
        or "vacuous" in lowered
        or "surviving mutant" in lowered
        or "near-vacuous" in lowered
    )


def _spec_refinement_candidate_findings(result: AuditResult) -> list[dict]:
    """Emit additive spec-refinement candidates already derivable from audit evidence.

    These rows are review candidates only. A vacuity signal says the measured
    postcondition discrimination is weak; a counterexample does not distinguish
    implementation defect from specification defect. Neither row is proof,
    approval, or an automatic rewrite.
    """
    rows: list[dict] = []
    mutation_entries = capture_mutation_evidence(result.spec_health_issues) or []
    mutation_by_message = {
        str(entry.get("source_message")): entry for entry in mutation_entries
    }
    for message in result.spec_health_issues:
        if _is_malformed(message) or _is_encoding_gap(message) or not _is_spec_vacuity_signal(message):
            continue
        mutation = mutation_by_message.get(message)
        row = _finding(
            result.source_file,
            category="spec",
            severity="info",
            confidence="medium",
            verification_basis="refinement-vacuity",
            evidence_tier="spec_refinement_candidate",
            message=(
                "spec refinement candidate (resolve_vacuity; unreviewed proposal only, never proof): "
                + message
            ),
            triage_bucket="spec_review",
        )
        if mutation is not None:
            # Additive evidence payload, deliberately outside the stable
            # fingerprint inputs: structured capture improves reviewability
            # without re-opening consumer baselines for the same text finding.
            row["mutation_evidence"] = mutation
        rows.append(row)
    seen_counterexample_functions: set[str] = set()
    for entry in result.counterexample_values:
        if not isinstance(entry, dict):
            continue
        function_name = str(entry.get("function_name") or "<unknown>")
        if function_name in seen_counterexample_functions:
            continue
        seen_counterexample_functions.add(function_name)
        rows.append(
            _finding(
                result.source_file,
                category="spec",
                severity="info",
                confidence="medium",
                verification_basis="refinement-counterexample",
                evidence_tier="spec_refinement_candidate",
                message=(
                    "spec refinement candidate (human_decision_required; counterexample does not distinguish "
                    "implementation defect from specification defect; unreviewed proposal only, never proof): "
                    + function_name
                ),
                triage_bucket="spec_review",
            )
        )
    return rows


def _finding(
    source_file: str,
    *,
    category: str,
    severity: str,
    confidence: str,
    verification_basis: str,
    evidence_tier: str,
    message: str,
    triage_bucket: str,
    line: int | None = None,
) -> dict:
    return {
        "schema": FINDINGS_SCHEMA,
        "category": category,
        "severity": severity,
        "confidence": confidence,
        "verification_basis": verification_basis,
        # Additive tier classification of the evidence machinery. Not part of
        # the fingerprint: reclassifying a tier must never re-open triage or
        # baseline state for the same underlying finding.
        "evidence_tier": evidence_tier,
        "message": _redact_message(str(message), [source_file]),
        "source_file": source_file,
        "line": line,
        "triage_bucket": triage_bucket,
        "fingerprint": _fingerprint(
            category,
            verification_basis,
            _redact_message(str(message), [source_file]),
            _stable_source_key(source_file),
            line,
        ),
    }


def _trusted_atom_finding(source_file: str, atom: dict) -> dict:
    line = atom.get("line") if isinstance(atom, dict) else None
    line = line if type(line) is int and line > 0 else None
    atom_name = atom.get("atom") if isinstance(atom, dict) else ""
    message = "trusted atom bypasses Z3 verification" + (
        f": {atom_name}" if atom_name else ""
    )
    row = _finding(
        source_file,
        category="advisory",
        severity="warning",
        confidence="high",
        verification_basis="trusted-atom",
        # A trusted atom is a spec-level decision that weakens assurance —
        # the atom bypasses verification — so it tiers as a spec-quality
        # signal, never as defect evidence and never as a coverage
        # limitation of the extraction machinery.
        evidence_tier="spec_quality",
        message=message,
        triage_bucket="advisory",
        line=line,
    )
    return row


def _violation_tier(message: str, llm_extraction: bool) -> str:
    """Classify a verification-violation row into an evidence tier.

    Conservative rule: nothing whose evidence chain passed through an
    unverified model escalates to ``verified_defect_evidence``.

    - Native replay executes the real audited code, so it is verified
      defect evidence in either lane.
    - Deterministic static analysis reads the source directly — no model
      fidelity question exists — so it is verified defect evidence in
      either lane.
    - Solver-backed evidence and its failure notices concern the
      extracted model. With a deterministic extraction chain that is what
      the issue contract calls verified defect evidence; with an
      LLM-influenced extraction the model's fidelity is itself unverified,
      so the row is a solver-confirmed defect in an unverified model —
      a strong ``llm_hypothesis`` about the code, no more.
    - Tool-startup failures surfaced through the violations channel are
      operational: nothing about the code was learned.
    """
    lowered = message.lower()
    if lowered.startswith("mumei verify failed to start"):
        return "environment"
    basis = _violation_basis(message)
    if basis in {"native-replay", "deterministic-static-analysis"}:
        return "verified_defect_evidence"
    if llm_extraction:
        return "llm_hypothesis"
    return "verified_defect_evidence"


def _is_solver_failure_notice(message: str) -> bool:
    heading, _, _ = message.partition(":")
    return heading.lower().split() == ["mumei", "verify", "failed"]


def _violation_basis(message: str, *, classify_failure_notice: bool = True) -> str:
    lowered = message.lower()
    if lowered.startswith("mumei verify failed to start"):
        return "operational"
    if "native-replay:" in lowered:
        return "native-replay"
    if lowered.startswith("body-port:"):
        return "body-port"
    if (
        "counterexample" in lowered
        or "counter-example" in lowered
        or "status=refuted" in lowered
        or "status=failed" in lowered
    ):
        return "z3"
    if classify_failure_notice and _is_solver_failure_notice(message):
        return "z3"
    return "deterministic-static-analysis"


def _violation_confidence(message: str) -> str:
    basis = _violation_basis(message)
    if basis == "native-replay":
        return "high"
    if basis == "body-port":
        return "medium"
    if basis == "z3":
        return "high" if "counterexample" in message.lower() or "counter-example" in message.lower() else "medium"
    lowered_message = message.lower()
    if "hardcoded credential" in lowered_message:
        return "high"
    if "credential comparison" in lowered_message and "timing side channel" in lowered_message:
        return "high"
    if re.fullmatch(
        r"solidity function `[^`]+` discards the success flag of a low-level value call(?: at line \d+)?",
        lowered_message,
    ):
        return "high"
    if re.fullmatch(
        r"solidity function `[^`]+` discards the boolean return of an erc20-like token transfer(?: at line \d+)?",
        lowered_message,
    ):
        return "high"
    if re.fullmatch(
        r"python function `[^`]+` generates credential material with direct weak randomness(?: at line \d+)?",
        lowered_message,
    ):
        return "high"
    if re.fullmatch(
        r"go function `[^`]+` generates credential material from a timestamp(?: at line \d+)?",
        lowered_message,
    ):
        return "high"
    if re.fullmatch(
        r"solidity function `[^`]+` derives random winner selection from predictable block entropy(?: at line \d+)?",
        lowered_message,
    ):
        return "high"
    return "medium"


def _spec_category(message: str) -> str:
    if _is_malformed(message):
        return "error"
    if _is_encoding_gap(message):
        return "model_limitation"
    return "spec"


def _spec_basis(message: str) -> str:
    if _is_malformed(message):
        return "deterministic-extraction-check"
    if _is_encoding_gap(message):
        return "mumei-encoding"
    return "z3-spec-health"


def _is_malformed(message: str) -> bool:
    return message.startswith("malformed-extraction:") or ": malformed-extraction:" in message


def _is_encoding_gap(message: str) -> bool:
    return message.startswith("encoding-gap") or ": encoding-gap:" in message


def _unverifiable_keys() -> tuple[str, ...]:
    return (
        "skipped_rate_limited",
        "timeout",
        "encoding_gap",
        "no_function_declarations",
        "other",
    )


def _unverifiable_category(
    result: AuditResult, directory: AuditDirectoryResult | None = None
) -> str:
    issues = [
        *result.errors,
        *result.spec_health_issues,
        *result.verification_violations,
        *result.cross_validation_gaps,
    ]
    lowered = [issue.lower() for issue in issues]
    lowered_errors = [issue.lower() for issue in result.errors]
    if result.verification_status == "no_runtime_atoms":
        return "no_function_declarations"
    if (
        result.skipped_rate_limited
        or (
            directory is not None
            and result.source_file in directory.skipped_rate_limited_files
        )
        or any(marker in issue for issue in lowered_errors for marker in _RATE_LIMIT_MARKERS)
    ):
        return "skipped_rate_limited"
    if any(marker in issue for issue in lowered_errors for marker in _TIMEOUT_MARKERS):
        return "timeout"
    lowering_markers = (
        "spec_lowering_failed",
        "skipped unsupported z3 clause",
        "unsupported clause",
        "unsupported expression",
        "forall() requires exactly",
        "unknown function:",
        "expected bool for",
        "spec_not_boolean",
        "must lower to boolean",
    )
    if any(
        _is_encoding_gap(issue) or any(marker in issue.lower() for marker in lowering_markers)
        for issue in issues
    ):
        return "encoding_gap"
    if not result.spec_extracted or any(
        marker in issue
        for issue in lowered
        for marker in ("no mumei atoms", "no supported source", "no functions")
    ):
        return "no_function_declarations"
    return "other"


def _triage_dict(
    refuted: list[str], verified: list[str], unverifiable: dict[str, list[str]]
) -> dict:
    return {
        "schema": TRIAGE_SCHEMA,
        "refuted": refuted,
        "verified": verified,
        "unverifiable": unverifiable,
        "counts": {
            "refuted": len(refuted),
            "verified": len(verified),
            "unverifiable": sum(len(files) for files in unverifiable.values()),
            "unverifiable_by_cause": {
                key: len(files) for key, files in unverifiable.items()
            },
        },
    }

_ABSOLUTE_PATH_RE = re.compile(r"(?<![\w:/])\/(?:[^\s\"'`<>|,.;:]+/)+[^\s\"'`<>|,.;:]*")


def _display_path(path: str) -> str:
    try:
        resolved = Path(path).resolve()
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, ValueError):
        return "<path>"


def _redact_message(text: str, known_paths: list[str]) -> str:
    redacted = str(text)
    replacements: dict[str, str] = {}
    for value in known_paths:
        if not value:
            continue
        expanded = os.path.expanduser(value)
        for form in {value, expanded, os.path.realpath(expanded)}:
            if os.path.isabs(form):
                replacements[form] = _display_path(form)
    for form in sorted(replacements, key=len, reverse=True):
        redacted = redacted.replace(form, replacements[form])
    return _ABSOLUTE_PATH_RE.sub("<path>", redacted)


def _stable_source_key(source_file: str) -> str:
    """Use a checkout-relative source key when possible for stable CI fingerprints."""
    try:
        path = _lexical_absolute_path(source_file)
        start = path if path.is_dir() else path.parent
        checkout_root = None
        for candidate in (start, *start.parents):
            if (candidate / ".git").exists():
                # Use the outermost checkout: nested submodules need path keys
                # relative to the audited superproject, not colliding keys
                # relative to each submodule root.
                checkout_root = candidate
        if checkout_root is not None:
            return path.relative_to(checkout_root).as_posix()
        return path.relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, ValueError):
        pass
    return Path(source_file).as_posix()


_FINGERPRINT_MESSAGE_ALIASES = (
    # Presentation-only wording tightening must not reopen baseline triage for
    # the same semantic finding. Keep aliases narrow and versioned here rather
    # than normalizing arbitrary prose.
    ("without an enforced non-zero precondition", "without a non-zero contract"),
    ("spec non-zero precondition assumed", "spec precondition assumed"),
)


def canonical_fingerprint_message(message: str) -> str:
    for current, legacy in _FINGERPRINT_MESSAGE_ALIASES:
        message = message.replace(current, legacy)
    return message


def _fingerprint(
    category: str, basis: str, message: str, source_file: str, line: int | None
) -> str:
    if category == "code" and basis == "z3" and _is_solver_failure_notice(message):
        basis = _violation_basis(message, classify_failure_notice=False)
    message = canonical_fingerprint_message(message)
    return hashlib.sha256(
        f"{category}\0{basis}\0{message}\0{source_file}\0{line}".encode(
            "utf-8", errors="replace"
        )
    ).hexdigest()

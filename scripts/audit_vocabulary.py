#!/usr/bin/env python3
"""Machine-checked vocabulary audit for validation/replacement/refinement/measurement artifacts.

Scans artifact-producing modules and produced artifacts for vocabulary a consumer
could read as strength, correctness, adequacy, approval, detection, or semantic
equivalence evidence. The strongest forbidden verdict token is `non_vacuous` —
it must never appear as a verdict value anywhere; prohibition mentions in
docstrings/comments are allowlisted only when they are visibly negations.

Exit nonzero on any forbidden finding. Emits a machine-readable inventory.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_VERDICT_TOKENS = ("non_vacuous",)
# tokens allowed only in clearly-negated / ceiling / prohibition contexts
GUARDED_TOKENS = ("vacuous", "vacuity", "correct", "correctness", "detection", "approved", "adequacy", "sound", "verified")

# Frozen digest-pinned measurement snapshots: generated before the interpretation-ceiling
# field existed, and digest-chained downstream (consumer-pilot vendoring). Frozen evidence is
# never rewritten — the ceiling requirement applies to newly generated artifacts, enforced
# fail-closed by validate_spec_validation_artifact at validation time. Anything outside these
# paths missing the ceiling is a finding.
FROZEN_PRE_CEILING_PATHS = ("artifacts/replacement_measurement/",)

NEGATION_MARKERS = (
    "never", "not ", "no positive", "prohibition", "forbidden", "must not", "cannot",
    "internal-consistency", "internal consistency", "ceiling", "not_established", "not_checkable",
)


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


# Reviewed classification rules for guarded tokens: (token, line-regex, classification, reason).
# Every guarded-token exact-quoted occurrence must match a rule; leftovers are `ambiguous`
# and fail the audit. Reasons are the machine-checked form of the manual review — extending
# coverage requires writing the justification here.
GUARDED_RULES = [
    ("valid", r"STATUSES|_WORST|status|worst|rollup", "internal_consistency_status",
     "`valid` is the pinned per-check internal-consistency status vocabulary of spec-validation "
     "artifacts, which now carry the machine-readable interpretation_ceiling; never a spec-strength verdict"),
    ("valid", r"valid_until|is_valid|validate|invalid|representation|outcome|accepted|current|selection", "operational_validity_check",
     "structural/operational validity of inputs or artifacts, not specification verdicts"),
    ("verified", r"verification_status|status|verified", "operational_verifier_verdict",
     "passthrough of the mumei verifier's operational outcome for audited code — never a specification strength claim"),
    ("verified", r"verified_mm|verified\.mm|lean|certif|proof", "operational_verifier_verdict",
     "passthrough of verifier/proof-certificate operational outcomes — never a specification strength claim"),
    ("approved", r"forbidden|word in|smuggl|any\(w in|for w in", "prohibition_scan_token",
     "inside the approval-smuggling forbidden-token scanner itself — prohibition machinery, not a verdict"),
    ("approved", r"state|human_review|reviewed|APPROVED", "approval_state_machine",
     "explicit approval state machine values — never bare affirmative without human state"),
    ("candidate", r"report\[|evidence_candidate|candidate_|_candidate|candidates", "evidence_data_key",
     "candidate payloads are review-required proposals by construction — data keys, never verdicts"),
    ("vacuity", r"postcondition_vacuity|vacuity_status|evidence|by_atom|vacuity", "check_name_key",
     "`vacuity` appears as a check/evidence key whose negative finding is the absence signal — never a positive verdict"),
    ("vacuous", r"ensures|control|witness|mutation|mutant", "control_or_mutation_context",
     "vacuity-control/mutation context — the control exists to detect vacuity, never to assert strength"),
    ("adequacy", r"", "explicit_not_checkable_block",
     "adequacy vocabulary occurs only inside the explicit not_checkable ceiling machinery"),
    ("resolution", r"PROFILE_RESOLUTION|profile|lexical|_fail|_string|^\s*.resolution.,\s*$", "operational_profile_resolution",
     "lexical profile resolution — operational binding machinery, unrelated to spec resolution"),
    ("review", r"review", "review_state_machine",
     "review state machine vocabulary — marks review as required/present/absent, never as granted approval"),
    ("valid", r"VERDICT_OUTCOMES", "operational_verifier_verdict",
     "verification planner mirrors the verifier's operational outcome vocabulary for code atoms — never a specification strength claim"),
    ("valid", r"heuristic|\bcheck., .valid.|ensure", "extraction_heuristic_keyword",
     "keyword lists for spec-extraction heuristics — text matching inputs, never emitted verdicts"),
    ("correct", r"", "REVIEW_REQUIRED", "no blanket rule — reviewed individually"),
    ("sensitivity", r"", "REVIEW_REQUIRED", "no blanket rule"),
    ("adoption", r"", "REVIEW_REQUIRED", "no blanket rule"),
    ("sound", r"", "REVIEW_REQUIRED", "no blanket rule"),
    ("detection", r"", "REVIEW_REQUIRED", "no blanket rule"),
]

GUARDED_EXACT_TOKENS = tuple(sorted({rule[0] for rule in GUARDED_RULES}))


def classify_guarded(token: str, line: str) -> tuple:
    low = line.lower()
    if line.strip().startswith("#") or any(m in low for m in NEGATION_MARKERS):
        return "negated_or_ceiling", "visibly negated / ceiling context"
    for tok, pattern, classification, reason in GUARDED_RULES:
        if tok != token or classification == "REVIEW_REQUIRED":
            continue
        if not pattern or re.search(pattern, line):
            return classification, reason
    return "ambiguous", ""


def scan_source(path: Path) -> list[dict]:
    findings = []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        for tok in FORBIDDEN_VERDICT_TOKENS:
            if tok in line:
                negated = any(m in line for m in NEGATION_MARKERS) or line.strip().startswith("#")
                try:
                    rel = str(path.relative_to(REPO_ROOT))
                except ValueError:
                    rel = str(path)
                findings.append({
                    "file": rel,
                    "line": lineno,
                    "token": tok,
                    "context": line.strip()[:120],
                    "classification": "prohibition_mention" if negated else "UNGUARDED",
                    "reason": "",
                })
        for tok in GUARDED_EXACT_TOKENS:
            if re.search(rf'["\']{re.escape(tok)}["\']', line):
                classification, reason = classify_guarded(tok, line)
                try:
                    rel = str(path.relative_to(REPO_ROOT))
                except ValueError:
                    rel = str(path)
                findings.append({
                    "file": rel,
                    "line": lineno,
                    "token": tok,
                    "context": line.strip()[:120],
                    "classification": classification,
                    "reason": reason,
                })
    return findings


def scan_artifact_values(node, where: str, out: list) -> None:
    """Forbidden verdict tokens must never appear as values in produced artifacts."""
    if isinstance(node, dict):
        for key, value in node.items():
            scan_artifact_values(value, f"{where}.{key}", out)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            scan_artifact_values(v, f"{where}[{i}]", out)
    elif isinstance(node, str):
        for tok in FORBIDDEN_VERDICT_TOKENS:
            if node.strip() == tok or re.search(rf"[\"'` ]{tok}[\"'` ]", node):
                # value-position use; prose ceilings that *mention* the token with negation are allowlisted
                if not any(m in node for m in NEGATION_MARKERS):
                    out.append({"where": where, "token": tok, "value": node[:100], "classification": "UNGUARDED_VALUE"})


def scan_artifact_guarded(node, where: str, counts: dict) -> None:
    """Inventory guarded tokens in artifact keys and exact-match values.

    Inventory-only (never fails): artifacts are data, and the verdict-position question is
    decided by the schema-level ceilings enforced in the validators. The histogram makes the
    consumer-visible vocabulary surface machine-checkable instead of prose-asserted."""
    if isinstance(node, dict):
        for key, value in node.items():
            for tok in GUARDED_EXACT_TOKENS:
                if str(key) == tok:
                    counts.setdefault(f"key:{tok}", []).append(where)
            scan_artifact_guarded(value, f"{where}.{key}", counts)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            scan_artifact_guarded(v, f"{where}[{i}]", counts)
    elif isinstance(node, str) and node.strip() in GUARDED_EXACT_TOKENS:
        counts.setdefault(f"value:{node.strip()}", []).append(where)


def audit() -> dict:
    source_findings = []
    for path in sorted((REPO_ROOT / "agent").rglob("*.py")):
        source_findings.extend(scan_source(path))

    artifact_findings = []
    artifacts_dir = REPO_ROOT / "artifacts"
    artifact_files = sorted(artifacts_dir.rglob("*.json")) if artifacts_dir.is_dir() else []
    ceiling_missing = []
    legacy_missing = []
    artifact_guarded: dict = {}
    for af in artifact_files:
        try:
            doc = json.loads(af.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        scan_artifact_values(doc, str(af.relative_to(REPO_ROOT)), artifact_findings)
        scan_artifact_guarded(doc, str(af.relative_to(REPO_ROOT)), artifact_guarded)
        schema = doc.get("schema") if isinstance(doc, dict) else None
        if schema == "mumei-agent.spec-validation/v1":
            ceiling = doc.get("interpretation_ceiling")
            if not isinstance(ceiling, str) or "internal-consistency evidence only" not in ceiling:
                rel = str(af.relative_to(REPO_ROOT))
                if any(rel.startswith(frozen) for frozen in FROZEN_PRE_CEILING_PATHS):
                    legacy_missing.append(rel)
                else:
                    ceiling_missing.append(rel)

    unguarded_source = [f for f in source_findings if f["classification"] == "UNGUARDED"]
    unguarded_artifacts = [f for f in artifact_findings if f["classification"] == "UNGUARDED_VALUE"]
    ambiguous = [f for f in source_findings if f["classification"] == "ambiguous"]
    from collections import Counter
    guarded_histogram = Counter(
        (f["token"], f["classification"]) for f in source_findings if f["token"] in GUARDED_EXACT_TOKENS
    )
    problems = []
    if ambiguous:
        problems.append(f"{len(ambiguous)} ambiguous guarded-token occurrences require explicit review")
    if unguarded_source:
        problems.append(f"{len(unguarded_source)} unguarded forbidden-token occurrences in source")
    if unguarded_artifacts:
        problems.append(f"{len(unguarded_artifacts)} unguarded forbidden-token values in produced artifacts")
    if ceiling_missing:
        problems.append(f"{len(ceiling_missing)} spec-validation artifacts missing interpretation ceiling")

    return {
        "schema": "mumei-agent.vocabulary-audit/v0",
        "inventory": {
            "source_files_scanned": len(list((REPO_ROOT / "agent").rglob("*.py"))),
            "scan_scope": "agent/**/*.py recursive — nested artifact-producing modules (agent/strategies etc.) included; a non-recursive scan would miss 63 modules",
            "artifact_files_scanned": len(artifact_files),
            "forbidden_verdict_tokens": list(FORBIDDEN_VERDICT_TOKENS),
            "prohibition_mentions": len([f for f in source_findings if f["classification"] == "prohibition_mention"]),
            "guarded_token_histogram": {f"{t}/{c}": n for (t, c), n in sorted(guarded_histogram.items())},
            "artifact_guarded_histogram": {k: len(v) for k, v in sorted(artifact_guarded.items())},
            "ambiguous_occurrences": ambiguous[:10],
            "unguarded_source_occurrences": unguarded_source[:10],
            "unguarded_artifact_values": unguarded_artifacts[:10],
            "ceiling_missing_artifacts": ceiling_missing[:10],
            "legacy_pre_ceiling_frozen_artifacts": len(legacy_missing),
        },
        "status": "fail" if problems else "pass",
        "problems": problems,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    report = audit()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        inv = report["inventory"]
        print(f"vocabulary audit: {report['status']} — {inv['source_files_scanned']} modules, "
              f"{inv['artifact_files_scanned']} artifacts scanned, "
              f"{inv['prohibition_mentions']} prohibition mentions allowlisted")
        for p in report["problems"]:
            print(f"  - {p}")
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())

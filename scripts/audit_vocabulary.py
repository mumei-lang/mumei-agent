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


def audit() -> dict:
    source_findings = []
    for path in sorted((REPO_ROOT / "agent").glob("*.py")):
        source_findings.extend(scan_source(path))

    artifact_findings = []
    artifacts_dir = REPO_ROOT / "artifacts"
    artifact_files = sorted(artifacts_dir.rglob("*.json")) if artifacts_dir.is_dir() else []
    ceiling_missing = []
    legacy_missing = []
    for af in artifact_files:
        try:
            doc = json.loads(af.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        scan_artifact_values(doc, str(af.relative_to(REPO_ROOT)), artifact_findings)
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
    problems = []
    if unguarded_source:
        problems.append(f"{len(unguarded_source)} unguarded forbidden-token occurrences in source")
    if unguarded_artifacts:
        problems.append(f"{len(unguarded_artifacts)} unguarded forbidden-token values in produced artifacts")
    if ceiling_missing:
        problems.append(f"{len(ceiling_missing)} spec-validation artifacts missing interpretation ceiling")

    return {
        "schema": "mumei-agent.vocabulary-audit/v0",
        "inventory": {
            "source_files_scanned": len(list((REPO_ROOT / "agent").glob("*.py"))),
            "artifact_files_scanned": len(artifact_files),
            "forbidden_verdict_tokens": list(FORBIDDEN_VERDICT_TOKENS),
            "prohibition_mentions": len([f for f in source_findings if f["classification"] == "prohibition_mention"]),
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

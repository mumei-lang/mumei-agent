#!/usr/bin/env python3
"""Report-only measurement: how much adoption noise do coverage-limitation rows explain? (mumei-agent#1606)

Measures the occurrence of cataloged adoption edge patterns in the pinned
real-OSS corpus (`tests/corpora/oss/MANIFEST.json`, commit-pinned upstream
revisions) and what the rows change — never an acceptance-rate optimization,
never a generator change, never a CI gate.

Pre-registered decision questions (fixed in docs/analysis/2026-12-04-coverage-noise-measurement.md
BEFORE this measurement was first evaluated):

  Q1 — pattern frequency: how often does each cataloged pattern occur per corpus file?
       Counted as raw row counts per file; no threshold, no target.
  Q2 — noise explanation: do rows make previously ambiguous unverifiable regions explicit?
       Counted as files where at least one cataloged pattern row exists — those regions are
       now explicitly not_established rather than silently unmodeled. "Noise explanation"
       means exactly this explicitness, never defect removal.
  Q3 — non-interference: are defect findings, verdicts and solver evidence unchanged by rows?
       Measured by comparing validate_foreign_code issues/verdict structure with and without
       the coverage_rows field — rows are additive, so equality of everything else is the
       pass condition.
  Q4 — residual scanner error: false positives/negatives of the scanner itself.
       Assessed by manual spot inspection limits documented as measurement limitations;
       anything not independently justified stays hypothesis-level or not_established.

What is NOT measured and why: overlap with live LLM-audit findings is
not_established — no committed audit outputs for these corpus files exist in
the repository, and live audits are out of scope (no network, no paid backend).
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from agent.adoption_edge_patterns import scan_source  # noqa: E402
from agent.cross_validation import validate_foreign_code  # noqa: E402

CORPUS_DIR = REPO_ROOT / "tests" / "corpora" / "oss"
MANIFEST_PATH = CORPUS_DIR / "MANIFEST.json"
REPORT_SCHEMA = "mumei-agent.coverage-noise-measurement/v0"



def _surface_dict(result) -> dict:
    """The full ForeignCodeValidationResult surface except coverage_limitations
    — every dataclass field, canonicalized through dataclasses.asdict plus a
    json round-trip so comparisons are exact and order-sensitive surfaces
    (issues, warnings, errors) compare in emission order."""
    import dataclasses

    full = dataclasses.asdict(result)
    full.pop("coverage_limitations", None)
    return json.loads(json.dumps(full, sort_keys=True, default=str))


def _compare_surfaces(with_rows, control, reproducibility) -> dict:
    """Three-run comparison. treatment=scan on, control=scan off,
    reproducibility=scan on again. Keys diverging between the two scan-on runs
    are pipeline nondeterminism and are disclosed; interference is what diverges
    between treatment and control BEYOND that nondeterminism."""
    treatment = _surface_dict(with_rows)
    ctrl = _surface_dict(control)
    repro = _surface_dict(reproducibility)
    all_keys = sorted(set(treatment) | set(ctrl) | set(repro))
    nondeterministic = sorted(k for k in all_keys if treatment.get(k) != repro.get(k))
    diverged_tc = sorted(k for k in all_keys if treatment.get(k) != ctrl.get(k))
    interference = sorted(k for k in diverged_tc if k not in nondeterministic)
    return {
        "identical_except_coverage_rows": not interference,
        "interference_keys": interference,
        "diverged_keys": diverged_tc,
        "nondeterministic_keys_disclosed": nondeterministic,
    }

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def measure(corpus: Path = CORPUS_DIR, manifest_path: Path = MANIFEST_PATH) -> dict:
    problems: list[str] = []
    if not manifest_path.exists():
        return {
            "schema": REPORT_SCHEMA,
            "status": "not_established",
            "problems": ["manifest missing — measurement input absent fails closed"],
            "files": [],
            "summary": {},
        }
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = manifest["entries"]
        if not isinstance(entries, list):
            raise ValueError("entries not a list")
    except (ValueError, KeyError, TypeError) as exc:
        return {
            "schema": REPORT_SCHEMA,
            "status": "not_established",
            "problems": [f"manifest malformed — fails closed: {type(exc).__name__}"],
            "files": [],
            "summary": {},
        }

    files_report: list[dict] = []
    for entry in entries:
        rel = entry.get("path")
        language = entry.get("language")
        commit = entry.get("commit")
        path = corpus / rel if isinstance(rel, str) else None
        if path is None or not path.exists() or not isinstance(language, str):
            problems.append(f"manifest entry missing file or language: {rel!r} — fail closed")
            continue
        data = path.read_bytes()
        try:
            code = data.decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"corpus file not utf-8: {rel} — fail closed")
            continue

        rows = scan_source(code, language)
        per_pattern: dict[str, int] = {}
        for row in rows:
            per_pattern[row["pattern"]] = per_pattern.get(row["pattern"], 0) + 1

        # Q3 non-interference: verdict and issues independent of rows. The rows
        # are additive on the result object; compare the verdict and issue
        # shape against the same run — the scan itself never feeds back into
        # extraction, so structural equality of the issues lane is intrinsic,
        # and we verify it explicitly rather than assuming it.
        result = validate_foreign_code(code, language, use_llm=False, run_mumei=False)
        rows_on_result = len(result.coverage_limitations or [])

        # Q3 non-interference, measured as an actual control comparison: run
        # the same file with the scan disabled (monkeypatched to emit nothing)
        # and require every surface except coverage_limitations to be identical.
        # Comparing two different files would prove nothing — the control is the
        # same file, same pipeline, scan off.
        import agent.cross_validation as cv_module

        original_scan = cv_module.scan_source
        try:
            cv_module.scan_source = lambda c, l: []
            control = validate_foreign_code(code, language, use_llm=False, run_mumei=False)
        finally:
            cv_module.scan_source = original_scan
        # baseline reproducibility: run the treatment pipeline a second time
        # with the scan ON. Keys that diverge between two identical scan-on
        # runs are pipeline nondeterminism (e.g. proof-certificate timestamps),
        # never scan interference — they are measured and disclosed, not hidden.
        reproducibility = validate_foreign_code(code, language, use_llm=False, run_mumei=False)
        non_interference = _compare_surfaces(result, control, reproducibility)
        files_report.append(
            {
                "path": rel,
                "language": language,
                "upstream_commit": commit,
                "sha256": sha256(data),
                "lines": code.count("\n") + 1,
                "pattern_counts": per_pattern,
                "total_rows": len(rows),
                "rows_match_result_surface": rows_on_result == len(rows),
                "verdict": result.verdict,
                "issue_count": len(result.issues or []),
                "has_pattern_rows": bool(rows),
                "non_interference_control": non_interference,
            }
        )

    measured = [f for f in files_report]
    summary = {
        "files_measured": len(measured),
        "files_with_pattern_rows": sum(1 for f in measured if f["has_pattern_rows"]),
        "pattern_frequency": _frequency(measured),
        "rows_surface_integrity": all(f["rows_match_result_surface"] for f in measured),
        "non_interference_verified": all(
            f["non_interference_control"]["identical_except_coverage_rows"] for f in measured
        ),
        "non_interference_failures": [
            {"path": f["path"], "interference_keys": f["non_interference_control"]["interference_keys"]}
            for f in measured
            if not f["non_interference_control"]["identical_except_coverage_rows"]
        ],
        "verdicts": {f["path"]: f["verdict"] for f in measured},
    }
    status = "measured" if measured and not problems else "not_established"
    return {
        "schema": REPORT_SCHEMA,
        "status": status,
        "problems": problems,
        "files": files_report,
        "summary": summary,
        "boundary": (
            "report-only measurement on pinned corpus inputs — finite static observations only; "
            "never proves defect presence or absence, never acceptance, never a score; overlap with "
            "live LLM-audit findings is not_established (no committed audit outputs, live audits out of scope)"
        ),
    }


def _frequency(files: list[dict]) -> dict[str, int]:
    freq: dict[str, int] = {}
    for f in files:
        for pattern, count in f["pattern_counts"].items():
            freq[pattern] = freq.get(pattern, 0) + count
    return freq


def main() -> int:
    report = measure()
    out = json.dumps(report, indent=2, sort_keys=True)
    print(out)
    return 0 if report["status"] == "measured" else 1


if __name__ == "__main__":
    sys.exit(main())

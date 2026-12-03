"""#1594 — deterministic multi-round replacement-iteration fixture measurement.

Executes the merged #1586 semantics (`agent/multi_round_measurement.py`) end to
end against a digest-pinned machine-readable round-provider fixture, persists
committed draft versions as digest-bound artifacts, threads them into #1570
reviewer-burden evidence, and emits an independently inspectable measurement
report.

Deterministic fixture execution only: no network, no LLM credentials, no hidden
cost. Fixture/provider output remains untrusted draft bytes — measured through
exactly the same semantics as any output. This is measurement of the iteration
process, never adoption, approval, correctness, defect detection, semantic
equivalence, false-acceptance resolution, or specification adequacy. No
acceptance-rate target exists here and nothing is tuned against benchmark
outcomes.

Fixture contract (`mumei-agent.multi-round-fixture/v1`):

    {
      "schema": "mumei-agent.multi-round-fixture/v1",
      "rows": [
        {
          "id": "<row identity>",
          "initial_draft": "<v0 draft text>",
          "initial_validation": {
            "candidates": {"candidates": [{"kind": "resolve_vacuity"}]} | null,
            "terminal_state": "<canonical terminal state>",
            "burden": <non-negative number, optional>
          },
          "attempts": [
            {
              "generation": {"generation_outcome": "bytes_obtained", "draft_text": "..."},
              "validation": {"validation_outcome": "validation_completed", ...}
            },
            ...
          ]
        }
      ]
    }

Attempts are replayed in order, one per measurement round — including retries
of a single version (infrastructure failures consume an attempt without
committing a version). An exhausted fixture ends the series as
`generation_not_available` — visible in the report, never silently extended.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

FIXTURE_SCHEMA = "mumei-agent.multi-round-fixture/v1"
REPORT_SCHEMA = "mumei-agent.multi-round-fixture-measurement/v1"

INTERPRETATION_CEILING = (
    "this report measures the iteration process on deterministic replayed inputs only — "
    "a validated replacement is never adoption, approval, correctness, defect detection, "
    "semantic equivalence, false-acceptance resolution, or specification adequacy; "
    "evidence absence is never zero and never strength; no acceptance-rate target exists "
    "and nothing herein is tuned against known benchmark outcomes"
)

TERMINAL_STATES = frozenset({
    "draft_candidate_for_review", "human_decision_required", "no_progress",
    "solver_limitation", "input_not_established", "loop_bound_exhausted",
})
GENERATION_OUTCOMES = frozenset({
    "bytes_obtained", "backend_not_configured", "backend_failure",
    "malformed_or_schema_invalid_output", "pending", "admission_refused_no_call", "not_justified",
})


def _candidates_problems(candidates: object, where: str) -> list[str]:
    """Candidates shape is machine input to the admission rule — malformed
    shapes must be rejected pre-measurement, never crash inside
    iteration_justified or silently read as absence."""
    if candidates is None:
        return []
    if not isinstance(candidates, dict):
        return [f"{where}: candidates must be null or an object"]
    inner = candidates.get("candidates")
    if inner is not None and not isinstance(inner, list):
        return [f"{where}: candidates.candidates must be a list when present"]
    if isinstance(inner, list):
        for index, cand in enumerate(inner):
            if not isinstance(cand, dict):
                return [f"{where}: candidates.candidates[{index}] is not an object"]
            if not isinstance(cand.get("kind"), str):
                return [f"{where}: candidates.candidates[{index}].kind must be a string"]
    return []


def validate_fixture(fixture: object) -> list[str]:
    """Fail-closed structural validation of the round-provider fixture."""
    problems: list[str] = []
    if not isinstance(fixture, dict):
        return ["fixture is not an object"]
    if fixture.get("schema") != FIXTURE_SCHEMA:
        problems.append(f"schema must be {FIXTURE_SCHEMA}")
    rows = fixture.get("rows")
    if not isinstance(rows, list) or not rows:
        problems.append("rows missing or empty — measurement without rows is not interpretable")
        return problems
    seen_ids: set = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            problems.append(f"rows[{index}] is not an object")
            continue
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            problems.append(f"rows[{index}] missing id")
        elif row_id in seen_ids:
            problems.append(f"duplicate row id {row_id!r} — ambiguous input fails closed")
        else:
            seen_ids.add(row_id)
        if not isinstance(row.get("initial_draft"), str) or not row.get("initial_draft"):
            problems.append(f"row {row_id}: initial_draft missing — v0 anchor is mandatory")
        iv = row.get("initial_validation")
        if not isinstance(iv, dict):
            problems.append(f"row {row_id}: initial_validation missing — v0 evidence is mandatory")
        else:
            ts = iv.get("terminal_state")
            if ts not in TERMINAL_STATES:
                problems.append(f"row {row_id}: initial terminal_state {ts!r} outside canonical vocabulary")
            burden = iv.get("burden")
            if burden is not None and (not isinstance(burden, (int, float)) or isinstance(burden, bool) or burden < 0):
                problems.append(f"row {row_id}: initial burden malformed")
            problems.extend(_candidates_problems(iv.get("candidates"), f"row {row_id} initial_validation"))
        attempts = row.get("attempts")
        if not isinstance(attempts, list):
            problems.append(f"row {row_id}: attempts missing — provider replay must be explicit")
            continue
        for aindex, attempt in enumerate(attempts):
            if not isinstance(attempt, dict):
                problems.append(f"row {row_id}: attempts[{aindex}] is not an object")
                continue
            gen = attempt.get("generation")
            if not isinstance(gen, dict) or gen.get("generation_outcome") not in GENERATION_OUTCOMES:
                problems.append(f"row {row_id}: attempts[{aindex}] generation outcome outside pinned vocabulary")
            elif gen.get("generation_outcome") == "bytes_obtained" and not isinstance(gen.get("draft_text"), str):
                problems.append(f"row {row_id}: attempts[{aindex}] bytes_obtained without draft text")
            val = attempt.get("validation")
            if not isinstance(val, dict) or not isinstance(val.get("validation_outcome"), str):
                problems.append(f"row {row_id}: attempts[{aindex}] validation record malformed")
            else:
                vts = val.get("terminal_state")
                if val.get("validation_outcome") == "validation_completed":
                    # terminal state is mandatory on completed validation — a missing
                    # state reads as a final semantic stop downstream, masking malformed input
                    if vts is None:
                        problems.append(f"row {row_id}: attempts[{aindex}] validation_completed without terminal_state — malformed input must never read as a semantic stop")
                    elif vts not in TERMINAL_STATES:
                        problems.append(f"row {row_id}: attempts[{aindex}] terminal_state {vts!r} outside canonical vocabulary")
                problems.extend(_candidates_problems(val.get("candidates"), f"row {row_id} attempts[{aindex}] validation"))
                burden = val.get("burden")
                if burden is not None and (not isinstance(burden, (int, float)) or isinstance(burden, bool) or burden < 0):
                    problems.append(f"row {row_id}: attempts[{aindex}] burden malformed")
    return problems


class FixtureRoundProvider:
    """Replays pinned fixture attempts in order. Deterministic, no network,
    no backend — fixture bytes are untrusted draft bytes of exactly the same
    class as any backend output."""

    def __init__(self, attempts: list[dict]) -> None:
        self._attempts = list(attempts)
        self._cursor = 0
        self._current: dict | None = None
        self.exhausted = False

    def generate(self, *, version_index: int, parent_draft: str) -> dict:
        if self._cursor >= len(self._attempts):
            self.exhausted = True
            # fixture exhausted — visible as generation_not_available upstream,
            # never silently extended or padded
            return {"generation_outcome": "pending"}
        self._current = self._attempts[self._cursor]
        self._cursor += 1
        return dict(self._current["generation"])

    def validate(self, *, version_index: int, draft_text: str) -> dict:
        if self._current is None:
            return {"validation_outcome": "backend_failure"}
        return dict(self._current.get("validation") or {"validation_outcome": "backend_failure"})


def run_measurement(*, fixture_bytes: bytes, output_dir: Path, created_at: str) -> dict:
    """Execute the deterministic measurement and build the report."""
    try:
        fixture = json.loads(fixture_bytes)
    except ValueError as exc:
        return {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": f"fixture bytes are not valid JSON — measurement input unreadable: {exc}",
        }
    fixture_problems = validate_fixture(fixture)
    if fixture_problems:
        return {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": f"fixture invalid fail-closed: {fixture_problems[0]}",
            "fixture_problems": fixture_problems,
        }

    from agent.multi_round_measurement import measure_series, validate_series
    from agent.replacement_draft_burden import assess_burden

    output_dir.mkdir(parents=True, exist_ok=True)
    drafts_dir = output_dir / "committed-drafts"
    drafts_dir.mkdir(exist_ok=True)

    series_records = []
    all_draft_refs = []
    negative_results = []
    for row in fixture["rows"]:
        row_id = row["id"]
        provider = FixtureRoundProvider(row["attempts"])
        iv = row["initial_validation"]
        initial_validation = {
            "candidates": iv.get("candidates"),
            "terminal_state": iv.get("terminal_state"),
            "burden": iv.get("burden"),
        }
        series = measure_series(
            initial_draft=row["initial_draft"],
            initial_validation=initial_validation,
            provider=provider,
        )
        validation_problems = validate_series(series)
        series["series_validation_problems"] = validation_problems
        if validation_problems:
            negative_results.append({
                "row": row_id,
                "kind": "series_validation_problems",
                "detail": f"semantics self-validation reported {len(validation_problems)} problem(s) — measurement series never silently trusted",
            })
        if provider.exhausted:
            negative_results.append({
                "row": row_id,
                "kind": "fixture_exhausted",
                "detail": "fixture attempts exhausted before a terminal stop — the series ended generation_not_available, which is never evidence of quality or defect",
            })
        if series.get("stop_reason") in {"loop_bound_exhausted", "no_progress_cap", "input_not_established_cap", "backend_failure_cap", "malformed_output_cap"}:
            negative_results.append({
                "row": row_id,
                "kind": "bound_or_cap_stop",
                "detail": f"stop_reason {series['stop_reason']} — exhausting a bound or cap is never evidence of defect or quality",
            })

        # persist committed draft versions as digest-bound artifacts. the digest
        # suffix is the uniqueness guarantee — identity-only naming overwrites
        # when drafts repeat identities (same failure class as #1585)
        refs = []
        # series records carry digests, not text — the fixture is the canonical
        # source of draft text, matched by digest never by position (positional
        # matching would mis-bind when attempts are retried or reordered)
        draft_text_by_digest: dict[str, str] = {hashlib.sha256(row["initial_draft"].encode()).hexdigest(): row["initial_draft"]}
        for attempt in row["attempts"]:
            gen = attempt.get("generation") or {}
            if gen.get("generation_outcome") == "bytes_obtained" and isinstance(gen.get("draft_text"), str):
                draft_text_by_digest[hashlib.sha256(gen["draft_text"].encode()).hexdigest()] = gen["draft_text"]
        persisted_versions = []
        version_digests = {0: series["initial_draft_sha256"]}
        for record in series.get("rounds", []):
            if record.get("validation_outcome") == "validation_completed" and "draft_sha256" in record:
                version_digests.setdefault(record["version_index"], record["draft_sha256"])
        for version_index, digest in sorted(version_digests.items()):
            text = draft_text_by_digest.get(digest)
            if text is None:
                negative_results.append({
                    "row": row_id,
                    "kind": "draft_text_unrecoverable",
                    "detail": f"version {version_index} digest {digest[:12]} has no matching draft text in the fixture — never fabricated",
                })
                continue
            data = text.encode()
            fname = f"committed-draft-{row_id}-v{version_index}-{digest[:12]}.json"
            (drafts_dir / fname).write_bytes(data)
            ref = {"path": f"committed-drafts/{fname}", "sha256": hashlib.sha256(data).hexdigest()}
            refs.append(ref)
            all_draft_refs.append(ref)
            persisted_versions.append({"version_index": version_index, "ref": ref})
        series["committed_draft_refs"] = persisted_versions
        series_records.append({"row_id": row_id, "series": series})

    # reviewer-burden evidence over persisted committed drafts — never summed
    # with process burden; resolution failures are honest not_established
    burden = assess_burden(all_draft_refs, evidence_root=output_dir)

    report = {
        "schema": REPORT_SCHEMA,
        "created_at": created_at,
        "overall": "measured",
        "input_digests": {
            "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
        },
        "rows": series_records,
        "reviewer_burden": burden,
        "negative_results": negative_results,
        "interpretation_ceiling": INTERPRETATION_CEILING,
        # escape/witness applicability, honestly: the deterministic fixture
        # contract replays validation outcomes rather than producing verified
        # atom evidence — spec-only escape analysis and witness sensitivity
        # require verifier execution against atom-shaped drafts, which is not
        # what this slice measures. absence is recorded, never silent.
        "additive_evidence_applicability": {
            "escape_evidence": "not_applicable — this slice replays validation outcomes deterministically; spec-only escape analysis is verifier-executed evidence about atom-shaped drafts, which replayed text drafts are not. never zero, never strength",
            "witness_evidence": "not_applicable — witness sensitivity requires a concrete witness with verified provenance around verifier-executed mutation analysis; the deterministic fixture supplies neither. absent-state evidence, never zero",
        },
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="deterministic multi-round fixture measurement (#1594)")
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=None, help="report path (default: <output-dir>/report.json)")
    args = parser.parse_args()

    fixture_bytes = args.fixture.read_bytes()
    report = run_measurement(
        fixture_bytes=fixture_bytes,
        output_dir=args.output_dir,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    report_path = args.report or (args.output_dir / "report.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_bytes(json.dumps(report, indent=2, sort_keys=True).encode() + b"\n")
    if report.get("overall") != "measured":
        print(f"measurement not established: {report.get('reason')}", file=sys.stderr)
        sys.exit(1)
    print(f"measurement report written: {report_path}")


if __name__ == "__main__":
    main()

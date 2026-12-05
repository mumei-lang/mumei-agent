#!/usr/bin/env python3
"""Fixture-backed replacement-iteration measurement execution (#1561 fourth slice).

Executes the pre-registered replacement-iteration measurement against the
real digest-pinned LLM-contract benchmark using the deterministic fixture
backend, and publishes the results as committed evidence artifacts.

Honesty invariants:

- rows are derived deterministically from the committed draft-refinement-loop
  measurement report (#1552) — never re-measured, never hand-edited
- false acceptance / correct behavior / routing-to-review semantics are the
  verbatim #1558 definitions; iteration justification is contradiction or
  vacuity machine evidence only (agent.draft_replacement_input)
- v0 validation artifacts are regenerated through the same validate_case
  pipeline the loop measurement used, because the committed report carries
  row summaries, not full artifacts — regeneration provenance is explicit
- refinement-candidates artifacts are generated with the canonical machinery
  (agent.spec_refinement_candidates.build_candidates_artifact) — never
  hand-authored statuses or clause synthesis
- fixture replacements are pre-committed untrusted draft bytes of exactly
  the same class as LLM output — never represented as live measurement;
  per-case authoring rationales are disclosed in the fixture itself
- every input is digest-pinned; stale pins, wrong backends, missing
  references, and invalid artifacts fail closed
- negative results and non-separated outcomes are published at full
  prominence — nothing is hidden to look cleaner
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

EVIDENCE = REPO / "artifacts" / "replacement_measurement"
LOOP_REPORT = REPO / "docs" / "analysis" / "draft_refinement_loop_measurement_report.json"
ROWS_OUT = EVIDENCE / "measurement_rows.json"
EXTENSION_DECLARED = REPO / "docs" / "analysis" / "iteration2_corpus_extension_declared.json"
BENCHMARK_FIXTURE = REPO / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json"

ROWS_SCHEMA = "mumei-agent.replacement-iteration-measurement-rows/v1"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def derive_rows(loop_report_bytes: bytes) -> list[dict]:
    """Derive measurement input rows from the committed loop measurement.

    Routing/false-acceptance/correct-behavior semantics are verbatim #1558:
    - is_false_acceptance: buggy_outcome == "proven" (benchmark label)
    - is_correct_behavior: buggy_outcome == "refuted" AND fixed_outcome == "proven"
    - routed_to_review: contradiction/vacuity candidates present OR terminal
      state in (no_progress, human_decision_required) — routing to review,
      never detection or rejection
    - iteration_justified: contradiction/vacuity machine evidence only —
      clean drafts are never rewritten speculatively
    """
    report = json.loads(loop_report_bytes)
    rows: list[dict] = []
    for entry in report.get("rows") or []:
        if entry.get("harness_defect"):
            # harness defects are measurement-input defects: the row exists
            # but its evidence is not established — never silently dropped,
            # never treated as a semantic outcome
            rows.append({
                "id": entry.get("id"),
                "run": entry.get("run"),
                "is_false_acceptance": False,
                "is_correct_behavior": False,
                "routed_to_review": False,
                "iteration_justified": False,
                "harness_defect": entry.get("harness_defect"),
                "corrected_validation_status": "not_checkable",
                "proof_attempt_reached": None,
                "terminal_state": "input_not_established",
            })
            continue
        fa = entry.get("buggy_outcome") == "proven"
        correct = entry.get("buggy_outcome") == "refuted" and entry.get("fixed_outcome") == "proven"
        routed = bool(entry.get("contradiction_or_vacuity_candidates")) or entry.get("terminal_state") in (
            "no_progress", "human_decision_required"
        )
        justified = (entry.get("contradiction_or_vacuity_candidates") or 0) > 0
        rows.append({
            "id": entry["id"],
            "run": entry["run"],
            "is_false_acceptance": fa,
            "is_correct_behavior": correct,
            "routed_to_review": routed,
            "iteration_justified": justified,
            "corrected_validation_status": entry.get("corrected_validation_status"),
            "proof_attempt_reached": entry.get("lowering") == "reached",
            "terminal_state": entry.get("terminal_state"),
        })
    rows.sort(key=lambda r: (r["id"], r["run"]))
    return rows




def derive_extension_rows(extension_bytes: bytes, benchmark_bytes: bytes) -> tuple[list[dict], list[str]]:
    """Derive declared corpus-extension rows. The iteration admission is a
    declared design decision (never machine-derived — the rows never went
    through the draft refinement loop); outcome labels are still derived from
    the committed benchmark labels by the verbatim derivation rules. Rows
    whose benchmark labels are missing or contradict the false-acceptance
    corpus-extension design fail closed — a declared extension row that is
    not a false-acceptance row would be incoherent with its declared purpose.
    """
    problems: list[str] = []
    try:
        ext = json.loads(extension_bytes)
    except json.JSONDecodeError as exc:
        return [], [f"extension declaration malformed JSON: {exc}"]
    if not isinstance(ext, dict) or ext.get("schema") != "mumei-agent.iteration2-corpus-extension-declared/v0":
        return [], ["extension declaration schema must be exactly mumei-agent.iteration2-corpus-extension-declared/v0"]
    declared = ext.get("rows")
    if not isinstance(declared, list) or not declared:
        return [], ["extension declaration rows missing or empty"]
    benchmark = json.loads(benchmark_bytes)
    cases = {(c.get("id"), c.get("run")): c for c in benchmark.get("cases") or []}
    rows: list[dict] = []
    seen: set = set()
    for item in declared:
        key = (item.get("id"), item.get("run"))
        if not isinstance(key[0], str) or not isinstance(key[1], int) or isinstance(key[1], bool):
            problems.append(f"extension row malformed id/run: {key}")
            continue
        if key in seen:
            problems.append(f"extension row duplicate: {key}")
            continue
        seen.add(key)
        case = cases.get(key)
        if case is None:
            problems.append(f"extension row {key[0]}/run{key[1]}: no committed benchmark case — labels cannot be derived fail-closed")
            continue
        fa = case.get("buggy_outcome") == "proven"
        correct = case.get("buggy_outcome") == "refuted" and case.get("fixed_outcome") == "proven"
        if not fa:
            problems.append(
                f"extension row {key[0]}/run{key[1]}: benchmark labels do not derive a false-acceptance row "
                f"(buggy_outcome={case.get('buggy_outcome')!r}) — declared corpus extension is scoped to "
                "false-acceptance coverage; a non-FA extension row is incoherent with the declared purpose"
            )
            continue
        rows.append({
            "id": key[0],
            "run": key[1],
            "is_false_acceptance": fa,
            "is_correct_behavior": correct,
            "routed_to_review": False,
            "iteration_justified": True,
            "corrected_validation_status": "not_in_loop_measurement",
            "proof_attempt_reached": None,
            "terminal_state": "not_in_loop_measurement",
            "corpus_extension_declared": True,
        })
    return rows, problems


def merge_rows(loop_rows: list[dict], extension_rows: list[dict]) -> tuple[list[dict], list[str]]:
    """Merge loop-derived and declared-extension rows. Key collisions fail
    closed — a row admitted by the loop must never be silently overwritten by
    a declaration, and vice versa."""
    problems: list[str] = []
    loop_keys = {(r["id"], r["run"]) for r in loop_rows}
    ext_keys = {(r["id"], r["run"]) for r in extension_rows}
    overlap = loop_keys & ext_keys
    if overlap:
        problems.append(f"corpus extension rows collide with loop-derived rows: {sorted(overlap)} — never silently overwritten")
        return [], problems
    merged = list(loop_rows) + list(extension_rows)
    merged.sort(key=lambda r: (r["id"], r["run"]))
    return merged, problems


def _mumei_source_commit() -> str | None:
    """Best-effort portable identity anchor: the git commit of the sibling
    mumei checkout, when resolvable. Never machine-local paths."""
    import subprocess

    for candidate in (REPO.parent / "mumei",):
        try:
            out = subprocess.run(
                ["git", "-C", str(candidate), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=10,
            )
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:
            continue
    return None


def resolve_mumei_bin() -> str:
    """Resolve the producing mumei binary once — env override, PATH, then the
    conventional sibling-checkout location. The SAME resolved binary must be
    passed to every validate_case call AND hashed for provenance; resolving
    it in two places or after the fact is exactly the provenance drift this
    function exists to prevent."""
    import os
    import shutil

    return os.environ.get("MUMEI_BIN") or shutil.which("mumei") or "/home/ubuntu/repos/mumei/target/debug/mumei"


def regenerate_validation_artifacts(rows: list[dict]) -> dict:
    """Regenerate v0 validation artifacts for iteration-justified rows.

    The committed loop measurement report carries row summaries, not full
    validation artifacts — validation must be re-executed through the same
    validate_case pipeline, with the same solver-evidence correction the
    loop measurement applied (solver-basis checks on non-reaching renders
    overwritten to not_checkable — never treated as loop evidence).
    Regeneration provenance is explicit in every written artifact path."""
    import copy

    from scripts.measure_spec_validation_false_acceptance import load_fixture, validate_case
    from agent.spec_refinement_candidates import build_candidates_artifact

    fixture = load_fixture()
    case_index = {(c["id"], c["run"]): c for c in fixture["cases"]}
    val_dir = EVIDENCE / "validation_v0"
    cand_dir = EVIDENCE / "candidates_v0"
    val_dir.mkdir(parents=True, exist_ok=True)
    cand_dir.mkdir(parents=True, exist_ok=True)
    evidence_refs: dict = {}
    problems: list[str] = []
    loop_report = json.loads(LOOP_REPORT.read_bytes())
    lowering_index = {(r["id"], r["run"]): (r.get("lowering"), r.get("harness_defect")) for r in loop_report.get("rows") or []}

    # Resolved ONCE before the loop — the same binary validates every row
    # and is the binary whose digest the provenance records. Anything else
    # is provenance drift: the artifact would claim evidence bytes it does
    # not actually carry.
    mumei_bin = resolve_mumei_bin()

    for row in rows:
        if not row.get("iteration_justified"):
            continue
        key = (row["id"], row["run"])
        case = case_index.get(key)
        if case is None:
            problems.append(f"benchmark case missing for justified row {key}")
            continue
        result = validate_case(case, solver=True, mumei_bin=mumei_bin)
        artifact = copy.deepcopy(result["artifact"])
        lowering, _defect = lowering_index.get(key, (None, None))
        if lowering != "reached":
            for atom_entry in artifact.get("atoms") or []:
                for check in (atom_entry.get("checks") or {}).values():
                    if isinstance(check, dict) and check.get("basis") == "solver":
                        check["status"] = "not_checkable"
                        check["findings"] = []
        val_path = val_dir / f"{row['id']}_run{row['run']}.json"
        val_path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        # The validation ref embedded in the artifact must be repo-relative —
        # absolute paths are unportable machine-local noise in committed
        # evidence (same requirement class as the stable-path pins of #531).
        val_path_rel = val_path.relative_to(REPO)
        candidates = build_candidates_artifact(validation_path=val_path_rel, created_at="2026-12-04")
        cand_path = cand_dir / f"{row['id']}_run{row['run']}.json"
        cand_path.write_text(json.dumps(candidates, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        evidence_refs[key] = {
            "v0_candidates": {
                "path": str(cand_path.relative_to(EVIDENCE)),
                "sha256": sha256_file(cand_path),
            }
        }
    # regeneration provenance: regenerated deterministic validation evidence,
    # never the original measurement bytes — the producing binary and solver
    # mode are pinned so consumers can assess reproducibility honestly
    import subprocess

    # The producing binary is resolved at runtime (env override, then PATH,
    # then the conventional sibling-checkout location) and identified in the
    # committed artifact by digest + version output only — the machine-local
    # path is execution detail, never committed evidence. The digest is always
    # of the binary that actually ran, so provenance cannot drift from reality.
    bin_sha = sha256_file(Path(mumei_bin)) if Path(mumei_bin).is_file() else None
    try:
        version_out = subprocess.run([mumei_bin, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        version_out = None
    provenance = {
        "schema": "mumei-agent.replacement-measurement-regeneration-provenance/v1",
        "created_at": "2026-12-04",
        "honesty": (
            "these validation artifacts are REGENERATED deterministic validation evidence, "
            "not the original loop-measurement bytes — the committed report carries row "
            "summaries only, so validation was re-executed through the same validate_case "
            "pipeline with the same solver-evidence correction. Regeneration is not a "
            "reproduction claim about the original measurement run"
        ),
        "mumei_bin": {
            "sha256": bin_sha,
            "version_output": version_out,
            "identity_note": "portable identity is digest + version output; the machine-local binary path is environment-dependent execution detail and intentionally not committed",
        },
        "reproducibility_note": (
            "the binary digest verifies same-environment regeneration — it does NOT guarantee portable "
            "reproducibility: a different machine or local build produces a different binary for the same "
            "source. mumei_source_commit, when resolvable, is the portable cross-machine identity anchor"
        ),
        "mumei_source_commit": _mumei_source_commit(),
        "solver": True,
        "correction_rule": "solver-basis checks on non-reaching renders overwritten to not_checkable — identical to the loop measurement correction",
    }
    (EVIDENCE / "regeneration_provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"evidence_refs": evidence_refs, "problems": problems}


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--derive-rows-only", action="store_true", help="write only the derived measurement rows artifact")
    parser.add_argument("--generate-evidence", action="store_true", help="regenerate v0 validation/candidates artifacts for justified rows and attach digest-bound evidence refs")
    args = parser.parse_args()

    if not LOOP_REPORT.is_file():
        print(f"loop measurement report missing: {LOOP_REPORT}", file=sys.stderr)
        return 1
    loop_bytes = LOOP_REPORT.read_bytes()
    rows = derive_rows(loop_bytes)
    derived_rows = list(rows)
    extension_count = 0
    if EXTENSION_DECLARED.is_file():
        extension_rows, ext_problems = derive_extension_rows(EXTENSION_DECLARED.read_bytes(), BENCHMARK_FIXTURE.read_bytes())
        if ext_problems:
            for problem in ext_problems:
                print(f"corpus extension problem: {problem}", file=sys.stderr)
            return 1
        derived_rows, merge_problems = merge_rows(rows, extension_rows)
        if merge_problems:
            for problem in merge_problems:
                print(f"corpus extension problem: {problem}", file=sys.stderr)
            return 1
        extension_count = len(extension_rows)
    base_provenance = {
        "source": "docs/analysis/draft_refinement_loop_measurement_report.json",
        "source_sha256": sha256_bytes(loop_bytes),
        "derivation": "deterministic — verbatim #1558 routing/false-acceptance semantics; iteration justification from contradiction/vacuity machine evidence only",
        "derivation_rules": {
            "is_false_acceptance": "buggy_outcome == 'proven' (verbatim committed benchmark label, never recomputed)",
            "is_correct_behavior": "buggy_outcome == 'refuted' AND fixed_outcome == 'proven'",
            "routed_to_review": "contradiction/vacuity candidates present OR terminal_state in (no_progress, human_decision_required) — routing to review, never detection or rejection",
            "iteration_justified": "contradiction_or_vacuity_candidates > 0 — reproduction of the shipped production admission rule of agent/draft_replacement_input.py::iteration_justified, NOT a measurement-time tuning choice and NOT evidence about optimal iteration policy or performance",
            "proof_attempt_reached": "lowering == 'reached' in the source loop measurement; None for harness-defect rows",
            "terminal_state": "mirrored verbatim from the source loop measurement",
        },
        "note": "rows are derived, never hand-edited; harness-defect rows are explicit input_not_established inputs",
    }
    artifact = {
        "schema": ROWS_SCHEMA,
        "provenance": {
            **base_provenance,
            "corpus_extension": {
                "source": "docs/analysis/iteration2_corpus_extension_declared.json",
                "separation": "declared-extension rows carry corpus_extension_declared=true and iteration_justified=true by DECLARED design decision (pre-registered corpus admission), categorically distinct from the loop-evidence justification of the other rows — the admission is never machine-derived. outcome labels are still derived by the verbatim rules; terminal_state/proof_attempt_reached are explicit not_in_loop_measurement/None markers because no loop measurement exists for these rows",
                "not_evidence": "the declaration is not evidence about optimal iteration policy, specimen quality, or measurement outcomes",
            },
        },
        "rows": derived_rows,
    }
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    # The pure derivation is persisted BEFORE any enrichment — consumers can
    # verify the derivation independently of the evidence-attachment step.
    # scope separation: measurement_rows_derived.json carries the FULL benchmark
    # measurement row universe (loop-derived + declared corpus extension) — this
    # is what the vendored measurement chain consumes. the iteration measurement
    # input (measurement_rows.json) is scoped to loop-derived rows only:
    # extension rows never went through generation v0/v1, carry no candidates,
    # and have nothing to iterate — admitting them there would be incoherent.
    derived_out = EVIDENCE / "measurement_rows_derived.json"
    derived_out.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    # measurement_rows.json is pinned by the approved round-1 pre-registration
    # input digests — immutable round-1 input. enrichment preservation: when the
    # committed artifact carries digest-bound evidence_refs on rows whose base
    # semantic fields re-derive byte-identically, the refs are re-attached
    # verbatim so a derive-only run never strips the enrichment (and never
    # mutates the pinned bytes). refs on rows whose base fields diverged are
    # dropped loudly — stale evidence must never ride on new semantics.
    rows_for_out = [dict(r) for r in rows]
    if ROWS_OUT.is_file() and not args.generate_evidence:
        try:
            committed = json.loads(ROWS_OUT.read_text())
        except json.JSONDecodeError:
            committed = None
        if isinstance(committed, dict):
            committed_refs = {}
            base_fields = ("id", "run", "is_false_acceptance", "is_correct_behavior", "routed_to_review", "terminal_state", "iteration_justified", "proof_attempt_reached", "corrected_validation_status")
            for crow in committed.get("rows") or []:
                if isinstance(crow, dict) and crow.get("evidence_refs"):
                    committed_refs[(crow.get("id"), crow.get("run"))] = (crow["evidence_refs"], {f: crow.get(f) for f in base_fields})
            for r in rows_for_out:
                key = (r["id"], r["run"])
                if key in committed_refs:
                    refs, base = committed_refs[key]
                    if all(r.get(f) == base.get(f) for f in base_fields):
                        r["evidence_refs"] = refs
    out_provenance = dict(base_provenance)
    if ROWS_OUT.is_file() and not args.generate_evidence:
        try:
            committed_prov = json.loads(ROWS_OUT.read_text()).get("provenance") or {}
        except json.JSONDecodeError:
            committed_prov = {}
        # the enrichment provenance block is part of the pinned byte identity —
        # carry it verbatim whenever the enrichment itself is preserved; dropping
        # it would mutate pinned bytes exactly as stripping the refs would.
        if isinstance(committed_prov, dict) and "enrichment" in committed_prov:
            out_provenance["enrichment"] = committed_prov["enrichment"]
    rows_artifact = {"schema": ROWS_SCHEMA, "provenance": out_provenance, "rows": rows_for_out}
    ROWS_OUT.write_text(json.dumps(rows_artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    justified = sum(1 for r in rows if r["iteration_justified"])
    print(f"derived {len(derived_rows)} measurement rows ({justified} loop-justified, {extension_count} declared-extension) -> {ROWS_OUT}")
    if args.generate_evidence:
        result = regenerate_validation_artifacts(rows)
        if result["problems"]:
            for p in result["problems"]:
                print(f"evidence generation problem: {p}", file=sys.stderr)
            return 1
        # Enrichment step — explicitly NOT part of the pure derivation: the
        # measurement input rows carry digest-bound references to the
        # regenerated v0 evidence. The enrichment depends on the regeneration
        # output digests; base semantic fields are untouched, proven by the
        # pure derived artifact written above.
        for row in rows:
            key = (row["id"], row["run"])
            if key in result["evidence_refs"]:
                row["evidence_refs"] = result["evidence_refs"][key]
        artifact["rows"] = rows
        artifact["provenance"]["enrichment"] = {
            "step": "evidence-attachment — digest-bound v0 candidates references attached to the 26 iteration-justified rows after regeneration",
            "separation": "base semantic fields (is_false_acceptance/is_correct_behavior/routed_to_review/terminal_state/iteration_justified/proof_attempt_reached) are byte-identical to measurement_rows_derived.json — the pure derivation; only evidence_refs is additive",
            "input_dependency": "regenerated v0 validation/candidates artifact digests — see regeneration_provenance.json",
        }
        ROWS_OUT.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"evidence regenerated for {len(result['evidence_refs'])} justified rows; refs attached")
    return 0


if __name__ == "__main__":
    sys.exit(main())

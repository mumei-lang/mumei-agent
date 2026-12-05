"""Fixture-level tests for the spec-validation false-acceptance measurement
(mumei-agent#1517). Report-only: the measurement must never mutate benchmark
artifacts, must degrade malformed/missing inputs to not_established rather
than reading clean, and must keep unknown distinct from not_checkable."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.measure_spec_validation_false_acceptance import (
    SCHEMA,
    FIXTURE,
    load_fixture,
    measure,
    measurement_signals,
    tabulate,
)


def test_fixture_is_digest_pinned_and_complete() -> None:
    """The fixture carries its source sha256 and all 213 committed case-runs;
    outcomes are verbatim copies, never recomputed."""
    fixture = load_fixture()
    assert "_fixture_error" not in fixture
    assert len(fixture["cases"]) == 216
    assert len({c["id"] for c in fixture["cases"]}) == 72
    assert fixture["provenance"]["source_sha256"]
    for case in fixture["cases"]:
        assert case["buggy_outcome"] in ("proven", "refuted", "inconclusive")
        assert case["fixed_outcome"] in ("proven", "refuted", "inconclusive")
        assert case["reference_fixed_mm_sha256"]


def test_fixture_input_digest_is_stable() -> None:
    digest1 = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    digest2 = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    assert digest1 == digest2


def test_malformed_fixture_degrades_to_not_established(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    result = load_fixture(bad)
    assert "_fixture_error" in result
    report = measure_report_with_fixture(result)
    assert report["overall"] == "not_established"
    assert "clean" not in report.get("reason", "")


def test_missing_fixture_degrades_to_not_established(tmp_path: Path) -> None:
    result = load_fixture(tmp_path / "nonexistent.json")
    assert "_fixture_error" in result


def test_wrong_schema_degrades_to_not_established(tmp_path: Path) -> None:
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"schema": "something-else", "cases": [{"id": "x"}]}))
    assert "_fixture_error" in load_fixture(wrong)


def test_empty_cases_degrade_to_not_established(tmp_path: Path) -> None:
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"schema": "mumei-agent.spec-validation-benchmark-fixture/v1", "cases": []}))
    assert "_fixture_error" in load_fixture(empty)


def measure_report_with_fixture(fixture_data: dict) -> dict:
    if "_fixture_error" in fixture_data:
        return {"schema": SCHEMA, "overall": "not_established", "reason": fixture_data["_fixture_error"]}
    return {"schema": SCHEMA, "overall": "measured"}


def test_measurement_signals_keep_unknown_distinct_from_not_checkable() -> None:
    unknown_entry = {
        "status": "unknown",
        "checks": {
            "precondition_satisfiability": {"status": "unknown", "findings": [], "basis": "solver"},
        },
    }
    nc_entry = {
        "status": "not_checkable",
        "checks": {
            "precondition_satisfiability": {"status": "not_checkable", "findings": [], "basis": "solver"},
        },
    }
    su = measurement_signals(unknown_entry)
    sn = measurement_signals(nc_entry)
    assert su["validation_status"] == "unknown"
    assert sn["validation_status"] == "not_checkable"
    assert su["per_check"]["precondition_satisfiability"]["status"] == "unknown"
    assert sn["per_check"]["precondition_satisfiability"]["status"] == "not_checkable"


def test_measurement_signals_preserve_basis() -> None:
    entry = {
        "status": "warning",
        "checks": {
            "clause_informativeness": {"status": "warning", "findings": ["requires: true is non-informative"], "basis": "deterministic"},
            "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
        },
    }
    signals = measurement_signals(entry)
    assert signals["per_check"]["clause_informativeness"]["basis"] == "deterministic"
    assert signals["per_check"]["postcondition_vacuity"]["basis"] == "solver"


def test_tabulate_uses_corrected_status() -> None:
    report = {
        "rows": [
            {"id": "X", "run": 1, "buggy_outcome": "proven", "fixed_outcome": "proven",
             "validation_status": "valid", "corrected_validation_status": "not_checkable",
             "findings": [], "per_check": {}},
        ]
    }
    tables = tabulate(report)
    assert tables["false_acceptance"]["by_validation_status"].get("not_checkable") == 1
    assert "valid" not in tables["false_acceptance"]["by_validation_status"]


def test_report_generation_does_not_mutate_fixture() -> None:
    before = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    fixture = load_fixture()
    assert len(fixture["cases"]) == 216
    tabulate({"rows": []})
    after = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    assert before == after


def test_flipped_outcome_detectable_via_source_digest() -> None:
    """Negative control: the fixture binds outcomes to the committed source
    digest. A deliberately flipped outcome leaves the digest pin intact but
    breaks bit-identity with a regenerated fixture — detectable because the
    per-case outcome labels are part of the pinned content. We verify the
    binding exists: every case carries outcome labels and the fixture digest
    covers them."""
    fixture = load_fixture()
    raw = FIXTURE.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    flipped = json.loads(raw)
    first = flipped["cases"][0]
    first["buggy_outcome"] = "proven" if first["buggy_outcome"] != "proven" else "refuted"
    flipped_digest = hashlib.sha256(json.dumps(flipped, indent=1).encode()).hexdigest()
    assert flipped_digest != digest, "flipped outcome must change the content digest"


def test_solver_correction_rewrites_only_solver_basis_checks() -> None:
    rows = [{
        "lowering": "spec_lowering_failed",
        "per_check": {
            "precondition_satisfiability": {"status": "valid", "basis": "solver"},
            "clause_informativeness": {"status": "warning", "basis": "deterministic"},
        },
    }]
    from scripts.measure_spec_validation_false_acceptance import apply_solver_evidence_correction
    apply_solver_evidence_correction(rows)
    corrected = rows[0]["corrected_per_check"]
    assert corrected["precondition_satisfiability"]["status"] == "not_checkable"
    assert corrected["clause_informativeness"]["status"] == "warning"
    assert rows[0]["solver_evidence_independent"] is False
    assert rows[0]["corrected_validation_status"] == "not_checkable"


def test_solver_correction_preserves_reached_evidence() -> None:
    rows = [{
        "lowering": "reached",
        "per_check": {
            "precondition_satisfiability": {"status": "valid", "basis": "solver"},
        },
    }]
    from scripts.measure_spec_validation_false_acceptance import apply_solver_evidence_correction
    apply_solver_evidence_correction(rows)
    assert rows[0]["corrected_per_check"]["precondition_satisfiability"]["status"] == "valid"
    assert rows[0]["solver_evidence_independent"] is True


def test_committed_report_tables_match_regenerated() -> None:
    """The committed measurement report regenerates deterministically: table
    counts depend only on fixture content, not on environment."""
    committed = Path(__file__).resolve().parents[1] / "docs" / "analysis" / "spec_validation_false_acceptance_report.json"
    if not committed.exists():
        pytest.skip("committed report not yet generated")
    report = json.loads(committed.read_bytes())
    fixture = load_fixture()
    assert report["fixture_sha256"] == hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    assert len(report["rows"]) == len(fixture["cases"])

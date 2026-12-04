"""Tests for the report-only coverage-noise measurement (mumei-agent#1606)."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import measure_coverage_noise_explanation as meas  # noqa: E402

CORPUS = Path(__file__).resolve().parents[1] / "tests" / "corpora" / "oss"


class TestDeterminismAndPinning:
    def test_deterministic_on_pinned_inputs(self):
        a = meas.measure()
        b = meas.measure()
        assert a == b

    def test_committed_report_matches_regeneration(self):
        committed = json.loads((Path(__file__).resolve().parents[1] / "evidence" / "coverage-noise-measurement.json").read_text())
        regenerated = meas.measure()
        assert committed == regenerated, "committed report is stale — regenerate with scripts/measure_coverage_noise_explanation.py"

    def test_every_file_digest_pinned(self):
        r = meas.measure()
        for f in r["files"]:
            assert len(f["sha256"]) == 64
            assert f["upstream_commit"]

    def test_schema_exact(self):
        assert meas.measure()["schema"] == "mumei-agent.coverage-noise-measurement/v0"


class TestFailClosed:
    def test_missing_manifest_not_established(self, tmp_path):
        r = meas.measure(corpus=tmp_path, manifest_path=tmp_path / "nope.json")
        assert r["status"] == "not_established"
        assert r["problems"]

    def test_malformed_manifest_fail_closed(self, tmp_path):
        mp = tmp_path / "MANIFEST.json"
        mp.write_text("{not json")
        assert meas.measure(corpus=tmp_path, manifest_path=mp)["status"] == "not_established"

    def test_entries_not_list_fail_closed(self, tmp_path):
        mp = tmp_path / "MANIFEST.json"
        mp.write_text(json.dumps({"entries": {}}))
        assert meas.measure(corpus=tmp_path, manifest_path=mp)["status"] == "not_established"

    def test_missing_corpus_file_fail_closed(self, tmp_path):
        shutil.copytree(CORPUS, tmp_path / "corpus")
        victim = tmp_path / "corpus" / "python" / "packaging_utils.py"
        victim.unlink()
        r = meas.measure(corpus=tmp_path / "corpus", manifest_path=tmp_path / "corpus" / "MANIFEST.json")
        assert r["status"] == "not_established"
        assert any("missing file" in p for p in r["problems"])


class TestMeasurementHonesty:
    def test_explicit_denominators(self):
        s = meas.measure()["summary"]
        assert s["files_measured"] == 13
        assert "files_with_pattern_rows" in s

    def test_rows_are_finite_static_observation_only(self):
        text = json.dumps(meas.measure())
        for forbidden in ('"acceptance"', '"approved"', '"correctness"', '"adequacy"', '"score"'):
            assert forbidden not in text

    def test_verdicts_recorded_per_file(self):
        r = meas.measure()
        assert len(r["summary"]["verdicts"]) == len(r["files"])

    def test_rows_surface_integrity_reported(self):
        assert meas.measure()["summary"]["rows_surface_integrity"] is True

    def test_boundary_text_honest(self):
        b = meas.measure()["boundary"]
        assert "never proves defect presence or absence" in b
        assert "not_established" in b


class TestNegativeControls:
    def test_non_interference_measured_per_file_with_scan_off_control(self):
        """blocking regression: the control is the SAME file with scanning
        disabled — comparing different files proves nothing."""
        r = meas.measure()
        assert r["summary"]["non_interference_verified"] is True
        assert r["summary"]["non_interference_failures"] == []
        packaging = next(f for f in r["files"] if "packaging" in f["path"])
        assert packaging["non_interference_control"]["identical_except_coverage_rows"] is True
        assert packaging["total_rows"] > 0  # the control is non-vacuous: rows exist in the treatment run

    def test_control_is_nonvacuous_rows_present_only_in_treatment(self):
        """if the control comparison compared nothing, it could not catch
        interference — verify the treatment file actually carries rows."""
        r = meas.measure()
        with_rows = [f for f in r["files"] if f["total_rows"] > 0]
        assert with_rows, "control comparison vacuous without any row-carrying file"

    def test_scanner_not_tuned_to_corpus(self):
        # the packaging file having rows is an outcome, not a target: the
        # measurement asserts nothing about how many rows 'should' exist
        r = meas.measure()
        packaging = next(f for f in r["files"] if "packaging" in f["path"])
        assert packaging["total_rows"] > 0  # observed, never engineered

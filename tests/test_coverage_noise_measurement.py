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

    def test_comparison_covers_full_result_surface(self):
        """blocking regression: the comparison must cover every dataclass field
        (verification/proof_certificate/lean_bridge/source_line_map/language
        included), not a hand-picked subset."""
        import dataclasses
        from agent.cross_validation import validate_foreign_code

        probe = validate_foreign_code("def f(xs):\n    return xs[-1]\n", "python", use_llm=False, run_mumei=False)
        full_keys = set(dataclasses.asdict(probe)) - {"coverage_limitations"}
        # the surface dict must contain every field — enforced by construction;
        # guard against regression to a subset implementation
        from measure_coverage_noise_explanation import _surface_dict

        surface = _surface_dict(probe)
        assert full_keys <= set(surface.keys()), sorted(full_keys - set(surface.keys()))

    def test_nondeterminism_disclosed_never_hidden(self):
        r = meas.measure()
        for f in r["files"]:
            ctrl = f["non_interference_control"]
            assert "nondeterministic_keys_disclosed" in ctrl
        sol = next(f for f in r["files"] if "openzeppelin_address" in f["path"])
        assert "proof_certificate" in sol["non_interference_control"]["nondeterministic_keys_disclosed"]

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


class TestNoiseRemeasurementEvidencePublication:
    ROOT = Path(__file__).resolve().parents[1] / "evidence" / "noise-remeasurement"

    @classmethod
    def _manifest(cls):
        return json.loads((cls.ROOT / "manifest.json").read_text())

    @classmethod
    def _archive(cls, name):
        import tarfile

        return tarfile.open(cls.ROOT / name, "r:gz")

    def test_archive_bytes_match_manifest(self):
        import hashlib

        manifest = self._manifest()
        assert manifest["schema"] == "mumei-agent.noise-remeasurement-evidence/v0"
        for name, meta in manifest["archives"].items():
            raw = (self.ROOT / name).read_bytes()
            assert len(raw) == meta["bytes"]
            assert hashlib.sha256(raw).hexdigest() == meta["sha256"]

    def test_internal_manifests_match_pinned_bytes(self):
        import hashlib

        manifest = self._manifest()
        for name, meta in manifest["archives"].items():
            with self._archive(name) as archive:
                member = archive.extractfile(meta["internal_manifest"])
                assert member is not None
                raw = member.read()
            assert len(raw) == meta["internal_manifest_bytes"]
            assert hashlib.sha256(raw).hexdigest() == meta["internal_manifest_sha256"]

    def test_remeasure8_and_9_required_lane_bytes_recompute(self):
        import hashlib

        for archive_name, prefix in [
            ("post-noise-batch-remeasurement.tar.gz", "remeasure8"),
            ("type-context-remeasurement.tar.gz", "remeasure9"),
            ("type-constructor-remeasurement.tar.gz", "remeasure10"),
            ("receiver-alias-remeasurement.tar.gz", "remeasure11"),
            ("exception-join-remeasurement.tar.gz", "remeasure12"),
            ("fresh-distinctness-remeasurement.tar.gz", "remeasure13"),
            ("sequence-subclass-remeasurement.tar.gz", "remeasure14"),
            ("generic-class-base-remeasurement.tar.gz", "remeasure15"),
            ("precondition-txorigin-remeasurement.tar.gz", "remeasure16"),
        ]:
            meta = self._manifest()["archives"][archive_name]
            with self._archive(archive_name) as archive:
                internal = json.loads(archive.extractfile(meta["internal_manifest"]).read())
                names = set(archive.getnames())
                for lane in ("before", "after"):
                    for target in ("packaging", "requests", "click", "urllib3", "dateutil"):
                        for filename in ("audit.json", "audit.sarif", "meta.json", "stdout.txt", "stderr.txt"):
                            path = f"{prefix}/{lane}/{target}/{filename}"
                            assert path in names
                            raw = archive.extractfile(path).read()
                            assert hashlib.sha256(raw).hexdigest() == internal[lane][target][filename]["sha256"]
                            assert len(raw) == internal[lane][target][filename]["bytes"]

    def test_adoption_controlled_required_target_bytes_recompute(self):
        import hashlib

        meta = self._manifest()["archives"]["adoption-noise-reduction-remeasurement.tar.gz"]
        with self._archive("adoption-noise-reduction-remeasurement.tar.gz") as archive:
            internal = json.loads(archive.extractfile(meta["internal_manifest"]).read())
            names = set(archive.getnames())
            for lane in ("before", "after"):
                for target in ("packaging", "requests", "click", "urllib3", "dateutil"):
                    for suffix in ("json", "sarif", "stdout", "stderr", "exit"):
                        path = f"adoption-remeasure-controlled/{lane}/{target}.{suffix}"
                        assert path in names
                        raw = archive.extractfile(path).read()
                        assert hashlib.sha256(raw).hexdigest() == internal[lane][target][suffix]["sha256"]
                        assert len(raw) == internal[lane][target][suffix]["bytes"]

    def test_remeasurement_report_audit_hashes_match_preserved_manifest(self):
        import re
        import tarfile

        for archive_name, report_name in [
            ("type-context-remeasurement.tar.gz", "2026-12-06-type-context-remeasurement.md"),
            ("type-constructor-remeasurement.tar.gz", "2026-12-06-type-constructor-remeasurement.md"),
            ("receiver-alias-remeasurement.tar.gz", "2026-12-06-receiver-alias-remeasurement.md"),
            ("exception-join-remeasurement.tar.gz", "2026-12-06-exception-join-remeasurement.md"),
            ("fresh-distinctness-remeasurement.tar.gz", "2026-12-06-fresh-distinctness-remeasurement.md"),
            ("sequence-subclass-remeasurement.tar.gz", "2026-12-06-sequence-subclass-remeasurement.md"),
            ("generic-class-base-remeasurement.tar.gz", "2026-12-06-generic-class-base-remeasurement.md"),
            ("precondition-txorigin-remeasurement.tar.gz", "2026-12-06-precondition-txorigin-remeasurement.md"),
        ]:
            meta = self._manifest()["archives"][archive_name]
            with tarfile.open(self.ROOT / archive_name, "r:gz") as archive:
                internal = json.loads(archive.extractfile(meta["internal_manifest"]).read())
            report = (Path(__file__).resolve().parents[1] / "docs" / "analysis" / report_name).read_text()
            for lane in ("before", "after"):
                row = next(line for line in report.splitlines() if line.startswith(f"| {lane} |"))
                hashes = re.findall(r"`([0-9a-f]{64})`", row)
                assert len(hashes) == 5
                for target, digest in zip(("packaging", "requests", "click", "urllib3", "dateutil"), hashes):
                    assert digest == internal[lane][target]["audit.json"]["sha256"]

    def test_publication_boundary_is_explicit(self):
        text = (Path(__file__).resolve().parents[1] / "docs" / "analysis" / "2026-12-06-noise-remeasurement-evidence-publication.md").read_text()
        assert "not correctness, adequacy, precision, recall" in text
        assert "independently reproducible" in text

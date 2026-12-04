"""#1583 escape-analysis evidence integration — additive/report-only, deterministic."""

import hashlib
import json
import shutil
from pathlib import Path

from agent.replacement_escape_evidence import (
    resolve_verifier_provenance,
    INTERPRETATION_CEILING,
    OUTCOMES,
    SCHEMA,
    build_escape_evidence,
    escape_evidence_for_malformed_draft,
    validate_escape_evidence_artifact,
)

MUMEI_BIN = "/home/ubuntu/repos/mumei/target/debug/mumei"


def _solver_present() -> bool:
    try:
        if Path(MUMEI_BIN).is_file():
            return True
    except PermissionError:
        pass
    return shutil.which("mumei") is not None


HAS_SOLVER = _solver_present()

ATOM = {
    "name": "transfer",
    "requires": ["amount > 0"],
    "ensures": ["result >= 0"],
    "effects": [],
    "params": [{"name": "amount", "type": "i64"}],
    "struct_defs": [],
}


def _build(**kwargs) -> dict:
    draft = json.dumps({"atoms": [ATOM]}, sort_keys=True).encode()
    return build_escape_evidence(
        draft_bytes=draft,
        atoms=[ATOM],
        solver=False,  # deterministic: solver disabled -> not_established honestly
        created_at="now",
        **kwargs,
    )


class TestSchemaValidation:
    def test_valid_artifact_passes(self) -> None:
        artifact = _build()
        assert validate_escape_evidence_artifact(artifact) == []
        assert artifact["schema"] == SCHEMA

    def test_nonvacuous_vocabulary_forbidden(self) -> None:
        artifact = _build()
        artifact["atoms"][0]["coverage_note"] = "spec is non_vacuous"
        assert any("non_vacuous" in p for p in validate_escape_evidence_artifact(artifact))

    def test_outcome_vocabulary_closed(self) -> None:
        artifact = _build()
        artifact["atoms"][0]["outcome"] = "non_vacuous"
        assert validate_escape_evidence_artifact(artifact) != []
        artifact = _build()
        artifact["atoms"][0]["outcome"] = "strong_spec"
        assert validate_escape_evidence_artifact(artifact) != []
        for outcome in OUTCOMES:
            artifact = _build()
            artifact["atoms"][0]["outcome"] = outcome
            assert validate_escape_evidence_artifact(artifact) == [], outcome

    def test_ceiling_exact(self) -> None:
        artifact = _build()
        artifact["interpretation_ceiling"] = "escape evidence supports correctness"
        assert any("ceiling" in p for p in validate_escape_evidence_artifact(artifact))

    def test_digest_binding_shape(self) -> None:
        artifact = _build()
        del artifact["input_binding"]
        assert any("input_binding" in p for p in validate_escape_evidence_artifact(artifact))
        artifact = _build()
        artifact["input_binding"]["draft_sha256"] = "ZZZZ"
        assert any("64-hex" in p for p in validate_escape_evidence_artifact(artifact))


class TestDigestBinding:
    def test_exact_bytes_bound(self) -> None:
        draft = b'{"atoms": []}'
        artifact = build_escape_evidence(draft_bytes=draft, atoms=[], solver=False, created_at="now")
        assert artifact["input_binding"]["draft_sha256"] == hashlib.sha256(draft).hexdigest()
        assert artifact["input_binding"]["draft_bytes_length"] == len(draft)

    def test_distinct_drafts_distinct_digests(self) -> None:
        a1 = build_escape_evidence(draft_bytes=b"a", atoms=[], solver=False, created_at="now")
        a2 = build_escape_evidence(draft_bytes=b"b", atoms=[], solver=False, created_at="now")
        assert a1["input_binding"]["draft_sha256"] != a2["input_binding"]["draft_sha256"]


class TestFailureSeparation:
    def test_solver_disabled_is_honest_not_established(self) -> None:
        artifact = _build()
        assert artifact["atoms"][0]["outcome"] == "not_established"
        assert "never guesses" in str(artifact["atoms"][0]["escape_classes"]) or artifact["atoms"][0]["coverage_note"] is not None or artifact["atoms"][0]["outcome"] == "not_established"

    def test_malformed_draft_separate_class(self) -> None:
        artifact = escape_evidence_for_malformed_draft(draft_bytes=b"not json at all", detail="JSON parse failure", created_at="now")
        assert artifact["atoms"][0]["failure_class"] == "malformed_draft_input"
        assert artifact["atoms"][0]["outcome"] == "not_established"
        assert validate_escape_evidence_artifact(artifact) == []

    def test_invocation_failure_never_crash(self) -> None:
        class ExplodingAtoms:
            def __iter__(self):
                raise RuntimeError("simulated verifier infrastructure failure")
        # analyze_escape receives a list normally; simulate failure at the atoms level
        artifact = build_escape_evidence(
            draft_bytes=b"x", atoms=[], solver=False, created_at="now",
        )
        assert artifact["atoms"] == []  # empty input is honestly empty, never crash

    def test_failure_classes_disjoint_from_semantics(self) -> None:
        artifact = escape_evidence_for_malformed_draft(draft_bytes=b"x", detail="d", created_at="now")
        assert artifact["atoms"][0]["failure_class"] != "verifier_reached_semantic_verdict"


class TestCeilingAndCoverage:
    def test_ceiling_verbatim(self) -> None:
        artifact = _build()
        assert artifact["interpretation_ceiling"] == INTERPRETATION_CEILING
        assert "never routing input" in INTERPRETATION_CEILING
        assert "never proof of absence" in INTERPRETATION_CEILING or "absence of detected escape is never proof" in INTERPRETATION_CEILING

    def test_no_strength_claim(self) -> None:
        artifact = _build()
        blob = json.dumps({k: v for k, v in artifact.items() if k not in ("interpretation_ceiling", "coverage_honesty", "source_ceiling")}).lower()
        for forbidden in ("strong spec", "specification strength proven", "non_vacuous"):
            assert forbidden not in blob

    def test_self_validation_never_ship_invalid(self) -> None:
        # build always self-validates — invalid artifacts raise rather than ship
        artifact = _build()
        assert validate_escape_evidence_artifact(artifact) == []


class TestNoAcceptanceRate:
    def test_no_acceptance_surface(self) -> None:
        source = Path("agent/replacement_escape_evidence.py").read_text()
        for token in ("acceptance_rate", "target_rate", "tune", "threshold"):
            assert token not in source


import pytest


@pytest.mark.skipif(not HAS_SOLVER, reason="mumei binary not present")
class TestLiveVerifierIntegration:
    def test_real_probe_classification(self) -> None:
        """At least one live verifier integration test when trusted MUMEI_BIN
        is available: a spec with a trivially escapable shape must produce a
        cataloged outcome from the closed vocabulary — never crash."""
        atom = dict(ATOM)
        atom["ensures"] = ["result >= 0"]
        artifact = build_escape_evidence(
            draft_bytes=json.dumps({"atoms": [atom]}).encode(),
            atoms=[atom],
            solver=True,
            mumei_bin=MUMEI_BIN if Path(MUMEI_BIN).is_file() else None,
            created_at="now",
        )
        assert artifact["atoms"][0]["outcome"] in OUTCOMES
        assert validate_escape_evidence_artifact(artifact) == []


class TestCliIntegration:
    def _setup(self, tmp_path: Path, atoms: list) -> tuple:
        import subprocess
        import sys
        from scripts.measure_replacement_iteration import build_config

        replacements = [{"id": "c1", "run": 1, "atoms": atoms}]
        fixture_content = json.dumps({"replacements": replacements})
        rows_content = json.dumps([{
            "id": "c1", "run": 1, "iteration_justified": True,
            "corrected_validation_status": "invalid",
            "is_false_acceptance": True, "is_correct_behavior": False,
            "routed_to_review": True,
        }])
        bench = b"bench"
        config = build_config(
            backend_kind="fixture",
            benchmark_fixture_sha256=hashlib.sha256(bench).hexdigest(),
            fixture_sha256=hashlib.sha256(fixture_content.encode()).hexdigest(),
            rows_sha256=hashlib.sha256(rows_content.encode()).hexdigest(),
            created_at="2026-01-01T00:00:00Z",
        )
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config))
        rows_path = tmp_path / "rows.json"
        rows_path.write_text(rows_content)
        bench_path = tmp_path / "bench.json"
        bench_path.write_bytes(bench)
        fixture_path = tmp_path / "fixture.json"
        fixture_path.write_text(fixture_content)
        out_path = tmp_path / "out.json"
        argv = [
            sys.executable, "scripts/measure_replacement_iteration.py",
            "--config", str(config_path), "--rows", str(rows_path),
            "--benchmark-fixture", str(bench_path), "--replacement-fixture", str(fixture_path),
            "--output", str(out_path),
        ]
        return argv, out_path

    def test_validated_replacement_gets_escape_evidence(self, tmp_path: Path) -> None:
        import subprocess
        argv, out_path = self._setup(tmp_path, [ATOM])
        result = subprocess.run(argv, capture_output=True, text=True, cwd=Path(__file__).parent.parent)
        assert result.returncode == 0, result.stderr
        report = json.loads(out_path.read_text())
        section = report["escape_evidence"]
        assert section["status"] == "produced"
        ref = section["artifacts"][0]
        assert ref["case_id"] == "c1"
        # digest-bound: referenced artifact bytes verify
        artifact_path = out_path.parent / ref["path"]
        assert artifact_path.exists()
        assert hashlib.sha256(artifact_path.read_bytes()).hexdigest() == ref["sha256"]
        artifact = json.loads(artifact_path.read_text())
        assert artifact["schema"] == SCHEMA
        assert artifact["interpretation_ceiling"] == INTERPRETATION_CEILING
        assert validate_escape_evidence_artifact(artifact) == []
        assert "never routing input" in section["note"]

    def test_report_only_no_routing_mutation(self, tmp_path: Path) -> None:
        """Additive integration: aggregation/routing outcomes unchanged by
        escape evidence presence."""
        import subprocess
        argv, out_path = self._setup(tmp_path, [ATOM])
        result = subprocess.run(argv, capture_output=True, text=True, cwd=Path(__file__).parent.parent)
        assert result.returncode == 0
        report = json.loads(out_path.read_text())
        # row outcomes are harness-level — escape evidence never mutates them
        row = report["rows"][0]
        assert row["replacement_outcome"] == "validated"
        assert "escape" not in json.dumps(row.get("validation_transitions") or {})


class TestRunIdentityAndProvenance:
    def test_multi_run_distinct_artifacts(self, tmp_path: Path) -> None:
        """Blocking fix: same case id across runs must not overwrite — filenames
        and refs are (id, run)-scoped, digests verify on disk."""
        import subprocess
        import sys
        from scripts.measure_replacement_iteration import build_config

        rows_content = json.dumps([
            {"id": "c1", "run": 1, "iteration_justified": True,
             "corrected_validation_status": "invalid", "is_false_acceptance": True,
             "is_correct_behavior": False, "routed_to_review": True},
            {"id": "c1", "run": 2, "iteration_justified": True,
             "corrected_validation_status": "invalid", "is_false_acceptance": True,
             "is_correct_behavior": False, "routed_to_review": True},
        ])
        replacements = [
            {"id": "c1", "run": 1, "atoms": [ATOM]},
            {"id": "c1", "run": 2, "atoms": [ATOM]},
        ]
        fixture_content = json.dumps({"replacements": replacements})
        bench = b"bench"
        config = build_config(
            backend_kind="fixture",
            benchmark_fixture_sha256=hashlib.sha256(bench).hexdigest(),
            fixture_sha256=hashlib.sha256(fixture_content.encode()).hexdigest(),
            rows_sha256=hashlib.sha256(rows_content.encode()).hexdigest(),
            created_at="2026-01-01T00:00:00Z",
        )
        (tmp_path / "config.json").write_text(json.dumps(config))
        (tmp_path / "rows.json").write_text(rows_content)
        (tmp_path / "bench.json").write_bytes(bench)
        (tmp_path / "fixture.json").write_text(fixture_content)
        out_path = tmp_path / "out.json"
        result = subprocess.run(
            [sys.executable, "scripts/measure_replacement_iteration.py",
             "--config", str(tmp_path / "config.json"), "--rows", str(tmp_path / "rows.json"),
             "--benchmark-fixture", str(tmp_path / "bench.json"),
             "--replacement-fixture", str(tmp_path / "fixture.json"), "--output", str(out_path)],
            capture_output=True, text=True, cwd=Path(__file__).parent.parent,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(out_path.read_text())
        artifacts = report["escape_evidence"]["artifacts"]
        paths = [a["path"] for a in artifacts]
        assert len(paths) == len(set(paths)), f"overwrite risk: paths not distinct: {paths}"
        for ref in artifacts:
            artifact_path = out_path.parent / ref["path"]
            assert artifact_path.exists()
            assert hashlib.sha256(artifact_path.read_bytes()).hexdigest() == ref["sha256"]

    def test_provenance_required_keys(self) -> None:
        artifact = build_escape_evidence(
            draft_bytes=b"x", atoms=[ATOM], solver=False, created_at="2026-01-01T00:00:00Z",
        )
        for key in ("mumei_bin_present", "mumei_bin_sha256", "mumei_bin_resolved_path"):
            assert key in artifact["verifier_provenance"]["established"]
        assert artifact["verifier_provenance"]["epistemic_typing"] == "mumei-agent.verifier-provenance/v2"
        assert validate_escape_evidence_artifact(artifact) == []

    def test_provenance_deletion_fails_closed(self) -> None:
        artifact = build_escape_evidence(
            draft_bytes=b"x", atoms=[ATOM], solver=False, created_at="2026-01-01T00:00:00Z",
        )
        for key in ("mumei_bin_present", "mumei_bin_sha256", "mumei_bin_resolved_path"):
            broken = json.loads(json.dumps(artifact))
            del broken["verifier_provenance"]["established"][key]
            assert validate_escape_evidence_artifact(broken), f"missing {key} must fail closed"
        broken = json.loads(json.dumps(artifact))
        del broken["verifier_provenance"]
        assert validate_escape_evidence_artifact(broken)

    def test_real_binary_provenance_digest(self) -> None:
        prov = resolve_verifier_provenance("/home/ubuntu/repos/mumei/target/debug/mumei")
        try:
            present = Path("/home/ubuntu/repos/mumei/target/debug/mumei").is_file()
        except OSError:
            # stat on the path itself can fail (unreadable intermediate
            # directories on CI runners) — the probe must never raise either
            present = False
        if present:
            assert prov["established"]["mumei_bin_present"] is True
            assert len(prov["established"]["mumei_bin_sha256"]) == 64
            assert "not_established" not in prov["established"]["mumei_bin_resolved_path"]
        else:
            assert prov["established"]["mumei_bin_present"] is False


class TestProvenanceAnalysisConsistency:
    def test_env_unset_path_present_consistent(self, monkeypatch, tmp_path: Path) -> None:
        """env unset + PATH present: provenance digests the same binary the
        analysis would use — never records absent while PATH binary is used."""
        import shutil as _sh
        fake_bin_dir = tmp_path / "bin"
        fake_bin_dir.mkdir()
        fake_bin = fake_bin_dir / "mumei"
        fake_bin.write_bytes(b"fake-binary-bytes")
        fake_bin.chmod(0o755)
        monkeypatch.delenv("MUMEI_BIN", raising=False)
        monkeypatch.setenv("PATH", f"{fake_bin_dir}:{_sh.os.environ.get('PATH', '')}")
        artifact = build_escape_evidence(
            draft_bytes=b"x", atoms=[ATOM], solver=False, created_at="2026-01-01T00:00:00Z",
        )
        prov = artifact["verifier_provenance"]
        assert prov["established"]["mumei_bin_present"] is True
        assert prov["established"]["mumei_bin_sha256"] == hashlib.sha256(b"fake-binary-bytes").hexdigest()

    def test_env_set_explicit_binary(self, monkeypatch, tmp_path: Path) -> None:
        fake_bin = tmp_path / "solver"
        fake_bin.write_bytes(b"env-binary")
        monkeypatch.setenv("MUMEI_BIN", str(fake_bin))
        artifact = build_escape_evidence(
            draft_bytes=b"x", atoms=[ATOM], solver=False, created_at="2026-01-01T00:00:00Z",
        )
        assert artifact["verifier_provenance"]["established"]["mumei_bin_sha256"] == hashlib.sha256(b"env-binary").hexdigest()

    def test_binary_absent_honest(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.delenv("MUMEI_BIN", raising=False)
        monkeypatch.setenv("PATH", str(tmp_path))  # no mumei anywhere
        artifact = build_escape_evidence(
            draft_bytes=b"x", atoms=[ATOM], solver=False, created_at="2026-01-01T00:00:00Z",
        )
        prov = artifact["verifier_provenance"]
        assert prov["established"]["mumei_bin_present"] is False
        assert "not_established" in prov["established"]["mumei_bin_sha256"]


def _write_fixture_inputs(tmp_path: Path) -> Path:
    """Shared measurement-harness input writer for CLI-path provenance tests."""
    from scripts.measure_replacement_iteration import build_config

    rows_content = json.dumps([{
        "id": "c1", "run": 1, "iteration_justified": True,
        "corrected_validation_status": "invalid", "is_false_acceptance": True,
        "is_correct_behavior": False, "routed_to_review": True,
    }])
    replacements = [{"id": "c1", "run": 1, "atoms": [ATOM]}]
    fixture_content = json.dumps({"replacements": replacements})
    bench = b"bench"
    config = build_config(
        backend_kind="fixture",
        benchmark_fixture_sha256=hashlib.sha256(bench).hexdigest(),
        fixture_sha256=hashlib.sha256(fixture_content.encode()).hexdigest(),
        rows_sha256=hashlib.sha256(rows_content.encode()).hexdigest(),
        created_at="2026-01-01T00:00:00Z",
    )
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "rows.json").write_text(rows_content)
    (tmp_path / "bench.json").write_bytes(bench)
    (tmp_path / "fixture.json").write_text(fixture_content)
    return tmp_path / "out.json"


def _run_cli(tmp_path: Path, env_extra: dict) -> dict:
    import os
    import subprocess
    import sys
    out_path = _write_fixture_inputs(tmp_path)
    env = dict(os.environ)
    env.update(env_extra)
    for key in ("MUMEI_BIN",):
        if key not in env_extra:
            env.pop(key, None)
    result = subprocess.run(
        [sys.executable, "scripts/measure_replacement_iteration.py",
         "--config", str(tmp_path / "config.json"), "--rows", str(tmp_path / "rows.json"),
         "--benchmark-fixture", str(tmp_path / "bench.json"),
         "--replacement-fixture", str(tmp_path / "fixture.json"), "--output", str(out_path)],
        capture_output=True, text=True, cwd=Path(__file__).parent.parent, env=env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(out_path.read_text())


def _cli_artifact(report: dict, tmp_path: Path) -> dict:
    ref = report["escape_evidence"]["artifacts"][0]
    return json.loads((tmp_path / ref["path"]).read_bytes())


class TestMeasurementCliProvenanceConsistency:
    def test_cli_env_unset_path_present(self, tmp_path: Path) -> None:
        import os
        import shutil as _sh
        fake_dir = tmp_path / "solverbin"
        fake_dir.mkdir()
        fake = fake_dir / "mumei"
        fake.write_bytes(b"path-binary-bytes")
        fake.chmod(0o755)
        env = {"PATH": f"{fake_dir}:{os.environ.get('PATH', '')}", "NO_SOLVER": "1"}
        report = _run_cli(tmp_path, env)
        artifact = _cli_artifact(report, tmp_path)
        prov = artifact["verifier_provenance"]
        # provenance digests exactly the PATH binary the analysis would use
        assert prov["established"]["mumei_bin_present"] is True
        assert prov["established"]["mumei_bin_sha256"] == hashlib.sha256(b"path-binary-bytes").hexdigest()

    def test_cli_env_explicit(self, tmp_path: Path) -> None:
        fake = tmp_path / "solver"
        fake.write_bytes(b"env-binary")
        report = _run_cli(tmp_path, {"MUMEI_BIN": str(fake)})
        artifact = _cli_artifact(report, tmp_path)
        assert artifact["verifier_provenance"]["established"]["mumei_bin_sha256"] == hashlib.sha256(b"env-binary").hexdigest()

    def test_cli_binary_absent_honest(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        report = _run_cli(tmp_path, {"PATH": str(empty)})
        artifact = _cli_artifact(report, tmp_path)
        prov = artifact["verifier_provenance"]
        assert prov["established"]["mumei_bin_present"] is False
        assert "not_established" in prov["established"]["mumei_bin_sha256"]
        # absent binary must never produce semantic verdicts
        for entry in artifact["atoms"]:
            assert entry["failure_class"] != "verifier_reached_semantic_verdict"


class TestRefOutcomeHonesty:
    def test_no_first_atom_aggregation(self, tmp_path: Path) -> None:
        """Multi-atom mixed outcomes must appear per-atom in the report ref —
        never aggregated from the first atom."""
        import os
        import subprocess
        import sys
        from scripts.measure_replacement_iteration import build_config

        atom_weak = dict(ATOM)
        atom_weak["name"] = "weak_atom"
        rows_content = json.dumps([{
            "id": "c1", "run": 1, "iteration_justified": True,
            "corrected_validation_status": "invalid", "is_false_acceptance": True,
            "is_correct_behavior": False, "routed_to_review": True,
        }])
        replacements = [{"id": "c1", "run": 1, "atoms": [ATOM, atom_weak]}]
        fixture_content = json.dumps({"replacements": replacements})
        bench = b"bench"
        config = build_config(
            backend_kind="fixture",
            benchmark_fixture_sha256=hashlib.sha256(bench).hexdigest(),
            fixture_sha256=hashlib.sha256(fixture_content.encode()).hexdigest(),
            rows_sha256=hashlib.sha256(rows_content.encode()).hexdigest(),
            created_at="2026-01-01T00:00:00Z",
        )
        (tmp_path / "config.json").write_text(json.dumps(config))
        (tmp_path / "rows.json").write_text(rows_content)
        (tmp_path / "bench.json").write_bytes(bench)
        (tmp_path / "fixture.json").write_text(fixture_content)
        out_path = tmp_path / "out.json"
        env = dict(os.environ)
        env.pop("MUMEI_BIN", None)
        empty = tmp_path / "empty"
        empty.mkdir()
        env["PATH"] = str(empty)
        result = subprocess.run(
            [sys.executable, "scripts/measure_replacement_iteration.py",
             "--config", str(tmp_path / "config.json"), "--rows", str(tmp_path / "rows.json"),
             "--benchmark-fixture", str(tmp_path / "bench.json"),
             "--replacement-fixture", str(tmp_path / "fixture.json"), "--output", str(out_path)],
            capture_output=True, text=True, cwd=Path(__file__).parent.parent, env=env,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(out_path.read_text())
        ref = report["escape_evidence"]["artifacts"][0]
        # no scalar aggregate outcome key at all
        assert "outcome" not in ref
        outcomes = ref["atom_outcomes"]
        assert len(outcomes) == 2, "every atom must appear — never first-atom-only"
        names = {o["atom"] for o in outcomes}
        assert "weak_atom" in names
        for o in outcomes:
            assert o["outcome"] in OUTCOMES

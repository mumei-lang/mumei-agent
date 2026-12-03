"""#1584 witness-sensitivity evidence integration — additive/report-only."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent.replacement_witness_evidence import (
    HEURISTIC_QUALITY_LABEL,
    INTERPRETATION_CEILING,
    SCHEMA,
    STATES,
    build_witness_evidence,
    validate_witness_evidence_artifact,
)

ATOM = {
    "name": "transfer",
    "params": [{"name": "amount", "type": "i64"}],
    "requires": ["amount > 0"],
    "ensures": ["result >= 0"],
}


def _witness(body: str, source_class: str = "caller_supplied", atom: str | None = None) -> dict:
    return {
        **({"atom": atom} if atom is not None else {}),
        "body": body,
        "provenance": {
            "source_class": source_class,
            "bytes_sha256": hashlib.sha256(body.encode()).hexdigest(),
        },
    }


def _valid() -> dict:
    return build_witness_evidence(
        draft_bytes=b"draft",
        atom_witness_pairs=[(ATOM, _witness("amount", atom="transfer"))],
        solver_bin=None,
        created_at="2026-01-01T00:00:00Z",
    )


class TestSchemaValidation:
    def test_valid_artifact_passes(self) -> None:
        assert validate_witness_evidence_artifact(_valid()) == []

    def test_forbidden_vocabulary_rejected(self) -> None:
        artifact = _valid()
        artifact["atoms"][0]["detail"] = "spec is " + "non" + "_vacuous"
        assert validate_witness_evidence_artifact(artifact)

    def test_state_vocabulary_closed(self) -> None:
        for state in sorted(STATES):
            artifact = _valid()
            artifact["atoms"][0]["state"] = state
            assert validate_witness_evidence_artifact(artifact) == [], state
        artifact = _valid()
        artifact["atoms"][0]["state"] = "sensitive"
        assert validate_witness_evidence_artifact(artifact)

    def test_ceiling_exact(self) -> None:
        artifact = _valid()
        artifact["interpretation_ceiling"] = INTERPRETATION_CEILING.replace("never", "sometimes")
        assert validate_witness_evidence_artifact(artifact)

    def test_heuristic_label_exact(self) -> None:
        artifact = _valid()
        artifact["heuristic_quality"] = "measured sensitivity level"
        assert validate_witness_evidence_artifact(artifact)

    def test_digest_binding_shape(self) -> None:
        artifact = _valid()
        artifact["input_binding"]["draft_sha256"] = "zz" * 32
        assert validate_witness_evidence_artifact(artifact)
        del artifact["input_binding"]["draft_bytes_length"]
        assert validate_witness_evidence_artifact(artifact)


class TestStatePropagation:
    def test_witness_absent_explicit(self) -> None:
        artifact = build_witness_evidence(
            draft_bytes=b"x", atom_witness_pairs=[(ATOM, None)],
            solver_bin=None, created_at="2026-01-01T00:00:00Z",
        )
        assert artifact["atoms"][0]["state"] == "witness_absent"

    def test_stripped_provenance_rejected(self) -> None:
        witness = {"body": "amount", "provenance": {"source_class": "caller_supplied"}}
        artifact = build_witness_evidence(
            draft_bytes=b"x", atom_witness_pairs=[(ATOM, witness)],
            solver_bin=None, created_at="2026-01-01T00:00:00Z",
        )
        assert artifact["atoms"][0]["state"] == "provenance_rejected"

    def test_digest_mismatch_rejected(self) -> None:
        witness = _witness("amount", atom="transfer")
        witness["provenance"]["bytes_sha256"] = "0" * 64
        artifact = build_witness_evidence(
            draft_bytes=b"x", atom_witness_pairs=[(ATOM, witness)],
            solver_bin=None, created_at="2026-01-01T00:00:00Z",
        )
        assert artifact["atoms"][0]["state"] == "provenance_rejected"

    def test_binary_absent_aborted_never_completed(self, monkeypatch) -> None:
        monkeypatch.delenv("MUMEI_BIN", raising=False)
        artifact = build_witness_evidence(
            draft_bytes=b"x", atom_witness_pairs=[(ATOM, _witness("amount", atom="transfer"))],
            solver_bin="/nonexistent/binary", created_at="2026-01-01T00:00:00Z",
        )
        state = artifact["atoms"][0]["state"]
        assert state in {"analysis_aborted"}, state
        assert state != "completed"

    def test_no_synthesis_anywhere(self) -> None:
        """No witness synthesis: absent witness stays absent, never generated."""
        artifact = build_witness_evidence(
            draft_bytes=b"x", atom_witness_pairs=[(ATOM, None)],
            solver_bin=None, created_at="2026-01-01T00:00:00Z",
        )
        assert artifact["atoms"][0]["state"] == "witness_absent"
        assert "witness_binding" not in artifact["atoms"][0]

    def test_unknown_upstream_state_fails_closed(self, monkeypatch) -> None:
        import agent.replacement_witness_evidence as mod

        def fake_batch(pairs, **kwargs):
            return {"ceiling": "x", "atoms": [{"atom": "a", "state": "mysterious_new_state"}], "summary": {}}
        monkeypatch.setattr("agent.witness_sensitivity.analyze_batch_sensitivity", fake_batch)
        artifact = build_witness_evidence(
            draft_bytes=b"x", atom_witness_pairs=[(ATOM, _witness("amount", atom="transfer"))],
            solver_bin=None, created_at="2026-01-01T00:00:00Z",
        )
        assert artifact["atoms"][0]["state"] == "analysis_aborted"
        assert "fail closed" in artifact["atoms"][0]["detail"]

    def test_self_validation_never_ships_invalid(self, monkeypatch) -> None:
        import agent.replacement_witness_evidence as mod
        monkeypatch.setattr(mod, "validate_witness_evidence_artifact", lambda a: ["forced invalid"])
        with pytest.raises(ValueError):
            build_witness_evidence(
                draft_bytes=b"x", atom_witness_pairs=[(ATOM, None)],
                solver_bin=None, created_at="2026-01-01T00:00:00Z",
            )


def _write_inputs(tmp_path: Path, witness_json: str) -> None:
    from scripts.measure_replacement_iteration import build_config
    rows_content = json.dumps([{
        "id": "c1", "run": 1, "iteration_justified": True,
        "corrected_validation_status": "invalid", "is_false_acceptance": True,
        "is_correct_behavior": False, "routed_to_review": True,
    }])
    atom_entry = dict(ATOM)
    if witness_json:
        atom_entry["witnesses"] = json.loads(witness_json)
    replacements = [{"id": "c1", "run": 1, "atoms": [atom_entry], "witnesses": json.loads(witness_json)}]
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


def _run_cli(tmp_path: Path, env_extra: dict) -> dict:
    out_path = tmp_path / "out.json"
    env = dict(os.environ)
    env.update(env_extra)
    result = subprocess.run(
        [sys.executable, "scripts/measure_replacement_iteration.py",
         "--config", str(tmp_path / "config.json"), "--rows", str(tmp_path / "rows.json"),
         "--benchmark-fixture", str(tmp_path / "bench.json"),
         "--replacement-fixture", str(tmp_path / "fixture.json"), "--output", str(out_path)],
        capture_output=True, text=True, cwd=Path(__file__).parent.parent, env=env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(out_path.read_text())


class TestCliIntegration:
    def test_validated_replacement_gets_witness_evidence(self, tmp_path: Path) -> None:
        witness = json.dumps([_witness("amount", atom="transfer")])
        _write_inputs(tmp_path, witness)
        report = _run_cli(tmp_path, {})
        section = report["witness_evidence"]
        assert section["status"] == "produced"
        ref = section["artifacts"][0]
        artifact_path = tmp_path / ref["path"]
        data = artifact_path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == ref["sha256"]
        artifact = json.loads(data)
        assert artifact["schema"] == SCHEMA
        assert validate_witness_evidence_artifact(artifact) == []
        assert "never routing input" in section["note"]
        # per-atom states, never aggregated
        assert "state" not in ref
        assert ref["atom_states"][0]["state"] in STATES

    def test_row_outcomes_never_mutated(self, tmp_path: Path) -> None:
        witness = json.dumps([_witness("amount", atom="transfer")])
        _write_inputs(tmp_path, witness)
        report = _run_cli(tmp_path, {})
        assert report["rows"][0]["replacement_outcome"] == "validated"

    def test_multi_run_distinct_artifacts(self, tmp_path: Path) -> None:
        witness = json.dumps([_witness("amount", atom="transfer")])
        _write_inputs(tmp_path, witness)
        rows = json.loads((tmp_path / "rows.json").read_text())
        rows.append(dict(rows[0], run=2))
        (tmp_path / "rows.json").write_text(json.dumps(rows))
        fixture = json.loads((tmp_path / "fixture.json").read_text())
        fixture["replacements"].append({"id": "c1", "run": 2, "atoms": [dict(ATOM)], "witnesses": json.loads(witness)})
        (tmp_path / "fixture.json").write_text(json.dumps(fixture))
        # refresh config digests
        from scripts.measure_replacement_iteration import build_config
        rows_content = (tmp_path / "rows.json").read_bytes()
        fixture_content = (tmp_path / "fixture.json").read_bytes()
        bench = b"bench"
        config = build_config(
            backend_kind="fixture",
            benchmark_fixture_sha256=hashlib.sha256(bench).hexdigest(),
            fixture_sha256=hashlib.sha256(fixture_content).hexdigest(),
            rows_sha256=hashlib.sha256(rows_content).hexdigest(),
            created_at="2026-01-01T00:00:00Z",
        )
        (tmp_path / "config.json").write_text(json.dumps(config))
        report = _run_cli(tmp_path, {})
        artifacts = report["witness_evidence"]["artifacts"]
        paths = [a["path"] for a in artifacts]
        assert len(paths) == len(set(paths)), f"overwrite risk: {paths}"
        for ref in artifacts:
            artifact_path = tmp_path / ref["path"]
            assert artifact_path.exists()
            assert hashlib.sha256(artifact_path.read_bytes()).hexdigest() == ref["sha256"]

    def test_absent_witnesses_section_honest(self, tmp_path: Path) -> None:
        _write_inputs(tmp_path, "[]")
        report = _run_cli(tmp_path, {})
        section = report["witness_evidence"]
        if section["status"] == "produced":
            for ref in section["artifacts"]:
                artifact = json.loads((tmp_path / ref["path"]).read_bytes())
                for entry in artifact["atoms"]:
                    assert entry["state"] == "witness_absent"


SOLVER = "/home/ubuntu/repos/mumei/target/debug/mumei"
HAS_SOLVER = False
try:
    HAS_SOLVER = Path(SOLVER).is_file()
except PermissionError:
    HAS_SOLVER = False


class TestLiveVerifierIntegration:
    @pytest.mark.skipif(not HAS_SOLVER, reason="trusted solver binary absent")
    def test_real_witness_probe_states(self) -> None:
        artifact = build_witness_evidence(
            draft_bytes=b"draft",
            atom_witness_pairs=[(ATOM, _witness("amount", atom="transfer"))],
            solver_bin=SOLVER,
            created_at="2026-01-01T00:00:00Z",
        )
        assert artifact["atoms"][0]["state"] in STATES
        assert validate_witness_evidence_artifact(artifact) == []


class TestProvenanceFailClosed:
    def test_provenance_present_and_valid(self) -> None:
        artifact = _valid()
        prov = artifact["verifier_provenance"]
        for key in ("mumei_bin_present", "mumei_bin_sha256", "mumei_bin_resolved_path", "mumei_source_commit"):
            assert key in prov

    def test_provenance_deletion_fails_closed(self) -> None:
        artifact = _valid()
        del artifact["verifier_provenance"]
        assert validate_witness_evidence_artifact(artifact)

    def test_provenance_missing_keys_fail_closed(self) -> None:
        for key in ("mumei_bin_present", "mumei_bin_sha256", "mumei_bin_resolved_path", "mumei_source_commit"):
            artifact = _valid()
            del artifact["verifier_provenance"][key]
            assert validate_witness_evidence_artifact(artifact), f"missing {key} must fail closed"

    def test_provenance_bool_strictness(self) -> None:
        artifact = _valid()
        artifact["verifier_provenance"]["mumei_bin_present"] = "true"
        assert validate_witness_evidence_artifact(artifact)


def _w(atom, body="x", provenance=True):
    w = {"atom": atom, "body": body}
    if provenance:
        w["provenance"] = {"source_class": "caller_supplied", "bytes_sha256": hashlib.sha256(body.encode()).hexdigest()}
    return w


ATOMS2 = [{"name": "alpha", "params": [], "requires": [], "ensures": []},
          {"name": "beta", "params": [], "requires": [], "ensures": []}]


class TestAtomIdentityBinding:
    def test_aligned_binding_clean(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        pairs, problems = bind_witnesses_to_atoms(ATOMS2, [_w("alpha"), _w("beta")])
        assert problems == []
        assert all(w is not None for _, w in pairs)

    def test_negative_reordering_rejected(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        pairs, problems = bind_witnesses_to_atoms(ATOMS2, [_w("beta"), _w("alpha")])
        assert any("out of atom order" in p or "positional order disagrees" in p for p in problems)
        # and crucially: no misattachment silently happened — binding never completed
        assert problems

    def test_negative_duplicate_atom_names(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        _, problems = bind_witnesses_to_atoms(ATOMS2, [_w("alpha"), _w("alpha")])
        assert any("duplicate" in p for p in problems)

    def test_negative_missing_atom_name_legacy_positional(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        legacy = {"body": "x", "provenance": {"source_class": "caller_supplied", "bytes_sha256": "0" * 64}}
        _, problems = bind_witnesses_to_atoms(ATOMS2, [legacy])
        assert any("positional" in p and "never semantic identity" in p for p in problems)
        _, problems2 = bind_witnesses_to_atoms(ATOMS2, [{"atom": "", "body": "x"}])
        assert problems2
        _, problems3 = bind_witnesses_to_atoms(ATOMS2, [{"atom": 42, "body": "x"}])
        assert problems3

    def test_negative_extra_witness_atom(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        _, problems = bind_witnesses_to_atoms(ATOMS2, [_w("alpha"), _w("gamma")])
        assert any("not in the measured atom set" in p for p in problems)

    def test_negative_count_mismatch_extra_witnesses(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        _, problems = bind_witnesses_to_atoms(ATOMS2, [_w("alpha"), _w("beta"), _w("gamma")])
        assert problems

    def test_missing_witness_atoms_are_absent_never_completed(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        pairs, problems = bind_witnesses_to_atoms(ATOMS2, [_w("alpha")])
        assert problems == []
        assert pairs[0][1] is not None
        assert pairs[1][1] is None  # beta honestly witness_absent — never fabricated

    def test_negative_duplicate_measured_atom_identities(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        dup = [{"name": "alpha", "params": [], "requires": [], "ensures": []},
               {"name": "alpha", "params": [], "requires": [], "ensures": []}]
        pairs, problems = bind_witnesses_to_atoms(dup, [_w("alpha")])
        assert any("duplicate measured atom identity" in p for p in problems)

    def test_negative_missing_measured_atom_identity(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        no_name = [{"params": [], "requires": [], "ensures": []}]
        _, problems = bind_witnesses_to_atoms(ATOMS2 + no_name, [_w("alpha")])
        assert any("no usable identity" in p for p in problems)
        empty_name = [{"name": "", "params": [], "requires": [], "ensures": []}]
        _, problems2 = bind_witnesses_to_atoms(ATOMS2 + empty_name, [_w("alpha")])
        assert any("no usable identity" in p for p in problems2)

    def test_unique_measured_identities_required_even_without_witnesses(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        dup = [{"name": "alpha"}, {"name": "alpha"}]
        _, problems = bind_witnesses_to_atoms(dup, [])
        assert any("duplicate measured atom identity" in p for p in problems)

    def test_non_object_witness_rejected(self):
        from agent.replacement_witness_evidence import bind_witnesses_to_atoms
        _, problems = bind_witnesses_to_atoms(ATOMS2, ["not-a-dict"])
        assert problems


class TestCliBindingEnforcement:
    def test_cli_single_aligned_witness_control_produced(self, tmp_path: Path) -> None:
        # control: one correctly-named witness for the single-atom row binds cleanly
        witness = json.dumps([_w("transfer")])
        _write_inputs(tmp_path, witness)
        report = _run_cli(tmp_path, {})
        assert report["witness_evidence"]["status"] == "produced"

    def test_cli_legacy_positional_witness_rejected_fail_closed(self, tmp_path: Path) -> None:
        # witness without explicit atom identity: no artifact, machine-visible rejection
        legacy = json.dumps([{"body": "amount", "provenance": {"source_class": "caller_supplied", "bytes_sha256": hashlib.sha256(b"amount").hexdigest()}}])
        _write_inputs(tmp_path, legacy)
        report = _run_cli(tmp_path, {})
        section = report["witness_evidence"]
        assert section["status"] == "not_produced"
        rejections = section.get("binding_rejections") or []
        assert rejections, "binding rejection must be machine-visible"
        assert any("positional" in prob or "explicit atom identity" in prob for prob in rejections[0]["problems"])
        # row outcomes unchanged — additive/report-only integration preserved
        assert report["rows"][0]["replacement_outcome"] == "validated"

    def test_cli_extra_witness_atom_rejected(self, tmp_path: Path) -> None:
        witness = json.dumps([_w("no_such_atom")])
        _write_inputs(tmp_path, witness)
        report = _run_cli(tmp_path, {})
        section = report["witness_evidence"]
        assert section["status"] == "not_produced"
        assert any("not in the measured atom set" in prob for prob in section["binding_rejections"][0]["problems"])

    def test_cli_duplicate_witness_atom_rejected(self, tmp_path: Path) -> None:
        witness = json.dumps([_w("transfer"), _w("transfer")])
        _write_inputs(tmp_path, witness)
        report = _run_cli(tmp_path, {})
        section = report["witness_evidence"]
        # single-atom rows: the second duplicate is a fail-closed duplicate identity
        assert section["status"] == "not_produced"
        assert any("duplicate" in prob for prob in section["binding_rejections"][0]["problems"])

    def test_cli_valid_binding_still_produces_evidence(self, tmp_path: Path) -> None:
        witness = json.dumps([_witness("amount", atom="transfer")])
        _write_inputs(tmp_path, witness)
        report = _run_cli(tmp_path, {})
        assert report["witness_evidence"]["status"] == "produced"
        assert "binding_rejections" not in report["witness_evidence"]

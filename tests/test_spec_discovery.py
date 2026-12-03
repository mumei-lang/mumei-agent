"""End-to-end tests for the Specification Discovery pipeline wrapper (discover-spec)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from agent.requirement_traceability import SCHEMA_VERSION, validate_artifact
from agent.spec_discovery import apply_reviewed_overlay, build_parser, main
from agent.requirement_mining import mine_requirements_text
from agent.requirement_traceability import TraceabilityError

FIXTURE_MD = """# Payment requirements

The transfer amount must be positive.
The ledger never goes negative in a settled state.
Refunds should be processed within five business days.
"""

FIXTURE_SPEC = {
    "task_id": "payment",
    "target_file": "std/payment.mm",
    "mode": "create",
    "atoms": [
        {
            "name": "transfer",
            "requires": "amount > 0",
            "ensures": "result >= 0",
            "effects": [],
        }
    ],
}

OVERLAY = [
    {
        "requirement_id": "REQ-001",
        "linked_clauses": [
            {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0"}
        ],
    },
    {
        # Reviewer looked at REQ-002 and confirmed no clause exists yet:
        # recognized but deliberately not formalized.
        "requirement_id": "REQ-002",
        "status": "unformalized",
    },
]


def _write(tmp_path: Path, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def _run(input_md: Path, output_dir: Path, *extra: str) -> None:
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args(["--input", str(input_md), "--output-dir", str(output_dir), *extra])
    main(args)


@pytest.fixture
def deterministic_inputs(tmp_path):
    md = _write(tmp_path, "requirements.md", FIXTURE_MD)
    spec = _write(tmp_path, "spec.json", json.dumps(FIXTURE_SPEC))
    overlay = _write(tmp_path, "overlay.json", json.dumps(OVERLAY))
    return md, spec, overlay


class TestDeterministicEndToEnd:
    def test_full_pipeline_outputs(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(overlay))
        assert (out / "requirements.json").exists()
        assert (out / "spec.json").exists()
        artifact = json.loads((out / "traceability.json").read_text(encoding="utf-8"))
        assert artifact["schema"] == SCHEMA_VERSION
        assert validate_artifact(artifact) == []

    def test_fixture_shows_formalized_and_unformalized(self, tmp_path, deterministic_inputs):
        """Acceptance: at least one formalized linked + one unformalized requirement."""
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(overlay))
        artifact = json.loads((out / "traceability.json").read_text(encoding="utf-8"))
        statuses = {e["requirement_id"]: e["status"] for e in artifact["requirements"]}
        assert statuses["REQ-001"] == "formalized"  # overlay supplied validated clause link
        assert statuses["REQ-002"] == "unformalized"  # reviewer-confirmed via overlay
        assert statuses["REQ-003"] == "assumed"  # mined weak-modal, untouched

    def test_mined_source_references_preserved(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(overlay))
        artifact = json.loads((out / "traceability.json").read_text(encoding="utf-8"))
        for entry in artifact["requirements"]:
            assert entry["source"].startswith(str(md) if str(md) in entry["source"] else "")
            assert "#L" in entry["source"]

    def test_no_auto_approval(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(overlay))
        artifact = json.loads((out / "traceability.json").read_text(encoding="utf-8"))
        for entry in artifact["requirements"]:
            assert entry["approval"]["state"] == "unreviewed"

    def test_without_overlay_nothing_formalized(self, tmp_path, deterministic_inputs):
        md, spec, _ = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec))
        artifact = json.loads((out / "traceability.json").read_text(encoding="utf-8"))
        assert artifact["coverage"]["by_status"]["formalized"] == 0


class TestFailClosedPipeline:
    def test_mining_failure_leaves_no_outputs(self, tmp_path):
        md = _write(tmp_path, "bad.md", "prose without any markers at all.")
        out = tmp_path / "out"
        with pytest.raises(SystemExit) as exc:
            _run(md, out, "--spec-file", str(_write(tmp_path, "s.json", json.dumps(FIXTURE_SPEC))))
        assert exc.value.code == 1
        assert not (out / "traceability.json").exists()
        assert not (out / "requirements.json").exists()
        assert not list(tmp_path.glob("discover-spec-*"))

    def test_dangling_overlay_link_fails_with_no_artifact(self, tmp_path, deterministic_inputs, capsys):
        md, spec, _ = deterministic_inputs
        bad_overlay = _write(tmp_path, "bad-overlay.json", json.dumps([
            {"requirement_id": "REQ-001", "linked_clauses": [
                {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 999"}]}
        ]))
        out = tmp_path / "out"
        with pytest.raises(SystemExit) as exc:
            _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(bad_overlay))
        assert exc.value.code == 1
        assert "traceability emission" in capsys.readouterr().err
        assert not (out / "traceability.json").exists()

    def test_unknown_overlay_id_rejected(self, tmp_path):
        candidates = mine_requirements_text("The system must comply fully.", source_name="x.md")
        with pytest.raises(TraceabilityError, match="does not match"):
            apply_reviewed_overlay(candidates, [{"requirement_id": "REQ-999", "linked_clauses": []}])

    def test_overlay_cannot_change_identity(self, tmp_path):
        candidates = mine_requirements_text("The system must comply fully.", source_name="x.md")
        original_text = candidates[0].extracted_text
        apply_reviewed_overlay(candidates, [{"requirement_id": "REQ-001", "extracted_text": "rewritten!"}])
        assert candidates[0].extracted_text == original_text

    def test_malformed_spec_file_rejected(self, tmp_path, deterministic_inputs):
        md, _, _ = deterministic_inputs
        bad_spec = _write(tmp_path, "bad.json", json.dumps({"no_atoms": True}))
        with pytest.raises(SystemExit) as exc:
            _run(md, tmp_path / "out", "--spec-file", str(bad_spec))
        assert exc.value.code == 1

    def test_overlay_non_list_rejected(self, tmp_path, deterministic_inputs):
        md, spec, _ = deterministic_inputs
        bad = _write(tmp_path, "ov.json", json.dumps({"not": "a list"}))
        with pytest.raises(SystemExit) as exc:
            _run(md, tmp_path / "out", "--spec-file", str(spec), "--reviewed-requirements", str(bad))
        assert exc.value.code == 1


class TestOverlayMerge:
    def test_overlay_supplies_links_and_rationale(self):
        candidates = mine_requirements_text("The system must comply fully.", source_name="x.md")
        apply_reviewed_overlay(candidates, [{
            "requirement_id": "REQ-001",
            "linked_clauses": [{"atom": "a", "clause_type": "requires", "clause_text": "x"}],
            "rationale": "reviewed by alice",
        }])
        assert candidates[0].linked_clauses[0].atom == "a"
        assert candidates[0].rationale == "reviewed by alice"

    def test_empty_links_list_does_not_clear(self):
        candidates = mine_requirements_text("The system must comply fully.", source_name="x.md")
        candidates[0].linked_clauses = []
        apply_reviewed_overlay(candidates, [{"requirement_id": "REQ-001"}])
        assert candidates[0].linked_clauses == []

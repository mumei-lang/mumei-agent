"""Tests for the extract-spec requirement traceability wiring (--requirements-file/--traceability-output)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent.extract_spec import build_parser, main
from agent.requirement_traceability import SCHEMA_VERSION, validate_artifact

SPEC = {
    "task_id": "trace-demo",
    "target_file": "std/math/trace_demo.mm",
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


def _fake_config():
    fake_config = MagicMock()
    fake_config.model = "test-model"
    fake_config.max_retries = 2
    fake_config.mumei_bin = "mumei"
    fake_config.create_client.return_value = MagicMock()
    return fake_config


def _run_main(argv, spec=SPEC):
    args = build_parser().parse_args(argv)
    with (
        patch("agent.extract_spec.AgentConfig", return_value=_fake_config()),
        patch("agent.extract_spec.create_mumei_client", return_value=MagicMock()),
        patch("agent.extract_spec.extract_spec", return_value=spec),
    ):
        main(args)


def _requirements_file(tmp_path: Path, entries) -> Path:
    path = tmp_path / "requirements.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


GOOD_REQUIREMENTS = [
    {
        "requirement_id": "REQ-001",
        "source": "docs/requirements.md#transfer",
        "extracted_text": "The transfer amount must be positive.",
        "linked_clauses": [
            {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0"}
        ],
    },
    {
        "requirement_id": "REQ-002",
        "source": "docs/requirements.md#settlement",
        "extracted_text": "Settlement is atomic.",
    },
]


class TestArtifactEmission:
    def test_artifact_written_and_valid(self, tmp_path):
        req_path = _requirements_file(tmp_path, GOOD_REQUIREMENTS)
        output = tmp_path / "spec.json"
        trace = tmp_path / "trace.json"
        _run_main([
            "--text", "transfer spec", "--output", str(output),
            "--requirements-file", str(req_path), "--traceability-output", str(trace),
        ])
        artifact = json.loads(trace.read_text(encoding="utf-8"))
        assert artifact["schema"] == SCHEMA_VERSION
        assert validate_artifact(artifact) == []
        statuses = {e["requirement_id"]: e["status"] for e in artifact["requirements"]}
        assert statuses == {"REQ-001": "formalized", "REQ-002": "unformalized"}
        assert artifact["spec_evidence_path"] == str(output)

    def test_output_spec_payload_unchanged(self, tmp_path):
        """Additive wiring: canonical spec output bytes must not change shape."""
        req_path = _requirements_file(tmp_path, GOOD_REQUIREMENTS)
        output = tmp_path / "spec.json"
        trace = tmp_path / "trace.json"
        _run_main([
            "--text", "transfer spec", "--output", str(output),
            "--requirements-file", str(req_path), "--traceability-output", str(trace),
        ])
        assert json.loads(output.read_text(encoding="utf-8")) == SPEC

    def test_nested_output_directory_created(self, tmp_path):
        req_path = _requirements_file(tmp_path, GOOD_REQUIREMENTS)
        trace = tmp_path / "deep" / "nested" / "trace.json"
        _run_main([
            "--text", "transfer spec", "--output", str(tmp_path / "spec.json"),
            "--requirements-file", str(req_path), "--traceability-output", str(trace),
        ])
        assert trace.exists()

    def test_revision_metadata_present(self, tmp_path):
        req_path = _requirements_file(tmp_path, GOOD_REQUIREMENTS)
        trace = tmp_path / "trace.json"
        _run_main([
            "--text", "transfer spec", "--output", str(tmp_path / "spec.json"),
            "--requirements-file", str(req_path), "--traceability-output", str(trace),
        ])
        revision = json.loads(trace.read_text(encoding="utf-8"))["revision"]
        assert revision["number"] == 1
        assert revision["created_at"]


class TestFailClosed:
    def test_traceability_output_requires_requirements_file(self, tmp_path, capsys):
        args = build_parser().parse_args([
            "--text", "x", "--output", str(tmp_path / "o.json"),
            "--traceability-output", str(tmp_path / "t.json"),
        ])
        with pytest.raises(SystemExit) as exc:
            main(args)
        assert exc.value.code == 1
        assert "--requirements-file" in capsys.readouterr().err

    def test_requirements_file_without_output_rejected(self, tmp_path, capsys):
        req_path = _requirements_file(tmp_path, GOOD_REQUIREMENTS)
        args = build_parser().parse_args([
            "--text", "x", "--output", str(tmp_path / "o.json"),
            "--requirements-file", str(req_path),
        ])
        with pytest.raises(SystemExit) as exc:
            main(args)
        assert exc.value.code == 1
        assert "no effect" in capsys.readouterr().err

    def test_contradiction_only_combination_rejected(self, tmp_path, capsys):
        req_path = _requirements_file(tmp_path, GOOD_REQUIREMENTS)
        args = build_parser().parse_args([
            "--text", "x", "--output", str(tmp_path / "o.json"),
            "--requirements-file", str(req_path),
            "--traceability-output", str(tmp_path / "t.json"),
            "--check-contradiction-only",
        ])
        with pytest.raises(SystemExit) as exc:
            main(args)
        assert exc.value.code == 1
        assert "check-contradiction-only" in capsys.readouterr().err

    def test_dangling_link_fails_run(self, tmp_path, capsys):
        entries = [
            {
                "requirement_id": "REQ-001",
                "source": "s",
                "extracted_text": "t",
                "linked_clauses": [
                    {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 999"}
                ],
            }
        ]
        req_path = _requirements_file(tmp_path, entries)
        trace = tmp_path / "trace.json"
        with pytest.raises(SystemExit) as exc:
            _run_main([
                "--text", "x", "--output", str(tmp_path / "o.json"),
                "--requirements-file", str(req_path), "--traceability-output", str(trace),
            ])
        assert exc.value.code == 1
        assert "does not exist" in capsys.readouterr().err
        assert not trace.exists()

    def test_malformed_requirements_file_fails(self, tmp_path, capsys):
        req_path = tmp_path / "requirements.json"
        req_path.write_text(json.dumps([{"requirement_id": "bad id with spaces"}]), encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            _run_main([
                "--text", "x", "--output", str(tmp_path / "o.json"),
                "--requirements-file", str(req_path), "--traceability-output", str(tmp_path / "t.json"),
            ])
        assert exc.value.code == 1

    def test_missing_requirements_file_fails(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc:
            _run_main([
                "--text", "x", "--output", str(tmp_path / "o.json"),
                "--requirements-file", str(tmp_path / "nope.json"),
                "--traceability-output", str(tmp_path / "t.json"),
            ])
        assert exc.value.code == 1
        assert "cannot read requirements file" in capsys.readouterr().err

    def test_no_traceability_options_means_no_artifact(self, tmp_path):
        output = tmp_path / "spec.json"
        _run_main(["--text", "x", "--output", str(output)])
        assert output.exists()
        assert list(tmp_path.glob("*.json")) == [output]


class TestRequirementsLoader:
    def test_non_list_file_rejected(self, tmp_path):
        from agent.requirement_traceability import TraceabilityError, load_requirements_file
        path = tmp_path / "r.json"
        path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
        with pytest.raises(TraceabilityError, match="JSON list"):
            load_requirements_file(str(path))

    def test_entry_must_be_object(self, tmp_path):
        from agent.requirement_traceability import TraceabilityError, load_requirements_file
        path = tmp_path / "r.json"
        path.write_text(json.dumps(["just-a-string"]), encoding="utf-8")
        with pytest.raises(TraceabilityError, match="must be an object"):
            load_requirements_file(str(path))

    def test_optional_fields_default(self, tmp_path):
        from agent.requirement_traceability import load_requirements_file
        path = tmp_path / "r.json"
        path.write_text(json.dumps([{
            "requirement_id": "REQ-1", "source": "s", "extracted_text": "t",
        }]), encoding="utf-8")
        reqs = load_requirements_file(str(path))
        assert reqs[0].approval_state == "unreviewed"
        assert reqs[0].linked_clauses == []
        assert reqs[0].evidence_paths == []

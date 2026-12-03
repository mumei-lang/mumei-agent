"""#1553 reviewer-consumption integration: terminal draft packages consumed
through audit evidence surfaces — report-only, never approval."""

import hashlib
import json
from pathlib import Path

from agent.draft_refinement_loop import BOUNDARY, SCHEMA, TERMINAL_STATES
from agent.spec_quality_evidence import assess_draft_refinement_loop, assess_spec_quality


def _write_loop_package(base: Path, *, terminal: str = "no_progress", versions: int = 2) -> Path:
    """Write a minimal valid loop report plus the input artifacts it binds."""
    (base / "spec-validation.json").write_text(json.dumps({"schema": "mumei-agent.spec-validation/v1", "atoms": []}))
    (base / "traceability.json").write_text(json.dumps({"schema": "mumei-agent.requirement-traceability/v1", "entries": []}))
    inputs = {}
    for name, fname in (("validation", "spec-validation.json"), ("traceability", "traceability.json")):
        inputs[name] = {"path": fname, "sha256": hashlib.sha256((base / fname).read_bytes()).hexdigest()}
    if versions > 1:
        (base / "spec-validation-v1.json").write_text(json.dumps({"schema": "mumei-agent.spec-validation/v1", "atoms": []}))
        inputs["replacement_validation"] = {"path": "spec-validation-v1.json", "sha256": hashlib.sha256((base / "spec-validation-v1.json").read_bytes()).hexdigest()}
    report = {
        "schema": SCHEMA,
        "created_at": "now",
        "admission": {"admitted": True, "reason": "all entries unreviewed"},
        "inputs": inputs,
        "draft_versions": [{"version": i, "source": "test", "sha256": hashlib.sha256(b"x").hexdigest(), "path": "drafts/draft-x.json"} for i in range(versions)],
        "iterations": 1 if versions > 1 else 0,
        "iteration_bound": 3,
        "terminal_state": terminal,
        "terminal_reason": "test reason",
        "approval": {"state": "unreviewed"},
        "boundary": BOUNDARY,
    }
    report_path = base / "loop-report.json"
    report_path.write_text(json.dumps(report))
    return report_path


class TestConsumption:
    def test_established_when_bindings_verify(self, tmp_path: Path) -> None:
        report_path = _write_loop_package(tmp_path)
        layer = assess_draft_refinement_loop(report_path)
        assert layer["status"] == "established"
        assert layer["terminal_state"] == "no_progress"
        assert layer["terminal_reason"] == "test reason"
        assert layer["iterations"] == 1
        # acceptance is never implied — reason pins the boundary verbatim
        assert "never acceptance" in layer["reason"]
        assert layer["reviewer_burden"]["draft_versions"] == 2
        sources = [v["source"] for v in layer["reviewer_burden"]["versions_detail"]]
        assert len(sources) == 2

    def test_verbatim_passthrough_terminal_vocabulary(self, tmp_path: Path) -> None:
        for terminal in sorted(TERMINAL_STATES):
            subdir = tmp_path / terminal
            subdir.mkdir()
            layer = assess_draft_refinement_loop(_write_loop_package(subdir, terminal=terminal))
            assert layer["terminal_state"] == terminal  # verbatim, never reinterpreted

    def test_version_scoping_separate_keys(self, tmp_path: Path) -> None:
        layer = assess_draft_refinement_loop(_write_loop_package(tmp_path))
        scoping = layer["version_scoping"]
        assert scoping["v1_validation_evidence"] is True
        assert "never mixed" in scoping["note"]

    def test_missing_artifact_not_established(self, tmp_path: Path) -> None:
        layer = assess_draft_refinement_loop(tmp_path / "absent.json")
        assert layer["status"] == "not_established"

    def test_malformed_artifact_not_established(self, tmp_path: Path) -> None:
        bad = tmp_path / "loop-report.json"
        bad.write_text("{not json")
        assert assess_draft_refinement_loop(bad)["status"] == "not_established"

    def test_invalid_report_not_established(self, tmp_path: Path) -> None:
        report_path = _write_loop_package(tmp_path)
        data = json.loads(report_path.read_text())
        data["approval"] = {"state": "reviewed"}  # laundering attempt
        report_path.write_text(json.dumps(data))
        layer = assess_draft_refinement_loop(report_path)
        assert layer["status"] == "not_established"

    def test_unresolvable_input_binding_not_established(self, tmp_path: Path) -> None:
        report_path = _write_loop_package(tmp_path)
        (tmp_path / "spec-validation-v1.json").unlink()  # referenced but missing
        layer = assess_draft_refinement_loop(report_path)
        assert layer["status"] == "not_established"
        assert "re-verified" in layer["reason"] or "unresolvable" in layer["reason"]

    def test_stale_digest_binding_not_established(self, tmp_path: Path) -> None:
        report_path = _write_loop_package(tmp_path)
        (tmp_path / "spec-validation-v1.json").write_text(json.dumps({"mutated": True}))
        layer = assess_draft_refinement_loop(report_path)
        assert layer["status"] == "not_established"
        assert "stale" in layer["reason"] or "re-verified" in layer["reason"]

    def test_replacement_generation_verbatim(self, tmp_path: Path) -> None:
        report_path = _write_loop_package(tmp_path)
        data = json.loads(report_path.read_text())
        data["replacement_generation"] = {"opted_in": True, "iteration_justified": True, "outcome": "bytes_obtained"}
        report_path.write_text(json.dumps(data))
        layer = assess_draft_refinement_loop(report_path)
        assert layer["replacement_generation"]["outcome"] == "bytes_obtained"


class TestQualityIntegration:
    def test_layer_present_in_quality_assessment(self, tmp_path: Path) -> None:
        _write_loop_package(tmp_path)
        quality = assess_spec_quality(tmp_path)
        assert "draft_refinement_loop" in quality["layers"]
        layer = quality["layers"]["draft_refinement_loop"]
        assert layer["status"] in ("established", "not_established", "weak", "unsupported")

    def test_absent_package_backward_compatible_shape(self, tmp_path: Path) -> None:
        quality = assess_spec_quality(tmp_path)
        layer = quality["layers"]["draft_refinement_loop"]
        assert layer["status"] == "not_established"
        assert "not supplied" in layer["reason"]

    def test_no_gate_or_verdict_surface(self, tmp_path: Path) -> None:
        """The layer never introduces gate/verdict/acceptance vocabulary —
        report-only integration means exactly that."""
        _write_loop_package(tmp_path)
        quality = assess_spec_quality(tmp_path)
        blob = json.dumps(quality["layers"]["draft_refinement_loop"]).lower()
        for forbidden in ("verdict", "gate", "acceptance_rate", "approved\"", "\"adopted"):
            assert forbidden not in blob, forbidden
        assert quality["layers"]["draft_refinement_loop"]["approval"] == {"state": "unreviewed"}

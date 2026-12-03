"""#1553 reviewer-consumption integration: terminal draft packages consumed
through audit evidence surfaces — report-only, never approval."""

import hashlib
import json
from pathlib import Path

from agent.draft_refinement_loop import BOUNDARY, SCHEMA, TERMINAL_STATES
from agent.spec_quality_evidence import assess_draft_refinement_loop, assess_spec_quality


def _write_draft(base: Path, index: int) -> dict:
    """Write real draft bytes so content-addressed re-verification is honest."""
    content = json.dumps({"atoms": [], "version": index}).encode()
    digest = hashlib.sha256(content).hexdigest()
    drafts = base / "drafts"
    drafts.mkdir(exist_ok=True)
    name = f"draft-{digest[:16]}.json"
    (drafts / name).write_bytes(content)
    return {"version": index, "source": "test", "sha256": digest, "path": f"drafts/{name}"}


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
        "draft_versions": [_write_draft(base, i) for i in range(versions)],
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


class TestCompleteness1559:
    def _package_with_candidates(self, tmp_path: Path) -> Path:
        report_path = _write_loop_package(tmp_path)
        # write real v0/v1 candidates artifacts and rebind inputs honestly
        def _candidate(atom, kind, clause):
            return {
                "atom": atom, "kind": kind, "clause": clause,
                "rationale": "test rationale",
                "proposed_clause_text": None,
                "approval": {"state": "unreviewed"},
                "evidence_refs": [{"path": "spec-validation.json", "kind": "spec_validation_evidence"}],
            }
        v0 = {"schema": "mumei-agent.spec-refinement-candidates/v1", "candidates": [
            _candidate("a", "human_decision_required", None),
            _candidate("b", "resolve_vacuity", "ensures"),
        ]}
        v1 = {"schema": "mumei-agent.spec-refinement-candidates/v1", "candidates": [
            _candidate("a", "resolve_contradiction", "requires"),
        ]}
        (tmp_path / "spec-refinement-candidates.json").write_text(json.dumps(v0))
        (tmp_path / "spec-refinement-candidates-v1.json").write_text(json.dumps(v1))
        data = json.loads(report_path.read_text())
        data["inputs"]["refinement_candidates"] = {"path": "spec-refinement-candidates.json", "sha256": hashlib.sha256((tmp_path / "spec-refinement-candidates.json").read_bytes()).hexdigest()}
        data["inputs"]["replacement_candidates"] = {"path": "spec-refinement-candidates-v1.json", "sha256": hashlib.sha256((tmp_path / "spec-refinement-candidates-v1.json").read_bytes()).hexdigest()}
        data["validation_transitions"] = {"transitions": [{"atom": "a", "before": "invalid", "after": "valid"}], "note": "verbatim test fixture"}
        report_path.write_text(json.dumps(data))
        return report_path

    def test_validation_transitions_verbatim(self, tmp_path: Path) -> None:
        report_path = self._package_with_candidates(tmp_path)
        layer = assess_draft_refinement_loop(report_path)
        assert layer["status"] == "established"
        assert layer["validation_transitions_present"] is True
        assert layer["validation_transitions"]["note"] == "verbatim test fixture"  # never reinterpreted

    def test_transitions_absent_backward_compatible(self, tmp_path: Path) -> None:
        layer = assess_draft_refinement_loop(_write_loop_package(tmp_path))
        assert layer["validation_transitions_present"] is False
        assert layer["status"] == "established"

    def test_candidates_burden_counted_from_underlying_artifacts(self, tmp_path: Path) -> None:
        layer = assess_draft_refinement_loop(self._package_with_candidates(tmp_path))
        burden = layer["reviewer_burden"]
        v0 = burden["v0_candidates"]
        v1 = burden["v1_candidates"]
        assert v0["candidate_count"] == 2 and v0["human_decision_items"] == 1 and v0["unresolved_items"] == 1
        assert v1["candidate_count"] == 1 and v1["unresolved_items"] == 1
        # v0/v1 separation preserved exactly — separate keys, never merged
        assert v0["path"] != v1["path"]

    def test_draft_bytes_reverified_after_publication(self, tmp_path: Path) -> None:
        layer = assess_draft_refinement_loop(_write_loop_package(tmp_path))
        verification = layer["reviewer_burden"]["draft_byte_verification"]
        assert all(entry["verified"] for entry in verification)
        assert len(verification) == 2

    def test_missing_draft_bytes_degrades(self, tmp_path: Path) -> None:
        report_path = _write_loop_package(tmp_path)
        # simulate publication cleanup loss: draft file referenced but absent
        for draft in (tmp_path / "drafts").iterdir():
            draft.unlink()
        layer = assess_draft_refinement_loop(report_path)
        assert layer["status"] == "not_established"
        assert "unresolvable" in layer["reason"] or "inspectable" in layer["reason"]

    def test_tampered_draft_bytes_degrades(self, tmp_path: Path) -> None:
        report_path = _write_loop_package(tmp_path)
        victim = next((tmp_path / "drafts").iterdir())
        victim.write_bytes(b'{"tampered": true}')
        layer = assess_draft_refinement_loop(report_path)
        assert layer["status"] == "not_established"
        assert "stale" in layer["reason"] or "tampered" in layer["reason"]

    def test_real_end_to_end_package_consumption(self, tmp_path: Path) -> None:
        """Realistic package: run the actual discovery pipeline with a
        replacement step, then consume the published artifacts after staging
        cleanup — the layer must establish with every binding verified."""
        import argparse
        from agent.spec_discovery import build_parser, main
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 1", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                "--validate-spec", "--no-solver", "--draft-loop", "--replacement-draft", str(replacement)]))
        layer = assess_draft_refinement_loop(out / "loop-report.json")
        assert layer["status"] == "established", layer.get("reason")
        assert layer["validation_transitions_present"] is True
        verification = layer["reviewer_burden"]["draft_byte_verification"]
        assert len(verification) == 2 and all(e["verified"] for e in verification)
        # stable output-relative paths — no staging leakage anywhere
        assert "discover-spec-" not in json.dumps(layer)
        assert layer["approval"] == {"state": "unreviewed"}


class TestReview1560Fixes:
    def test_draft_path_traversal_rejected_consumption_side(self, tmp_path: Path) -> None:
        """#1560 review 1: consumption layer refuses absolute/traversal/staging
        draft paths even if a malicious report slipped through."""
        report_path = _write_loop_package(tmp_path)
        data = json.loads(report_path.read_text())
        for bad in ("/etc/passwd", "../../outside.json", "discover-spec-abc/drafts/x.json"):
            data["draft_versions"][0]["path"] = bad
            report_path.write_text(json.dumps(data))
            layer = assess_draft_refinement_loop(report_path)
            assert layer["status"] == "not_established", bad
            # rejected either at production-shape validation or consumption-side
            # path defense — what matters is the layer never reads outside
            assert "stable" in layer["reason"] or "outside the evidence directory" in layer["reason"] or "forbidden" in layer["reason"]

    def test_draft_path_constraints_producer_side(self) -> None:
        """#1560 review 1: validate_loop_report structurally rejects unstable
        draft paths — stable drafts/ paths remain compatible."""
        from agent.draft_refinement_loop import validate_loop_report
        report = json.loads((Path(__file__).parent.parent / "tests" / "fixtures").exists() and "{}" or "{}")
        base_report = {
            "schema": "mumei-agent.draft-refinement-loop/v1",
            "created_at": "now",
            "admission": {"admitted": True, "reason": "ok"},
            "inputs": {},
            "draft_versions": [{"version": 0, "source": "x", "sha256": "a" * 64, "path": "drafts/draft-abc.json"}],
            "iterations": 0, "iteration_bound": 3,
            "terminal_state": "no_progress", "terminal_reason": "x",
            "approval": {"state": "unreviewed"},
            "boundary": __import__("agent.draft_refinement_loop", fromlist=["BOUNDARY"]).BOUNDARY,
        }
        assert not any("draft_versions" in p for p in validate_loop_report(dict(base_report)))
        for bad in ("/abs.json", "../escape.json", "discover-spec-xyz/drafts/x.json"):
            tampered = json.loads(json.dumps(base_report))
            tampered["draft_versions"][0]["path"] = bad
            assert any("draft_versions" in p for p in validate_loop_report(tampered)), bad

    def test_wrong_schema_candidates_not_resolvable(self, tmp_path: Path) -> None:
        """#1560 review 2: burden counts require canonical candidates artifacts."""
        report_path = self._package_with_candidates(tmp_path) if hasattr(self, "_package_with_candidates") else None
        # use the class helper via instance of TestCompleteness1559
        helper = TestCompleteness1559()
        report_path = helper._package_with_candidates(tmp_path)
        (tmp_path / "spec-refinement-candidates.json").write_text(json.dumps({"schema": "wrong-schema", "candidates": []}))
        # rebind digest so the input binding itself verifies — isolating the
        # canonical-validation failure as the only defect
        data = json.loads(report_path.read_text())
        data["inputs"]["refinement_candidates"]["sha256"] = hashlib.sha256((tmp_path / "spec-refinement-candidates.json").read_bytes()).hexdigest()
        report_path.write_text(json.dumps(data))
        layer = assess_draft_refinement_loop(report_path)
        v0 = layer["reviewer_burden"]["v0_candidates"]
        assert v0["resolvable"] is False
        assert "candidate_count" not in v0
        assert "validation_failure" in v0

    def test_malformed_candidates_shape_not_counted(self, tmp_path: Path) -> None:
        helper = TestCompleteness1559()
        report_path = helper._package_with_candidates(tmp_path)
        for bad_doc in (
            {"schema": "mumei-agent.spec-refinement-candidates/v1", "candidates": "not-a-list"},
            {"schema": "mumei-agent.spec-refinement-candidates/v1", "candidates": ["not-an-object"]},
        ):
            (tmp_path / "spec-refinement-candidates.json").write_text(json.dumps(bad_doc))
            data = json.loads(report_path.read_text())
            data["inputs"]["refinement_candidates"]["sha256"] = hashlib.sha256((tmp_path / "spec-refinement-candidates.json").read_bytes()).hexdigest()
            report_path.write_text(json.dumps(data))
            layer = assess_draft_refinement_loop(report_path)
            v0 = layer["reviewer_burden"]["v0_candidates"]
            assert v0["resolvable"] is False
            assert "candidate_count" not in v0

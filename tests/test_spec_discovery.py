"""End-to-end tests for the Specification Discovery pipeline wrapper (discover-spec)."""
from __future__ import annotations

import argparse
import json
import os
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


class TestRefinementWiring:
    """#1499: discover-spec --refine-against composes refine-review without duplication."""

    def _first_run(self, tmp_path, overlay_entries):
        md = _write(tmp_path, "requirements.md", FIXTURE_MD)
        spec = _write(tmp_path, "spec.json", json.dumps(FIXTURE_SPEC))
        overlay = _write(tmp_path, "overlay.json", json.dumps(overlay_entries))
        out = tmp_path / "run1"
        _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(overlay))
        return md, spec, overlay, out

    def test_refinement_artifact_emitted(self, tmp_path):
        md, spec, overlay, out1 = self._first_run(tmp_path, OVERLAY)
        revised = _write(tmp_path, "overlay2.json", json.dumps(OVERLAY + [
            {"requirement_id": "REQ-002", "linked_clauses": [
                {"atom": "transfer", "clause_type": "ensures", "clause_text": "result >= 0"}]},
        ]))
        # REQ-002 strengthened: unformalized -> formalized with a new link
        out2 = tmp_path / "run2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(revised),
             "--refine-against", str(out1 / "traceability.json"))
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        assert refinement["schema"] == "mumei-agent.spec-refinement-review/v1"
        assert validate_artifact(json.loads((out2 / "traceability.json").read_text(encoding="utf-8"))) == []

    def test_end_to_end_strengthened_weakening_unreviewed(self, tmp_path):
        """Acceptance fixture: one strengthened link, one weakening requiring rationale,
        unreviewed approval states throughout."""
        md = _write(tmp_path, "requirements.md", FIXTURE_MD)
        spec = _write(tmp_path, "spec.json", json.dumps(FIXTURE_SPEC))
        # first run: REQ-001 formalized with two links
        overlay1 = _write(tmp_path, "ov1.json", json.dumps([
            {"requirement_id": "REQ-001", "linked_clauses": [
                {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0"},
                {"atom": "transfer", "clause_type": "ensures", "clause_text": "result >= 0"},
            ]},
        ]))
        out1 = tmp_path / "run1"
        _run(md, out1, "--spec-file", str(spec), "--reviewed-requirements", str(overlay1))
        # second run: REQ-001 loses the ensures link (weakening), REQ-002 gains one (strengthening)
        overlay2 = _write(tmp_path, "ov2.json", json.dumps([
            {"requirement_id": "REQ-001", "linked_clauses": [
                {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0"}]},
            {"requirement_id": "REQ-002", "linked_clauses": [
                {"atom": "transfer", "clause_type": "ensures", "clause_text": "result >= 0"}]},
        ]))
        rationales = _write(tmp_path, "rat.json", json.dumps({"REQ-001": "ensures clause descoped by reviewer"}))
        out2 = tmp_path / "run2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay2),
             "--refine-against", str(out1 / "traceability.json"),
             "--refine-rationales", str(rationales))
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        by_id = {r["requirement_id"]: r for r in refinement["refinements"]}
        # strengthened: REQ-002 gained a link, not weakening
        assert by_id["REQ-002"]["change_type"] == "modified"
        assert "weakening" not in by_id["REQ-002"]
        added = [i for i in by_id["REQ-002"]["impacted_clauses"] if i["direction"] == "added"]
        assert added and added[0]["clause_type"] == "ensures"
        # weakening: REQ-001 lost a link, rationale present
        assert by_id["REQ-001"]["weakening"] is True
        assert by_id["REQ-001"]["rationale"] == "ensures clause descoped by reviewer"
        # rerun success is never approval
        assert all(r["approval"]["state"] == "unreviewed" for r in refinement["refinements"])

    def test_revision_chain_links_reruns(self, tmp_path):
        md, spec, overlay, out1 = self._first_run(tmp_path, OVERLAY)
        out2 = tmp_path / "run2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--refine-against", str(out1 / "traceability.json"))
        artifact = json.loads((out2 / "traceability.json").read_text(encoding="utf-8"))
        assert artifact["revision"]["number"] == 2
        assert artifact["revision"]["parent_revision"] == 1
        assert artifact["revision"]["change_reason"]

    def test_weakening_without_rationale_fails_closed(self, tmp_path, capsys):
        md, spec, overlay, out1 = self._first_run(tmp_path, [
            {"requirement_id": "REQ-001", "linked_clauses": [
                {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0"},
                {"atom": "transfer", "clause_type": "ensures", "clause_text": "result >= 0"}]},
        ])
        overlay2 = _write(tmp_path, "ov2.json", json.dumps([
            {"requirement_id": "REQ-001", "linked_clauses": [
                {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0"}]},
        ]))
        out2 = tmp_path / "run2"
        with pytest.raises(SystemExit) as exc:
            _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay2),
                 "--refine-against", str(out1 / "traceability.json"))
        assert exc.value.code == 1
        assert "silent clause weakening" in capsys.readouterr().err
        assert not (out2 / "refinement-review.json").exists()
        assert not (out2 / "traceability.json").exists()

    def test_rationales_without_refine_against_rejected(self, tmp_path):
        md, spec, overlay, _ = self._first_run(tmp_path, OVERLAY)
        rationales = _write(tmp_path, "rat.json", json.dumps({}))
        with pytest.raises(SystemExit) as exc:
            _run(md, tmp_path / "out", "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
                 "--refine-rationales", str(rationales))
        assert exc.value.code == 1

    def test_no_refinement_option_means_no_refinement_file(self, tmp_path):
        md, spec, overlay, out1 = self._first_run(tmp_path, OVERLAY)
        assert not (out1 / "refinement-review.json").exists()

    def test_explicit_approvals_only_path_to_human_reviewed(self, tmp_path):
        md, spec, overlay, out1 = self._first_run(tmp_path, OVERLAY)
        approvals = _write(tmp_path, "appr.json", json.dumps({
            "REQ-001": {"state": "human_reviewed", "actor": "alice@example.com"}}))
        out2 = tmp_path / "run2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--refine-against", str(out1 / "traceability.json"), "--refine-approvals", str(approvals))
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        entry = next(r for r in refinement["refinements"] if r["requirement_id"] == "REQ-001")
        assert entry["approval"]["state"] == "human_reviewed"
        others = [r for r in refinement["refinements"] if r["requirement_id"] != "REQ-001"]
        assert all(r["approval"]["state"] == "unreviewed" for r in others)


class TestValidationWiring:
    """#1512: discover-spec --validate-spec composes spec-validation as report-only evidence."""

    def test_validation_absent_by_default(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(overlay))
        assert not (out / "spec-validation.json").exists()

    def test_validation_artifact_emitted_with_requirement_rollup(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--validate-spec", "--no-solver")
        validation = json.loads((out / "spec-validation.json").read_text(encoding="utf-8"))
        assert validation["schema"] == "mumei-agent.spec-validation/v1"
        assert validation["spec_source"]["extraction_provenance"] == "deterministic"
        assert validation["adequacy"]["status"] == "not_checkable"
        assert validation["requirements_summary"]["total"] == 3
        req1 = next(r for r in validation["requirements"] if r["requirement_id"] == "REQ-001")
        assert req1["linked_atoms"] == ["transfer"]
        atom = validation["atoms"][0]
        assert atom["traceability"]["status"] == "linked"
        assert "REQ-001" in atom["traceability"]["requirement_ids"]

    def test_validation_no_solver_is_explicit_not_checkable(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver")
        validation = json.loads((out / "spec-validation.json").read_text(encoding="utf-8"))
        checks = validation["atoms"][0]["checks"]
        assert checks["precondition_satisfiability"]["status"] == "not_checkable"
        assert "solver checks disabled" in checks["precondition_satisfiability"]["findings"][0]
        assert checks["postcondition_vacuity"]["status"] == "not_checkable"

    def test_invalid_spec_is_visible_but_not_pipeline_rejection(self, tmp_path):
        md = _write(tmp_path, "requirements.md", FIXTURE_MD)
        bad_spec = dict(FIXTURE_SPEC)
        bad_spec["atoms"] = [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]
        spec = _write(tmp_path, "spec.json", json.dumps(bad_spec))
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver")
        validation = json.loads((out / "spec-validation.json").read_text(encoding="utf-8"))
        assert validation["atoms"][0]["status"] == "invalid"
        assert validation["adequacy"]["status"] == "not_checkable"
        # Discovery publishes report-only evidence; semantic invalidity is not approval,
        # rejection, or silent pipeline failure in this additive slice.

    def test_scalar_clause_strings_are_single_clauses_not_characters(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver")
        validation = json.loads((out / "spec-validation.json").read_text(encoding="utf-8"))
        findings = validation["atoms"][0]["checks"]["disconnected_clauses"]["findings"]
        assert not any(len(f) <= 20 and "ensures clause references" in f for f in findings)

    def test_scalar_clause_string_renders_as_one_clause(self):
        from agent.spec_validation import validate_extracted_atoms
        artifact = validate_extracted_atoms(
            [{"name": "f", "params": ["x: i64"], "requires": "x > 0", "ensures": "result >= 0"}],
            extraction_provenance="deterministic",
            source_description="fixture",
            solver=False,
        )
        checks = artifact["atoms"][0]["checks"]
        duplicate_findings = checks["duplicate_clauses"]["findings"]
        assert not any(len(finding) <= 3 for finding in duplicate_findings)

    def test_structural_validator_handles_non_object_spec_source(self):
        from agent.spec_validation import validate_spec_validation_artifact
        artifact = {
            "schema": "mumei-agent.spec-validation/v1",
            "spec_source": "not-an-object",
            "atoms": [],
            "adequacy": {"status": "not_checkable"},
            "extraction_limitations": [],
            "summary": {"atoms": 0},
        }
        problems = validate_spec_validation_artifact(artifact)
        assert any("spec_source" in problem for problem in problems)

    def test_validation_refinement_composition(self, tmp_path, deterministic_inputs):
        md, spec, overlay, out1 = TestRefinementWiring()._first_run(tmp_path, OVERLAY)
        out2 = tmp_path / "run2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--refine-against", str(out1 / "traceability.json"),
             "--validate-spec", "--no-solver")
        assert (out2 / "spec-validation.json").exists()
        assert (out2 / "refinement-review.json").exists()
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        assert refinement["validation_transitions"]["status"] == "not_established"

    def test_validation_refinement_transition_comparison_end_to_end(self, tmp_path):
        md = _write(tmp_path, "requirements.md", FIXTURE_MD)
        spec = _write(tmp_path, "spec.json", json.dumps(FIXTURE_SPEC))
        overlay = _write(tmp_path, "overlay.json", json.dumps(OVERLAY))
        out1 = tmp_path / "run1"
        _run(md, out1, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--validate-spec", "--no-solver")
        out2 = tmp_path / "run2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--refine-against", str(out1 / "traceability.json"),
             "--validate-spec", "--no-solver")
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        validation = refinement["validation_transitions"]
        assert validation["status"] == "established"
        transfer = next(t for t in validation["atom_transitions"] if t["atom"] == "transfer")
        assert transfer["before_status"] == transfer["after_status"]
        assert "approval" not in transfer

    def test_llm_extraction_provenance_is_conservative(self, tmp_path, monkeypatch):
        md = _write(tmp_path, "requirements.md", FIXTURE_MD)

        def fake_extract_main(args):
            Path(args.output).write_text(json.dumps(FIXTURE_SPEC), encoding="utf-8")

        import agent.extract_spec
        monkeypatch.setattr(agent.extract_spec, "main", fake_extract_main)
        out = tmp_path / "out"
        _run(md, out, "--validate-spec", "--no-solver")
        validation = json.loads((out / "spec-validation.json").read_text(encoding="utf-8"))
        assert validation["spec_source"]["extraction_provenance"] == "llm"
        assert any(entry["kind"] == "extraction_gap" for entry in validation["extraction_limitations"])

    def test_malformed_atoms_fail_closed_without_partial_outputs(self, tmp_path, deterministic_inputs):
        md, _, overlay = deterministic_inputs
        bad_spec = _write(tmp_path, "bad.json", json.dumps({"atoms": ["not-an-object"]}))
        out = tmp_path / "out"
        with pytest.raises(SystemExit) as exc:
            _run(md, out, "--spec-file", str(bad_spec), "--reviewed-requirements", str(overlay),
                 "--validate-spec", "--no-solver")
        assert exc.value.code == 1
        assert not (out / "traceability.json").exists()
        assert not (out / "spec-validation.json").exists()


    def test_malformed_atom_fields_are_invalid_evidence_not_crash(self, tmp_path, deterministic_inputs):
        md, _, _overlay = deterministic_inputs
        bad_spec = _write(tmp_path, "bad-fields.json", json.dumps({
            "atoms": [{"name": "transfer", "params": 1, "requires": [1], "ensures": "result >= 0"}]
        }))
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(bad_spec),
             "--validate-spec", "--no-solver")
        validation = json.loads((out / "spec-validation.json").read_text(encoding="utf-8"))
        assert validation["atoms"][0]["status"] == "invalid"
        assert validation["atoms"][0]["checks"]["input_shape"]["status"] == "invalid"

    def test_no_solver_requires_validate_spec(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        with pytest.raises(SystemExit) as exc:
            _run(md, tmp_path / "out", "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
                 "--no-solver")
        assert exc.value.code == 1

    def test_spec_validation_structural_validator_fail_closed(self):
        from agent.spec_validation import validate_spec_validation_artifact
        artifact = {
            "schema": "mumei-agent.spec-validation/v1",
            "spec_source": {"path": "x", "kind": "extraction", "extraction_provenance": "deterministic"},
            "atoms": [{"atom": "a", "status": "valid", "traceability": {"status": "not_linked"}, "checks": {"c": {}}}],
            "adequacy": {"status": "valid"},
            "extraction_limitations": [],
            "summary": {"atoms": 1},
        }
        assert any("adequacy" in problem for problem in validate_spec_validation_artifact(artifact))
        artifact["adequacy"] = {"status": "not_checkable"}
        assert validate_spec_validation_artifact(artifact, expect_requirements=True)


class TestClassifyFailuresWiring:
    """#1525: discover-spec --classify-failures wires failure classification as
    report-only, digest-bound evidence — never a gate, oracle, or approval."""

    def test_classification_absent_by_default(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver")
        assert not (out / "failure-classification.json").exists()

    def test_requires_validate_spec(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        with pytest.raises(SystemExit) as exc:
            _run(md, out, "--spec-file", str(spec), "--classify-failures")
        assert exc.value.code == 1

    def test_verification_input_requires_classify_failures(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        verify = _write(tmp_path, "verify.json", json.dumps({"status": "failed"}))
        with pytest.raises(SystemExit) as exc:
            _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver",
                 "--verification-input", str(verify))
        assert exc.value.code == 1

    def test_classification_emitted_and_structurally_valid(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures")
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        assert artifact["schema"] == "mumei-agent.failure-classification/v1"
        from agent.failure_classification import validate_classification_artifact
        assert validate_classification_artifact(artifact) == []
        assert len(artifact["classifications"]) == 1
        assert artifact["classifications"][0]["atom"] == "transfer"

    def test_inputs_digest_bound_to_emitted_validation(self, tmp_path, deterministic_inputs):
        import hashlib
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures")
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        validation_bytes = (out / "spec-validation.json").read_bytes()
        assert artifact["inputs"]["validation"]["sha256"] == hashlib.sha256(validation_bytes).hexdigest()

    def test_no_solver_yields_not_established_never_spec_defect(self, tmp_path, deterministic_inputs):
        # Even a deterministic contradiction hint (requires: false) must not
        # produce specification_defect_candidate without solver evidence —
        # checkability absence dominates honestly.
        md, spec, overlay = deterministic_inputs
        bad_spec = dict(FIXTURE_SPEC)
        bad_spec["atoms"] = [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]
        spec = _write(tmp_path, "badspec.json", json.dumps(bad_spec))
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures")
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        entry = artifact["classifications"][0]
        assert entry["category"] == "not_established"
        assert entry["category"] != "specification_defect_candidate"

    def test_missing_verification_input_fails_before_publish(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        with pytest.raises(SystemExit) as exc:
            _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures",
                 "--verification-input", str(tmp_path / "nonexistent.json"))
        assert exc.value.code == 1
        # fail-closed publish: partial misleading artifacts are never left behind
        assert not (out / "failure-classification.json").exists()
        assert not (out / "spec-validation.json").exists()

    def test_no_approval_fields_or_overclaim_vocabulary(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures")
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        assert "approval" not in artifact
        assert "approved" not in artifact
        for entry in artifact["classifications"]:
            assert "approval" not in entry
            assert "not approval" in entry["boundary"] or "not approval" in artifact["boundary"]

    def test_inputs_not_mutated(self, tmp_path, deterministic_inputs):
        import hashlib
        md, spec, overlay = deterministic_inputs
        verify = _write(tmp_path, "verify.json", json.dumps({"status": "failed", "diagnostics": []}))
        verify_digest_before = hashlib.sha256(verify.read_bytes()).hexdigest()
        spec_digest_before = hashlib.sha256(spec.read_bytes()).hexdigest()
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures",
             "--verification-input", str(verify))
        assert hashlib.sha256(verify.read_bytes()).hexdigest() == verify_digest_before
        assert hashlib.sha256(spec.read_bytes()).hexdigest() == spec_digest_before

    def test_counterexample_evidence_flows_into_classification(self, tmp_path, deterministic_inputs):
        # no-solver validation means spec-internal evidence is incomplete, so a
        # counterexample can at most yield inconclusive — never a candidate.
        md, spec, overlay = deterministic_inputs
        verify = _write(tmp_path, "verify.json", json.dumps({
            "status": "failed",
            "diagnostics": [{"atom": "transfer", "code": "failed", "message": "Verification Error: Postcondition not satisfied. Counter-example: amount = 1"}],
        }))
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures",
             "--verification-input", str(verify))
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        assert artifact["classifications"][0]["category"] in ("inconclusive", "not_established")
        assert artifact["inputs"]["verification"]["sha256"]

    def test_malformed_verification_input_does_not_crash_or_fabricate(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        verify = _write(tmp_path, "verify.json", "{not json")
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures",
             "--verification-input", str(verify))
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        assert artifact["classifications"][0]["category"] in ("inconclusive", "not_established")

    def test_refinement_chain_coexists_with_classification(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out1 = tmp_path / "out1"
        _run(md, out1, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--validate-spec", "--no-solver")
        out2 = tmp_path / "out2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--validate-spec", "--no-solver", "--classify-failures",
             "--refine-against", str(out1 / "traceability.json"))
        assert (out2 / "refinement-review.json").exists()
        assert (out2 / "failure-classification.json").exists()
        # unrelated refinement artifact content is not invalidated by classification
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        assert refinement["schema"] == "mumei-agent.spec-refinement-review/v1"

    def test_classification_failure_does_not_rewrite_prior_artifacts(self, tmp_path, deterministic_inputs):
        import hashlib
        md, spec, overlay = deterministic_inputs
        out1 = tmp_path / "out1"
        _run(md, out1, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--validate-spec", "--no-solver")
        prior_digest = hashlib.sha256((out1 / "traceability.json").read_bytes()).hexdigest()
        out2 = tmp_path / "out2"
        _run(md, out2, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--validate-spec", "--no-solver", "--classify-failures",
             "--refine-against", str(out1 / "traceability.json"))
        assert hashlib.sha256((out1 / "traceability.json").read_bytes()).hexdigest() == prior_digest

    def test_digest_binding_changes_when_input_changes(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out1 = tmp_path / "out1"
        _run(md, out1, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures")
        a1 = json.loads((out1 / "failure-classification.json").read_text(encoding="utf-8"))
        changed_spec = dict(FIXTURE_SPEC)
        changed_spec["atoms"] = [{"name": "transfer_v2", "requires": "amount > 1", "ensures": "result >= 0", "effects": []}]
        spec2 = _write(tmp_path, "spec2.json", json.dumps(changed_spec))
        out2 = tmp_path / "out2"
        _run(md, out2, "--spec-file", str(spec2), "--validate-spec", "--no-solver", "--classify-failures")
        a2 = json.loads((out2 / "failure-classification.json").read_text(encoding="utf-8"))
        assert a1["inputs"]["validation"]["sha256"] != a2["inputs"]["validation"]["sha256"]


def _path_accessible(path: Path) -> bool:
    """exists() that fails closed: an unreadable parent or permission error
    means the binary is not available, never a collection-time crash."""
    try:
        return path.exists()
    except OSError:
        return False


def _solver_binary() -> str | None:
    """Resolve a usable solver binary the pipeline will actually pick up."""
    env = os.environ.get("MUMEI_BIN")
    if env and _path_accessible(Path(env)):
        return env
    candidate = Path("/home/ubuntu/repos/mumei/target/debug/mumei")
    if _path_accessible(candidate):
        return str(candidate)
    return None


class TestSolverBinaryResolution:
    """Access-inaccessible paths are not-available, never collection errors."""

    def test_permission_error_in_path_fails_closed(self, tmp_path, monkeypatch):
        import os as _os
        blocked = tmp_path / "blocked"
        blocked.mkdir()
        target = blocked / "mumei"
        monkeypatch.setattr(Path, "exists", lambda self: (_ for _ in ()).throw(PermissionError(13, "Permission denied")) if str(self).startswith(str(blocked)) else _os.path.exists(str(self)))
        assert _path_accessible(target) is False
        monkeypatch.setenv("MUMEI_BIN", str(target))
        # resolution must not raise and must fall through / return None
        result = _solver_binary()
        assert result is None or result != str(target)

    def test_nonexistent_env_path_not_returned(self, monkeypatch):
        monkeypatch.setenv("MUMEI_BIN", "/nonexistent/definitely-not-here/mumei")
        result = _solver_binary()
        assert result != "/nonexistent/definitely-not-here/mumei"


@pytest.mark.skipif(_solver_binary() is None, reason="solver-backed classification tests need the mumei binary")
class TestClassifyFailuresSolverBacked:
    """Solver-backed category evidence: candidates only with machine-checkable references."""

    @pytest.fixture(autouse=True)
    def _set_mumei_bin(self, monkeypatch):
        monkeypatch.setenv("MUMEI_BIN", _solver_binary())

    def _solver_spec(self, tmp_path, requires: str, ensures: str = "result >= 0") -> Path:
        spec = dict(FIXTURE_SPEC)
        spec["atoms"] = [{"name": "transfer", "params": ["amount: i64"], "requires": requires, "ensures": ensures, "effects": []}]
        return _write(tmp_path, "solver-spec.json", json.dumps(spec))

    def test_contradiction_classifies_specification_defect_candidate(self, tmp_path):
        md = _write(tmp_path, "requirements.md", FIXTURE_MD)
        spec = self._solver_spec(tmp_path, "amount > 0 && amount < 0")
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--classify-failures")
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        entry = artifact["classifications"][0]
        assert entry["category"] == "specification_defect_candidate"
        assert any(r["kind"] == "validation_contradiction" for r in entry["evidence_refs"])

    def test_counterexample_with_valid_spec_is_bounded_candidate(self, tmp_path):
        # Note: with stub-body rendering, solver-all-valid is only reachable when
        # the spec pins behavior the constant stub satisfies — the candidate path
        # is deliberately hard to reach, and inconclusive dominates for real
        # contracts (measurement-consistent, see #1517). ensures result == 0 is
        # the minimal spec shape that is both satisfied and non-vacuous here.
        md = _write(tmp_path, "requirements.md", FIXTURE_MD)
        spec = self._solver_spec(tmp_path, "amount > 0", ensures="result == 0")
        verify = _write(tmp_path, "verify.json", json.dumps({
            "status": "failed",
            "diagnostics": [{"atom": "transfer", "code": "failed", "message": "Verification Error: Postcondition not satisfied. Counter-example: amount = 1"}],
        }))
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--classify-failures",
             "--verification-input", str(verify))
        artifact = json.loads((out / "failure-classification.json").read_text(encoding="utf-8"))
        entry = artifact["classifications"][0]
        assert entry["category"] == "implementation_defect_candidate"
        assert "does not by itself prove" in entry["rationale"]


class TestRefinementClassificationLinkage:
    """#1528: refinement-review carries additive digest/path linkage to the
    failure-classification artifact when present."""

    def _two_revisions(self, tmp_path, deterministic_inputs, classify: bool = True):
        md, spec, overlay = deterministic_inputs
        out1 = tmp_path / "out1"
        args1 = ["--spec-file", str(spec), "--reviewed-requirements", str(overlay),
                 "--validate-spec", "--no-solver"]
        if classify:
            args1.append("--classify-failures")
        _run(md, out1, *args1)
        out2 = tmp_path / "out2"
        args2 = list(args1) + ["--refine-against", str(out1 / "traceability.json")]
        _run(md, out2, *args2)
        return out1, out2

    def test_linkage_present_and_digest_bound(self, tmp_path, deterministic_inputs):
        import hashlib
        out1, out2 = self._two_revisions(tmp_path, deterministic_inputs)
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        linkage = refinement["failure_classification_evidence"]
        assert linkage["after"]["status"] == "linked"
        expected = hashlib.sha256((out2 / "failure-classification.json").read_bytes()).hexdigest()
        assert linkage["after"]["sha256"] == expected
        assert linkage["before"]["status"] == "linked"
        expected_before = hashlib.sha256((out1 / "failure-classification.json").read_bytes()).hexdigest()
        assert linkage["before"]["sha256"] == expected_before
        assert "never implies approval" in linkage["trust_boundary"]

    def test_linkage_absent_classification_is_not_established_not_invalid(self, tmp_path, deterministic_inputs):
        out1, out2 = self._two_revisions(tmp_path, deterministic_inputs, classify=False)
        refinement = json.loads((out2 / "refinement-review.json").read_text(encoding="utf-8"))
        linkage = refinement["failure_classification_evidence"]
        assert linkage["before"]["status"] == "not_established"
        assert linkage["after"]["status"] == "not_established"
        # refinement artifact itself stays structurally valid
        from agent.spec_refinement_review import validate_refinement_artifact
        problems = validate_refinement_artifact(refinement)
        assert not any("failure_classification" in p for p in problems)
        assert refinement["schema"] == "mumei-agent.spec-refinement-review/v1"

    def test_no_linkage_when_no_refinement(self, tmp_path, deterministic_inputs):
        md, spec, overlay = deterministic_inputs
        out = tmp_path / "out"
        _run(md, out, "--spec-file", str(spec), "--validate-spec", "--no-solver", "--classify-failures")
        assert not (out / "refinement-review.json").exists()

    def test_malformed_sibling_classification_degrades_only_linkage(self, tmp_path, deterministic_inputs):
        out1, _ = self._two_revisions(tmp_path, deterministic_inputs)
        # corrupt the prior revision's classification artifact, rerun refinement
        (out1 / "failure-classification.json").write_text("{corrupted")
        md, spec, overlay = deterministic_inputs
        out3 = tmp_path / "out3"
        _run(md, out3, "--spec-file", str(spec), "--reviewed-requirements", str(overlay),
             "--validate-spec", "--no-solver", "--classify-failures",
             "--refine-against", str(out1 / "traceability.json"))
        refinement = json.loads((out3 / "refinement-review.json").read_text(encoding="utf-8"))
        linkage = refinement["failure_classification_evidence"]
        assert linkage["before"]["status"] == "not_established"
        assert "malformed" in linkage["before"]["reason"]
        assert linkage["after"]["status"] == "linked"
        # unrelated refinement evidence unaffected
        assert refinement["refinements"]

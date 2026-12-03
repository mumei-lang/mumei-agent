"""Tests for the specification refinement review artifact (mumei-agent.spec-refinement-review/v1)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from agent.spec_validation import INTERPRETATION_CEILING
from agent.spec_refinement_review import (
    SCHEMA_VERSION,
    RefinementError,
    diff_traceability_revisions,
    validate_refinement_artifact,
)

CREATED = "2026-12-03T00:00:00Z"


def trace_entry(rid, status, links=()):
    return {
        "requirement_id": rid,
        "status": status,
        "linked_clauses": [dict(link) for link in links],
        "source": "src",
        "extracted_text": "text",
        "evidence_paths": [],
        "approval": {"state": "unreviewed"},
    }


def artifact(entries, revision=1):
    return {
        "schema": "mumei-agent.requirement-traceability/v1",
        "revision": {"number": revision, "created_at": CREATED},
        "requirements": entries,
    }


LINK = {"atom": "transfer", "clause_type": "requires", "clause_text": "amount > 0"}
LINK2 = {"atom": "transfer", "clause_type": "ensures", "clause_text": "result >= 0"}


@pytest.fixture
def before_after():
    before = artifact([
        trace_entry("REQ-001", "formalized", [LINK, LINK2]),
        trace_entry("REQ-002", "unformalized"),
        trace_entry("REQ-003", "needs_review"),
    ], revision=1)
    after = artifact([
        trace_entry("REQ-001", "formalized", [LINK]),  # weakened: one link removed
        # REQ-002 dropped
        trace_entry("REQ-003", "needs_review"),  # unchanged
        trace_entry("REQ-004", "unformalized"),  # added
    ], revision=2)
    return before, after


def diff(before, after, **kwargs):
    return diff_traceability_revisions(before, after, created_at=CREATED, **kwargs)


class TestDiff:
    def test_change_types_derived(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "scope narrowed", "REQ-002": "out of scope"})
        types = {r["requirement_id"]: r["change_type"] for r in art["refinements"]}
        assert types == {"REQ-001": "modified", "REQ-002": "dropped", "REQ-003": "unchanged", "REQ-004": "added"}

    def test_weakening_detected_on_link_removal(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        entry = next(r for r in art["refinements"] if r["requirement_id"] == "REQ-001")
        assert entry["weakening"] is True
        directions = {(i["clause_type"], i["direction"]) for i in entry["impacted_clauses"]}
        assert ("ensures", "removed") in directions

    def test_weakening_on_formalized_status_loss(self):
        before = artifact([trace_entry("REQ-001", "formalized", [LINK])])
        after = artifact([trace_entry("REQ-001", "unformalized")], revision=2)
        art = diff(before, after, rationales={"REQ-001": "r"})
        assert art["refinements"][0]["weakening"] is True

    def test_weakening_on_clause_text_change(self):
        before = artifact([trace_entry("REQ-001", "formalized", [LINK])])
        weaker = dict(LINK, clause_text="amount > -100")
        after = artifact([trace_entry("REQ-001", "formalized", [weaker])], revision=2)
        art = diff(before, after, rationales={"REQ-001": "r"})
        assert art["refinements"][0]["weakening"] is True

    def test_strengthening_is_not_weakening(self):
        before = artifact([trace_entry("REQ-001", "formalized", [LINK])])
        after = artifact([trace_entry("REQ-001", "formalized", [LINK, LINK2])], revision=2)
        art = diff(before, after)
        assert "weakening" not in art["refinements"][0]

    def test_default_approval_is_unreviewed_never_approved(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        assert all(r["approval"]["state"] == "unreviewed" for r in art["refinements"])

    def test_reviewer_inputs_applied(self, before_after):
        before, after = before_after
        art = diff(
            before, after,
            rationales={"REQ-001": "narrowed", "REQ-002": "dropped"},
            approvals={"REQ-001": {"state": "human_reviewed", "actor": "alice@example.com"}},
            evidence_refs={"REQ-001": ["evidence/x.json"]},
        )
        entry = next(r for r in art["refinements"] if r["requirement_id"] == "REQ-001")
        assert entry["approval"] == {"state": "human_reviewed", "actor": "alice@example.com"}
        assert entry["evidence_refs"] == ["evidence/x.json"]

    def test_revision_metadata_carried(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        assert art["base_revision"] == 1
        assert art["target_revision"] == 2
        assert art["schema"] == SCHEMA_VERSION

    def test_unknown_reviewer_input_ids_rejected(self, before_after):
        before, after = before_after
        with pytest.raises(RefinementError, match="unknown requirement ids"):
            diff(before, after, rationales={"REQ-999": "typo"})


class TestValidationNegativeControls:
    def test_valid_diff_validates_clean(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        assert validate_refinement_artifact(art, before, after) == []

    def test_silent_dropping_not_representable(self, before_after):
        """A refinement artifact missing the dropped REQ-002 entry is invalid."""
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        art["refinements"] = [r for r in art["refinements"] if r["requirement_id"] != "REQ-002"]
        problems = validate_refinement_artifact(art, before, after)
        assert any("silent dropping" in p for p in problems)

    def test_dropped_without_rationale_invalid(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        victim = next(r for r in art["refinements"] if r["change_type"] == "dropped")
        del victim["rationale"]
        assert any("silent dropping" in p for p in validate_refinement_artifact(art, before, after))

    def test_weakening_without_rationale_invalid(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        victim = next(r for r in art["refinements"] if r.get("weakening"))
        del victim["rationale"]
        assert any("silent clause weakening" in p for p in validate_refinement_artifact(art, before, after))

    def test_linkage_typo_in_snapshot_invalid(self, before_after):
        """Reviewer-overlay typo: a snapshot claim that does not match the actual artifacts."""
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        victim = next(r for r in art["refinements"] if r["requirement_id"] == "REQ-001")
        victim["after"]["linked_clauses"][0]["clause_text"] = "amount > 999"  # typo'd link
        assert any("inconsistent" in p for p in validate_refinement_artifact(art, before, after))

    def test_unknown_requirement_entries_invalid(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        art["refinements"].append({
            "requirement_id": "REQ-999", "change_type": "added",
            "before": None, "after": {"status": "unformalized", "linked_clauses": []},
            "impacted_clauses": [], "approval": {"state": "unreviewed"},
        })
        assert any("unknown requirement ids" in p for p in validate_refinement_artifact(art, before, after))

    def test_human_reviewed_requires_actor(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        art["refinements"][0]["approval"] = {"state": "human_reviewed"}
        assert any("requires an actor" in p for p in validate_refinement_artifact(art))

    def test_wrong_schema_flagged(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        art["schema"] = "v0"
        assert any("schema" in p for p in validate_refinement_artifact(art))

    def test_structural_only_validation_without_inputs(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        assert validate_refinement_artifact(art) == []


def validation_artifact(atom_rows, provenance="deterministic"):
    atoms = []
    for row in atom_rows:
        name, status = row[0], row[1]
        checks = row[2] if len(row) > 2 else {"precondition_satisfiability": {"status": status, "findings": [], "basis": "solver"}}
        atoms.append({"atom": name, "status": status, "checks": checks, "traceability": {"status": "not_linked"}})
    return {
        "schema": "mumei-agent.spec-validation/v1",
        "spec_source": {"kind": "extraction", "extraction_provenance": provenance},
        "atoms": atoms,
        "adequacy": {"status": "not_checkable"},
        "extraction_limitations": [],
        "summary": {"atoms": len(atoms)},
        "interpretation_ceiling": INTERPRETATION_CEILING,
    }


class TestLegacyValidationArtifactCompat:
    def test_missing_ceiling_transitions_not_established_traceability_unaffected(self, before_after):
        before, after = before_after
        legacy = validation_artifact([("transfer", "valid")])
        del legacy["interpretation_ceiling"]
        art = diff(
            before, after,
            rationales={"REQ-001": "x", "REQ-002": "y"},
            before_validation=legacy,
            after_validation=validation_artifact([("transfer", "valid")]),
        )
        vt = art["validation_transitions"]
        assert vt["status"] == "not_established"
        assert vt["atom_transitions"] == []
        assert "interpretation_ceiling" in vt["reason"]
        # traceability refinement evidence is unaffected by the legacy validation artifact
        assert len(art["refinements"]) >= 3
        assert validate_refinement_artifact(art) == []


class TestValidationTransitions:
    def test_invalid_to_valid_is_contradiction_fixed_but_never_approval(self):
        before = artifact([])
        after = artifact([], revision=2)
        art = diff(
            before, after,
            before_validation=validation_artifact([("transfer", "invalid")]),
            after_validation=validation_artifact([("transfer", "valid")]),
        )
        validation = art["validation_transitions"]
        transition = validation["atom_transitions"][0]
        assert validation["status"] == "established"
        assert "contradiction_fixed" in transition["classifications"]
        assert "approval" not in transition
        assert validate_refinement_artifact(art, before, after) == []

    def test_valid_to_invalid_is_contradiction_introduced(self):
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("transfer", "valid")]),
            after_validation=validation_artifact([("transfer", "invalid")]),
        )
        classes = art["validation_transitions"]["atom_transitions"][0]["classifications"]
        assert "contradiction_introduced" in classes

    def test_warning_introduced_and_resolved(self):
        introduced = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "valid")]),
            after_validation=validation_artifact([("a", "warning")]),
        )["validation_transitions"]["atom_transitions"][0]["classifications"]
        resolved = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "warning")]),
            after_validation=validation_artifact([("a", "valid")]),
        )["validation_transitions"]["atom_transitions"][0]["classifications"]
        assert "warning_introduced" in introduced
        assert "warning_resolved" in resolved

    def test_evidence_loss_is_not_improvement(self):
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "valid")]),
            after_validation=validation_artifact([("a", "unknown")]),
        )
        classes = art["validation_transitions"]["atom_transitions"][0]["classifications"]
        assert "checkability_lost" in classes
        assert "unchanged" not in classes

    def test_unknown_to_valid_is_evidence_gain_not_approval(self):
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "unknown")]),
            after_validation=validation_artifact([("a", "valid")]),
        )
        transition = art["validation_transitions"]["atom_transitions"][0]
        assert "checkability_gained" in transition["classifications"]
        assert "approval" not in transition

    def test_not_checkable_to_valid_check_transition_visible(self):
        before_checks = {"precondition_satisfiability": {"status": "not_checkable", "findings": [], "basis": "solver"}}
        after_checks = {"precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"}}
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "unknown", before_checks)]),
            after_validation=validation_artifact([("a", "valid", after_checks)]),
        )
        transition = art["validation_transitions"]["atom_transitions"][0]
        check = transition["check_transitions"][0]
        assert check["check"] == "precondition_satisfiability"
        assert "checkability_gained" in check["classifications"]


    def test_missing_check_in_one_revision_is_evidence_transition_not_malformed(self):
        before_checks = {"precondition_satisfiability": {"status": "unknown", "findings": [], "basis": "solver"}}
        after_checks = {
            "precondition_satisfiability": {"status": "unknown", "findings": [], "basis": "solver"},
            "input_shape": {"status": "invalid", "findings": [], "basis": "deterministic"},
        }
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "unknown", before_checks)]),
            after_validation=validation_artifact([("a", "invalid", after_checks)]),
        )
        transition = art["validation_transitions"]["atom_transitions"][0]
        input_shape = next(c for c in transition["check_transitions"] if c["check"] == "input_shape")
        assert input_shape["before_status"] == "not_established"
        assert input_shape["classifications"] == ["checkability_gained"]


    @pytest.mark.parametrize(("before_status", "after_status", "expected"), [
        ("valid", "valid", "unchanged"),
        ("warning", "warning", "unchanged"),
        ("invalid", "invalid", "unchanged"),
        ("unknown", "unknown", "no_positive_evidence_unchanged"),
        ("not_checkable", "not_checkable", "no_positive_evidence_unchanged"),
        ("unknown", "not_checkable", "status_changed"),
    ])
    def test_status_matrix_unchanged_and_no_positive_evidence(self, before_status, after_status, expected):
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", before_status)]),
            after_validation=validation_artifact([("a", after_status)]),
        )
        assert expected in art["validation_transitions"]["atom_transitions"][0]["classifications"]


    def test_missing_check_unknown_and_not_checkable_are_not_malformed(self):
        before_checks = {}
        after_checks = {
            "precondition_satisfiability": {"status": "unknown", "findings": [], "basis": "solver"},
            "postcondition_vacuity": {"status": "not_checkable", "findings": [], "basis": "solver"},
        }
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "unknown", {"input_shape": {"status": "valid", "findings": [], "basis": "deterministic"}})]),
            after_validation=validation_artifact([("a", "unknown", after_checks)]),
        )
        transitions = {c["check"]: c["classifications"] for c in art["validation_transitions"]["atom_transitions"][0]["check_transitions"]}
        assert transitions["precondition_satisfiability"] == ["checkability_gained"]
        assert transitions["postcondition_vacuity"] == ["status_changed"]
        assert transitions["input_shape"] == ["checkability_lost"]

    def test_malformed_check_status_is_fail_closed_at_check_level(self):
        before_checks = {"precondition_satisfiability": {"status": "unknown", "findings": [], "basis": "solver"}}
        after_checks = {"precondition_satisfiability": {"status": "proved", "findings": [], "basis": "solver"}}
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("a", "unknown", before_checks)]),
            after_validation=validation_artifact([("a", "unknown", after_checks)]),
        )
        check = art["validation_transitions"]["atom_transitions"][0]["check_transitions"][0]
        assert check["classifications"] == ["malformed_check_status"]

    def test_atom_added_and_removed(self):
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([("old", "valid")]),
            after_validation=validation_artifact([("new", "valid")]),
        )
        classes = {t["atom"]: t["classifications"] for t in art["validation_transitions"]["atom_transitions"]}
        assert classes["old"] == ["atom_removed"]
        assert classes["new"] == ["atom_added"]

    def test_missing_validation_is_not_established_and_traceability_remains_valid(self, before_after):
        before, after = before_after
        art = diff(before, after, rationales={"REQ-001": "x", "REQ-002": "y"})
        validation = art["validation_transitions"]
        assert validation["status"] == "not_established"
        assert "not supplied" in validation["reason"]
        assert validate_refinement_artifact(art, before, after) == []

    def test_malformed_validation_is_not_established_not_invalidating(self, before_after):
        before, after = before_after
        art = diff(
            before, after,
            rationales={"REQ-001": "x", "REQ-002": "y"},
            before_validation={"schema": "wrong"},
            after_validation=validation_artifact([]),
        )
        assert art["validation_transitions"]["status"] == "not_established"
        assert validate_refinement_artifact(art, before, after) == []

    def test_extraction_provenance_remains_distinguished(self):
        art = diff(
            artifact([]), artifact([], revision=2),
            before_validation=validation_artifact([], provenance="llm"),
            after_validation=validation_artifact([], provenance="deterministic"),
        )
        validation = art["validation_transitions"]
        assert validation["before_extraction_provenance"] == "llm"
        assert validation["after_extraction_provenance"] == "deterministic"


    def test_inconsistent_validation_summary_is_invalid(self):
        before, after = artifact([]), artifact([], revision=2)
        art = diff(
            before, after,
            before_validation=validation_artifact([("a", "invalid")]),
            after_validation=validation_artifact([("a", "valid")]),
        )
        art["validation_transitions"]["summary"]["total_atoms"] = 99
        assert any("total_atoms inconsistent" in p for p in validate_refinement_artifact(art))



    def test_not_established_validation_cannot_carry_transitions(self):
        before, after = artifact([]), artifact([], revision=2)
        art = diff(before, after)
        art["validation_transitions"]["atom_transitions"] = [{
            "atom": "a", "before_status": "invalid", "after_status": "valid", "classifications": ["contradiction_fixed"],
        }]
        assert any("must not carry atom transitions" in p for p in validate_refinement_artifact(art))

    def test_validation_classification_vocabulary_is_fail_closed(self):
        before, after = artifact([]), artifact([], revision=2)
        art = diff(
            before, after,
            before_validation=validation_artifact([("a", "invalid")]),
            after_validation=validation_artifact([("a", "valid")]),
        )
        art["validation_transitions"]["atom_transitions"][0]["classifications"] = ["proof_of_correctness"]
        assert any("outside pinned vocabulary" in p for p in validate_refinement_artifact(art))

    def test_validation_transition_cannot_launder_approval(self):
        before, after = artifact([]), artifact([], revision=2)
        art = diff(
            before, after,
            before_validation=validation_artifact([("a", "invalid")]),
            after_validation=validation_artifact([("a", "valid")]),
        )
        art["validation_transitions"]["atom_transitions"][0]["approval"] = {"state": "human_reviewed"}
        assert any("must never carry approval" in p for p in validate_refinement_artifact(art))


class TestCli:
    def test_report_only_cli_writes_valid_artifact(self, tmp_path):
        import argparse
        from agent.spec_refinement_review import build_parser, main
        before = artifact([trace_entry("REQ-001", "formalized", [LINK])])
        after = artifact([], revision=2)
        bp = tmp_path / "before.json"
        ap = tmp_path / "after.json"
        bp.write_text(json.dumps(before), encoding="utf-8")
        ap.write_text(json.dumps(after), encoding="utf-8")
        rationales = tmp_path / "r.json"
        rationales.write_text(json.dumps({"REQ-001": "descoped by reviewer"}), encoding="utf-8")
        out = tmp_path / "review.json"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        args = parser.parse_args(["--before", str(bp), "--after", str(ap), "--output", str(out), "--rationales", str(rationales)])
        main(args)
        artifact_out = json.loads(out.read_text(encoding="utf-8"))
        assert artifact_out["schema"] == SCHEMA_VERSION
        assert validate_refinement_artifact(artifact_out, before, after) == []


    def test_cli_compares_optional_validation_artifacts(self, tmp_path):
        import argparse
        from agent.spec_refinement_review import build_parser, main
        before = artifact([])
        after = artifact([], revision=2)
        bp = tmp_path / "before.json"
        ap = tmp_path / "after.json"
        bp.write_text(json.dumps(before), encoding="utf-8")
        ap.write_text(json.dumps(after), encoding="utf-8")
        bv = tmp_path / "before-validation.json"
        av = tmp_path / "after-validation.json"
        bv.write_text(json.dumps(validation_artifact([("a", "invalid")])), encoding="utf-8")
        av.write_text(json.dumps(validation_artifact([("a", "valid")])), encoding="utf-8")
        out = tmp_path / "review.json"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        args = parser.parse_args([
            "--before", str(bp), "--after", str(ap), "--output", str(out),
            "--before-validation", str(bv), "--after-validation", str(av),
        ])
        main(args)
        written = json.loads(out.read_text(encoding="utf-8"))
        transition = written["validation_transitions"]["atom_transitions"][0]
        assert "contradiction_fixed" in transition["classifications"]

    def test_cli_fails_on_dangling_rationale_id(self, tmp_path, capsys):
        import argparse
        from agent.spec_refinement_review import build_parser, main
        bp = tmp_path / "before.json"
        ap = tmp_path / "after.json"
        bp.write_text(json.dumps(artifact([])), encoding="utf-8")
        ap.write_text(json.dumps(artifact([], revision=2)), encoding="utf-8")
        rationales = tmp_path / "r.json"
        rationales.write_text(json.dumps({"REQ-999": "typo"}), encoding="utf-8")
        parser = argparse.ArgumentParser()
        build_parser(parser)
        args = parser.parse_args(["--before", str(bp), "--after", str(ap), "--output", str(tmp_path / "o.json"), "--rationales", str(rationales)])
        with pytest.raises(SystemExit) as exc:
            main(args)
        assert exc.value.code == 1
        assert "unknown requirement ids" in capsys.readouterr().err
        assert not (tmp_path / "o.json").exists()

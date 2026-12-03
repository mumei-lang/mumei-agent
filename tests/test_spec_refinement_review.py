"""Tests for the specification refinement review artifact (mumei-agent.spec-refinement-review/v1)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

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

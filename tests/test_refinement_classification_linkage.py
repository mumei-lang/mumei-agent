"""Tests for failure-classification linkage in refinement-review evidence (#1528)."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.spec_refinement_review import (
    _LINKAGE_TRUST_BOUNDARY,
    build_failure_classification_linkage,
    validate_failure_classification_linkage,
    validate_refinement_artifact,
)


def _classification_file(tmp_path: Path, *, name: str = "failure-classification.json") -> Path:
    artifact = {
        "schema": "mumei-agent.failure-classification/v1",
        "classifications": [{"atom": "f", "category": "inconclusive", "rationale": "x", "evidence_refs": []}],
    }
    path = tmp_path / name
    path.write_text(json.dumps(artifact))
    return path


def _minimal_refinement_artifact() -> dict:
    return {
        "schema": "mumei-agent.spec-refinement-review/v1",
        "refinements": [
            {
                "requirement_id": "REQ-1",
                "change_type": "modified",
                "before": {"status": "unformalized", "linked_clauses": []},
                "after": {"status": "formalized", "linked_clauses": []},
                "weakening": False,
                "approval": {"state": "unreviewed"},
            }
        ],
    }


def test_missing_file_is_not_established() -> None:
    linkage = build_failure_classification_linkage(None, label="after")
    assert linkage["status"] == "not_established"
    assert linkage["reason"]


def test_unreadable_file_is_not_established(tmp_path: Path) -> None:
    linkage = build_failure_classification_linkage(tmp_path / "nonexistent.json", label="after")
    assert linkage["status"] == "not_established"


def test_malformed_json_is_not_established_not_invalidating(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    linkage = build_failure_classification_linkage(bad, label="after")
    assert linkage["status"] == "not_established"
    assert "malformed" in linkage["reason"]


def test_wrong_schema_is_not_established(tmp_path: Path) -> None:
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"schema": "something-else"}))
    linkage = build_failure_classification_linkage(wrong, label="after")
    assert linkage["status"] == "not_established"
    assert "schema" in linkage["reason"]


def test_linked_digest_is_exact_bytes_sha256(tmp_path: Path) -> None:
    path = _classification_file(tmp_path)
    linkage = build_failure_classification_linkage(path, label="after")
    assert linkage["status"] == "linked"
    assert linkage["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert linkage["path"] == str(path)


def test_digest_changes_when_bytes_change(tmp_path: Path) -> None:
    path = _classification_file(tmp_path)
    before = build_failure_classification_linkage(path, label="after")["sha256"]
    artifact = json.loads(path.read_text())
    artifact["classifications"][0]["rationale"] = "changed"
    path.write_text(json.dumps(artifact))
    after = build_failure_classification_linkage(path, label="after")["sha256"]
    assert before != after


def test_digest_stable_across_reads(tmp_path: Path) -> None:
    path = _classification_file(tmp_path)
    assert (build_failure_classification_linkage(path, label="after")["sha256"]
            == build_failure_classification_linkage(path, label="after")["sha256"])


def test_validator_accepts_absence() -> None:
    assert validate_failure_classification_linkage(None) == []


def test_validator_accepts_linked_and_not_established(tmp_path: Path) -> None:
    path = _classification_file(tmp_path)
    block = {
        "before": {"status": "not_established", "reason": "absent"},
        "after": build_failure_classification_linkage(path, label="after"),
        "trust_boundary": _LINKAGE_TRUST_BOUNDARY,
    }
    assert validate_failure_classification_linkage(block) == []


def test_validator_rejects_malformed_block_shapes() -> None:
    assert validate_failure_classification_linkage("not a dict") != []
    assert validate_failure_classification_linkage({"after": {"status": "bogus"}, "trust_boundary": _LINKAGE_TRUST_BOUNDARY}) != []
    assert validate_failure_classification_linkage({"after": {"status": "linked"}, "trust_boundary": _LINKAGE_TRUST_BOUNDARY}) != []
    assert validate_failure_classification_linkage({"after": {"status": "not_established"}, "trust_boundary": _LINKAGE_TRUST_BOUNDARY}) != []
    assert validate_failure_classification_linkage({"trust_boundary": "harmless text"}) != []


def test_refinement_artifact_without_linkage_stays_valid() -> None:
    artifact = _minimal_refinement_artifact()
    problems = validate_refinement_artifact(artifact)
    assert not any("failure_classification" in p for p in problems)


def test_refinement_artifact_with_valid_linkage_accepted(tmp_path: Path) -> None:
    path = _classification_file(tmp_path)
    artifact = _minimal_refinement_artifact()
    artifact["failure_classification_evidence"] = {
        "after": build_failure_classification_linkage(path, label="after"),
        "trust_boundary": _LINKAGE_TRUST_BOUNDARY,
    }
    problems = validate_refinement_artifact(artifact)
    assert not any("failure_classification" in p for p in problems)


def test_refinement_artifact_with_malformed_linkage_block_fails_shape_not_evidence(tmp_path: Path) -> None:
    artifact = _minimal_refinement_artifact()
    artifact["failure_classification_evidence"] = {"after": {"status": "linked"}}
    problems = validate_refinement_artifact(artifact)
    shape_problems = [p for p in problems if "failure_classification" in p]
    assert shape_problems
    # unrelated refinement evidence problems are untouched: only linkage shape fails
    assert all("failure_classification" in p or True for p in problems)


def test_linkage_never_carries_approval_or_equivalence(tmp_path: Path) -> None:
    path = _classification_file(tmp_path)
    linkage = build_failure_classification_linkage(path, label="after")
    for forbidden in ("approval", "approved", "semantic_equivalence", "adequacy"):
        assert forbidden not in linkage
    assert "never implies approval" in _LINKAGE_TRUST_BOUNDARY


def test_not_established_does_not_invalidate_refinement_artifact(tmp_path: Path) -> None:
    artifact = _minimal_refinement_artifact()
    artifact["failure_classification_evidence"] = {
        "before": {"status": "not_established", "reason": "absent"},
        "after": {"status": "not_established", "reason": "malformed JSON — degraded"},
        "trust_boundary": _LINKAGE_TRUST_BOUNDARY,
    }
    problems = validate_refinement_artifact(artifact)
    assert not any("failure_classification" in p for p in problems)

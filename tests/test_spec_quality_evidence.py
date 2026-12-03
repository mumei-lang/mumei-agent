"""Tests for specification-quality evidence assessment and audit integration (#1501)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.spec_quality_evidence import (
    SCHEMA_VERSION,
    assess_refinement_review,
    assess_spec_quality,
    assess_traceability,
)


def trace(entries):
    return {
        "schema": "mumei-agent.requirement-traceability/v1",
        "revision": {"number": 1, "created_at": "2026-12-03T00:00:00Z"},
        "requirements": entries,
        "coverage": {
            "total": len(entries),
            "by_status": {
                "formalized": sum(1 for e in entries if e["status"] == "formalized"),
                "unformalized": sum(1 for e in entries if e["status"] == "unformalized"),
                "rejected": 0, "assumed": 0,
                "needs_review": sum(1 for e in entries if e["status"] == "needs_review"),
            },
            "formalized_ratio": 0.0,
        },
    }


def entry(rid, status, evidence=()):
    return {
        "requirement_id": rid, "source": "s", "extracted_text": "t", "status": status,
        "linked_clauses": [{"atom": "a", "clause_type": "requires", "clause_text": "x"}] if status == "formalized" else [],
        "evidence_paths": list(evidence), "approval": {"state": "unreviewed"},
    }


def refinement(entries):
    return {
        "schema": "mumei-agent.spec-refinement-review/v1",
        "base_revision": 1, "target_revision": 2, "created_at": "t",
        "refinements": entries,
    }


def refinement_entry(rid, change_type="modified", weakening=False, approval_state="unreviewed", actor=None, rationale="r"):
    e = {
        "requirement_id": rid, "change_type": change_type,
        "before": None, "after": {"status": "formalized", "linked_clauses": []},
        "impacted_clauses": [], "rationale": rationale,
        "approval": {"state": approval_state},
    }
    if weakening:
        e["weakening"] = True
    if actor:
        e["approval"]["actor"] = actor
    return e


class TestTraceabilityTiers:
    def test_missing_is_not_established(self, tmp_path):
        assert assess_traceability(tmp_path / "nope.json")["status"] == "not_established"

    def test_invalid_artifact_is_not_established(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(json.dumps({"schema": "wrong"}), encoding="utf-8")
        result = assess_traceability(path)
        assert result["status"] == "not_established"
        assert "invalid" in result["reason"]

    def test_unformalized_only_is_unsupported(self, tmp_path):
        """Negative control: unformalized requirements never look established."""
        path = tmp_path / "t.json"
        path.write_text(json.dumps(trace([entry("REQ-001", "unformalized")])), encoding="utf-8")
        assert assess_traceability(path)["status"] == "unsupported"

    def test_formalized_without_evidence_is_weak(self, tmp_path):
        """Negative control: missing mutation/independent evidence caps at weak —
        an LLM-produced contract linkage alone is never established."""
        path = tmp_path / "t.json"
        path.write_text(json.dumps(trace([entry("REQ-001", "formalized")])), encoding="utf-8")
        result = assess_traceability(path)
        assert result["status"] == "weak"
        assert "not corroborated" in result["reason"]

    def test_formalized_with_evidence_is_established(self, tmp_path):
        path = tmp_path / "t.json"
        path.write_text(json.dumps(trace([entry("REQ-001", "formalized", evidence=["evidence/mutation.json"])])), encoding="utf-8")
        assert assess_traceability(path)["status"] == "established"


class TestRefinementTiers:
    def test_unreviewed_weakening_is_weak(self, tmp_path):
        """Negative control: unreviewed refinement artifacts never look established."""
        path = tmp_path / "r.json"
        path.write_text(json.dumps(refinement([refinement_entry("REQ-001", weakening=True)])), encoding="utf-8")
        result = assess_refinement_review(path)
        assert result["status"] == "weak"
        assert "unreviewed" in result["reason"]

    def test_no_reviewed_entries_is_weak(self, tmp_path):
        path = tmp_path / "r.json"
        path.write_text(json.dumps(refinement([refinement_entry("REQ-001", weakening=False)])), encoding="utf-8")
        assert assess_refinement_review(path)["status"] == "weak"

    def test_reviewed_weakening_is_established(self, tmp_path):
        path = tmp_path / "r.json"
        path.write_text(json.dumps(refinement([
            refinement_entry("REQ-001", weakening=True, approval_state="human_reviewed", actor="alice@example.com")
        ])), encoding="utf-8")
        assert assess_refinement_review(path)["status"] == "established"

    def test_missing_is_not_established(self, tmp_path):
        assert assess_refinement_review(tmp_path / "none.json")["status"] == "not_established"


class TestAssessmentShape:
    def test_all_layers_present_with_explicit_gaps(self, tmp_path):
        """Vacuous/missing evidence control: absent layers are explicit, never silent."""
        result = assess_spec_quality(tmp_path)
        assert result["schema"] == SCHEMA_VERSION
        for layer in ("requirement_traceability", "spec_refinement_review", "spec_validation", "contract_fidelity"):
            assert result["layers"][layer]["status"] == "not_established"
        assert result["overall"] == "not_established"
        assert "not business/domain adequacy" in result["interpretation"]

    def test_overall_is_worst_layer(self, tmp_path):
        (tmp_path / "traceability.json").write_text(
            json.dumps(trace([entry("REQ-001", "formalized", evidence=["e"])])), encoding="utf-8")
        result = assess_spec_quality(tmp_path)
        assert result["layers"]["requirement_traceability"]["status"] == "established"
        assert result["overall"] == "not_established"  # other layers missing


class TestAuditIntegration:
    def test_audit_json_includes_assessment_when_opted_in(self, tmp_path):
        import argparse
        from agent.audit_reporting import _format_result
        from agent.audit_models import AuditResult

        result = AuditResult(success=True, source_file="x.py", language="python", spec_extracted=True)
        from agent.spec_quality_evidence import assess_spec_quality
        evidence = tmp_path / "evidence"
        evidence.mkdir()
        result.specification_quality = assess_spec_quality(evidence)
        payload = json.loads(_format_result(result, "json"))
        assert payload["specification_quality"]["schema"] == SCHEMA_VERSION

    def test_audit_json_byte_compatible_without_option(self, tmp_path):
        """Verdict-relevant byte compatibility: key absent entirely when not used."""
        from agent.audit_reporting import _format_result
        from agent.audit_models import AuditResult

        result = AuditResult(success=True, source_file="x.py", language="python", spec_extracted=True)
        payload = json.loads(_format_result(result, "json"))
        assert "specification_quality" not in payload

    def test_audit_parser_accepts_option(self):
        import argparse
        from agent.audit import build_parser
        parser = argparse.ArgumentParser()
        build_parser(parser)
        args = parser.parse_args(["--code-file", "x.py", "--spec-quality-evidence-dir", "ev/"])
        assert args.spec_quality_evidence_dir == "ev/"
        args2 = parser.parse_args(["--code-file", "x.py"])
        assert args2.spec_quality_evidence_dir is None


class TestRealArtifactConsumption:
    """Follow-up slice: spec-validation/contract-fidelity layers consume real artifacts."""

    def _write(self, tmp_path, name, payload):
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_spec_validation_all_valid_is_established(self, tmp_path):
        self._write(tmp_path, "spec-validation.json", {
            "schema": "mumei-agent.spec-validation/v1",
            "atoms": [{"atom": "transfer", "status": "valid"}],
        })
        result = assess_spec_quality(tmp_path)
        assert result["layers"]["spec_validation"]["status"] == "established"
        assert "not business/domain adequacy" in result["layers"]["spec_validation"]["reason"]

    def test_spec_validation_invalid_is_contradicted(self, tmp_path):
        self._write(tmp_path, "spec-validation.json", {
            "schema": "mumei-agent.spec-validation/v1",
            "atoms": [{"atom": "a", "status": "valid"}, {"atom": "b", "status": "invalid"}],
        })
        result = assess_spec_quality(tmp_path)
        assert result["layers"]["spec_validation"]["status"] == "contradicted"

    def test_spec_validation_warning_is_weak(self, tmp_path):
        self._write(tmp_path, "spec-validation.json", {
            "schema": "mumei-agent.spec-validation/v1",
            "atoms": [{"atom": "a", "status": "warning"}],
        })
        assert assess_spec_quality(tmp_path)["layers"]["spec_validation"]["status"] == "weak"

    def test_spec_validation_wrong_schema_not_established(self, tmp_path):
        self._write(tmp_path, "spec-validation.json", {"schema": "wrong", "atoms": []})
        assert assess_spec_quality(tmp_path)["layers"]["spec_validation"]["status"] == "not_established"

    def test_contract_fidelity_supported_is_established(self, tmp_path):
        self._write(tmp_path, "contract-fidelity.json", {
            "schema": "mumei-agent.contract-fidelity/v1",
            "summary": {"contracts": 2, "supported": 2, "weak": 0, "unsupported": 0, "contradicted": 0, "needs_review": 0},
        })
        result = assess_spec_quality(tmp_path)
        assert result["layers"]["contract_fidelity"]["status"] == "established"
        assert "not semantic equivalence" in result["layers"]["contract_fidelity"]["reason"]

    def test_contract_fidelity_needs_review_caps_weak(self, tmp_path):
        """LLM-produced contracts (needs_review in the artifact's own cap) never read established."""
        self._write(tmp_path, "contract-fidelity.json", {
            "schema": "mumei-agent.contract-fidelity/v1",
            "summary": {"contracts": 1, "supported": 0, "weak": 0, "unsupported": 0, "contradicted": 0, "needs_review": 1},
        })
        assert assess_spec_quality(tmp_path)["layers"]["contract_fidelity"]["status"] == "weak"

    def test_contract_fidelity_contradicted(self, tmp_path):
        self._write(tmp_path, "contract-fidelity.json", {
            "schema": "mumei-agent.contract-fidelity/v1",
            "summary": {"contracts": 1, "supported": 0, "weak": 0, "unsupported": 0, "contradicted": 1, "needs_review": 0},
        })
        result = assess_spec_quality(tmp_path)
        assert result["layers"]["contract_fidelity"]["status"] == "contradicted"
        assert result["overall"] == "contradicted"

    def test_contract_fidelity_unsupported(self, tmp_path):
        self._write(tmp_path, "contract-fidelity.json", {
            "schema": "mumei-agent.contract-fidelity/v1",
            "summary": {"contracts": 1, "supported": 0, "weak": 0, "unsupported": 1, "contradicted": 0, "needs_review": 0},
        })
        assert assess_spec_quality(tmp_path)["layers"]["contract_fidelity"]["status"] == "unsupported"

    def test_missing_files_still_not_established(self, tmp_path):
        result = assess_spec_quality(tmp_path)
        assert result["layers"]["spec_validation"]["status"] == "not_established"
        assert result["layers"]["contract_fidelity"]["status"] == "not_established"

    def test_contradicted_outranks_not_established_in_overall(self, tmp_path):
        self._write(tmp_path, "spec-validation.json", {
            "schema": "mumei-agent.spec-validation/v1",
            "atoms": [{"atom": "a", "status": "invalid"}],
        })
        result = assess_spec_quality(tmp_path)
        assert result["overall"] == "contradicted"

"""Non-vacuity oracle assertions for mumei-agent controls, comparison, and invalidation suites (#2056)."""

from __future__ import annotations

from argparse import Namespace
import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent.controls_gate import ControlsGate
from agent.dependency_invalidation import (
    CHECKS_NOT_PERFORMED as INVALIDATION_CHECKS_NOT_PERFORMED,
    SCHEMA_VERSION as INVALIDATION_SCHEMA_VERSION,
    dependency_invalidation_map,
)
from agent.evidence_compare import main_compare
from tests.oracle_non_vacuity import OracleNonVacuityReport, OracleRequirements


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _evidence_json(
    sha256: str,
    *,
    spec_id: str = "source.postcondition",
    spec_sha256: str = "0" * 64,
    schema: str = "mumei.verification-evidence/v1",
) -> str:
    return json.dumps(
        {
            "schema_version": schema,
            "subject": {
                "id": "mumei_source",
                "kind": "mumei_source",
                "sha256": sha256,
            },
            "specification": {"id": spec_id, "sha256": spec_sha256},
            "obligation_id": "source_postcondition:" + spec_sha256,
        }
    )


def _atom_controls_result(
    name: str,
    status: str,
    *,
    tested: int,
    killed: int = 0,
    survived: int = 0,
    unanalyzable: int = 0,
) -> dict:
    mutants: list[dict] = []
    for index in range(killed):
        mutants.append({"id": f"killed-{index}", "outcome": "killed"})
    for index in range(survived):
        mutants.append(
            {
                "id": f"survived-{index}",
                "outcome": "survived",
                "detail": f"surviving mutant {index}",
            }
        )
    for index in range(unanalyzable):
        mutants.append({"id": f"unknown-{index}", "outcome": "unanalyzable"})
    return {
        "returncode": 1 if status in {"weak", "inconclusive"} else 0,
        "report": {
            "atoms": [
                {
                    "name": name,
                    "status": status,
                    "tested": tested,
                    "killed": killed,
                    "survived": survived,
                    "unanalyzable": unanalyzable,
                    "mutants": mutants,
                }
            ]
        },
        "stderr": "",
    }


def test_oracle_non_vacuity_validator_self_test() -> None:
    baseline = OracleNonVacuityReport(
        oracle_name="self_test",
        comparisons=2,
        hits=1,
        invalidations=1,
        positive_controls_fired=1,
        negative_controls_rejected=1,
        not_covered=("uncovered_lane_example",),
    )
    invalidation_req = OracleRequirements.invalidation_oracle()
    ok, summary = baseline.validate(invalidation_req)
    assert ok is True
    assert isinstance(summary, str)
    assert "self_test:" in summary

    vacuous_cases = [
        ("blank_name", {"oracle_name": "   "}),
        ("zero_comparisons", {"comparisons": 0}),
        ("zero_hits", {"hits": 0}),
        ("zero_invalidations", {"invalidations": 0}),
        ("zero_positive_controls", {"positive_controls_fired": 0}),
        ("zero_negative_controls", {"negative_controls_rejected": 0}),
        ("empty_not_covered", {"not_covered": ()}),
        ("blank_not_covered", {"not_covered": (" ",)}),
    ]
    for label, override in vacuous_cases:
        fields = {
            "oracle_name": baseline.oracle_name,
            "comparisons": baseline.comparisons,
            "hits": baseline.hits,
            "invalidations": baseline.invalidations,
            "positive_controls_fired": baseline.positive_controls_fired,
            "negative_controls_rejected": baseline.negative_controls_rejected,
            "not_covered": baseline.not_covered,
            **override,
        }
        candidate = OracleNonVacuityReport(**fields)
        valid, violations = candidate.validate(invalidation_req)
        assert valid is False, f"{label} must fail non-vacuity validation"
        assert isinstance(violations, list) and violations
        with pytest.raises(AssertionError):
            candidate.assert_non_vacuous(invalidation_req)

    controls_req = OracleRequirements.controls_oracle()
    no_cache_report = OracleNonVacuityReport(
        oracle_name="controls_self_test",
        comparisons=2,
        hits=0,
        invalidations=0,
        positive_controls_fired=1,
        negative_controls_rejected=1,
        not_covered=("live_binary_lane",),
    )
    ok, _ = no_cache_report.validate(controls_req)
    assert ok is True

    controls_missing_negative = OracleNonVacuityReport(
        oracle_name="controls_self_test",
        comparisons=2,
        hits=0,
        invalidations=0,
        positive_controls_fired=1,
        negative_controls_rejected=0,
        not_covered=("live_binary_lane",),
    )
    ok, _ = controls_missing_negative.validate(controls_req)
    assert ok is False

    controls_negative_optional_counter = OracleNonVacuityReport(
        oracle_name="controls_self_test",
        comparisons=2,
        hits=-1,
        invalidations=0,
        positive_controls_fired=1,
        negative_controls_rejected=1,
        not_covered=("live_binary_lane",),
    )
    ok, _ = controls_negative_optional_counter.validate(controls_req)
    assert ok is False


def test_controls_gate_oracle_non_vacuity() -> None:
    gate = ControlsGate("require")
    comparisons = 0
    positive_controls_fired = 0
    negative_controls_rejected = 0

    # Positive controls: discriminating atoms with killed > 0 and survived == 0.
    for atom_name, killed in (("strong_add", 2), ("strong_clamp", 3)):
        client = MagicMock()
        client.controls_check.return_value = _atom_controls_result(
            atom_name, "discriminating", tested=killed, killed=killed
        )
        outcome = gate.check(client, "spec.mm", [atom_name])
        assert outcome.passed is True
        assert outcome.atoms[atom_name]["status"] == "discriminating"
        assert outcome.atoms[atom_name]["killed"] == killed
        comparisons += 1
        positive_controls_fired += 1

    # Negative controls: weak and inconclusive atoms must be rejected in require mode.
    weak_client = MagicMock()
    weak_client.controls_check.return_value = _atom_controls_result(
        "weak_add", "weak", tested=2, killed=1, survived=1
    )
    weak_outcome = gate.check(weak_client, "spec.mm", ["weak_add"])
    assert weak_outcome.passed is False
    assert weak_outcome.atoms["weak_add"]["status"] == "weak"
    assert weak_outcome.atoms["weak_add"]["surviving"] == ["survived-0"]
    comparisons += 1
    negative_controls_rejected += 1

    inconclusive_client = MagicMock()
    inconclusive_client.controls_check.return_value = _atom_controls_result(
        "timeout_atom", "inconclusive", tested=1, unanalyzable=1
    )
    inconclusive_outcome = gate.check(
        inconclusive_client, "spec.mm", ["timeout_atom"]
    )
    assert inconclusive_outcome.passed is False
    assert inconclusive_outcome.atoms["timeout_atom"]["status"] == "inconclusive"
    comparisons += 1
    negative_controls_rejected += 1

    # Vacuous shapes (no_mutants / not_checked / empty atom list) must not inflate
    # positive_controls_fired.
    for vacuous_status in ("no_mutants", "not_checked"):
        vacuous_client = MagicMock()
        vacuous_client.controls_check.return_value = _atom_controls_result(
            "noop_atom", vacuous_status, tested=0
        )
        vacuous_outcome = gate.check(vacuous_client, "spec.mm", ["noop_atom"])
        assert vacuous_outcome.atoms["noop_atom"]["status"] == vacuous_status

    empty_client = MagicMock()
    empty_outcome = gate.check(empty_client, "spec.mm", [])
    assert empty_outcome.passed is False
    assert empty_outcome.atoms == {}
    empty_client.controls_check.assert_not_called()

    report = OracleNonVacuityReport(
        oracle_name="agent_controls_gate",
        comparisons=comparisons,
        hits=0,
        invalidations=0,
        positive_controls_fired=positive_controls_fired,
        negative_controls_rejected=negative_controls_rejected,
        not_covered=(
            "live_mumei_binary_controls_integration_lane",
            "solver_timeout_live_z3_lane",
            "llm_repair_loop_ranking_lane",
        ),
    )
    summary = report.assert_non_vacuous(OracleRequirements.controls_oracle())
    assert "agent_controls_gate:" in summary
    assert "not_covered=[" in summary


def test_evidence_compare_oracle_non_vacuity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _write(name: str, content: str) -> str:
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        return str(path)

    comparisons = 0
    positive_controls_fired = 0
    negative_controls_rejected = 0

    # Positive control: identical subject and specification match.
    same_body = _evidence_json(_sha256("atom add"))
    a_pos = _write("pos_a.json", same_body)
    b_pos = _write("pos_b.json", same_body)
    assert main_compare(Namespace(evidence_a=a_pos, evidence_b=b_pos, output=None)) == 0
    pos_payload = json.loads(capsys.readouterr().out)
    assert pos_payload["claims_match"] is True
    assert "claim_truth" in pos_payload["checks_not_performed"]
    assert "file_identity" in pos_payload["checks_not_performed"]
    comparisons += 1
    positive_controls_fired += 1

    # Negative control 1: subject mismatch.
    a_subj = _write("subj_a.json", _evidence_json(_sha256("atom x")))
    b_subj = _write("subj_b.json", _evidence_json(_sha256("atom y")))
    assert (
        main_compare(Namespace(evidence_a=a_subj, evidence_b=b_subj, output=None)) == 0
    )
    subj_payload = json.loads(capsys.readouterr().out)
    assert subj_payload["subject_match"] is False
    assert subj_payload["claims_match"] is False
    comparisons += 1
    negative_controls_rejected += 1

    # Negative control 2: specification mismatch.
    shared_sha = _sha256("atom shared")
    a_spec = _write("spec_a.json", _evidence_json(shared_sha, spec_id="spec.v1"))
    b_spec = _write("spec_b.json", _evidence_json(shared_sha, spec_id="spec.v2"))
    assert (
        main_compare(Namespace(evidence_a=a_spec, evidence_b=b_spec, output=None)) == 0
    )
    spec_payload = json.loads(capsys.readouterr().out)
    assert spec_payload["specification_match"] is False
    assert spec_payload["claims_match"] is False
    comparisons += 1
    negative_controls_rejected += 1

    # Negative control 3: wrong schema fails closed with exit code 1.
    a_bad = _write("bad_schema.json", _evidence_json(shared_sha, schema="other/v99"))
    assert (
        main_compare(Namespace(evidence_a=a_bad, evidence_b=b_spec, output=None)) == 1
    )
    capsys.readouterr()
    comparisons += 1
    negative_controls_rejected += 1

    report = OracleNonVacuityReport(
        oracle_name="agent_evidence_compare",
        comparisons=comparisons,
        hits=0,
        invalidations=0,
        positive_controls_fired=positive_controls_fired,
        negative_controls_rejected=negative_controls_rejected,
        not_covered=(
            "claim_truth_reverification",
            "file_identity_binding",
            "cross_repo_bundle_signature_verification",
        ),
    )
    summary = report.assert_non_vacuous(OracleRequirements.comparison_oracle())
    assert "agent_evidence_compare:" in summary
    assert "not_covered=[" in summary


def test_dependency_invalidation_oracle_non_vacuity(tmp_path: Path) -> None:
    std_dir = tmp_path / "std"
    std_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "a.mm": "atom a()\n    requires: true;\n",
        "b.mm": 'import "std/a" as a;\n',
        "c.mm": 'import "std/b" as b;\n',
        "independent.mm": "atom independent()\n    requires: true;\n",
        "broken.mm": 'import "std/nonexistent" as missing;\n',
    }
    for rel, body in files.items():
        (std_dir / rel).write_text(body, encoding="utf-8")

    result = dependency_invalidation_map(std_dir, "std/a.mm")
    assert result["schema_version"] == INVALIDATION_SCHEMA_VERSION
    assert result["re_derive"] == ["std/b.mm", "std/c.mm"]
    assert result["unaffected"] == ["std/independent.mm"]
    assert result["undetermined"] == ["std/broken.mm"]
    assert result["checks_not_performed"] == list(INVALIDATION_CHECKS_NOT_PERFORMED)

    hits = len(result["unaffected"])
    invalidations = len(result["re_derive"])
    negative_controls_rejected = len(result["re_derive"]) + len(result["undetermined"])
    comparisons = hits + negative_controls_rejected

    report = OracleNonVacuityReport(
        oracle_name="agent_dependency_invalidation",
        comparisons=comparisons,
        hits=hits,
        invalidations=invalidations,
        positive_controls_fired=hits,
        negative_controls_rejected=negative_controls_rejected,
        not_covered=(
            "semantic_contract_diff_invalidation",
            "cross_repo_std_dependency_graph",
            "runtime_cache_file_eviction",
        ),
    )
    summary = report.assert_non_vacuous(OracleRequirements.invalidation_oracle())
    assert "agent_dependency_invalidation:" in summary
    assert "not_covered=[" in summary

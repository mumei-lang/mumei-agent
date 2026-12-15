import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.mumei_client import MumeiClient
from agent.spec_refinement_loop import run_spec_refinement_step

BASELINE = """
atom tally(n: i64) -> i64
  requires: n >= 0;
  ensures: result >= 0;
  body: { n }
"""
STRENGTHENED = BASELINE.replace("result >= 0", "result >= n")
NARROWED = BASELINE.replace("n >= 0", "n > 0")
WEAKENED = BASELINE.replace("result >= 0", "result >= -1")
CONTRADICTION = BASELINE.replace("result >= 0", "false")


def _step(candidate, *, mumei_bin="fixture-mumei", **kwargs):
    options = {
        "decision_mode": "auto_provisional",
        "allow_auto_provisional_consumer": True,
        **kwargs,
    }
    return run_spec_refinement_step(
        before_source=BASELINE,
        after_source=candidate,
        failure_classification="missing_assumption",
        rationale="Review the tally contract",
        mumei_bin=mumei_bin,
        **options,
    )


def _core_report(status, finding):
    return {
        "returncode": 0 if status == "pass" else 1,
        "report": {
            "schema": "mumei.erosion-report/v1",
            "status": status,
            "atoms": [{"name": "tally", "status": finding, "findings": [{"status": finding}]}],
        },
    }


@pytest.mark.parametrize(
    ("candidate", "core_status", "finding", "z3py_verdict", "status", "review"),
    [
        (BASELINE, "pass", "preserved", "pass", "agreement", False),
        (STRENGTHENED, "pass", "strengthened", "pass", "agreement", False),
        (NARROWED, "fail", "pre_weakened", "pass", "mismatch", True),
        (WEAKENED, "pass", "preserved", "fail", "mismatch", True),
        (CONTRADICTION, "fail", "ensures_unsat", "fail", "agreement", True),
    ],
    ids=["preserved", "strengthened", "core-veto", "z3py-veto", "both-reject"],
)
def test_core_erosion_crosscheck(monkeypatch, candidate, core_status, finding, z3py_verdict, status, review):
    report = _core_report(core_status, finding)

    def erosion_check(client, candidate_path, baseline_path):
        assert client.mumei_bin == "fixture-mumei"
        assert Path(candidate_path).read_text(encoding="utf-8") == candidate
        assert Path(baseline_path).read_text(encoding="utf-8") == BASELINE
        return report

    monkeypatch.setattr(MumeiClient, "erosion_check", erosion_check)
    bundle = _step(candidate)
    crosscheck = bundle["core_erosion_crosscheck"]
    assert crosscheck["status"] == status
    assert crosscheck["core_status"] == core_status
    assert crosscheck["core_findings"] == report["report"]["atoms"]
    assert crosscheck["z3py_verdict"] == z3py_verdict
    assert crosscheck["needs_human_review"] is review
    assert bundle["decision_validation_problems"] == []
    if review:
        assert bundle["decision_record"]["approval_mode"] == "blocked_needs_human"
        assert bundle["consumer_verdict"]["requires_human_review"] is True
        assert bundle["next_action"] == "blocked_needs_human"
        assert bundle["can_apply_provisional_iteration"] is False
        assert bundle["promotable_to_production_acceptance"] is False
    elif candidate == STRENGTHENED:
        assert bundle["next_action"] == "apply_provisional_iteration_only"


def test_mismatch_cannot_be_emitted_as_approved(monkeypatch):
    monkeypatch.setattr(
        MumeiClient, "erosion_check", lambda *_: _core_report("fail", "pre_weakened"),
    )
    bundle = _step(
        NARROWED,
        decision_mode="human_required",
        human_decision="approved",
        human_reviewer="example-reviewer",
        external_reference="https://example.invalid/review",
    )
    assert bundle["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert bundle["consumer_verdict"]["requires_human_review"] is True
    assert bundle["promotable_to_production_acceptance"] is False


def test_unconfigured_core_is_explicit_but_keeps_legacy_gate():
    bundle = _step(STRENGTHENED, mumei_bin=None)
    crosscheck = bundle["core_erosion_crosscheck"]
    assert crosscheck["status"] == "core_unavailable"
    assert crosscheck["core_status"] is None
    assert crosscheck["needs_human_review"] is False
    assert bundle["next_action"] == "apply_provisional_iteration_only"


def test_core_does_not_compare_a_different_candidate_from_z3py(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate.mm"
    candidate.write_text(BASELINE, encoding="utf-8")
    monkeypatch.setattr(MumeiClient, "erosion_check", lambda *_: pytest.fail("unexpected Core call"))
    bundle = _step(STRENGTHENED, candidate_path=candidate)
    assert bundle["core_erosion_crosscheck"]["status"] == "core_unavailable"
    assert bundle["next_action"] == "blocked_needs_human"


@pytest.mark.parametrize(
    "result",
    [
        {"returncode": 4, "report": None, "stderr": "untrusted stdout/stderr"},
        {"returncode": 0, "report": {"schema": "mumei.erosion-report/v1", "status": "pass", "atoms": []}},
        {**_core_report("fail", "ensures_unsat"), "returncode": 0},
        FileNotFoundError("fixture did not launch"),
    ],
    ids=["input-error", "empty-report", "inconsistent-report", "missing-executable"],
)
def test_configured_but_unavailable_core_fails_closed(monkeypatch, result):
    def erosion_check(*_):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(MumeiClient, "erosion_check", erosion_check)
    bundle = _step(STRENGTHENED)
    crosscheck = bundle["core_erosion_crosscheck"]
    assert crosscheck["status"] == "core_unavailable"
    assert crosscheck["core_findings"] == []
    assert crosscheck["needs_human_review"] is True
    assert bundle["next_action"] == "blocked_needs_human"
    assert "untrusted stdout/stderr" not in json.dumps(bundle)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("candidate", "finding", "status", "next_action"),
    [
        (STRENGTHENED, "strengthened", "agreement", "apply_provisional_iteration_only"),
        (NARROWED, "pre_weakened", "mismatch", "blocked_needs_human"),
        (CONTRADICTION, "ensures_unsat", "agreement", "blocked_needs_human"),
    ],
    ids=["strengthening", "narrowing-mismatch", "contradiction"],
)
def test_refine_spec_cli_with_real_core(tmp_path, monkeypatch, mumei_executable, candidate, finding, status, next_action):
    monkeypatch.setenv("MUMEI_BIN", mumei_executable)
    baseline = tmp_path / "baseline.mm"
    baseline.write_text(BASELINE, encoding="utf-8")
    revised = tmp_path / "candidate.mm"
    revised.write_text(candidate, encoding="utf-8")
    process = subprocess.run(
        [
            sys.executable, "-m", "agent", "refine-spec",
            "--before", str(baseline), "--after", str(revised),
            "--rationale", "Review the tally contract",
            "--failure-classification", "missing_assumption",
            "--decision-mode", "auto_provisional",
            "--consumer-mode", "provisional_iteration",
        ],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert process.returncode == 0, process.stderr
    bundle = json.loads(process.stdout)
    crosscheck = bundle["core_erosion_crosscheck"]
    assert crosscheck["status"] == status
    assert finding in {f["status"] for atom in crosscheck["core_findings"] for f in atom["findings"]}
    assert crosscheck["needs_human_review"] is (next_action == "blocked_needs_human")
    assert bundle["next_action"] == next_action

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agent import draft_sweep, paste_back_measurement
from scripts import measure_draft_sweep

BIN = Path("/trusted/verifier")
DIVIDE, POST, BODY = draft_sweep.TARGETS
STD = """atom safe_divide(a: i64, b: i64)
    requires: b != 0;
    ensures: true;
    body: {
        a / b
    };
"""
EXAMPLE = """atom clamp_percent(x: i64) -> i64
requires: true;
ensures: result >= 0 && result <= 100
    && (x < 0 => result == 0)
    && (0 <= x && x <= 100 => result == x)
    && (x > 100 => result == 100);
body: if x < 0 { 0 } else { if x > 100 { 100 } else { x } };
"""


@pytest.fixture
def source_tree(tmp_path):
    for target, text in ((DIVIDE, STD), (POST, EXAMPLE)):
        file = tmp_path / target.file
        file.parent.mkdir(parents=True)
        file.write_text(text, encoding="utf-8")
    return tmp_path


class Verifier:
    def __init__(self, alter_draft=None, alter_probe=None, alter_restore=False):
        self.alter_draft = alter_draft
        self.alter_probe = alter_probe
        self.alter_restore = alter_restore
        self.observed = []

    def __call__(self, args, *, cwd, stdin, **_options):
        assert args[:2] == [str(BIN), "verify"]
        assert stdin == subprocess.DEVNULL
        assert _options["env"]["MUMEI_QUERY_CACHE"] == "off"
        source = (cwd / args[2]).read_text(encoding="utf-8")
        if args[2] == "probe.mm":
            report = {"atom": "paste_back_probe", "exit_code": 0, "ensures_outcomes": [{"outcome": "proved"}]}
            if self.alter_probe == "missing":
                report.pop("ensures_outcomes")
            elif self.alter_probe == "timeout":
                report.update(exit_code=3, outcome_class="timeout")
            return subprocess.CompletedProcess(args, report["exit_code"], json.dumps(report), "secret-stderr")
        self.observed.append((cwd, source))
        divide = "safe_divide" in source
        no_pre = divide and DIVIDE.omission not in source
        no_post = not divide and POST.omission not in source
        no_body = not divide and BODY.omission not in source
        rejected = no_pre or no_body
        atom = DIVIDE.atom if divide else POST.atom
        n_cost = 0 if divide else 4 if no_post else 5
        n_clauses = 3 if no_body else n_cost
        code = int(rejected)
        report = {
            "atom": atom, "exit_code": code, "status": "failed" if rejected else "success",
            "outcome_class": "refuted" if rejected else "passed",
            "diagnostics": ([{
                "atom": atom, "code": "failed", "severity": "error",
                "failure_type": "division_by_zero" if no_pre else "postcondition_violated",
                "tags": ["z3_sat", "failed"], "message": "secret-diagnostic",
            }] if rejected else []),
        }
        if not no_pre:
            report["ensures_outcomes"] = [{"clause": "x >= 0"} for _ in range(n_clauses)]
        trace = {
            "version": 1, "atom": atom, "source_file": args[2], "partial": False,
            "outcome": "error" if rejected else "verified",
            "cost_report": {
                "phase": "Phase 5: ensures verification", "metric": "primary_query_assertions",
                "unit": "smt_assertion", "unmeasured_reason": "phase_not_reached" if no_pre else None,
                "obligations": [
                    {"count": 2, "unmeasured_reason": None, "wall_time_timeout": "not_timed_out"}
                    for _ in range(n_cost)
                ],
            },
        }
        if self.alter_restore and len(self.observed) == 3:
            trace["cost_report"]["obligations"] = [
                {"count": 1, "unmeasured_reason": None, "wall_time_timeout": "not_timed_out"},
            ]
        if no_body:
            if self.alter_draft == "wall_timeout":
                raise subprocess.TimeoutExpired(args, 60)
            if self.alter_draft in {"timeout", "resource_limit", "unknown"}:
                report.update(exit_code=3, outcome_class=self.alter_draft, status="inconclusive")
                code = 3
            if self.alter_draft == "crash":
                code = -11
            if self.alter_draft == "empty_stdout":
                return subprocess.CompletedProcess(args, code, "", "secret-stderr")
            if self.alter_draft == "missing_diagnostic":
                report.pop("diagnostics")
            if self.alter_draft == "changed_diagnostic":
                report["diagnostics"][0]["severity"] = "warning"
            if self.alter_draft == "invalid_label":
                report["diagnostics"][0]["failure_type"] = {"secret-key": "secret-value"}
            if self.alter_draft == "missing_clause":
                report["ensures_outcomes"].pop()
            if self.alter_draft == "cached":
                trace["outcome"] = "cached"
            if self.alter_draft == "query_timeout":
                trace["cost_report"]["obligations"][0]["wall_time_timeout"] = "timed_out"
            if self.alter_draft == "unknown_query":
                trace["cost_report"]["obligations"][0]["wall_time_timeout"] = "unknown"
            if self.alter_draft == "cached_query":
                trace["cost_report"]["obligations"][0]["wall_time_timeout"] = "not_observed"
            if self.alter_draft == "missing_timeout_state":
                trace["cost_report"]["obligations"][0].pop("wall_time_timeout")
            if self.alter_draft == "changed_cost":
                trace["cost_report"]["obligations"][0]["count"] = 3
            if self.alter_draft == "invalid_artifact":
                trace["cost_report"]["obligations"][0] = None
        if not (no_body and self.alter_draft == "missing_artifact"):
            output = cwd / "phases" / "atom"
            output.mkdir(parents=True)
            (output / "phases.json").write_text(json.dumps(trace), encoding="utf-8")
        return subprocess.CompletedProcess(args, code, json.dumps(report), "secret-stderr")


def _run(source_tree, monkeypatch, capsys, **kwargs):
    verifier = Verifier(**kwargs)
    monkeypatch.setattr(subprocess, "run", verifier)
    code = measure_draft_sweep.main([str(source_tree), str(BIN)])
    output = capsys.readouterr()
    assert not output.err and "secret" not in output.out
    assert str(source_tree) not in output.out and str(BIN) not in output.out
    return code, json.loads(output.out), verifier.observed


def test_fixed_omissions_are_read_only_and_converge(source_tree, monkeypatch, capsys):
    code, report, observed = _run(source_tree, monkeypatch, capsys)
    assert code == report["regressions"] == 0
    assert report["targets"] == 3
    assert report["draft_verdicts"] == {"refuted": 2, "passed": 1}
    assert report["changes"] == {
        "verdict": {"changed": 2, "unchanged": 1},
        "diagnostics": {"changed": 2, "unchanged": 1},
        "cost": {"changed": 2, "unchanged": 1},
        "paste_back": {"changed": 2, "unchanged": 1},
        "convergence": {"converged": 3},
    }
    for target, start in zip(draft_sweep.TARGETS, range(0, 9, 3)):
        full, draft, restored = [source for _, source in observed[start:start + 3]]
        assert full == restored
        expected = full.replace(target.omission, "", 1)
        if target is BODY:
            expected = expected.removesuffix(" };\n") + ";\n"
        assert draft == expected != full
    assert len({cwd for cwd, _ in observed}) == 9
    assert all(not cwd.exists() for cwd, _ in observed)
    assert (source_tree / DIVIDE.file).read_text(encoding="utf-8") == STD
    assert (source_tree / POST.file).read_text(encoding="utf-8") == EXAMPLE


def test_sweep_overrides_cache_in_every_child_without_mutating_parent(source_tree, monkeypatch, capsys):
    monkeypatch.setenv("MUMEI_QUERY_CACHE", "on")
    code, report, _ = _run(source_tree, monkeypatch, capsys)
    assert code == report["regressions"] == 0
    assert os.environ["MUMEI_QUERY_CACHE"] == "on"


def test_detector_fails_when_a_previously_displayed_clause_disappears(source_tree, monkeypatch, capsys):
    code, report, _ = _run(source_tree, monkeypatch, capsys, alter_draft="missing_clause")
    assert code == report["regressions"] == 1
    assert report["results"][BODY.name]["regressed_dimensions"] == ["paste_back"]


@pytest.mark.parametrize(("alteration", "dimension"), [
    ("changed_diagnostic", "diagnostics"),
    ("changed_cost", "cost"),
])
def test_detector_fails_on_independent_diagnostic_or_cost_drift(source_tree, monkeypatch, capsys, alteration, dimension):
    code, report, _ = _run(source_tree, monkeypatch, capsys, alter_draft=alteration)
    assert code == report["regressions"] == 1
    assert report["results"][BODY.name]["regressed_dimensions"] == [dimension]


@pytest.mark.parametrize(("alteration", "verdict", "unmeasured"), [
    ("wall_timeout", "process_timeout", "diagnostics"),
    ("timeout", "timeout", "diagnostics"),
    ("query_timeout", "timeout", "diagnostics"),
    ("unknown_query", "refuted", "cost"),
    ("cached_query", "refuted", "cost"),
    ("missing_timeout_state", "refuted", "cost"),
    ("resource_limit", "resource_limit", "diagnostics"),
    ("unknown", "inconclusive", "diagnostics"),
    ("crash", "execution_error", "diagnostics"),
    ("empty_stdout", "invalid_output", "diagnostics"),
    ("missing_artifact", "refuted", "cost"),
    ("cached", "refuted", "cost"),
    ("invalid_artifact", "refuted", "cost"),
    ("missing_diagnostic", "refuted", "diagnostics"),
    ("invalid_label", "refuted", "diagnostics"),
])
def test_incomplete_measurements_fail(source_tree, monkeypatch, capsys, alteration, verdict, unmeasured):
    code, report, _ = _run(source_tree, monkeypatch, capsys, alter_draft=alteration)
    row = report["results"][BODY.name]
    assert code == report["regressions"] == 1
    assert row["observation"]["draft"]["verdict"] == verdict
    assert row["comparison"][unmeasured] == "unmeasured"
    assert row["comparison"]["convergence"] == "not_measured"


@pytest.mark.parametrize("alteration", ["missing", "timeout"])
def test_broken_paste_back_does_not_count_as_converged(source_tree, monkeypatch, capsys, alteration):
    code, report, _ = _run(source_tree, monkeypatch, capsys, alter_probe=alteration)
    assert code == 1 and report["regressions"] == 2
    row = report["results"][BODY.name]
    assert row["observation"]["draft"]["paste_back"] == ["not_run"] * 3
    assert row["comparison"]["convergence"] == "not_measured"


def test_replay_drift_is_reported_separately(source_tree, monkeypatch, capsys):
    code, report, _ = _run(source_tree, monkeypatch, capsys, alter_restore=True)
    assert code == report["regressions"] == 1
    row = report["results"][DIVIDE.name]
    assert row["regressed_dimensions"] == ["convergence"]
    assert row["comparison"]["convergence"] == "diverged"


def test_missing_source_does_not_remove_targets(source_tree, monkeypatch, capsys):
    (source_tree / DIVIDE.file).unlink()
    code, report, observed = _run(source_tree, monkeypatch, capsys)
    assert code == report["regressions"] == 1
    assert len(observed) == 6 and report["targets"] == 3
    assert report["draft_verdicts"]["missing_source"] == 1


def test_rejects_incomplete_baseline(source_tree):
    with pytest.raises(ValueError, match="draft baseline"):
        draft_sweep.sweep(source_tree, BIN, {target.name: {} for target in draft_sweep.TARGETS})


@pytest.mark.parametrize(("code", "verdict"), [
    (3, "unknown"), (1, "timeout"), (1, "resource_limit"), (3, "unsupported_fragment"),
])
def test_original_paste_back_probe_rejects_inconclusive_exit(tmp_path, monkeypatch, code, verdict):
    report = {"atom": "paste_back_probe", "exit_code": code, "outcome_class": verdict,
              "ensures_outcomes": [{"outcome": "proved"}]}
    monkeypatch.setattr(paste_back_measurement, "_run", lambda *_: subprocess.CompletedProcess(
        [], code, json.dumps(report), "",
    ))
    assert paste_back_measurement._check_mumei(BIN, "", tmp_path)[:2] == ("not_run", "not_run")


def test_explicit_parser_error_is_still_a_measured_negative(tmp_path, monkeypatch):
    report = {
        "atom": "paste_back_probe", "exit_code": 3, "outcome_class": "unsupported_fragment",
        "ensures_outcomes": [{"outcome": "skipped"}],
        "diagnostics": [{"message": "Skipped unsupported Z3 clause: ensures clause 'x x': unexpected token x"}],
    }
    monkeypatch.setattr(paste_back_measurement, "_run", lambda *_: subprocess.CompletedProcess(
        [], 3, json.dumps(report), "",
    ))
    assert paste_back_measurement._check_mumei(BIN, "", tmp_path)[:2] == ("failed", "not_run")

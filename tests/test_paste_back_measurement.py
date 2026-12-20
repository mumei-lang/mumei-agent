from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent import paste_back_measurement as paste


ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "tests/fixtures/paste_back/corpus.json"
SCRIPT = ROOT / "scripts/measure_paste_back.py"
TOOL = Path("/trusted/tool")


def _process(stdout, code=0):
    if isinstance(stdout, dict):
        stdout = json.dumps(stdout)
    return subprocess.CompletedProcess([], code, stdout, "")


def _case(expression="x >= 0", expected="type_passed"):
    return {
        "id": "clause",
        "surface": "verify_clause",
        "payload": {"ensures_outcomes": [{"clause": expression}]},
        "expected": [expected],
        "context": {"bindings": {"x": "i64"}, "return_type": "i64"},
    }


def _report(**fields):
    return {"atom": "paste_back_probe", "exit_code": 1, "z3_version": "4.14.1.0", **fields}


def test_baseline_without_tools():
    report = paste.measure(paste.load_json(CORPUS.read_text(encoding="utf-8")))
    assert report["overall"] == {
        "denominator": 11, "parse_success": 0, "parse_failure": 0, "parse_not_run": 11,
        "type_check_success": 0, "type_check_failure": 0, "type_check_not_run": 11, "not_run": 11,
        "missing": 3, "out_of_scope": 1, "parse_rate": None, "type_check_rate": None,
        "expectations": {"matched": 4, "mismatched": 0, "not_run": 11},
    }
    assert report["by_intent"]["intended_positive"]["denominator"] == 3
    assert report["by_intent"]["intended_negative"]["denominator"] == 8
    assert report["by_surface"]["lean_goal"]["denominator"] == 4
    assert report["z3_versions"] == []


@pytest.mark.parametrize("text", [
    "", "{}", "[]", "{broken", '[{"id":"a","id":"b"}]', '[{"x":{"y":0,"y":1}}]',
    "[NaN]", "[Infinity]", "[-Infinity]", "[1e999]",
])
def test_invalid_or_empty_corpus(text):
    with pytest.raises(ValueError):
        paste.measure(paste.load_json(text))


@pytest.mark.parametrize("payload", [
    {}, {"ensures_outcomes": []}, {"ensures_outcomes": [{}]},
    {"ensures_outcomes": [{"clause": None}]}, {"ensures_outcomes": [{"clause": " \n "}]},
])
def test_missing_clause_is_not_a_failed_attempt(payload):
    case = _case(expected="missing")
    case["payload"] = payload
    report = paste.measure([case])
    assert report["results"][0]["parse"] == "not_applicable"
    assert report["overall"]["denominator"] == 0
    assert report["overall"]["missing"] == 1


def test_string_and_object_diagnostics_remain_prose():
    case = {
        "id": "messages", "surface": "verify_message",
        "payload": {"diagnostics": ["x > 0", {"message": "Try x > 0"}, {}]},
        "expected": ["out_of_scope", "out_of_scope", "missing"],
    }
    summary = paste.measure([case])["overall"]
    assert (summary["denominator"], summary["out_of_scope"], summary["missing"]) == (0, 2, 1)


def test_atom_keyed_invariant_reports_select_only_the_named_atom():
    payload = {"inferred_invariants": {
        "first": [{"adopted": ["x > 0"]}],
        "second": [{"adopted": []}, {"adopted": ["y > 0", None]}],
    }}
    assert paste._expressions("verify_invariant", payload, "second") == [None, "y > 0", None]
    assert paste._expressions("verify_invariant", payload, "absent") == [None]


def test_lean_goal_blocks_support_continuations_and_do_not_consume_prose():
    log = (
        "⊢ ignored\n"
        "error: ./Generated.lean:12:15: unsolved goals\n"
        "x : Int\n⊢ x > 0 ∧\n    x < 3\n\n"
        "case next\ny : Int\n⊢ y = 0\n"
        "error: Lean exited with code 1\n⊢ ignored\n"
        "Generated.lean:13:1: error: unsolved goals\n⊢ \n"
    )
    assert paste._expressions("lean_goal", log, None) == ["x > 0 ∧\n    x < 3", "y = 0", ""]


@pytest.mark.parametrize(("report", "code", "outcome"), [
    (_report(ensures_outcomes=[{"outcome": "fails_on_some_inputs"}]), 1, "type_passed"),
    (_report(exit_code=0, ensures_outcomes=[{"outcome": "proved"}]), 0, "type_passed"),
    (_report(exit_code=3, ensures_outcomes=[{"outcome": "skipped"}],
             diagnostics=[{"message":
                 "Skipped unsupported Z3 clause: ensures clause '(x x) || true': "
                 "unexpected trailing input starting at token"
             }]), 3, "parse_failed"),
    (_report(reason="Verification Error: unresolved name(s) in ensures: __mumei_unexpected_token"),
     1, "parse_failed"),
    (_report(atom=None, exit_code=4, status="input_error",
             raw_reason="Syntax error(s) in 'probe.mm':\n  expected ;, found <EOF> at 5:1"),
     4, "parse_failed"),
    (_report(reason="Verification Error: unresolved name(s) in ensures: missing"), 1, "type_failed"),
    (_report(reason="Verification Error: ensures clause 'x' must lower to boolean"), 1, "type_failed"),
    (_report(reason="Verification Error: failed to lower ensures clause "
                    "'(\"unexpected token\") || true': Verification Error: Expected bool for ||"),
     1, "type_failed"),
    (_report(reason="Verification Error: failed to lower ensures clause 'x': Verification Error: Expected int"),
     1, "type_failed"),
    (_report(exit_code=3, ensures_outcomes=[{"outcome": "skipped"}]), 3, "not_run"),
    (_report(ensures_outcomes=[{"outcome": "assumed"}]), 1, "not_run"),
    (_report(ensures_outcomes=[{"outcome": []}]), 1, "not_run"),
    (_report(atom=None, exit_code=4, status="input_error", raw_reason="Could not read 'probe.mm'"),
     4, "not_run"),
    (_report(ensures_outcomes=[{"outcome": "proved"}]), 2, "not_run"),
    ("not JSON", 0, "not_run"),
], ids=[
    "refuted", "proved", "trailing", "recovered", "unclosed", "unbound", "not-boolean",
    "quoted-diagnostic", "operand-type", "skipped", "assumed", "malformed", "missing-source",
    "infra", "non-json",
])
def test_verifier_classification(monkeypatch, report, code, outcome):
    def run(binary, args, cwd):
        assert binary == TOOL and args == ["verify", "probe.mm", "--json", "--disable-execution-log"]
        source = (cwd / "probe.mm").read_text(encoding="utf-8")
        assert "paste_back_probe(x: i64)" in source
        assert "ensures: ((x >= 0) || true);" in source
        return _process(report, code)

    monkeypatch.setattr(paste, "_run", run)
    result = paste.measure([_case()], mumei_bin=TOOL)
    row = result["results"][0]
    assert row["outcome"] == outcome
    assert row["expectation"] == (
        "not_run" if outcome == "not_run" else "matched" if outcome == "type_passed" else "mismatched"
    )
    assert result["z3_versions"] == ([] if isinstance(report, str) else ["4.14.1.0"])


@pytest.mark.parametrize(("parse_output", "type_output", "outcome"), [
    (_process("paste_back_parse_ok\n"), _process(""), "type_passed"),
    (_process("Probe.lean:3:0: error: paste_back_parse_failed\n", 1), None, "parse_failed"),
    (_process("paste_back_parse_ok\n"), _process("Probe.lean:3:3: error: type mismatch\n", 1),
     "type_failed"),
    (_process("paste_back_parse_ok\n"), _process("Probe.lean:2:3: error: unknown identifier\n", 1),
     "not_run"),
    (_process("paste_back_parse_ok\n"), _process("warning: declaration uses 'sorry'\n"), "not_run"),
    (_process("paste_back_parse_ok\n"), None, "not_run"),
    (_process("toolchain unavailable", 1), None, "not_run"),
], ids=["passed", "syntax", "type", "context", "sorry", "type-unavailable", "parser-unavailable"])
def test_lean_classification(monkeypatch, parse_output, type_output, outcome):
    sources = []

    def run(binary, args, cwd):
        assert binary == TOOL and args == ["Probe.lean"]
        sources.append((cwd / "Probe.lean").read_text(encoding="utf-8"))
        return parse_output if len(sources) == 1 else type_output

    monkeypatch.setattr(paste, "_run", run)
    corpus = [{
        "id": "goal", "surface": "lean_goal",
        "payload": "error: Probe.lean:2:45: unsolved goals\n⊢ x > 0\n",
        "context": {"binders": "(x : Int)"}, "expected": ["type_passed"],
    }]
    report = paste.measure(corpus, lean_bin=TOOL)
    assert report["results"][0]["outcome"] == outcome
    assert 'runParserCategory (← getEnv) `term "x > 0"' in sources[0]
    if parse_output.returncode == 0:
        assert "example (x : Int) : Sort _ :=" in sources[1]
    if outcome == "parse_failed":
        assert report["overall"]["type_check_rate"] == 0
        assert report["overall"]["type_check_not_run"] == 1
    elif outcome == "not_run" and parse_output.returncode == 0:
        assert report["overall"]["parse_rate"] == 1
        assert report["overall"]["type_check_rate"] is None


def test_rejects_relative_tools_and_does_not_run_unsupported_source(monkeypatch):
    with pytest.raises(ValueError, match="absolute"):
        paste.measure([_case()], mumei_bin=Path("mumei"))
    monkeypatch.setattr(paste, "_run", lambda *args: pytest.fail("must not run unsupported source"))
    report = paste.measure([_case("true); ensures: (true")], mumei_bin=TOOL)
    assert report["results"][0]["outcome"] == "not_run"


def test_unavailable_binary_does_not_count_as_a_failure(tmp_path):
    report = paste.measure([_case()], mumei_bin=tmp_path / "missing")
    assert report["overall"]["not_run"] == 1
    assert report["overall"]["denominator"] == 1


def test_rejects_fixture_drift():
    with pytest.raises(ValueError, match="outcome count"):
        paste.measure([_case() | {"expected": []}])
    with pytest.raises(ValueError, match="unique identifier"):
        paste.measure([_case(), _case()])
    with pytest.raises(ValueError, match="string or null"):
        paste.measure([_case(42)])


def test_cli_redacts_untrusted_input_and_prints_json(tmp_path):
    malformed = tmp_path / "malformed.json"
    malformed.write_text('{"fake-secret-sentinel":\n', encoding="utf-8")
    failure = subprocess.run([sys.executable, str(SCRIPT), str(malformed)], capture_output=True, text=True)
    assert failure.returncode == 2 and not failure.stdout
    assert "fake-secret-sentinel" not in failure.stderr
    result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["overall"]["denominator"] == 11
    assert "Postcondition" not in result.stdout

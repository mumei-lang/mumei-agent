from __future__ import annotations

import json
import os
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


def test_invariant_map_requires_a_string_atom():
    case = {
        "id": "invariants", "surface": "verify_invariant",
        "payload": {"inferred_invariants": {}}, "atom": ["wrong"], "expected": ["missing"],
    }
    with pytest.raises(ValueError, match="nonblank string"):
        paste.measure([case])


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


def test_lean_empty_blocks_are_counted_even_with_another_goal(monkeypatch):
    monkeypatch.setattr(paste, "_check_lean", lambda *args: ("passed", "passed"))
    case = {
        "id": "mixed_goals", "surface": "lean_goal",
        "payload": "error: unsolved goals\nx : Nat\n"
                   "warning: goal omitted\n"
                   "error: Foo.lean:1:2: unsolved goals\nx : Nat\n⊢ x = x\n"
                   "error: unsolved goals\nx : Nat\n",
        "context": {"binders": [None, "(x : Nat)", None]},
        "expected": ["missing", "type_passed", "missing"],
    }
    report = paste.measure([case], lean_bin=TOOL)
    assert [(row["slot"], row["outcome"]) for row in report["results"]] == [
        (1, "missing"), (2, "type_passed"), (3, "missing"),
    ]
    assert report["overall"]["denominator"] == 1
    assert report["overall"]["missing"] == 2
    assert report["by_intent"]["coverage_control"]["denominator"] == 0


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
    (_report(exit_code=False, ensures_outcomes=[{"outcome": "proved"}]), 0, "not_run"),
    (_report(exit_code=0, ensures_outcomes=[{"outcome": "proved"}] * 2), 0, "not_run"),
    (_report(atom=None, exit_code=4, status="input_error", raw_reason="Could not read 'probe.mm'"),
     4, "not_run"),
    (_report(ensures_outcomes=[{"outcome": "proved"}]), 2, "not_run"),
    ("not JSON", 0, "not_run"),
], ids=[
    "refuted", "proved", "trailing", "recovered", "unclosed", "unbound", "not-boolean",
    "quoted-diagnostic", "operand-type", "skipped", "assumed", "malformed", "bool-exit",
    "extra-clause", "missing-source", "infra", "non-json",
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
        "context": {"binders": ["(x : Int)"]}, "expected": ["type_passed"],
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


def test_mumei_probe_preserves_original_division_guard(monkeypatch):
    def run(_binary, _args, cwd):
        source = (cwd / "probe.mm").read_text(encoding="utf-8")
        assert "ensures: ((x / d >= 0) || true);" in source
        if "requires: d != 0;" in source:
            return _process(_report(exit_code=0, ensures_outcomes=[{"outcome": "proved"}]))
        return _process(_report(reason="Verification Error: Division by zero possible"), 1)

    monkeypatch.setattr(paste, "_run", run)
    case = _case("x / d >= 0")
    case["context"]["bindings"]["d"] = "i64"
    assert paste.measure([case], mumei_bin=TOOL)["results"][0]["outcome"] == "not_run"
    case["context"]["requires"] = "d != 0"
    assert paste.measure([case], mumei_bin=TOOL)["results"][0]["outcome"] == "type_passed"


def test_unavailable_binary_does_not_count_as_a_failure(tmp_path):
    report = paste.measure([_case()], mumei_bin=tmp_path / "missing")
    assert report["overall"]["not_run"] == 1
    assert report["overall"]["denominator"] == 1


@pytest.mark.parametrize("binders", [
    "(x : Int)\n#check Int", '(x : String) (h : x = "unterminated)',
    '(x : String) (h : x = "ok") #check String',
], ids=["multiline", "unclosed-string", "command-outside-string"])
def test_unsupported_lean_binders_do_not_reach_subprocess(monkeypatch, binders):
    monkeypatch.setattr(paste, "_run", lambda *args: pytest.fail("unsafe binder reached subprocess"))
    report = paste.measure([{
        "id": "goal", "surface": "lean_goal",
        "payload": "Probe.lean:2:45: error: unsolved goals\n⊢ x > 0\n",
        "context": {"binders": [binders]},
        "expected": ["type_passed"],
    }], lean_bin=TOOL)
    assert report["overall"]["not_run"] == 1
    assert report["overall"]["parse_rate"] is None


def test_lean_string_literals_do_not_change_binder_structure(monkeypatch):
    literal = r'"text ) # ; -- /- \"quoted\""'
    binders = f"(s : String) (h : s = {literal})"
    probes = []

    def run(_binary, args, work):
        source = (work / args[0]).read_text(encoding="utf-8")
        probes.append(source)
        if "runParserCategory" in source:
            return _process("paste_back_parse_ok\n")
        assert f"example {binders} : Sort _ :=" in source
        return _process("")

    monkeypatch.setattr(paste, "_run", run)
    case = {
        "id": "string_hypothesis", "surface": "lean_goal",
        "payload": f"error: unsolved goals\ns : String\nh : s = {literal}\n⊢ s = {literal}\n",
        "context": {"binders": [binders]}, "expected": ["type_passed"],
    }
    report = paste.measure([case], lean_bin=TOOL)
    assert len(probes) == 2
    assert report["overall"]["parse_rate"] == report["overall"]["type_check_rate"] == 1


def test_lean_goals_with_same_name_use_their_own_binding_type(monkeypatch):
    checking_sources = []

    def run(_binary, args, cwd):
        source = (cwd / args[0]).read_text(encoding="utf-8")
        if "runParserCategory" in source:
            return _process("paste_back_parse_ok\n")
        checking_sources.append(source)
        expected = "(x : Bool)" if "Bool.not" in source else "(x : Int)"
        return _process("") if expected in source else _process("Probe.lean:3:3: error: type mismatch\n", 1)

    monkeypatch.setattr(paste, "_run", run)
    case = {
        "id": "differently_typed_local", "surface": "lean_goal",
        "payload": "error: unsolved goals\nx : Int\n⊢ x + 1 > 0\n\n"
                   "case next\nx : Bool\n⊢ Bool.not x = true\n",
        "context": {"binders": ["(x : Int)", "(x : Bool)"]},
        "expected": ["type_passed", "type_passed"],
    }
    result = paste.measure([case], lean_bin=TOOL)
    assert len(checking_sources) == 2
    assert [row["outcome"] for row in result["results"]] == ["type_passed", "type_passed"]
    for bad_binders in ["(x : Int)", ["(x : Int)"], ["(x : Int)", None]]:
        with pytest.raises(ValueError):
            paste.measure([case | {"context": {"binders": bad_binders}}])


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
    unknown = subprocess.run(
        [sys.executable, str(SCRIPT), "--" + str(tmp_path / "fake-secret-sentinel")],
        capture_output=True, text=True,
    )
    assert unknown.returncode == 2 and not unknown.stdout
    assert "fake-secret-sentinel" not in unknown.stderr and str(tmp_path) not in unknown.stderr
    result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["overall"]["denominator"] == 11
    assert "Postcondition" not in result.stdout


@pytest.mark.parametrize("contents", [
    '[{"id":"x","id":"y"}]', "[NaN]", "[1e999]", "[" * 10_000 + "0" + "]" * 10_000,
    '[{"id":"x","surface":"verify_invariant","payload":{"inferred_invariants":{}},"atom":["x"],'
    '"expected":["missing"]}]',
], ids=["duplicate-key", "nan", "overflow", "nested", "invalid-atom"])
def test_invalid_cli_corpus_has_no_traceback(tmp_path, contents):
    path = tmp_path / "corpus.json"
    path.write_text(contents, encoding="utf-8")
    process = subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True)
    assert process.returncode == 2 and not process.stdout
    assert process.stderr == "measure_paste_back.py: invalid arguments or corpus; see --help\n"


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX executable script fixtures")
def test_cli_child_process_uses_temporary_cwd_and_redacts_output(tmp_path):
    executable = tmp_path / "fake-mumei"
    record = executable.with_suffix(".cwd")
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "cwd = pathlib.Path.cwd()\n"
        "pathlib.Path(__file__).with_suffix('.cwd').write_text(str(cwd))\n"
        "assert sys.argv[1:] == ['verify', 'probe.mm', '--json', '--disable-execution-log']\n"
        "assert 'x: i64' in pathlib.Path('probe.mm').read_text()\n"
        "assert sys.stdin.read() == ''\n"
        "print(cwd, 'fake_secret_stderr', file=sys.stderr)\n"
        "print(json.dumps({'atom': 'paste_back_probe', 'exit_code': 1, "
        "'reason': 'Verification Error: unresolved name(s) in ensures: fake_secret_reason'}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    path = tmp_path / "inputs.json"
    case = _case("fake_secret_expression > 0")
    case["id"] = "fake_secret_fixture_id"
    path.write_text(json.dumps([case]), encoding="utf-8")
    process = subprocess.run(
        [sys.executable, str(SCRIPT), str(path), "--mumei-bin", str(executable)],
        capture_output=True, text=True,
    )
    assert process.returncode == 1 and not process.stderr
    cwd = Path(record.read_text())
    assert cwd != ROOT and cwd != tmp_path and not cwd.exists()
    assert str(cwd) not in process.stdout and str(ROOT) not in process.stdout
    assert "fake_secret" not in process.stdout
    row = json.loads(process.stdout)["results"][0]
    assert (row["case"], row["outcome"], row["expectation"]) == (1, "type_failed", "mismatched")

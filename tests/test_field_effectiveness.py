import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.field_effectiveness import _expression, _failure_stage, classify, measure, verification_outcome


@pytest.mark.parametrize(
    "domain,fixed,buggy,weak,mutation,expected",
    [
        ("proof", "proof", "refutation", False, {"status": "no_mutants"}, ("discriminating", True)),
        ("proof", "proof", "proof", True, {"status": "no_mutants"}, ("vacuous_or_weak", False)),
        ("proof", "proof", "proof", False, {"status": "weak", "survived": 1}, ("vacuous_or_weak", False)),
        ("proof", "proof", "proof", False, {"status": "weak", "killed": 1, "survived": 1}, ("non_discriminating", True)),
        ("proof", "proof", "proof", False, {"status": "no_mutants"}, ("non_discriminating", None)),
        ("proof", "refutation", "proof", False, {}, ("overstrict", None)),
        ("refutation", "not_run", "not_run", False, {}, ("overstrict", None)),
        ("proof", "proof", "unsupported", False, {}, ("unsupported", None)),
        ("proof", "proof", "timeout", False, {}, ("inconclusive", None)),
        ("proof", "proof", "refutation", False, {"status": "inconclusive"}, ("inconclusive", None)),
    ],
)
def test_classifications(domain, fixed, buggy, weak, mutation, expected):
    assert classify(domain, fixed, buggy, weak, mutation) == expected


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"classification": "discriminating"}, "none"),
        ({"generation": "out_of_profile"}, "out_of_profile"),
        ({"generation": "missing"}, "generation"),
        ({"generation": "signature_mismatch"}, "generation"),
        ({"generation": "unsupported"}, "generation"),
        ({"classification": "overstrict", "domain_check": "refutation"}, "domain_overstrict"),
        ({"classification": "overstrict", "domain_check": "proof"}, "postcondition_overstrict"),
        (
            {"classification": "vacuous_or_weak", "refinement_candidate": "underspecified_intent"},
            "underspecified_intent",
        ),
        ({"classification": "non_discriminating"}, "contract_weak"),
        ({"classification": "vacuous_or_weak"}, "contract_weak"),
        ({"classification": "unsupported"}, "inconclusive"),
        ({}, "inconclusive"),
    ],
)
def test_failure_stage_reports_where_the_final_outcome_stopped(fields, expected):
    row = {"classification": "inconclusive", "generation": "provided", **fields}
    assert _failure_stage(row) == expected


def evidence(*, refuted=False):
    status = "failed" if refuted else "verified"
    z3 = "sat" if refuted else "unsat"
    code = int(refuted)
    return code, {
        "atom": "increment",
        "status": "failed" if refuted else "success",
        "outcome_class": "refuted" if refuted else "passed",
        "exit_code": code,
        "context_reachability": "reachable",
        "skipped_clauses": 0,
        "diagnostics": [],
        "ensures_outcomes": [{"outcome": "fails_on_some_inputs" if refuted else "proved"}],
    }, {"all_verified": not refuted, "atoms": [{"name": "increment", "status": status,
                                                "encoding": "int",
                                                "acceptance_path": "not_accepted" if refuted else "fresh_z3",
                                                "z3_check_result": z3, "z3_result_class": z3}]}


@pytest.mark.parametrize("refuted", [False, True])
def test_agreeing_core_evidence(refuted):
    assert verification_outcome(*evidence(refuted=refuted), "increment") == ("refutation" if refuted else "proof")


def test_always_false_is_a_refutation():
    code, report, cert = evidence(refuted=True)
    report["ensures_outcomes"][0]["outcome"] = "always_false"
    assert verification_outcome(code, report, cert, "increment") == "refutation"


@pytest.mark.parametrize(
    "target,change,expected",
    [
        ("report", {"outcome_class": "unknown"}, "unknown"),
        ("report", {"outcome_class": "timeout"}, "timeout"),
        ("report", {"outcome_class": "unsupported_fragment"}, "unsupported"),
        ("report", {"skipped_clauses": 1}, "unknown"),
        ("report", {"ensures_outcomes": [{"outcome": "unknown"}]}, "unknown"),
        ("report", {"ensures_outcomes": []}, "unknown"),
        ("report", {"context_reachability": "unreachable"}, "unknown"),
        ("report", {"diagnostics": [{"tags": ["z3_unknown"]}]}, "unknown"),
        ("cert", {"atoms": []}, "unknown"),
        ("atom", {"z3_check_result": "unknown"}, "unknown"),
        ("atom", {"z3_result_class": "timeout"}, "unknown"),
        ("atom", {"z3_check_result": "skipped"}, "unknown"),
        ("atom", {"acceptance_path": "trusted"}, "unknown"),
        ("atom", {"acceptance_path": "project_cache_reuse"}, "unknown"),
        ("atom", {"name": "different"}, "unknown"),
    ],
)
def test_no_false_proof(target, change, expected):
    code, report, cert = evidence()
    {"report": report, "cert": cert, "atom": cert["atoms"][0]}[target].update(change)
    assert verification_outcome(code, report, cert, "increment") == expected


def test_timeout_and_missing_certificate_never_prove():
    code, report, cert = evidence()
    assert verification_outcome(None, report, cert, "increment") == "timeout"
    assert verification_outcome(code, report, None, "increment") == "unknown"


def test_empty_clause_evidence_requires_actual_literal_true():
    code, report, cert = evidence()
    report["ensures_outcomes"] = []
    cert["atoms"][0]["ensures"] = "true"
    assert verification_outcome(code, report, cert, "increment") == "unknown"
    assert verification_outcome(code, report, cert, "increment", literal_true=True) == "proof"


def _cases(tmp_path):
    (tmp_path / "generated.mm").write_bytes(
        b"atom increment(x: i64) -> i64 requires: true; ensures: true; body: 9000;\n"
    )
    (tmp_path / "review.json").write_text(json.dumps({
        "source": "original successor specification", "ensures": "result == x + 1",
    }))
    return {
        "id": "increment", "target_signature": "atom increment(x: i64) -> i64",
        "domain": "x >= 0 && x <= 1000", "fixed_body": "x + 1", "buggy_body": "x - 1",
        "generated": "generated.mm", "review": "review.json", "human_edit_count": 1,
    }


def _manifest(tmp_path, cases):
    manifest = tmp_path / "corpus.json"
    manifest.write_text(json.dumps({"schema": "mumei-agent.field-corpus/v1", "cases": cases}))
    return manifest


@pytest.fixture
def fake_core(monkeypatch):
    calls = []

    def run(command, *, cwd, **kwargs):
        source = (cwd / "input.mm").read_text()
        calls.append((command[1], source))
        assert "9000" not in source
        if command[1] == "controls":
            survives = "ensures: result >= 0;" in source
            return subprocess.CompletedProcess(command, 0, json.dumps({"atoms": [{
                "name": "increment", "status": "weak" if survives else "discriminating", "tested": 1,
                "killed": int(not survives), "survived": int(survives), "unanalyzable": 0,
                "mutants": [{"id": "change", "outcome": "survived" if survives else "killed"}],
            }]}).encode())
        refuted = "result == x + 1" in source and "body: x - 1;" in source
        code, report, cert = evidence(refuted=refuted)
        (cwd / "proof.json").write_text(json.dumps(cert))
        return subprocess.CompletedProcess(command, code, json.dumps(report).encode())

    monkeypatch.setattr("agent.field_effectiveness.subprocess.run", run)
    return calls


def test_reviewed_refinement_strengthens_a_proving_weak_contract(tmp_path, fake_core):
    manifest = _manifest(tmp_path, [_cases(tmp_path), {"id": "aliasing", "exclusion": "aliasing"}])
    output = tmp_path / "out"
    report = measure(manifest, output, Path(sys.executable), 1)
    assert report["passed"]
    row, excluded = report["rows"]
    assert [a["classification"] for a in row["attempts"]] == ["vacuous_or_weak", "discriminating"]
    assert row["attempts"][0]["verification"] == {"fixed": "proof", "buggy": "proof"}
    assert row["attempts"][1]["verification"] == {"fixed": "proof", "buggy": "refutation"}
    assert sum(command == "controls" for command, _ in fake_core) == 2
    assert excluded["verification"] == "out_of_profile"
    assert row["failure_stage"] == "none"
    assert excluded["failure_stage"] == "out_of_profile"
    assert row["correspondence_status"] == excluded["correspondence_status"] == "unchecked"
    summary = report["summary"]
    assert summary["failure_stage"] == {
        "none": 1, "out_of_profile": 1, "generation": 0, "domain_overstrict": 0,
        "postcondition_overstrict": 0, "underspecified_intent": 0, "contract_weak": 0, "inconclusive": 0,
    }
    assert summary["underspecified_intent_cases"] == []
    assert summary["initial_verification"]["proof"] == 2
    assert summary["verification"]["refutation"] == 1
    assert summary["verification"]["out_of_profile"] == 2
    assert summary["domain_checks"]["proof"] == 1
    assert summary["human_edit_count"] == summary["applied_reviewed_clauses"] == 1
    assert summary["signature_match"]["rate"] == summary["mutation_discrimination"]["rate"] == 1
    assert report["wall_seconds"] >= 0
    assert json.loads((output / "report.json").read_bytes()) == report
    artifacts = {p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()}
    assert set(report["artifact_sha256"]) == artifacts - {"report.json"}
    for path, digest in report["artifact_sha256"].items():
        assert digest == hashlib.sha256((output / path).read_bytes()).hexdigest()


def test_unreviewed_weakness_returns_intent_candidate(tmp_path, fake_core):
    case = _cases(tmp_path)
    del case["review"]
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    assert not report["passed"]
    assert report["rows"][0]["refinement_candidate"] == "underspecified_intent"
    assert len(report["rows"][0]["attempts"]) == 1
    assert report["rows"][0]["failure_stage"] == "underspecified_intent"
    assert report["summary"]["failure_stage"]["underspecified_intent"] == 1
    assert report["summary"]["underspecified_intent_cases"] == ["increment"]


def test_underspecified_intent_case_ids_are_sorted(tmp_path, fake_core):
    case = _cases(tmp_path)
    del case["review"]
    manifest = _manifest(tmp_path, [{**case, "id": "z"}, {**case, "id": "a"}])
    report = measure(manifest, tmp_path / "out", Path(sys.executable), 1)
    assert [row["id"] for row in report["rows"]] == ["z", "a"]
    assert report["summary"]["underspecified_intent_cases"] == ["a", "z"]


@pytest.mark.parametrize(
    "expected,generated_contract",
    [
        ("domain_overstrict", "requires: x > 0; ensures: true;"),
        ("postcondition_overstrict", "requires: true; ensures: result == x - 1;"),
    ],
)
def test_report_separates_domain_and_postcondition_overstrictness(
    tmp_path, fake_core, monkeypatch, expected, generated_contract,
):
    case = _cases(tmp_path)
    (tmp_path / "generated.mm").write_text(
        f"atom increment(x: i64) -> i64 {generated_contract} body: 9000;"
    )
    run = subprocess.run

    def with_refutation(command, *, cwd, **kwargs):
        source = (cwd / "input.mm").read_text()
        if command[1] == "verify" and (
            "ensures: x > 0;" in source
            or ("ensures: result == x - 1;" in source and "body: x + 1;" in source)
        ):
            code, report, cert = evidence(refuted=True)
            (cwd / "proof.json").write_text(json.dumps(cert))
            return subprocess.CompletedProcess(command, code, json.dumps(report).encode())
        return run(command, cwd=cwd, **kwargs)

    monkeypatch.setattr("agent.field_effectiveness.subprocess.run", with_refutation)
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    row, = report["rows"]
    assert row["classification"] == "overstrict"
    assert row["failure_stage"] == expected
    assert report["summary"]["failure_stage"][expected] == 1
    outcomes = row["attempts"][0]["verification"]
    if expected == "domain_overstrict":
        assert row["domain_check"] == "refutation"
        assert outcomes == {"fixed": "not_run", "buggy": "not_run"}
        assert not fake_core
    else:
        assert row["domain_check"] == "proof"
        assert outcomes == {"fixed": "refutation", "buggy": "proof"}
    assert not report["passed"]


def test_rust_heldout_fixture_exercises_review_and_missing_intent(tmp_path, monkeypatch):
    manifest = Path(__file__).parent / "fixtures" / "field_effectiveness" / "rust_heldout_corpus.json"

    def verify(_probe, directory, source, atom, *, literal_true, vacuity=False):
        if atom == "page_offset_in_bounds":
            assert "requires: len >= 0;" in source
            if directory.name != "domain":
                op = "<=" if directory.name == "buggy" else "<"
                assert f"body: offset >= 0 && offset {op} len;" in source
            assert literal_true
            return "proof", vacuity, "int"
        assert atom == "checked_withdraw_guard"
        assert "requires: balance >= 0;" in source
        assert "body: false;" not in source or directory.name == "domain"
        if literal_true:
            return "proof", vacuity, "int"
        assert "ensures: result == (amount > 0 && amount <= balance);" in source
        if directory.name == "buggy":
            assert "body: amount > 0 && amount < balance;" in source
            return "refutation", False, "int"
        assert "body: amount > 0 && amount <= balance;" in source
        return "proof", False, "int"

    def mutation(_probe, directory, source, atom):
        return {"status": "weak", "survived": 1} if "ensures: true;" in source else {
            "status": "discriminating", "killed": 1,
        }

    monkeypatch.setattr("agent.field_effectiveness.CoreProbe.verify", verify)
    monkeypatch.setattr("agent.field_effectiveness.CoreProbe.mutation", mutation)
    report = measure(manifest, tmp_path / "out", Path(sys.executable), 1)
    by_id = {row["id"]: row for row in report["rows"]}
    reviewed = by_id["rust-checked-withdraw-guard"]
    assert [attempt["classification"] for attempt in reviewed["attempts"]] == [
        "vacuous_or_weak", "discriminating",
    ]
    assert reviewed["failure_stage"] == "none"
    missing_intent = by_id["rust-page-offset-in-bounds"]
    assert [attempt["classification"] for attempt in missing_intent["attempts"]] == ["vacuous_or_weak"]
    assert missing_intent["failure_stage"] == "underspecified_intent"
    assert report["summary"]["underspecified_intent_cases"] == ["rust-page-offset-in-bounds"]
    assert all(row["correspondence_status"] == "unchecked" for row in by_id.values())
    assert not report["passed"]


def test_structured_and_solidity_corpus_transplants_both_projections(tmp_path, monkeypatch):
    manifest = Path(__file__).parent / "fixtures" / "field_effectiveness" / "structured_and_solidity_corpus.json"
    cases = {case["target_signature"].split("(")[0][5:]: case for case in json.loads(manifest.read_text())["cases"]}
    seen = set()

    def verify(_probe, directory, source, atom, *, literal_true, vacuity=False):
        case = cases[atom]
        assert f"requires: {case['domain']};" in source
        seen.add((atom, directory.name))
        if directory.name == "domain":
            return "proof", False, "int"
        side = "fixed" if vacuity else directory.name
        assert f"body: {case[f'{side}_body']};" in source
        assert not literal_true
        return ("refutation" if side == "buggy" else "proof"), False, "int"

    def mutation(_probe, directory, source, atom):
        assert f"body: {cases[atom]['fixed_body']};" in source
        return {"status": "discriminating", "tested": 1, "killed": 1}

    monkeypatch.setattr("agent.field_effectiveness.CoreProbe.verify", verify)
    monkeypatch.setattr("agent.field_effectiveness.CoreProbe.mutation", mutation)
    report = measure(manifest, tmp_path / "out", Path(sys.executable), 1)
    assert report["passed"]
    assert {row["id"] for row in report["rows"]} == {
        "cpython-calendar", "solidity-owner-or-approved", "solidity-spend-within-limits", "solidity-fee-within-cap",
    }
    assert all(row["classification"] == "discriminating" and row["failure_stage"] == "none" for row in report["rows"])
    assert seen == {(atom, stage) for atom in cases for stage in ("domain", "fixed", "buggy", "vacuity")}


@pytest.mark.parametrize("source", [
    "x + 1",
    "{ x }",
    "if x <= 0 { 0 } else { x }",
    "{ let n = x + 1; n }",
    "{ let ok = flag => x >= 0; ok && x > (0 - 1) }",
    "{\nlet n = x + 1;\nlet ok = n <= 5;\n!(ok && flag)\n}",
    "{ let n = if flag { x } else { 0 }; let next = n + 1; if next != 0 { next } else { n } }",
    "{ let n = if flag { 1 } else if x > 0 { 2 } else { 3 }; n }",
], ids=["scalar", "braced-scalar", "conditional", "one-let", "implication", "mixed-locals", "conditional-let", "else-if"])
def test_scalar_bodies_admit_sequential_immutable_bindings(source):
    names = {"x", "flag"}
    assert _expression(f"  {source}\n", names, body=True) == source
    assert names == {"x", "flag"}


def test_scalar_body_and_condition_allow_contextual_keyword_parameter():
    names = {"consume"}
    condition = "consume >= 0"
    body = "{ let remaining = consume - 1; remaining }"
    assert _expression(condition, names) == condition
    assert _expression(body, names, body=True) == body


@pytest.mark.parametrize("source", [
    None, "", " " * 4097 + "x", "{ " + "(" * 80 + "x" + ")" * 80 + " }",
    "{ let café = x; x }", "{ let n = x\u00a0+ 1; n }", "{ let n = x\x1c + 1; n }",
    "{}", "{ let n = x; }", "{ let n = x; n; }", "{; x }",
    "{ let n = x; let ok = true; }", "{ let n = x;; n }", "{ let n = x n }",
    "let n = x; n", "{ let n = y; let y = x; n }", "{ let n = n; n }",
    "{ let x = 0; x }", "{ let n = x; let n = 1; n }",
    "{ let result = x; result }", "{ let true = x; x }", "{ let extern = x; x }",
    "{ let task_group = x; x }", "{ let return = x; x }", "{ let mut n = x; n }",
    "{ let n: f64 = x; n }", "{ let n = 1.0; n }", "{ let n = (x, x); n }",
    "{ let n = &x; n }", "{ let n = [x]; n }", "{ let n = x; n = 0; n }",
    "{ let n = x; n = 0 }", "x = 0", "if flag { x = 0 } else { x }",
    "{ let n = if flag { x = 0 } else { x }; n }",
    "{ let n = if flag { let k = x; k } else { x }; n }",
    "if flag { 1 } + 2 else { 3 }", "if flag 1 else { 3 }", "if flag { 1 } else 3",
    "{ let n = if flag { x x } else { x }; n }", "{ let n = x; {{n} n} }",
    "{ let n = x(x); n }", "{ let n = call x(x); n }", "{ let n = x::ffi(); n }",
    "{ let n = if x (x) else { 0 }; n }", "{ let n = x < flag > (x); n }",
    "{ let n = x < (flag) > (x); n }", "{ let n = x < flag < x >> (x); n }",
    "{ let n = x < flag > { x }; n }", "{ let N = x; if N { x } else { 0 } }",
    "{ let n = perform x(x); n }", "{ let n = x; import x; n }",
    "{ let n = x; while flag { n } }", "{ let n = x; for x in n { n } }",
    "{ let n = x; loop { n } }", "{ let n = x; return n }",
    "{ let n = x; // ignored\n n }", "{ let n = x /* ignored */; n }",
    "{ let n = x; n }; atom n() -> i64 body: 1",
], ids=[
    "non-string", "empty", "too-long", "too-deep",
    "unicode-name", "unicode-space", "ascii-separator",
    "empty-block", "missing-tail", "trailing-semicolon", "leading-semicolon",
    "lets-only", "double-semicolon", "missing-semicolon",
    "unbraced-let", "forward-reference", "self-reference",
    "parameter-shadow", "local-shadow",
    "result", "literal-name", "extern", "task-group", "return-name", "let-mut",
    "typed-let", "float", "tuple",
    "borrow", "array", "assignment-statement",
    "assignment-tail", "bare-assignment", "conditional-assignment",
    "assignment-in-rhs", "nested-let",
    "operator-before-else", "unbraced-then", "unbraced-else", "multiple-branch-exprs", "multiple-block-exprs",
    "direct-call", "call-keyword", "qualified-call",
    "call-in-if-test", "generic-call", "tuple-type-call", "nested-generic-call",
    "generic-struct", "struct-in-if-test",
    "effect-call", "import", "while", "for", "loop", "return",
    "line-comment", "block-comment", "trailing-atom",
])
def test_scalar_bodies_reject_non_scalar_or_out_of_scope_syntax(source):
    with pytest.raises(ValueError):
        _expression(source, {"x", "flag"}, body=True)


@pytest.mark.parametrize(
    "source",
    ["{ let n = x; n > 0 }", "{ x > 0 }", "if flag { true } else { false }", "x > 0;"],
    ids=["let", "block", "conditional", "semicolon"],
)
def test_conditions_remain_expression_only(source):
    with pytest.raises(ValueError):
        _expression(source, {"x", "flag"})


def test_conditions_preserve_scalar_implications():
    condition = "(x >= 0 => result >= x) && (x < 0 => result == 0)"
    assert _expression(condition, {"x", "result"}) == condition


@pytest.mark.parametrize("surface", ["domain", "fixed_body", "buggy_body", "requires", "ensures", "review"])
def test_unsupported_projection_or_contract_never_runs_core(tmp_path, fake_core, surface):
    case = _cases(tmp_path)
    if surface in {"fixed_body", "buggy_body"}:
        case[surface] = "{ let n = x; n = n + 1 }"
    elif surface == "domain":
        case[surface] = "{ let n = x; n >= 0 }"
    elif surface == "review":
        (tmp_path / "review.json").write_text(json.dumps({
            "source": "original successor specification",
            "ensures": "{ let n = x + 1; result == n }",
        }))
    else:
        artifact = tmp_path / "generated.mm"
        artifact.write_text(artifact.read_text().replace(f"{surface}: true", f"{surface}: {{ x > 0 }}"))
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    assert report["rows"][0]["generation"] == "unsupported"
    assert report["rows"][0]["failure_stage"] == "generation"
    assert not report["passed"]
    assert not fake_core


@pytest.mark.parametrize("fixed,buggy", [("int", "bv64"), ("bv64", "bv64"), ("int", None)])
def test_incompatible_or_missing_integer_encodings_do_not_discriminate(tmp_path, fake_core, monkeypatch, fixed, buggy):
    case = _cases(tmp_path)
    (tmp_path / "generated.mm").write_text(
        "atom increment(x: i64) -> i64 ensures: result == x + 1; body: x;"
    )
    run = subprocess.run

    def with_encodings(command, *, cwd, **kwargs):
        result = run(command, cwd=cwd, **kwargs)
        source = (cwd / "input.mm").read_text()
        if command[1] == "verify" and "ensures: result == x + 1;" in source:
            certificate = cwd / "proof.json"
            data = json.loads(certificate.read_bytes())
            row = data["atoms"][0]
            encoding = buggy if "body: x - 1;" in source else fixed
            if encoding is None:
                del row["encoding"]
            else:
                row["encoding"] = encoding
            certificate.write_text(json.dumps(data))
        return result

    monkeypatch.setattr("agent.field_effectiveness.subprocess.run", with_encodings)
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    row = report["rows"][0]
    assert row["domain_integer_encoding"] == "int"
    assert row["attempts"][0]["integer_encodings"] == {"fixed": fixed, "buggy": buggy}
    assert row["attempts"][0]["verification"] == {"fixed": "proof", "buggy": "refutation"}
    assert row["classification"] == "inconclusive"
    assert not report["passed"]


def test_surviving_mutant_drives_reviewed_strengthening(tmp_path, fake_core):
    case = _cases(tmp_path)
    (tmp_path / "generated.mm").write_text(
        "atom increment(x: i64) -> i64 requires: true; ensures: result >= 0; body: 9000;"
    )
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    first, second = report["rows"][0]["attempts"]
    assert first["mutation"]["survived"] == 1
    assert not first["vacuity_signal"]
    assert first["classification"] == "vacuous_or_weak"
    assert second["classification"] == "discriminating"
    assert any("ensures: (result >= 0) && (result == x + 1);" in source for _, source in fake_core)


@pytest.mark.parametrize("field,value,status", [
    ("target_signature", "atom other(x: i64) -> i64", "signature_mismatch"),
    ("fixed_body", "x; atom injected() -> i64", "unsupported"),
    ("generated", None, "missing"),
])
def test_unevaluable_inputs_do_not_run_core(tmp_path, fake_core, field, value, status):
    case = _cases(tmp_path)
    case[field] = value
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    assert report["summary"]["generation"][status] == 1
    assert report["rows"][0]["failure_stage"] == "generation"
    assert report["rows"][0]["correspondence_status"] == "unchecked"
    assert not report["passed"]
    assert not fake_core


def test_additional_atoms_are_not_transplanted(tmp_path, fake_core):
    case = _cases(tmp_path)
    source = tmp_path / "generated.mm"
    source.write_text(source.read_text() + "atom helper() -> i64 body: 0;\n")
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    assert report["rows"][0]["signature_match"] is True
    assert report["rows"][0]["classification"] == "unsupported"
    assert not fake_core


def test_comments_empty_effects_first_and_repeated_conditions(tmp_path, fake_core):
    case = _cases(tmp_path)
    (tmp_path / "generated.mm").write_text(
        "// atom ignored(x: i64) -> i64;\n"
        "atom increment(x: i64) -> i64\n"
        "effects: []; // before the conditions\n"
        "requires: x >= 0;\n"
        "ensures: result >= 0;\n"
        "requires: x <= 1000; // both bounds must survive\n"
        "ensures: result == x + 1;\n"
        "body: 9000;\n"
    )
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    assert report["rows"][0]["signature_match"] is True
    assert report["passed"]
    assert "ensures: (x >= 0) && (x <= 1000);" in fake_core[0][1]
    paired_inputs = [source for command, source in fake_core if command == "verify" and "body: 0;" not in source]
    assert len(paired_inputs) == 3
    assert all("ensures: (result >= 0) && (result == x + 1);" in source for source in paired_inputs)


@pytest.mark.parametrize("clause", ["effects: [Log];", "requires: ;", "semantics: bitvec;"])
def test_unsupported_clause_cannot_be_silently_skipped(tmp_path, fake_core, clause):
    case = _cases(tmp_path)
    (tmp_path / "generated.mm").write_text(f"atom increment(x: i64) -> i64 {clause} body: 9000;")
    report = measure(_manifest(tmp_path, [case]), tmp_path / "out", Path(sys.executable), 1)
    assert report["rows"][0]["classification"] == "unsupported"
    assert not fake_core


def test_empty_and_invalid_corpus(tmp_path, fake_core):
    report = measure(_manifest(tmp_path, []), tmp_path / "out", Path(sys.executable), 1)
    assert not report["passed"]
    assert report["summary"]["signature_match"] == {"numerator": 0, "denominator": 0, "rate": None}
    assert not any(report["summary"]["failure_stage"].values())
    assert report["summary"]["underspecified_intent_cases"] == []
    with pytest.raises(ValueError, match="duplicate"):
        case = _cases(tmp_path)
        measure(_manifest(tmp_path, [case, case]), tmp_path / "out2", Path(sys.executable), 1)
    assert not fake_core


@pytest.mark.parametrize("artifact", ["stdout.json", "proof.json"])
def test_private_core_output_is_withheld_and_never_used(tmp_path, monkeypatch, artifact):
    sentinel = "not-a-real-key-sentinel"
    monkeypatch.setenv("LLM_API_KEY", sentinel)

    def run(command, *, cwd, env, **kwargs):
        assert "LLM_API_KEY" not in env
        code, report, cert = evidence()
        leaking = report if artifact == "stdout.json" else cert
        leaking["location"] = str(tmp_path / "private-file")
        (cwd / "proof.json").write_text(json.dumps(cert))
        return subprocess.CompletedProcess(command, code, json.dumps(report).encode())

    monkeypatch.setattr("agent.field_effectiveness.subprocess.run", run)
    output = tmp_path / "out"
    report = measure(_manifest(tmp_path, [_cases(tmp_path)]), output, Path(sys.executable), 1)
    assert report["rows"][0]["domain_check"] == "unknown"
    assert report["rows"][0]["failure_stage"] == "inconclusive"
    assert not report["passed"]
    directory = output / "case-0000" / "domain"
    assert not (directory / artifact).exists()
    assert json.loads((directory / "run.json").read_bytes())["withheld_artifacts"] == [artifact]
    for path in output.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert str(tmp_path).encode() not in data
            assert sentinel.encode() not in data

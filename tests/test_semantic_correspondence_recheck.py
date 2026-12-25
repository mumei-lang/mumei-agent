from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

from agent import semantic_correspondence_recheck as recheck

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/semantic_correspondence/clamp_nonnegative"
REPORT_SCHEMA = json.loads(
    (ROOT / "schema/semantic-correspondence-report-v1.schema.json").read_text()
)
SOURCE = (FIXTURE / "source.mm").read_text()
SOLVER = (FIXTURE / "solver-input.smt2").read_text()
ENSURES = "(x < 0 => result == 0) && (x >= 0 => result == x)"
BODY = "{ if x < 0 { 0 } else { x } }"
ZERO = "#x0000000000000000"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dump(document: dict) -> bytes:
    return (json.dumps(document, separators=(",", ":")) + "\n").encode()


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _evaluate(bundle: Path) -> dict:
    report = recheck.evaluate_bundle(bundle)
    jsonschema.validate(report, REPORT_SCHEMA)
    return report


def _bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    shutil.copytree(FIXTURE, bundle)
    return bundle


def _rebind(bundle: Path, contract_edit=None, manifest_edit=None) -> None:
    """Refresh every digest so only the intended semantic defect remains."""
    contract = _load(bundle / "semantic-contract.json")
    source = (bundle / "source.mm").read_bytes()
    solver = (bundle / "solver-input.smt2").read_bytes()
    contract["source_sha256"] = _sha(source)
    contract["transformation"]["output_identity"] = _sha(solver)
    if contract_edit:
        contract_edit(contract)
    (bundle / "semantic-contract.json").write_bytes(_dump(contract))
    manifest = _load(bundle / "correspondence-manifest.json")
    manifest["atom"] = contract["atom"]
    manifest["obligation_id"] = contract["obligation_id"]
    for key, name in (
        ("source", "source.mm"),
        ("semantic_contract", "semantic-contract.json"),
        ("solver_input", "solver-input.smt2"),
    ):
        data = (bundle / name).read_bytes()
        manifest[key] = {"sha256": _sha(data), "size_bytes": len(data)}
    if manifest_edit:
        manifest_edit(manifest)
    (bundle / "correspondence-manifest.json").write_bytes(_dump(manifest))


def _identity_edit(atom, params, ensures_text, body_text):
    def edit(contract):
        identity = json.dumps(
            {
                "ensures": ensures_text,
                "params": [{"name": name, "type": "i64"} for name in params],
                "profile": "mumei.pure-i64-comparison/v1",
                "requires": "true",
                "return_type": "i64",
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        contract["atom"] = atom
        contract["specification_sha256"] = _sha(identity)
        contract["obligation_id"] = f"{atom}:postcondition:{_sha(identity)}"
        contract["implementation_sha256"] = _sha(body_text.encode())
        contract["specification"]["binders"] = [
            {"name": name, "type": "i64"} for name in params
        ]
        contract["specification"]["ensures"] = ensures_text

    return edit


def _script(params: int, ensures: str) -> str:
    declarations = "".join(
        f"(declare-fun input_{index} () (_ BitVec 64))\n" for index in range(params)
    )
    return (
        f"(set-logic QF_BV)\n{declarations}"
        f"(assert (and true (not {ensures})))\n(check-sat)\n"
    )


def _custom(tmp_path, source, solver, params, ensures_text, body_text) -> dict:
    bundle = _bundle(tmp_path)
    (bundle / "source.mm").write_text(source)
    (bundle / "solver-input.smt2").write_text(solver)
    _rebind(bundle, _identity_edit("f", params, ensures_text, body_text))
    return _evaluate(bundle)


def _atom(ensures: str, body: str, params: str = "x: i64") -> str:
    return (
        f"atom f({params}) -> i64\nrequires: true;\n"
        f"ensures: {ensures};\nbody: {body};\n"
    )


def test_exporter_fixture_validates_deterministically(tmp_path):
    bundle = _bundle(tmp_path)
    report = _evaluate(bundle)

    assert report["outcome"] == "validated"
    assert report["failure_reasons"] == []
    assert all(report["checks"].values())
    contract = _load(bundle / "semantic-contract.json")
    assert report["obligation_id"] == contract["obligation_id"]
    assert report["solver_input_sha256"] == _sha(SOLVER.encode())
    assert report["canonical_solver_input_sha256"] == _sha(SOLVER.encode())
    assert report["validator"]["implementation_sha256"] == _sha(
        Path(recheck.__file__).read_bytes()
    )
    assert report == _evaluate(FIXTURE)
    assert str(tmp_path) not in json.dumps(report)


def test_comments_and_whitespace_are_the_only_normalization(tmp_path):
    bundle = _bundle(tmp_path)
    noisy = "; handwritten ( comment\n" + SOLVER.replace(" ", " \t\r\n ")
    (bundle / "solver-input.smt2").write_text(noisy)
    _rebind(bundle)
    report = _evaluate(bundle)

    assert report["outcome"] == "validated"
    assert report["solver_input_sha256"] == _sha(noisy.encode())
    assert report["canonical_solver_input_sha256"] == _sha(SOLVER.encode())


ACCEPTED = {
    "chain": (
        _atom("0 <= result < 10", "{ x }"),
        f"(and (bvsle {ZERO} input_0) (bvslt input_0 #x000000000000000a))",
        "0 <= result < 10",
        "{ x }",
    ),
    "precedence": (
        _atom("x < 1 => x < 2 => x < 3 || x < 4 && x < 5", "x"),
        "(=> (=> (bvslt input_0 #x0000000000000001) "
        "(bvslt input_0 #x0000000000000002)) "
        "(or (bvslt input_0 #x0000000000000003) "
        "(and (bvslt input_0 #x0000000000000004) "
        "(bvslt input_0 #x0000000000000005))))",
        "x < 1 => x < 2 => x < 3 || x < 4 && x < 5",
        "x",
    ),
    "not_and_negative_literal": (
        _atom("!(x != -1) || (result) > x", "{ if !(x < 0) { -1; } else { x; } }"),
        "(or (not (not (= input_0 #xffffffffffffffff))) "
        "(bvsgt (ite (not (bvslt input_0 #x0000000000000000)) "
        "#xffffffffffffffff input_0) input_0))",
        "!(x != - 1) ||(result) > x",
        "{ if !(x < 0) { - 1; } else { x; } }",
    ),
    "unused_result": (
        _atom("true", "x"),
        "true",
        "true",
        "x",
    ),
}


@pytest.mark.parametrize("case", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_independent_reencoding_accepts_canonical_forms(tmp_path, case):
    source, ensures, ensures_text, body_text = case
    report = _custom(
        tmp_path, source, _script(1, ensures), ["x"], ensures_text, body_text
    )

    assert report["failure_reasons"] == []
    assert report["outcome"] == "validated"


def test_zero_parameter_atom(tmp_path):
    report = _custom(
        tmp_path,
        _atom("result == 007", "7", params=""),
        _script(0, "(= #x0000000000000007 #x0000000000000007)"),
        [],
        "result == 7",
        "7",
    )

    assert report["outcome"] == "validated"


UNSUPPORTED_BODIES = {
    "call": "g(x)",
    "array": "x[0]",
    "loop": "{ while x < 0 invariant: true { x } }",
    "effect": "perform Log.write(x)",
    "addition": "x + 1",
    "multiplication": "x * 2",
    "division": "x / 2",
    "shift": "x << 1",
    "bitand": "x & 1",
    "negated_variable": "-x",
    "spaced_negation": "- 1",
    "float": "1.5",
    "exponent": "1e3",
    "out_of_range": "9223372036854775808",
    "let": "{ let y = x; y }",
    "two_statements": "{ x; x }",
    "nested_block": "{ { x } }",
    "else_if": "if x < 0 { 0 } else if x < 1 { 1 } else { x }",
    "unbraced_branch": "if x < 0 0 else { x }",
    "missing_else": "{ if x < 0 { 0 } }",
    "struct": "X { a: x }",
    "boolean_body": "true",
    "result_in_body": "result",
    "unbound": "y",
    "chain_in_condition": "{ if 0 < x < 1 { 0 } else { x } }",
    "generic_call": "{ if x < x > (x) { 0 } else { x } }",
    "condition_call": "{ if x (false) else true { 0 } else { x } }",
    "cast": "x as i64",
    "string": '"x"',
    "control_space": "x\x1c",
}

UNSUPPORTED_ENSURES = {
    "forall": "forall(i, 0, 1, true)",
    "exists": "exists(i, 0, 1, true)",
    "call": "g(result) == x",
    "arithmetic": "result == x + 0",
    "bare_result": "result",
    "bare_param": "x",
    "conditional": "if true { true } else { false }",
    "nested_comparison": "0 < (x < 1) < 2",
    "boolean_operand": "(x && x) == 0",
    "trailing_tokens": "x == 0 x",
    "generic_call": "result < result > (x)",
    "tuple_type_argument": "result < (0) > (x) >= x",
}


@pytest.mark.parametrize(
    ("ensures", "body"),
    [("true", body) for body in UNSUPPORTED_BODIES.values()]
    + [(ensures, "x") for ensures in UNSUPPORTED_ENSURES.values()],
    ids=[f"body-{name}" for name in UNSUPPORTED_BODIES]
    + [f"ensures-{name}" for name in UNSUPPORTED_ENSURES],
)
def test_unsupported_source_constructs(tmp_path, ensures, body):
    bundle = _bundle(tmp_path)
    (bundle / "source.mm").write_text(_atom(ensures, body))
    _rebind(bundle)
    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert report["failure_reasons"] == ["unsupported_source_construct"]
    assert report["checks"]["source_profile_valid"] is False


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        (SOURCE.replace("requires: true", "requires: x > 0"), "vacuity"),
        (SOURCE.replace("requires: true", "requires: (true)"), "vacuity"),
        (SOURCE.replace("requires: true;\n", ""), "profile"),
        (SOURCE + "atom g() -> i64 requires: true; ensures: true; body: 0;", "profile"),
        (SOURCE.replace("x: i64", "x: u64"), "profile"),
        (SOURCE.replace("-> i64", "-> i32"), "profile"),
        (SOURCE.replace("x: i64", "result: i64"), "profile"),
        (SOURCE.replace("x: i64", "x: i64, x: i64"), "profile"),
        (
            _atom(
                "true", "x", ", ".join(["x: i64"] + [f"p{i}: i64" for i in range(16)])
            ),
            "profile",
        ),
        (_atom("true", "(" * 49 + "x" + ")" * 49), "profile"),
        (_atom("!" * 49 + "true", "x"), "profile"),
        (_atom(" && ".join(["true"] * 250), "x"), "profile"),
        ("trusted " + SOURCE, "unsupported"),
        ("fn " + SOURCE, "unsupported"),
    ],
    ids=[
        "requires-comparison",
        "requires-parenthesized",
        "requires-missing",
        "second-atom",
        "unsigned-param",
        "narrow-return",
        "result-param",
        "duplicate-param",
        "too-many-params",
        "nesting",
        "prefix-run",
        "tokens",
        "trusted-marker",
        "leading-keyword",
    ],
)
def test_source_profile_failures(tmp_path, source, reason):
    bundle = _bundle(tmp_path)
    (bundle / "source.mm").write_text(source)
    _rebind(bundle)
    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert report["failure_reasons"] == [
        {
            "vacuity": "vacuity_control_unsupported",
            "profile": "source_profile_violation",
            "unsupported": "unsupported_source_construct",
        }[reason]
    ]


MISMATCH = "solver_input_reencoding_mismatch"
DECLARATION = "solver_input_declaration_mismatch"
UNBOUND = "solver_input_unbound_symbol"
LOGIC = "solver_input_logic_mismatch"
CONTRACT = "solver_input_contract_violation"
DECLARE = "(declare-fun input_0 () (_ BitVec 64))\n"


@pytest.mark.parametrize(
    ("solver", "reasons"),
    [
        (SOLVER.replace("bvslt", "bvsgt"), [MISMATCH]),
        (SOLVER.replace("bvslt", "bvult"), [MISMATCH]),
        (SOLVER.replace("bvsge", "bvuge"), [MISMATCH]),
        (SOLVER.replace("(not (and", "(and (and"), [MISMATCH]),
        (SOLVER.replace("(and true (not", "(and true (and"), [MISMATCH]),
        (SOLVER.replace(f"{ZERO} input_0)", f"input_0 {ZERO})"), [MISMATCH]),
        (
            SOLVER.replace(
                f"(ite (bvslt input_0 {ZERO}) {ZERO} input_0)",
                f"(ite (bvslt input_0 {ZERO}) input_0 {ZERO})",
            ),
            [MISMATCH],
        ),
        (
            SOLVER.replace(
                f"(= (ite (bvslt input_0 {ZERO}) {ZERO} input_0) input_0)",
                "(= input_0 input_0)",
            ),
            [MISMATCH],
        ),
        (SOLVER.replace("BitVec 64", "BitVec 32"), [DECLARATION]),
        (SOLVER.replace("(_ BitVec 64)", "Int"), [DECLARATION]),
        (SOLVER.replace(DECLARE, DECLARE * 2), [DECLARATION]),
        (
            SOLVER.replace(DECLARE, DECLARE + DECLARE.replace("_0", "_1")),
            [DECLARATION],
        ),
        (SOLVER.replace(DECLARE, ""), [DECLARATION, UNBOUND]),
        (SOLVER.replace("input_0) input_0", "input_0) y"), [UNBOUND, MISMATCH]),
        (SOLVER.replace("QF_BV", "QF_LIA"), [LOGIC]),
        (SOLVER.replace("(set-logic QF_BV)\n", ""), [LOGIC]),
        ("; VALIDATED_CORRESPONDENCE\n", [LOGIC]),
        ("sat\n", [LOGIC]),
        (SOLVER + "(check-sat)\n", [CONTRACT]),
        (SOLVER + "(get-proof)\n", [CONTRACT]),
        (SOLVER.replace("(check-sat)\n", ""), [CONTRACT]),
        (SOLVER.replace("(assert", "(assert true)\n(assert"), [CONTRACT]),
        (SOLVER.replace("input_0", "|input_0|"), [CONTRACT]),
        (SOLVER + '(echo "x")\n', [CONTRACT]),
        (SOLVER + ")", [CONTRACT]),
        (SOLVER + "(", [CONTRACT]),
        (SOLVER.replace(" ", "\x0c", 1), [CONTRACT]),
        ("(" * 300, ["validator_resource_failure"]),
        ("()" * 16_385, ["validator_resource_failure"]),
    ],
    ids=[
        "less-to-greater",
        "signed-to-unsigned-lt",
        "signed-to-unsigned-ge",
        "polarity",
        "lost-negation",
        "operand-order",
        "branch-swap",
        "result-substitution",
        "narrow-sort",
        "integer-sort",
        "duplicate-declaration",
        "extra-declaration",
        "missing-declaration",
        "unbound-symbol",
        "wrong-logic",
        "missing-logic",
        "marker-only",
        "handwritten-result",
        "second-check-sat",
        "extra-command",
        "missing-check-sat",
        "second-assert",
        "quoted-symbol",
        "string-literal",
        "stray-close",
        "stray-open",
        "form-feed",
        "depth-bound",
        "token-bound",
    ],
)
def test_solver_input_mutations(tmp_path, solver, reasons):
    assert solver != SOLVER
    bundle = _bundle(tmp_path)
    (bundle / "solver-input.smt2").write_text(solver)
    _rebind(bundle)
    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert report["failure_reasons"] == reasons
    assert report["checks"]["reencoding_exact_match_valid"] is False


@pytest.mark.parametrize("name", ["source.mm", "solver-input.smt2"])
def test_mutation_without_rebinding_is_a_digest_mismatch(tmp_path, name):
    bundle = _bundle(tmp_path)
    (bundle / name).write_bytes((bundle / name).read_bytes() + b"\n")
    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert "bundle_digest_mismatch" in report["failure_reasons"]


def test_source_mutation_with_rebound_digests_breaks_the_binding(tmp_path):
    bundle = _bundle(tmp_path)
    (bundle / "source.mm").write_text(SOURCE.replace("x < 0 =>", "x <= 0 =>"))
    _rebind(bundle)
    report = _evaluate(bundle)

    assert report["failure_reasons"] == [
        "semantic_contract_binding_mismatch",
        "solver_input_reencoding_mismatch",
    ]


@pytest.mark.parametrize(
    "edit",
    [
        lambda c: c.update(atom="other"),
        lambda c: c.update(obligation_id="clamp_nonnegative:postcondition:0"),
        lambda c: c.update(specification_sha256="0" * 64),
        lambda c: c.update(implementation_sha256="0" * 64),
        lambda c: c.update(source_sha256="0" * 64),
        lambda c: c["transformation"].update(output_identity="0" * 64),
        lambda c: c["specification"].update(ensures="true"),
        lambda c: c["specification"].update(binders=[]),
    ],
    ids=[
        "atom",
        "obligation",
        "specification",
        "implementation",
        "source",
        "output",
        "ensures",
        "binders",
    ],
)
def test_contract_binding_mutations(tmp_path, edit):
    bundle = _bundle(tmp_path)
    _rebind(bundle, edit)
    report = _evaluate(bundle)

    assert report["failure_reasons"] == ["semantic_contract_binding_mismatch"]
    assert report["obligation_id"] is None


@pytest.mark.parametrize(
    "edit",
    [
        lambda c: c.update(profile="mumei.pure-i64-comparison/v1"),
        lambda c: c["numeric_semantics"].update(source_integer="mathematical"),
        lambda c: c["numeric_semantics"].update(solver_integer="Int"),
        lambda c: c.update(solver="z3"),
        lambda c: c.pop("assumptions"),
        lambda c: c["specification"].update(requires="x > 0"),
        lambda c: c["transformation"].update(validation="validated"),
        lambda c: c.update(assumptions=["none"]),
        lambda c: c["assumptions"].pop(),
        lambda c: c.update(exclusions=["none"]),
    ],
    ids=[
        "legacy-profile",
        "math-integer",
        "solver-integer",
        "extra-key",
        "missing-key",
        "requires",
        "producer-verdict",
        "replaced-assumptions",
        "dropped-tcb-assumption",
        "replaced-exclusions",
    ],
)
def test_contract_shape_is_closed(tmp_path, edit):
    bundle = _bundle(tmp_path)
    _rebind(bundle, edit)
    report = _evaluate(bundle)

    assert report["failure_reasons"] == ["invalid_semantic_contract_json"]


@pytest.mark.parametrize(
    "edit",
    [
        lambda m: m.update(schema_version="mumei.semantic-correspondence-manifest/v2"),
        lambda m: m.update(integer_model="math"),
        lambda m: m.update(solver_logic="QF_LIA"),
        lambda m: m.update(extra=True),
        lambda m: m["source"].update(size_bytes=True),
        lambda m: m["exporter"].update(configuration_fingerprint="0" * 64),
    ],
    ids=[
        "version",
        "integer-model",
        "logic",
        "extra-key",
        "boolean-size",
        "foreign-fingerprint",
    ],
)
def test_manifest_shape_is_closed(tmp_path, edit):
    bundle = _bundle(tmp_path)
    _rebind(bundle, manifest_edit=edit)
    report = _evaluate(bundle)

    assert report["failure_reasons"] == ["invalid_manifest_json"]
    assert report["outcome"] == "not_validated"


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("correspondence-manifest.json", "invalid_manifest_json"),
        ("semantic-contract.json", "invalid_semantic_contract_json"),
    ],
    ids=["manifest", "contract"],
)
@pytest.mark.parametrize(
    "raw",
    [b"{", b'{"a":1,"a":1}', b'{"x":{"a":1,"a":2}}', b"NaN", b"\xff", b"[" * 60_000],
    ids=["truncated", "duplicate", "nested-duplicate", "nan", "not-utf8", "deep"],
)
def test_invalid_json_members(tmp_path, name, reason, raw):
    bundle = _bundle(tmp_path)
    (bundle / name).write_bytes(raw)
    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert reason in report["failure_reasons"]


def _missing(bundle):
    (bundle / "source.mm").unlink()


def _extra(bundle):
    (bundle / "proof.cpc").write_text("unsat")


def _symlink(bundle):
    target = bundle.parent / "outside.mm"
    (bundle / "source.mm").rename(target)
    (bundle / "source.mm").symlink_to(target)


def _directory(bundle):
    (bundle / "source.mm").unlink()
    (bundle / "source.mm").mkdir()


def _fifo(bundle):
    (bundle / "source.mm").unlink()
    os.mkfifo(bundle / "source.mm")


def _oversized(bundle):
    (bundle / "source.mm").write_bytes(b" " * 65_537)


@pytest.mark.parametrize(
    "damage", [_missing, _extra, _symlink, _directory, _fifo, _oversized]
)
def test_invalid_bundle_members(tmp_path, damage):
    bundle = _bundle(tmp_path)
    damage(bundle)
    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert report["failure_reasons"][0] == "invalid_bundle_member"
    assert report["checks"]["bundle_members_valid"] is False


def test_symlinked_or_absent_bundle_directory(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(_bundle(tmp_path), target_is_directory=True)
    for bundle in (link, tmp_path / "absent"):
        report = _evaluate(bundle)
        assert report["failure_reasons"] == ["invalid_bundle_member"]


def _run(bundle: Path, output: Path) -> int:
    command = [sys.executable, "-m", "agent", "semantic-correspondence-recheck"]
    command += ["--bundle", str(bundle), "--output", str(output)]
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert str(bundle.parent) not in completed.stdout + completed.stderr
    return completed.returncode


def test_cli_writes_identical_reports_and_exit_status(tmp_path):
    bundle = _bundle(tmp_path)
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    assert _run(bundle, first) == 0
    assert _run(bundle, second) == 0
    assert first.read_bytes() == second.read_bytes()
    assert str(tmp_path) not in first.read_text()

    (bundle / "solver-input.smt2").write_text(SOLVER.replace("bvslt", "bvsgt"))
    assert _run(bundle, first) == 1
    assert _load(first)["outcome"] == "not_validated"


def test_cli_refuses_to_write_over_the_bundle(tmp_path):
    bundle = _bundle(tmp_path)
    alias = tmp_path / "alias.json"
    os.link(bundle / "source.mm", alias)
    for output in (bundle / "report.json", bundle / "source.mm", alias):
        assert _run(bundle, output) == 1
    assert (bundle / "source.mm").read_text() == SOURCE
    assert not (bundle / "report.json").exists()


def test_deep_conditions_are_rejected_independently_of_the_stack(tmp_path):
    bundle = _bundle(tmp_path)
    (bundle / "source.mm").write_text(_atom("true", "if " * 400 + "x"))
    _rebind(bundle)

    def nested(frames):
        return nested(frames - 1) if frames else _evaluate(bundle)

    for report in (nested(0), nested(300)):
        assert report["failure_reasons"] == ["source_profile_violation"]


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs procfs")
def test_rejected_members_do_not_leak_descriptors(tmp_path):
    bundle = _bundle(tmp_path)
    _directory(bundle)
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(5):
        _evaluate(bundle)

    assert len(os.listdir("/proc/self/fd")) == before


@pytest.mark.parametrize(
    "field",
    [
        "source_sha256",
        "semantic_contract_sha256",
        "solver_input_sha256",
        "canonical_solver_input_sha256",
        "obligation_id",
    ],
)
def test_schema_requires_identities_on_a_validated_report(field):
    report = recheck.evaluate_bundle(FIXTURE)
    report[field] = None
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(report, REPORT_SCHEMA)


@pytest.mark.parametrize(
    ("kwargs"),
    [
        {"timeout_ms": 0},
        {"timeout_ms": -1},
        {"timeout_ms": True},
        {"timeout_ms": recheck.MAX_TIMEOUT_MS + 1},
        {"memory_mb": 0},
        {"memory_mb": -5},
        {"memory_mb": False},
        {"memory_mb": recheck.MAX_MEMORY_MB + 1},
    ],
    ids=[
        "timeout-zero",
        "timeout-negative",
        "timeout-bool",
        "timeout-too-large",
        "memory-zero",
        "memory-negative",
        "memory-bool",
        "memory-too-large",
    ],
)
def test_invalid_resource_limits_are_refused(kwargs):
    with pytest.raises(ValueError):
        recheck.evaluate_bundle(FIXTURE, **kwargs)


def test_validator_timeout_fails_closed_with_resource_failure(monkeypatch):
    ticks = iter([100.0, 101.0])
    monkeypatch.setattr(recheck.time, "monotonic", lambda: next(ticks, 102.0))

    report = recheck.evaluate_bundle(FIXTURE, timeout_ms=500)
    jsonschema.validate(report, REPORT_SCHEMA)

    assert report["outcome"] == "not_validated"
    assert "validator_resource_failure" in report["failure_reasons"]


def test_validator_memory_limit_fails_closed_with_resource_failure(monkeypatch):
    rss_values = iter([10 * 1024 * 1024, 30 * 1024 * 1024])
    monkeypatch.setattr(
        recheck, "_current_rss_bytes", lambda: next(rss_values, 30 * 1024 * 1024)
    )

    report = recheck.evaluate_bundle(FIXTURE, memory_mb=16)
    jsonschema.validate(report, REPORT_SCHEMA)

    assert report["outcome"] == "not_validated"
    assert "validator_resource_failure" in report["failure_reasons"]


def test_validator_peak_memory_limit_catches_transient_spike(monkeypatch):
    # Current memory stays low (1 MiB), but peak traced allocation exceeds 16 MiB.
    monkeypatch.setattr(
        recheck.tracemalloc,
        "get_traced_memory",
        lambda: (1 * 1024 * 1024, 20 * 1024 * 1024),
    )

    report = recheck.evaluate_bundle(FIXTURE, memory_mb=16)
    jsonschema.validate(report, REPORT_SCHEMA)

    assert report["outcome"] == "not_validated"
    assert "validator_resource_failure" in report["failure_reasons"]


def test_validator_timeout_aborts_during_contract_json_decode(monkeypatch):
    # First few monotonic() calls stay before deadline (init + manifest);
    # subsequent call inside JSON object_pairs_hook jumps past deadline.
    calls = {"n": 0}

    def fake_monotonic() -> float:
        calls["n"] += 1
        return 100.0 if calls["n"] <= 4 else 200.0

    monkeypatch.setattr(recheck.time, "monotonic", fake_monotonic)

    report = recheck.evaluate_bundle(FIXTURE, timeout_ms=500)
    jsonschema.validate(report, REPORT_SCHEMA)

    assert report["outcome"] == "not_validated"
    assert "validator_resource_failure" in report["failure_reasons"]


def test_cli_accepts_and_validates_resource_limit_flags(tmp_path):
    output = tmp_path / "report.json"
    parser = recheck.build_semantic_correspondence_recheck_parser()

    code = recheck.main_semantic_correspondence_recheck(
        parser.parse_args(
            [
                "--bundle",
                str(FIXTURE),
                "--output",
                str(output),
                "--timeout-ms",
                "5000",
                "--memory-mb",
                "256",
            ]
        )
    )
    assert code == 0
    assert json.loads(output.read_text())["outcome"] == "validated"

    bad_output = tmp_path / "bad.json"
    bad_code = recheck.main_semantic_correspondence_recheck(
        parser.parse_args(
            [
                "--bundle",
                str(FIXTURE),
                "--output",
                str(bad_output),
                "--timeout-ms",
                "0",
            ]
        )
    )
    assert bad_code == 1
    assert not bad_output.exists()


ARITHMETIC_FIXTURES = (
    "arith_add_one",
    "arith_div_requires",
    "arith_div_under_if",
    "arith_nested_ifs",
    "arith_remainder",
    "arith_precedence",
    "arith_left_assoc",
)
P1 = "mumei.pure-i64-comparison-bitvector/v1"
P2 = "mumei.pure-i64-arithmetic-bitvector/v1"
MINIMUM = "#x8000000000000000"
MINUS_ONE = "#xffffffffffffffff"
ONE = "#x0000000000000001"


def _defined(dividend: str, divisor: str) -> str:
    return (
        f"(and (not (= {divisor} {ZERO})) "
        f"(not (and (= {dividend} {MINIMUM}) (= {divisor} {MINUS_ONE}))))"
    )


DIVIDE_DEFINED = _defined("input_0", "input_1")


def _arithmetic_bundle(tmp_path: Path, name: str) -> Path:
    bundle = tmp_path / "bundle"
    shutil.copytree(FIXTURE.parent / name, bundle)
    return bundle


def _arithmetic_identity_edit(requires, ensures, body, profile=None):
    def edit(contract):
        identity = json.dumps(
            {
                "ensures": ensures,
                "params": contract["specification"]["binders"],
                "profile": profile or "mumei.pure-i64-arithmetic/v1",
                "requires": requires,
                "return_type": "i64",
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        atom = contract["atom"]
        contract["specification_sha256"] = _sha(identity)
        contract["obligation_id"] = f"{atom}:postcondition:{_sha(identity)}"
        contract["implementation_sha256"] = _sha(body.encode())
        contract["specification"]["requires"] = requires
        contract["specification"]["ensures"] = ensures

    return edit


def _arithmetic_custom(
    tmp_path,
    body,
    conclusion,
    *,
    requires="true",
    ensures="true",
    condition="true",
    body_text=None,
) -> dict:
    bundle = _arithmetic_bundle(tmp_path, "arith_div_requires")
    (bundle / "source.mm").write_text(
        "atom arith_div_requires(x: i64, y: i64) -> i64\n"
        f"requires: {requires};\nensures: {ensures};\nbody: {body};\n"
    )
    declarations = "".join(
        f"(declare-fun input_{index} () (_ BitVec 64))\n" for index in range(2)
    )
    (bundle / "solver-input.smt2").write_text(
        f"(set-logic QF_BV)\n{declarations}"
        f"(assert (and {condition} (not {conclusion})))\n(check-sat)\n"
    )
    _rebind(bundle, _arithmetic_identity_edit(requires, ensures, body_text or body))
    return _evaluate(bundle)


@pytest.mark.parametrize("name", ARITHMETIC_FIXTURES)
def test_arithmetic_fixtures_validate(tmp_path, name):
    bundle = _arithmetic_bundle(tmp_path, name)
    report = _evaluate(bundle)

    assert report["failure_reasons"] == []
    assert report["outcome"] == "validated"
    assert report["source_profile"] == P2
    assert all(report["checks"].values())
    before = (bundle / "correspondence-manifest.json").read_bytes()
    _rebind(bundle)
    assert (bundle / "correspondence-manifest.json").read_bytes() == before


def test_comparison_fixture_keeps_its_profile_and_is_not_an_arithmetic_bundle(
    tmp_path,
):
    bundle = _bundle(tmp_path)
    assert _evaluate(bundle)["source_profile"] == P1
    _rebind(bundle, manifest_edit=lambda m: m.update(source_profile=P2))

    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert "invalid_manifest_json" in report["failure_reasons"]


ARITHMETIC_ACCEPTED = {
    "definedness_once_although_result_occurs_twice": (
        "{ x / y }",
        f"(and {DIVIDE_DEFINED} (= (bvsdiv input_0 input_1) (bvsdiv input_0 input_1)))",
        {"ensures": "result == result"},
    ),
    "post_order": (
        "{ x / y %(y / x) }",
        f"(and {DIVIDE_DEFINED} {_defined('input_1', 'input_0')} "
        + _defined("(bvsdiv input_0 input_1)", "(bvsdiv input_1 input_0)")
        + " true)",
        {},
    ),
    "definedness_without_result": (
        "x / y",
        f"(and {DIVIDE_DEFINED} true)",
        {},
    ),
    "negative_literals_and_parentheses": (
        "{ (x - -1) * -2 }",
        f"(= (bvmul (bvsub input_0 {MINUS_ONE}) #xfffffffffffffffe) input_0)",
        {"ensures": "result == x", "body_text": "{(x - - 1) * - 2 }"},
    ),
    "true_false_and_chain_in_requires": (
        "{ x }",
        "true",
        {
            "requires": "! false && 0 < x < y",
            "condition": "(and (not false) (and (bvslt #x0000000000000000 input_0) "
            "(bvslt input_0 input_1)))",
        },
    ),
}


@pytest.mark.parametrize(
    "case", ARITHMETIC_ACCEPTED.values(), ids=ARITHMETIC_ACCEPTED.keys()
)
def test_arithmetic_reencoding_accepts(tmp_path, case):
    body, conclusion, options = case
    report = _arithmetic_custom(tmp_path, body, conclusion, **options)

    assert report["failure_reasons"] == []


QUOTIENT = f"(=> (= input_0 {ZERO}) (= (bvsdiv input_0 input_1) {ZERO}))"
GUARDED = f"(=> (bvsgt input_0 {ZERO}) {DIVIDE_DEFINED})"
ARITHMETIC_SOLVER_MUTATIONS = {
    "definedness_missing": ("arith_div_requires", f"{DIVIDE_DEFINED} ", ""),
    "minimum_over_minus_one_missing": (
        "arith_div_requires",
        DIVIDE_DEFINED,
        f"(not (= input_1 {ZERO}))",
    ),
    "guard_missing": ("arith_div_under_if", GUARDED, DIVIDE_DEFINED),
    "nested_guard_order": (
        "arith_nested_ifs",
        f"(and (bvsgt input_0 {ZERO}) (bvsgt input_1 "
        "(bvmul input_0 #x0000000000000002)))",
        "(and (bvsgt input_1 (bvmul input_0 #x0000000000000002)) "
        f"(bvsgt input_0 {ZERO}))",
    ),
    "unsigned_division": ("arith_div_requires", "bvsdiv", "bvudiv"),
    "unsigned_remainder": ("arith_remainder", "bvsrem", "bvurem"),
    "operand_order": (
        "arith_div_requires",
        "(bvsdiv input_0 input_1)",
        "(bvsdiv input_1 input_0)",
    ),
    "precedence": (
        "arith_precedence",
        "(bvadd input_0 (bvmul input_1 #x0000000000000002))",
        "(bvmul (bvadd input_0 input_1) #x0000000000000002)",
    ),
    "right_associated": (
        "arith_left_assoc",
        f"(bvsub (bvsub input_0 input_1) {ONE})",
        f"(bvsub input_0 (bvsub input_1 {ONE}))",
    ),
    "requires_replaced_by_true": (
        "arith_div_requires",
        f"(assert (and (not (= input_1 {ZERO})) ",
        "(assert (and true ",
    ),
}


@pytest.mark.parametrize(
    "case",
    ARITHMETIC_SOLVER_MUTATIONS.values(),
    ids=ARITHMETIC_SOLVER_MUTATIONS.keys(),
)
def test_arithmetic_solver_input_mutations(tmp_path, case):
    name, old, new = case
    bundle = _arithmetic_bundle(tmp_path, name)
    solver = (bundle / "solver-input.smt2").read_text()
    assert old in solver
    (bundle / "solver-input.smt2").write_text(solver.replace(old, new))
    _rebind(bundle)

    assert _evaluate(bundle)["failure_reasons"] == [MISMATCH]


ARITHMETIC_UNSUPPORTED = {
    "division_in_condition": ("{ if x / y > 0 { x } else { y } }", {}),
    "remainder_in_condition": ("{ if x > y % 2 { x } else { y } }", {}),
    "division_in_nested_condition": (
        "{ if x > 0 { if (x / y) > 0 { x } else { y } } else { y } }",
        {},
    ),
    "arithmetic_in_requires": ("{ x }", {"requires": "x + 1 > y"}),
    "arithmetic_in_ensures": ("{ x }", {"ensures": "result == x + 1"}),
    "result_in_requires": ("{ x }", {"requires": "result > 0"}),
    "unary_minus_on_a_name": ("{ -x }", {}),
    "detached_negative_literal": ("{ x * - 1 }", {}),
    "power": ("{ x ** 2 }", {}),
    "shift": ("{ x << 1 }", {}),
    "call": ("{ abs(x) + 1 }", {}),
    "oversized_literal": ("{ x - 9223372036854775808 }", {}),
}


@pytest.mark.parametrize(
    "case", ARITHMETIC_UNSUPPORTED.values(), ids=ARITHMETIC_UNSUPPORTED.keys()
)
def test_arithmetic_unsupported_source_constructs(tmp_path, case):
    body, options = case
    report = _arithmetic_custom(tmp_path, body, "true", **options)

    assert "unsupported_source_construct" in report["failure_reasons"]


@pytest.mark.parametrize("requires", ["false", "(false)"])
def test_arithmetic_literal_false_requires_is_rejected(tmp_path, requires):
    report = _arithmetic_custom(
        tmp_path,
        "{ x }",
        "true",
        requires=requires,
        condition="false",
        body_text="{ x }",
    )

    assert report["failure_reasons"] == ["vacuity_control_unsupported"]


def test_arithmetic_is_still_rejected_by_the_comparison_profile(tmp_path):
    report = _custom(
        tmp_path,
        _atom("true", "{ x + 1 }"),
        _script(1, "true"),
        ["x"],
        "true",
        "{ x + 1 }",
    )

    assert report["failure_reasons"] == ["unsupported_source_construct"]


def test_arithmetic_identity_with_comparison_profile_string_is_rejected(tmp_path):
    bundle = _arithmetic_bundle(tmp_path, "arith_div_requires")
    _rebind(
        bundle,
        _arithmetic_identity_edit(
            "y != 0",
            "x == 0 => result == 0",
            "{ x / y }",
            profile="mumei.pure-i64-comparison/v1",
        ),
    )

    assert _evaluate(bundle)["failure_reasons"] == [
        "semantic_contract_binding_mismatch"
    ]


def test_arithmetic_contract_requires_dropped_is_rejected(tmp_path):
    bundle = _arithmetic_bundle(tmp_path, "arith_div_requires")
    _rebind(
        bundle,
        _arithmetic_identity_edit("true", "x == 0 => result == 0", "{ x / y }"),
    )

    assert _evaluate(bundle)["failure_reasons"] == [
        "semantic_contract_binding_mismatch"
    ]


ARITHMETIC_CONTRACT_MUTATIONS = {
    "arithmetic": lambda c: c["numeric_semantics"].update(arithmetic="not_in_profile"),
    "division": lambda c: c["numeric_semantics"].update(division="not_in_profile"),
    "relation": lambda c: c["transformation"].update(
        relation="literal_true_requires_and_negated_postcondition_after_result_substitution"
    ),
    "assumption_missing": lambda c: c["assumptions"].pop(),
    "profile": lambda c: c.update(profile=P1),
}


@pytest.mark.parametrize(
    "edit",
    ARITHMETIC_CONTRACT_MUTATIONS.values(),
    ids=ARITHMETIC_CONTRACT_MUTATIONS.keys(),
)
def test_arithmetic_contract_shape_is_closed(tmp_path, edit):
    bundle = _arithmetic_bundle(tmp_path, "arith_div_requires")
    _rebind(bundle, edit)
    report = _evaluate(bundle)

    assert report["outcome"] == "not_validated"
    assert "invalid_semantic_contract_json" in report["failure_reasons"]


def test_arithmetic_manifest_rejects_comparison_fingerprint(tmp_path):
    bundle = _arithmetic_bundle(tmp_path, "arith_add_one")
    _rebind(
        bundle,
        manifest_edit=lambda m: m["exporter"].update(
            configuration_fingerprint=recheck.EXPORTER_FINGERPRINT
        ),
    )

    assert "invalid_manifest_json" in _evaluate(bundle)["failure_reasons"]

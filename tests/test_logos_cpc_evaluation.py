"""Unit tests for the Logos consumer-side CPC checker evaluation harness (#1775)."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

import agent.cvc5_cpc_coverage_matrix as matrix
import agent.logos_cpc_evaluation as logos_eval
from agent.cvc5_cpc_coverage_matrix import MatrixFixture
from agent.logos_cpc_evaluation import (
    LOGOS_CHECKER_KIND,
    NON_CLAIMS,
    REPORT_SCHEMA,
    bind_and_adapt_proof_for_logos,
    run_logos_evaluation,
    trusted_base_comparison,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "schema" / "logos-cpc-evaluation-report-v1.schema.json"
EVIDENCE_DIR = REPO_ROOT / "docs" / "evidence" / "2026-12-25-logos-cpc-checker-evaluation"
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_logos_cpc_evaluation.py"

CHECKER_BOUNDARY_AVAILABLE = matrix._checker_boundaries_enforceable()
requires_checker_boundary = pytest.mark.skipif(
    not CHECKER_BOUNDARY_AVAILABLE,
    reason="checker process isolation boundaries unavailable on this host",
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_signature_root(tmp_path: Path) -> Path:
    root = tmp_path / "cpc-sig"
    root.mkdir()
    (root / "Cpc.eo").write_text('(include "./theories/Ints.eo")\n', encoding="utf-8")
    theories = root / "theories"
    theories.mkdir()
    (theories / "Ints.eo").write_text("(declare-const Int Type)\n", encoding="utf-8")
    return root


def _make_fake_cvc5(tmp_path: Path) -> Path:
    script = f"""#!{sys.executable}
import hashlib
import sys

if "--version" in sys.argv:
    sys.stdout.write("This is cvc5 version 1.5.0 [fake]\\n")
    sys.exit(0)

data = sys.stdin.buffer.read()
text = data.decode("utf-8", errors="replace")

if "(assert (> x 3))" in text:
    sys.stdout.write("sat\\n")
    sys.exit(0)

# Emit a CPC proof body omitting declare-const (like --proof-print-reference)
# and assuming the first assertion verbatim so consumer binding matches.
lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("(assert ")]
assumes = []
for idx, ln in enumerate(lines):
    body = ln[len("(assert "):-1].strip()
    assumes.append(f"(assume @p{{idx}} {{body}})")
if not assumes:
    assumes = ["(assume @p0 true)"]

proof = (
    "unsat\\n(\\n"
    + "\\n".join(assumes)
    + "\\n(step @p99 false :rule resolution :premises (@p0))\\n"
    + ")\\n"
)
sys.stdout.write(proof)
sys.exit(0)
"""
    return _make_executable(tmp_path / "fake_cvc5", script)


def _make_fake_ethos(tmp_path: Path) -> Path:
    script = """#!/usr/bin/python3
import pathlib
import sys

args = sys.argv[1:]
proof_path = pathlib.Path(args[-1])
proof_text = proof_path.read_text(encoding="utf-8", errors="replace")

ref_text = ""
for arg in args:
    if arg.startswith("--reference="):
        ref_text = pathlib.Path(arg.split("=", 1)[1]).read_text(encoding="utf-8", errors="replace")

if "broken_rule" in proof_text or ":rule trust" in proof_text or ":rule contra" in proof_text:
    sys.stderr.write("Error: invalid proof rule\\n")
    sys.exit(1)
if proof_text.count("(") != proof_text.count(")"):
    sys.stderr.write("Error: unexpected EOF\\n")
    sys.exit(1)
# Check simple reference binding: every (assume @pN <expr>) must appear in ref_text
for line in proof_text.splitlines():
    s = line.strip()
    if s.startswith("(assume "):
        parts = s[len("(assume "):-1].split(None, 1)
        if len(parts) == 2 and parts[1] not in ref_text:
            sys.stderr.write("Error: assumption does not match reference\\n")
            sys.exit(1)

sys.stdout.write("correct\\n")
sys.exit(0)
"""
    return _make_executable(tmp_path / "fake_ethos", script)


def _make_fake_logos(tmp_path: Path, mode: str = "normal") -> Path:
    script = f"""#!/usr/bin/python3
import os
import pathlib
import resource
import signal
import sys
import time

MODE = {mode!r}

if MODE == "timeout":
    time.sleep(5)
    sys.exit(0)
if MODE == "crash":
    os.kill(os.getpid(), signal.SIGABRT)

# Simulate Lean 4 RLIMIT_AS floor check on memory_floor_probe
soft_as, _ = resource.getrlimit(resource.RLIMIT_AS)
if MODE == "normal" and soft_as != resource.RLIM_INFINITY and soft_as <= 512 * 1024 * 1024:
    sys.stderr.write(
        "libc++abi: terminating due to uncaught exception of type lean::exception: "
        "failed to create thread: Resource temporarily unavailable\\n"
    )
    os.kill(os.getpid(), signal.SIGABRT)

proof_path = pathlib.Path(sys.argv[-1])
text = proof_path.read_text(encoding="utf-8", errors="replace")

if MODE == "incomplete":
    sys.stderr.write("Error: assumption 0 has no SMT-LIB translation\\n")
    sys.stdout.write("incomplete\\n")
    sys.exit(2)
if MODE == "incorrect":
    sys.stderr.write("Error: the checker became stuck at step @p2 (proof command 1)\\n")
    sys.stdout.write("incorrect\\n")
    sys.exit(1)
if MODE == "parse_error":
    sys.stderr.write(f"Error parsing proof: {{proof_path}}: unknown identifier x\\n")
    sys.exit(1)

if text.count("(") != text.count(")"):
    sys.stderr.write("Error parsing proof: offset 10: expected ')'\\n")
    sys.exit(1)
if "broken_rule" in text or ":rule trust" in text:
    sys.stderr.write("Error parsing proof: Error: unknown rule\\n")
    sys.exit(1)
if "(lambda " in text:
    sys.stderr.write("Error: assumption 0 has no SMT-LIB translation\\n")
    sys.stdout.write("incomplete\\n")
    sys.exit(2)
if ":rule contra" in text:
    sys.stderr.write("Error: the checker became stuck at step @p2 (proof command 1)\\n")
    sys.stdout.write("incorrect\\n")
    sys.exit(1)

# Reject assume after step
seen_step = False
for line in text.splitlines():
    s = line.strip()
    if s.startswith("(step "):
        seen_step = True
    elif s.startswith("(assume ") and seen_step:
        sys.stderr.write("Error parsing proof: Error: assumption after the first proof step\\n")
        sys.exit(1)

# Require declare-const if proof mentions free identifier x or a
if (" x " in text or "(> x " in text or "(< x " in text) and "(declare-const x " not in text:
    sys.stderr.write("Error parsing proof: Error: unknown identifier x\\n")
    sys.exit(1)

sys.stdout.write("correct\\n")
sys.exit(0)
"""
    return _make_executable(tmp_path / f"fake_logos_{mode}", script)


# ---------------------------------------------------------------------------
# 1. Consumer binding & adaptation unit tests
# ---------------------------------------------------------------------------


def test_bind_and_adapt_qf_lia_success() -> None:
    smt2 = (
        b"(set-logic QF_LIA)\n"
        b"(declare-const x Int)\n"
        b"(assert (> x 5))\n"
        b"(assert (< x 5))\n"
        b"(check-sat)\n"
    )
    proof = (
        b"(define @t1 () (> x 5))\n"
        b"(assume @p0 @t1)\n"
        b"(assume @p1 (< x 5))\n"
        b"(step @p2 false :rule resolution :premises (@p0 @p1))\n"
    )
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is True
    assert res.reason == "ok"
    assert res.declaration_count == 1
    assert res.input_assert_count == 2
    assert res.proof_assume_count == 2
    assert res.adapted_proof_bytes is not None
    assert res.adapted_proof_bytes.startswith(b"(declare-const x Int)\n")
    assert proof in res.adapted_proof_bytes


def test_bind_and_adapt_bv_literals_and_unary_minus() -> None:
    smt2 = (
        b"(set-logic QF_BV)\n"
        b"(declare-const x (_ BitVec 8))\n"
        b"(assert (= x (_ bv5 8)))\n"
        b"(assert (= x #x05))\n"
        b"(check-sat)\n"
    )
    proof = (
        b"(assume @p0 (= x #b00000101))\n"
        b"(step @p1 false :rule resolution :premises (@p0))\n"
    )
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is True
    assert res.reason == "ok"


def test_bind_and_adapt_unary_minus_numeral() -> None:
    smt2 = b"(declare-const x Int)\n(assert (= x (- 5)))\n(check-sat)\n"
    proof = b"(assume @p0 (= x -5))\n(step @p1 false :rule resolution :premises (@p0))\n"
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is True


def test_bind_and_adapt_quantifier_var_canonicalization() -> None:
    smt2 = (
        b"(set-logic LIA)\n"
        b"(declare-const a Int)\n"
        b"(assert (forall ((x Int)) (> x 0)))\n"
        b"(assert (<= a 0))\n"
        b"(check-sat)\n"
    )
    proof = (
        b'(assume @p0 (forall (@list (@var "x" Int)) (> (@var "x" Int) 0)))\n'
        b"(assume @p1 (<= a 0))\n"
        b"(step @p2 false :rule resolution :premises (@p0 @p1))\n"
    )
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is True
    assert res.declaration_count == 1
    assert res.proof_assume_count == 2


def test_bind_and_adapt_rejects_mismatched_assumption() -> None:
    smt2 = b"(declare-const x Int)\n(assert (> x 10))\n(check-sat)\n"
    proof = b"(assume @p0 (> x 5))\n(step @p1 false :rule resolution :premises (@p0))\n"
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is False
    assert res.reason == "proof_assumption_not_in_reference_input"


def test_bind_and_adapt_rejects_no_assumptions() -> None:
    smt2 = b"(declare-const x Int)\n(assert (> x 5))\n(check-sat)\n"
    proof = b"(step @p0 false :rule resolution)\n"
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is False
    assert res.reason == "proof_has_no_assumptions"


def test_bind_and_adapt_rejects_malformed_proof() -> None:
    smt2 = b"(declare-const x Int)\n(assert (> x 5))\n(check-sat)\n"
    proof = b"(assume @p0 (> x 5)\n"
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is False
    assert res.reason.startswith("proof_parse_error")


def test_bind_and_adapt_rejects_malformed_input() -> None:
    smt2 = b"(declare-const x Int\n"
    proof = b"(assume @p0 (> x 5))\n"
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is False
    assert res.reason.startswith("reference_input_parse_error")
    assert res.adapted_proof_bytes is None


def test_bind_and_adapt_budget_exceeded_fails_closed() -> None:
    smt2 = b"(declare-const x Int)\n(assert (> x 5))\n(check-sat)\n"
    proof = b"(assume @p0 (> x 5))\n" + (b"; pad\n" * 50)
    res = bind_and_adapt_proof_for_logos(smt2, proof, max_binding_proof_bytes=64)
    assert res.bound is False
    assert res.reason == "proof_exceeds_binding_budget"
    # Declarations are still prepended so the harness can measure checker timeout/OOM
    assert res.adapted_proof_bytes is not None
    assert res.adapted_proof_bytes.startswith(b"(declare-const x Int)\n")


def test_bind_and_adapt_alias_cycle_depth_budget_fails_closed() -> None:
    smt2 = b"(declare-const x Int)\n(assert (> x 5))\n(check-sat)\n"
    proof = (
        b"(define @t1 () @t2)\n"
        b"(define @t2 () @t1)\n"
        b"(assume @p0 @t1)\n"
    )
    res = bind_and_adapt_proof_for_logos(smt2, proof)
    assert res.bound is False
    assert res.reason.startswith("define_expansion_failed")


# ---------------------------------------------------------------------------
# 2. Isolated Logos runner unit tests
# ---------------------------------------------------------------------------


@requires_checker_boundary
def test_run_logos_checker_verdicts_and_pin_mismatch(tmp_path: Path) -> None:
    proof = b"(declare-const x Int)\n(assume @p0 (> x 5))\n(step @p1 false :rule resolution :premises (@p0))\n"

    # Pin mismatch fails closed before executing binary
    logos_ok = _make_fake_logos(tmp_path, mode="normal")
    pin_res = logos_eval._run_logos_checker(
        proof,
        logos_path=str(logos_ok),
        expected_logos_sha256="0" * 64,
        timeout_ms=5_000,
        memory_mb=4096,
    )
    assert pin_res["checker_result"] == "pin_mismatch"
    assert pin_res["failure_class"] == "checker_pin_mismatch"

    # Valid run -> rechecked
    ok_sha = _sha256(logos_ok.read_bytes())
    ok_res = logos_eval._run_logos_checker(
        proof,
        logos_path=str(logos_ok),
        expected_logos_sha256=ok_sha,
        timeout_ms=5_000,
        memory_mb=4096,
    )
    assert ok_res["checker_result"] == "rechecked"
    assert ok_res["stdout_verdict"] == "correct"

    # Incomplete (exit 2) -> incomplete (never rechecked)
    logos_inc = _make_fake_logos(tmp_path, mode="incomplete")
    inc_res = logos_eval._run_logos_checker(
        proof,
        logos_path=str(logos_inc),
        expected_logos_sha256=_sha256(logos_inc.read_bytes()),
        timeout_ms=5_000,
        memory_mb=4096,
    )
    assert inc_res["checker_result"] == "incomplete"
    assert inc_res["stdout_verdict"] == "incomplete"
    assert inc_res["checker_exit_code"] == 2

    # Incorrect (exit 1) -> rejected
    logos_bad = _make_fake_logos(tmp_path, mode="incorrect")
    bad_res = logos_eval._run_logos_checker(
        proof,
        logos_path=str(logos_bad),
        expected_logos_sha256=_sha256(logos_bad.read_bytes()),
        timeout_ms=5_000,
        memory_mb=4096,
    )
    assert bad_res["checker_result"] == "rejected"
    assert bad_res["stdout_verdict"] == "incorrect"

    # Parse error redacts absolute temp paths
    logos_pe = _make_fake_logos(tmp_path, mode="parse_error")
    pe_res = logos_eval._run_logos_checker(
        proof,
        logos_path=str(logos_pe),
        expected_logos_sha256=_sha256(logos_pe.read_bytes()),
        timeout_ms=5_000,
        memory_mb=4096,
    )
    assert pe_res["checker_result"] == "parse_error"
    assert str(tmp_path) not in pe_res["stderr_excerpt"]
    assert "<tempdir>" in pe_res["stderr_excerpt"]

    # Crash (SIGABRT) -> crash
    logos_crash = _make_fake_logos(tmp_path, mode="crash")
    crash_res = logos_eval._run_logos_checker(
        proof,
        logos_path=str(logos_crash),
        expected_logos_sha256=_sha256(logos_crash.read_bytes()),
        timeout_ms=5_000,
        memory_mb=4096,
    )
    assert crash_res["checker_result"] == "crash"
    assert crash_res["checker_exit_code"] == -signal.SIGABRT

    # Timeout -> timeout
    logos_to = _make_fake_logos(tmp_path, mode="timeout")
    to_res = logos_eval._run_logos_checker(
        proof,
        logos_path=str(logos_to),
        expected_logos_sha256=_sha256(logos_to.read_bytes()),
        timeout_ms=200,
        memory_mb=4096,
    )
    assert to_res["checker_result"] == "timeout"


# ---------------------------------------------------------------------------
# 3. End-to-end harness & schema validation with fake binaries
# ---------------------------------------------------------------------------


@requires_checker_boundary
def test_run_logos_evaluation_end_to_end_fake_binaries(tmp_path: Path) -> None:
    cvc5 = _make_fake_cvc5(tmp_path)
    ethos = _make_fake_ethos(tmp_path)
    logos = _make_fake_logos(tmp_path, mode="normal")
    sig_root = _make_signature_root(tmp_path)

    fixtures = (
        MatrixFixture(
            fixture_id="qf_lia_contradiction",
            fragment="QF_LIA",
            tier="base",
            expected_kind="unsat_rechecked",
            description="Base QF_LIA contradiction.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-const x Int)\n"
                "(assert (> x 5))\n"
                "(assert (< x 5))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_lia_linear_combination",
            fragment="QF_LIA",
            tier="base",
            expected_kind="unsat_rechecked",
            description="Base QF_LIA linear combination.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-const x Int)\n"
                "(assert (> x 10))\n"
                "(assert (< x 0))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_lia_negative_sat",
            fragment="QF_LIA",
            tier="base",
            expected_kind="sat",
            description="SAT negative fixture.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-const x Int)\n"
                "(assert (> x 3))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="unsupported_incremental_push_pop",
            fragment="UNSUPPORTED_SHAPE",
            tier="unsupported_boundary",
            expected_kind="unsupported",
            description="Unsupported incremental push/pop.",
            smt2_text="(set-logic QF_LIA)\n(push 1)\n(check-sat)\n(pop 1)\n",
        ),
    )

    report = run_logos_evaluation(
        cvc5_path=str(cvc5),
        ethos_path=str(ethos),
        signature_root=str(sig_root),
        logos_path=str(logos),
        fixtures=fixtures,
        checker_timeout_ms=5_000,
    )

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(report, schema)

    assert report["schema_version"] == REPORT_SCHEMA
    assert report["tool_identities"]["logos"]["kind"] == LOGOS_CHECKER_KIND
    assert report["non_claims"] == list(NON_CLAIMS)
    assert report["summary"]["base_unsat_rows"] == 2
    assert report["summary"]["base_ethos_rechecked"] == 2
    assert report["summary"]["base_logos_bound_rechecked"] == 2
    assert report["summary"]["base_logos_raw_rechecked"] == 0
    assert report["summary"]["all_rows_ethos_logos_bound_agree"] is True
    assert report["summary"]["all_negative_controls_passed"] is True
    assert report["summary"]["total_negative_controls"] == 8
    assert report["memory_floor_probe"]["at_ethos_memory_mb"]["checker_result"] == "crash"
    assert report["memory_floor_probe"]["at_logos_memory_mb"]["checker_result"] == "rechecked"
    assert report["recommendation"]["outcome"] == "keep_as_research_lane"
    # Verify neg_truncated_proof_body reports raw Logos and consumer-bound Logos separately
    trunc = next(
        c for c in report["negative_controls"] if c["control_id"] == "neg_truncated_proof_body"
    )
    assert trunc["logos_raw_result"] == "parse_error"
    assert trunc["logos_bound_result"] == "input_binding_rejected"
    # Verify no fabricated stress timeout blocker when no stress row was run
    assert all("timed out" not in b for b in report["recommendation"]["blockers_for_adoption_review"])


def test_fragment_matrix_even_length_median() -> None:
    rows = [
        {
            "fragment": "QF_LIA",
            "tier": "base",
            "expected_kind": "unsat_rechecked",
            "solver_result": "unsat",
            "ethos": {"checker_result": "rechecked", "checker_time_ms": 80.0},
            "logos_raw": {"checker_result": "parse_error"},
            "logos_bound": {
                "checker_result": "rechecked",
                "input_binding_ok": True,
                "checker_time_ms": 70.0,
            },
        },
        {
            "fragment": "QF_LIA",
            "tier": "base",
            "expected_kind": "unsat_rechecked",
            "solver_result": "unsat",
            "ethos": {"checker_result": "rechecked", "checker_time_ms": 90.0},
            "logos_raw": {"checker_result": "parse_error"},
            "logos_bound": {
                "checker_result": "rechecked",
                "input_binding_ok": True,
                "checker_time_ms": 110.0,
            },
        },
    ]
    fm = logos_eval._build_fragment_matrix(rows)
    assert fm["QF_LIA"]["ethos_median_ms"] == 85.0
    assert fm["QF_LIA"]["logos_bound_median_ms"] == 90.0


def test_trusted_base_comparison_structure() -> None:
    tcb = trusted_base_comparison()
    assert set(tcb.keys()) == {
        "reduced",
        "unchanged",
        "enlarged_or_shifted",
    }
    for items in tcb.values():
        assert len(items) >= 2
        assert all(isinstance(x, str) and x for x in items)


# ---------------------------------------------------------------------------
# 4. Pinned committed evidence validation
# ---------------------------------------------------------------------------


def test_committed_evidence_matches_schema_and_checksums() -> None:
    report_path = EVIDENCE_DIR / "evaluation-report.json"
    sums_path = EVIDENCE_DIR / "SHA256SUMS"
    assert report_path.is_file()
    assert sums_path.is_file()

    report = json.loads(report_path.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(report, schema)

    summary = report["summary"]
    assert summary["total_rows"] == 20
    assert summary["base_unsat_rows"] == 8
    assert summary["base_ethos_rechecked"] == 8
    assert summary["base_logos_bound_rechecked"] == 8
    assert summary["base_logos_raw_rechecked"] == 0
    assert summary["all_rows_ethos_logos_bound_agree"] is True
    assert summary["all_negative_controls_passed"] is True
    assert summary["passed_negative_controls"] == 8
    assert report["recommendation"]["outcome"] == "keep_as_research_lane"
    assert report["memory_floor_probe"]["at_ethos_memory_mb"]["checker_result"] == "crash"
    assert report["memory_floor_probe"]["at_logos_memory_mb"]["checker_result"] == "rechecked"

    # Verify SHA256SUMS
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected_hash, rel_name = line.split(None, 1)
        target = EVIDENCE_DIR / rel_name.strip()
        assert target.is_file()
        assert _sha256(target.read_bytes()) == expected_hash


# ---------------------------------------------------------------------------
# 5. CLI runner test
# ---------------------------------------------------------------------------


@requires_checker_boundary
def test_cli_runner_rejects_relative_or_missing_binary(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(RUNNER_SCRIPT),
            "--cvc5",
            str(tmp_path / "missing_cvc5"),
            "--ethos",
            str(tmp_path / "missing_ethos"),
            "--checker-signature-root",
            str(tmp_path),
            "--logos",
            str(tmp_path / "missing_logos"),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )
    assert proc.returncode != 0

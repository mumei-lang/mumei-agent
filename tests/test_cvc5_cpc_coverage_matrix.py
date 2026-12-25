"""Unit tests for the cvc5 CPC proof-production coverage matrix harness (#1774)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

import agent.cvc5_cpc_coverage_matrix as matrix
from agent.cvc5_cpc_coverage_matrix import (
    FAILURE_CLASSES,
    NON_CLAIMS,
    REPORT_SCHEMA,
    MatrixFixture,
    default_matrix_fixtures,
    detect_unsupported_shapes,
    has_trust_step,
    run_coverage_matrix,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "schema" / "cvc5-cpc-coverage-matrix-report-v1.schema.json"
EVIDENCE_DIR = REPO_ROOT / "docs" / "evidence" / "2026-12-25-cvc5-cpc-coverage-matrix"
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_cvc5_cpc_coverage_matrix.py"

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
    (root / "Cpc.eo").write_text("(include \"./theories/Ints.eo\")\n", encoding="utf-8")
    theories = root / "theories"
    theories.mkdir()
    (theories / "Ints.eo").write_text("(declare-const Int Type)\n", encoding="utf-8")
    return root


def _make_fake_cvc5(tmp_path: Path, mode: str = "normal") -> Path:
    """Create a deterministic fake cvc5 executable supporting multiple test modes."""
    script = f"""#!{sys.executable}
import hashlib
import os
import signal
import sys
import time

MODE = {mode!r}

if "--version" in sys.argv:
    sys.stdout.write("This is cvc5 version 1.5.0 [fake]\\n")
    sys.exit(0)

data = sys.stdin.buffer.read()
digest = hashlib.sha256(data).hexdigest()

if MODE == "timeout":
    time.sleep(5)
    sys.exit(0)
if MODE == "signal_crash":
    os.kill(os.getpid(), signal.SIGKILL)
if MODE == "error_crash":
    sys.stderr.write("internal solver error\\n")
    sys.exit(2)
if MODE == "trust_refused":
    sys.stderr.write("Error: cannot produce proof without trust (--no-proof-allow-trust)\\n")
    sys.exit(1)
if MODE == "solver_unsupported":
    sys.stderr.write("Error: proofs are not supported for this logic\\n")
    sys.exit(1)
if MODE == "unknown":
    sys.stdout.write("unknown\\n")
    sys.exit(0)
if MODE == "no_proof":
    sys.stdout.write("unsat\\n")
    sys.exit(0)
if MODE == "envelope_invalid":
    sys.stdout.write("unsat\\nnot-an-envelope\\n")
    sys.exit(0)
if MODE == "trust_step_body":
    sys.stdout.write("unsat\\n(\\n(step @t0 false :rule trust)\\n)\\n")
    sys.exit(0)
if MODE == "oversized":
    sys.stdout.write("unsat\\n(\\n" + ("a" * 4096) + "\\n)\\n")
    sys.exit(0)
if MODE == "sat_with_proof":
    sys.stdout.write("sat\\n(\\n(step @t0 false :rule resolution)\\n)\\n")
    sys.exit(0)

# Normal mode: return sat for negative_sat fixtures, valid CPC proof otherwise.
if b"(assert (> x 3))" in data or b"(assert (bvsgt x (_ bv0 64)))" in data:
    sys.stdout.write("sat\\n")
    sys.exit(0)

proof = (
    "unsat\\n(\\n"
    f"; ref={{digest}}\\n"
    "(assume @p0 true)\\n"
    "(step @t1 false :rule resolution :premises (@p0))\\n"
    ")\\n"
)
sys.stdout.write(proof)
sys.exit(0)
"""
    return _make_executable(tmp_path / f"fake-cvc5-{mode}", script)


def _make_fake_ethos(tmp_path: Path, mode: str = "strict") -> Path:
    """Create a fake Ethos executable validating reference digest, corruption, and completeness."""
    script = f"""#!/usr/bin/python3
import hashlib
import os
import signal
import sys
import time

MODE = {mode!r}

if MODE == "timeout":
    time.sleep(5)
    sys.exit(0)
if MODE == "signal_crash":
    os.kill(os.getpid(), signal.SIGSEGV)
if MODE == "wrong_stdout":
    sys.stdout.write("incomplete\\n")
    sys.exit(0)
if MODE == "nonempty_stderr":
    sys.stdout.write("correct\\n")
    sys.stderr.write("warning: something\\n")
    sys.exit(0)
if MODE == "permissive":
    sys.stdout.write("correct\\n")
    sys.exit(0)

ref_path = None
proof_path = None
for arg in sys.argv[1:]:
    if arg.startswith("--reference="):
        ref_path = arg.split("=", 1)[1]
    elif not arg.startswith("--"):
        proof_path = arg

if ref_path is None or proof_path is None:
    sys.stderr.write("Error: missing reference or proof\\n")
    sys.exit(1)

ref_digest = hashlib.sha256(open(ref_path, "rb").read()).hexdigest()
proof_bytes = open(proof_path, "rb").read()

if f"; ref={{ref_digest}}".encode("ascii") not in proof_bytes:
    sys.stderr.write("Fatal failure: reference mismatch\\n")
    os.kill(os.getpid(), signal.SIGABRT)

if b" false :rule resolution" not in proof_bytes:
    sys.stderr.write("Fatal failure: proof does not prove false\\n")
    os.kill(os.getpid(), signal.SIGABRT)

sys.stdout.write("correct\\n")
sys.exit(0)
"""
    return _make_executable(tmp_path / f"fake-ethos-{mode}", script)


def _validate_report_schema(report: dict) -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(instance=report, schema=schema)


# ---------------------------------------------------------------------------
# Pure helper tests (always run)
# ---------------------------------------------------------------------------


def test_default_corpus_invariants() -> None:
    fixtures = default_matrix_fixtures()
    ids = [f.fixture_id for f in fixtures]
    assert len(ids) == len(set(ids))
    tiers = {f.tier for f in fixtures}
    assert tiers == {"base", "smoke", "unsupported_boundary"}
    fragments = {f.fragment for f in fixtures}
    assert {"QF_LIA", "QF_BV", "QF_NIA", "LIA", "QF_AUFLIA", "UNSUPPORTED_SHAPE"} <= fragments
    for fixture in fixtures:
        assert fixture.smt2_text.endswith("\n")
        assert fixture.input_sha256 == _sha256(fixture.smt2_bytes)


@pytest.mark.parametrize(
    ("smt2", "expected_shape"),
    [
        (
            b"(set-logic QF_LIA)\n(declare-fun x () Int)\n(push 1)\n(assert (> x 0))\n(check-sat)\n(pop 1)\n",
            "incremental_push_pop",
        ),
        (
            b"(set-logic QF_LIA)\n(define-fun-rec f ((n Int)) Int n)\n(assert (= (f 0) 0))\n(check-sat)\n",
            "recursive_define_fun",
        ),
        (
            b"(set-logic QF_LIA)\n(declare-fun x () Int)\n(assert (> x 0))\n(check-sat)\n(check-sat)\n",
            "multiple_check_sat",
        ),
        (
            b"(set-logic QF_LIA)\n(declare-fun x () Int)\n(assert (> x 0))\n",
            "missing_check_sat",
        ),
        (
            b"(set-logic QF_LIA)\n(declare-fun x () Int)\n(check-sat)\n",
            "missing_assertion",
        ),
        (
            b"(set-logic QF_LIA)\n(declare-fun x () Int)\n(assert (> x 0))\n(check-sat)\n(get-model)\n",
            "unsupported_command:get-model",
        ),
        (
            b"(set-logic QF_LIA\n",
            "malformed_smtlib",
        ),
    ],
    ids=[
        "push_pop",
        "define_fun_rec",
        "multiple_check_sat",
        "missing_check_sat",
        "missing_assertion",
        "get_model",
        "malformed",
    ],
)
def test_detect_unsupported_shapes(smt2: bytes, expected_shape: str) -> None:
    shapes = detect_unsupported_shapes(smt2)
    assert expected_shape in shapes


def test_detect_unsupported_shapes_accepts_valid_base_and_smoke() -> None:
    for fixture in default_matrix_fixtures():
        shapes = detect_unsupported_shapes(fixture.smt2_bytes)
        if fixture.tier == "unsupported_boundary":
            assert shapes
        else:
            assert shapes == [], f"unexpected shapes for {fixture.fixture_id}: {shapes}"


@pytest.mark.parametrize(
    ("proof_body", "expected"),
    [
        (b"(step @t1 false :rule resolution :premises (@p0))\n", False),
        (b"(step @t1 false :rule trust :premises (@p0))\n", True),
        (b"(step @t1 false :rule sorry)\n", True),
        (b"(step @t1 false :rule hole)\n", True),
        (b"(step @t1 false :rule arith_sum_ub)\n", False),
    ],
    ids=["resolution", "trust", "sorry", "hole", "arith_sum_ub"],
)
def test_has_trust_step(proof_body: bytes, expected: bool) -> None:
    assert has_trust_step(proof_body) is expected


def test_path_validation_rejects_relative_symlink_and_missing_cpc(tmp_path: Path) -> None:
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path)
    ethos = _make_fake_ethos(tmp_path)

    with pytest.raises(ValueError, match="absolute"):
        run_coverage_matrix(
            cvc5_path="relative/cvc5",
            checker_path=str(ethos),
            signature_root=str(sig_root),
        )

    sym = tmp_path / "cvc5-link"
    sym.symlink_to(cvc5)
    with pytest.raises(ValueError, match="symlink"):
        run_coverage_matrix(
            cvc5_path=str(sym),
            checker_path=str(ethos),
            signature_root=str(sig_root),
        )

    bad_sig = tmp_path / "bad-sig"
    bad_sig.mkdir()
    (bad_sig / "Other.eo").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="Cpc.eo"):
        run_coverage_matrix(
            cvc5_path=str(cvc5),
            checker_path=str(ethos),
            signature_root=str(bad_sig),
        )

    with pytest.raises(ValueError, match="signature_root"):
        run_coverage_matrix(
            cvc5_path=str(cvc5),
            checker_path=str(ethos),
            signature_root=str(sig_root),
            artifact_output_dir=sig_root / "artifacts",
        )

    with pytest.raises(ValueError, match="solver_timeout_ms"):
        run_coverage_matrix(
            cvc5_path=str(cvc5),
            checker_path=str(ethos),
            signature_root=str(sig_root),
            solver_timeout_ms=0,
        )

    with pytest.raises(ValueError, match="checker_memory_mb"):
        run_coverage_matrix(
            cvc5_path=str(cvc5),
            checker_path=str(ethos),
            signature_root=str(sig_root),
            checker_memory_mb=-1,
        )

    with pytest.raises(ValueError, match="cvc5_archive_sha256"):
        run_coverage_matrix(
            cvc5_path=str(cvc5),
            checker_path=str(ethos),
            signature_root=str(sig_root),
            cvc5_archive_sha256="deadbeef",
        )

    with pytest.raises(ValueError, match="checker_source_commit"):
        run_coverage_matrix(
            cvc5_path=str(cvc5),
            checker_path=str(ethos),
            signature_root=str(sig_root),
            checker_source_commit="abc",
        )


# ---------------------------------------------------------------------------
# End-to-end harness & failure-class matrix (with fake cvc5 + fake Ethos)
# ---------------------------------------------------------------------------


@requires_checker_boundary
def test_full_coverage_matrix_passes_with_fake_tools(tmp_path: Path) -> None:
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, "normal")
    ethos = _make_fake_ethos(tmp_path, "strict")
    artifacts_dir = tmp_path / "artifacts"

    report = run_coverage_matrix(
        cvc5_path=str(cvc5),
        checker_path=str(ethos),
        signature_root=str(sig_root),
        cvc5_archive_sha256="a" * 64,
        cpc_signature_archive_sha256="b" * 64,
        checker_source_commit="74756fb0c4a8be42e0867c4fb718c012172d5507",
        checker_archive_sha256="c" * 64,
        artifact_output_dir=artifacts_dir,
    )

    _validate_report_schema(report)
    assert report["schema_version"] == REPORT_SCHEMA
    assert report["tool_identities"]["cvc5"]["version"] == "1.5.0"
    assert report["tool_identities"]["cpc_signature"]["file_count"] == 2
    assert report["summary"]["base_matrix_passed"] is True
    assert report["summary"]["unsupported_boundary_passed"] is True
    assert report["summary"]["all_negative_controls_passed"] is True
    assert report["summary"]["passed_negative_controls"] == 7
    assert report["recommendation"]["proceed_with_next_checker_evaluation"] is True
    assert set(report["recommendation"]["pilot_base_fragments"]) == {"QF_LIA", "QF_BV"}
    assert set(report["non_claims"]) == set(NON_CLAIMS)
    assert (artifacts_dir / "qf_lia_contradiction.cpc.out").is_file()


@requires_checker_boundary
@pytest.mark.parametrize(
    ("cvc5_mode", "ethos_mode", "expected_failure_class", "extra_kwargs"),
    [
        ("unknown", "strict", "unknown", {}),
        ("no_proof", "strict", "no_proof", {}),
        ("envelope_invalid", "strict", "envelope_invalid", {}),
        ("trust_step_body", "strict", "trust_step", {}),
        ("trust_refused", "strict", "trust_step", {}),
        ("solver_unsupported", "strict", "unsupported", {}),
        ("error_crash", "strict", "crash", {}),
        ("signal_crash", "strict", "crash", {}),
        ("timeout", "strict", "timeout", {"solver_timeout_ms": 200}),
        ("oversized", "strict", "unsupported", {"max_artifact_bytes": 512}),
        ("normal", "timeout", "timeout", {"checker_timeout_ms": 200}),
        ("normal", "signal_crash", "crash", {}),
        ("normal", "wrong_stdout", "checker_rejected", {}),
        ("normal", "nonempty_stderr", "checker_rejected", {}),
    ],
    ids=[
        "solver_unknown",
        "solver_no_proof",
        "solver_envelope_invalid",
        "proof_trust_step",
        "solver_trust_refused",
        "solver_unsupported",
        "solver_error_crash",
        "solver_signal_crash",
        "solver_timeout",
        "artifact_oversized",
        "checker_timeout",
        "checker_signal_crash",
        "checker_wrong_stdout",
        "checker_nonempty_stderr",
    ],
)
def test_failure_classes_are_distinguished(
    tmp_path: Path,
    cvc5_mode: str,
    ethos_mode: str,
    expected_failure_class: str,
    extra_kwargs: dict,
) -> None:
    assert expected_failure_class in FAILURE_CLASSES
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, cvc5_mode)
    ethos = _make_fake_ethos(tmp_path, ethos_mode)
    single_fixture = (default_matrix_fixtures()[0],)

    report = run_coverage_matrix(
        cvc5_path=str(cvc5),
        checker_path=str(ethos),
        signature_root=str(sig_root),
        fixtures=single_fixture,
        **extra_kwargs,
    )

    _validate_report_schema(report)
    row = report["rows"][0]
    assert row["failure_class"] == expected_failure_class
    assert row["row_passed"] is False
    assert report["recommendation"]["proceed_with_next_checker_evaluation"] is False


@requires_checker_boundary
def test_oversized_artifact_is_not_exported_or_rechecked_in_negative_controls(
    tmp_path: Path,
) -> None:
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, "oversized")
    ethos = _make_fake_ethos(tmp_path, "strict")
    artifacts_dir = tmp_path / "artifacts"
    single_fixture = (default_matrix_fixtures()[0],)

    report = run_coverage_matrix(
        cvc5_path=str(cvc5),
        checker_path=str(ethos),
        signature_root=str(sig_root),
        fixtures=single_fixture,
        max_artifact_bytes=512,
        artifact_output_dir=artifacts_dir,
    )

    _validate_report_schema(report)
    row = report["rows"][0]
    assert row["failure_class"] == "unsupported"
    assert row["unsupported_shapes"] == ["artifact_exceeds_max_bytes"]
    assert row["artifact_sha256"] is None
    assert not artifacts_dir.exists()
    for ctrl in report["negative_controls"]:
        assert ctrl["checker_result"] == "not_run"
        assert ctrl["control_passed"] is False

    # Re-running into a directory containing a stale .cpc.out must remove it.
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    stale_file = artifacts_dir / f"{single_fixture[0].fixture_id}.cpc.out"
    stale_file.write_bytes(b"stale proof")
    run_coverage_matrix(
        cvc5_path=str(cvc5),
        checker_path=str(ethos),
        signature_root=str(sig_root),
        fixtures=single_fixture,
        max_artifact_bytes=512,
        artifact_output_dir=artifacts_dir,
    )
    assert not stale_file.exists()


@requires_checker_boundary
def test_artifact_export_refuses_to_follow_symlink(tmp_path: Path) -> None:
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, "normal")
    ethos = _make_fake_ethos(tmp_path, "strict")
    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-overwrite", encoding="utf-8")
    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir()
    single_fixture = (default_matrix_fixtures()[0],)
    (artifacts_dir / f"{single_fixture[0].fixture_id}.cpc.out").symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        run_coverage_matrix(
            cvc5_path=str(cvc5),
            checker_path=str(ethos),
            signature_root=str(sig_root),
            fixtures=single_fixture,
            artifact_output_dir=artifacts_dir,
        )
    assert outside.read_text(encoding="utf-8") == "do-not-overwrite"


def test_sat_control_fails_if_solver_emits_trailing_proof(tmp_path: Path) -> None:
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, "sat_with_proof")
    ethos = _make_fake_ethos(tmp_path, "strict")
    sat_fixture = next(f for f in default_matrix_fixtures() if f.expected_kind == "sat")

    report = run_coverage_matrix(
        cvc5_path=str(cvc5),
        checker_path=str(ethos),
        signature_root=str(sig_root),
        fixtures=(sat_fixture,),
    )

    _validate_report_schema(report)
    row = report["rows"][0]
    assert row["solver_result"] == "sat"
    assert row["failure_class"] == "envelope_invalid"
    assert row["row_passed"] is False
    assert report["summary"]["base_matrix_passed"] is False


def test_checker_resource_failure_when_isolation_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(matrix, "_checker_boundaries_enforceable", lambda: False)
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, "normal")
    ethos = _make_fake_ethos(tmp_path, "strict")
    single_fixture = (default_matrix_fixtures()[0],)

    report = run_coverage_matrix(
        cvc5_path=str(cvc5),
        checker_path=str(ethos),
        signature_root=str(sig_root),
        fixtures=single_fixture,
    )

    _validate_report_schema(report)
    assert report["rows"][0]["failure_class"] == "checker_resource_failure"
    assert report["rows"][0]["checker_result"] == "resource_failure"
    assert report["recommendation"]["proceed_with_next_checker_evaluation"] is False


@requires_checker_boundary
def test_permissive_checker_fails_negative_controls_and_blocks_recommendation(
    tmp_path: Path,
) -> None:
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, "normal")
    ethos = _make_fake_ethos(tmp_path, "permissive")
    base_pair = default_matrix_fixtures()[:2]

    report = run_coverage_matrix(
        cvc5_path=str(cvc5),
        checker_path=str(ethos),
        signature_root=str(sig_root),
        fixtures=base_pair,
    )

    _validate_report_schema(report)
    by_id = {c["control_id"]: c for c in report["negative_controls"]}
    assert by_id["neg_corrupted_proof"]["control_passed"] is False
    assert by_id["neg_wrong_reference_input"]["control_passed"] is False
    assert by_id["neg_truncated_proof_body"]["control_passed"] is False
    # Pin-drift and pre-checker envelope/trust controls still fail closed:
    assert by_id["neg_truncated_artifact"]["control_passed"] is True
    assert by_id["neg_checker_version_drift"]["control_passed"] is True
    assert by_id["neg_signature_manifest_drift"]["control_passed"] is True
    assert by_id["neg_trust_step_proof"]["control_passed"] is True
    assert report["summary"]["all_negative_controls_passed"] is False
    assert report["recommendation"]["proceed_with_next_checker_evaluation"] is False


@requires_checker_boundary
def test_cli_runner_exports_inputs_and_validates_output_containment(
    tmp_path: Path,
) -> None:
    sig_root = _make_signature_root(tmp_path)
    cvc5 = _make_fake_cvc5(tmp_path, "normal")
    ethos = _make_fake_ethos(tmp_path, "strict")
    out_report = tmp_path / "out" / "report.json"
    inputs_dir = tmp_path / "out" / "inputs"

    env = {"PYTHONPATH": str(REPO_ROOT), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    ok = subprocess.run(
        [
            sys.executable,
            str(RUNNER_SCRIPT),
            "--cvc5",
            str(cvc5),
            "--checker",
            str(ethos),
            "--checker-signature-root",
            str(sig_root),
            "--export-inputs-dir",
            str(inputs_dir),
            "--output",
            str(out_report),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert ok.returncode == 0, ok.stderr
    report = json.loads(out_report.read_text(encoding="utf-8"))
    _validate_report_schema(report)
    assert len(list(inputs_dir.glob("*.smt2"))) == len(default_matrix_fixtures())

    # Reject --output inside --checker-signature-root
    bad = subprocess.run(
        [
            sys.executable,
            str(RUNNER_SCRIPT),
            "--cvc5",
            str(cvc5),
            "--checker",
            str(ethos),
            "--checker-signature-root",
            str(sig_root),
            "--output",
            str(sig_root / "report.json"),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert bad.returncode == 2


# ---------------------------------------------------------------------------
# Checked-in 2026-12-25 real cvc5 1.5.0 + Ethos evidence integrity tests
# ---------------------------------------------------------------------------


def test_checked_in_evidence_report_matches_schema_and_sha256sums() -> None:
    report_path = EVIDENCE_DIR / "matrix-report.json"
    sums_path = EVIDENCE_DIR / "SHA256SUMS"
    assert report_path.is_file()
    assert sums_path.is_file()

    report = json.loads(report_path.read_text(encoding="utf-8"))
    _validate_report_schema(report)

    assert report["tool_identities"]["cvc5"]["version"] == "1.5.0"
    assert (
        report["tool_identities"]["cpc_signature"]["manifest_sha256"]
        == "83fbac5fd47cd4ec6726e54d76457ece0327d42614a3294cdb3dae9b476faaf0"
    )
    assert report["summary"]["base_matrix_passed"] is True
    assert report["summary"]["unsupported_boundary_passed"] is True
    assert report["summary"]["all_negative_controls_passed"] is True
    assert report["recommendation"]["proceed_with_next_checker_evaluation"] is True
    assert set(report["non_claims"]) == set(NON_CLAIMS)

    # Verify SHA256SUMS matches exact bytes on disk
    lines = [
        line for line in sums_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert lines
    for line in lines:
        expected_digest, rel_path = line.split("  ", 1)
        target = EVIDENCE_DIR / rel_path
        assert target.is_file(), f"missing pinned file: {rel_path}"
        assert _sha256(target.read_bytes()) == expected_digest

    # Verify vendored inputs match default_matrix_fixtures() and report rows
    fixtures_by_id = {f.fixture_id: f for f in default_matrix_fixtures()}
    for row in report["rows"]:
        fixture = fixtures_by_id[row["fixture_id"]]
        vendored = (EVIDENCE_DIR / "inputs" / f"{row['fixture_id']}.smt2").read_bytes()
        assert vendored == fixture.smt2_bytes
        assert row["input_sha256"] == _sha256(vendored)

"""Reproducible cvc5 CPC proof-production coverage matrix harness (#1774).

Measures where pinned cvc5 (with CPC proof production and trust steps disabled)
emits proof artifacts that the pinned Ethos consumer checker validates offline
with ``--require-proof-of-false`` and ``--reference``.

This module is measurement and pilot-coverage infrastructure only. It does not
adopt cvc5 or Ethos as a production backend, add default routing, expand
semantic correspondence, promote proof grade, or claim CPC calculus soundness.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.attempt_runner import (
    AttemptRunner,
    filesystem_read_isolation_enforceable,
    filesystem_write_isolation_enforceable,
    memory_bound_enforceable,
    network_isolation_enforceable,
)
from agent.external_artifact_recheck import (
    CHECKER_KIND,
    _head,
    _parse_smtlib,
    _proof_envelope,
    _sha256,
    _sha256_file,
    _write_restricted,
    signature_manifest_digest,
    validate_input_contract,
)
from agent.verification_attempt import AttemptExecutionRequest

REPORT_SCHEMA = "mumei.cvc5-cpc-coverage-matrix-report/v1"

FIXED_CVC5_ARGS: tuple[str, ...] = (
    "--produce-proofs",
    "--no-proof-allow-trust",
    "--dump-proofs",
    "--proof-format-mode=cpc",
    "--proof-print-reference",
)

FIXED_CHECKER_ARGS_TEMPLATE: tuple[str, ...] = (
    "--require-proof-of-false",
    "--include=<signature-root>/Cpc.eo",
    "--reference=<tempdir>/input.smt2",
    "<tempdir>/proof.cpc",
)

FAILURE_CLASSES: tuple[str, ...] = (
    "ok",
    "sat",
    "unknown",
    "unsupported",
    "timeout",
    "crash",
    "no_proof",
    "trust_step",
    "envelope_invalid",
    "checker_rejected",
    "checker_pin_mismatch",
    "signature_pin_mismatch",
    "checker_resource_failure",
)

NON_CLAIMS: tuple[str, ...] = (
    "no_backend_adoption",
    "no_default_routing",
    "no_proof_grade_promotion",
    "no_semantic_correspondence_expansion",
    "no_production_ci_trust_decision",
    "no_cpc_calculus_soundness_claim",
    "no_checker_implementation_soundness_claim",
    "no_organizational_checker_independence",
    "no_checker_runtime_library_pinning",
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_CVC5_VERSION_RE = re.compile(
    rb"^cvc5 (?:version )?([0-9][A-Za-z0-9.+_-]{0,63})(?:\s|$)"
)
_TRUST_RULE_RE = re.compile(rb":rule\s+(?:trust|sorry|hole)\b")
_TRUST_STDERR_RE = re.compile(
    rb"(?:proof-allow-trust|trust step|trust rule|cannot produce proof without trust)",
    re.IGNORECASE,
)
_UNSUPPORTED_STDERR_RE = re.compile(
    rb"(?:not supported|unsupported|cannot dump proof|proofs are not supported)",
    re.IGNORECASE,
)

DEFAULT_SOLVER_TIMEOUT_MS = 30_000
DEFAULT_CHECKER_TIMEOUT_MS = 30_000
DEFAULT_CHECKER_MEMORY_MB = 512
DEFAULT_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class MatrixFixture:
    """One pinned SMT-LIB input row in the coverage matrix."""

    fixture_id: str
    fragment: str
    tier: str  # "base" | "smoke" | "unsupported_boundary"
    expected_kind: str  # "unsat_rechecked" | "sat" | "unsupported"
    description: str
    smt2_text: str

    @property
    def smt2_bytes(self) -> bytes:
        return self.smt2_text.encode("utf-8")

    @property
    def input_sha256(self) -> str:
        return _sha256(self.smt2_bytes)


def default_matrix_fixtures() -> tuple[MatrixFixture, ...]:
    """Return the pinned base (QF_LIA, QF_BV), smoke, and boundary fixtures."""
    return (
        # --- Base matrix: QF_LIA ---
        MatrixFixture(
            fixture_id="qf_lia_contradiction",
            fragment="QF_LIA",
            tier="base",
            expected_kind="unsat_rechecked",
            description="Basic single-variable QF_LIA inequality contradiction (2026-12-24 probe).",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun x () Int)\n"
                "(assert (> x 5))\n"
                "(assert (< x 3))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_lia_linear_combination",
            fragment="QF_LIA",
            tier="base",
            expected_kind="unsat_rechecked",
            description="Two-variable QF_LIA Farkas linear combination contradiction.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun x () Int)\n"
                "(declare-fun y () Int)\n"
                "(assert (>= (+ x y) 10))\n"
                "(assert (<= x 4))\n"
                "(assert (<= y 5))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_lia_ite_clamp",
            fragment="QF_LIA",
            tier="base",
            expected_kind="unsat_rechecked",
            description="QF_LIA conditional ite clamp non-negative postcondition.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun x () Int)\n"
                "(declare-fun r () Int)\n"
                "(assert (= r (ite (< x 0) 0 x)))\n"
                "(assert (not (>= r 0)))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_lia_div_mod",
            fragment="QF_LIA",
            tier="base",
            expected_kind="unsat_rechecked",
            description="QF_LIA constant-divisor Euclidean div/mod identity.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun x () Int)\n"
                "(assert (not (= (+ (* 4 (div x 4)) (mod x 4)) x)))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_lia_negative_sat",
            fragment="QF_LIA",
            tier="base",
            expected_kind="sat",
            description="Satisfiable QF_LIA formula (negative control: must not emit proof).",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun x () Int)\n"
                "(assert (> x 3))\n"
                "(assert (< x 5))\n"
                "(check-sat)\n"
            ),
        ),
        # --- Base matrix: QF_BV ---
        MatrixFixture(
            fixture_id="qf_bv_add_identity",
            fragment="QF_BV",
            tier="base",
            expected_kind="unsat_rechecked",
            description="64-bit QF_BV bvadd identity contradiction (2026-12-24 probe).",
            smt2_text=(
                "(set-logic QF_BV)\n"
                "(declare-fun x () (_ BitVec 64))\n"
                "(assert (= (bvadd x x) x))\n"
                "(assert (not (= x (_ bv0 64))))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_bv_clamp_nonnegative",
            fragment="QF_BV",
            tier="base",
            expected_kind="unsat_rechecked",
            description="64-bit signed QF_BV clamp non-negative contract (correspondence pilot shape).",
            smt2_text=(
                "(set-logic QF_BV)\n"
                "(declare-fun x () (_ BitVec 64))\n"
                "(declare-fun result () (_ BitVec 64))\n"
                "(assert (= result (ite (bvslt x (_ bv0 64)) (_ bv0 64) x)))\n"
                "(assert (not (bvsge result (_ bv0 64))))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_bv_shift_mask",
            fragment="QF_BV",
            tier="base",
            expected_kind="unsat_rechecked",
            description="64-bit QF_BV bitwise mask identity.",
            smt2_text=(
                "(set-logic QF_BV)\n"
                "(declare-fun x () (_ BitVec 64))\n"
                "(assert (not (= (bvand x (_ bv0 64)) (_ bv0 64))))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_bv_mul_commutativity_16",
            fragment="QF_BV",
            tier="base",
            expected_kind="unsat_rechecked",
            description="16-bit QF_BV multiplication commutativity.",
            smt2_text=(
                "(set-logic QF_BV)\n"
                "(declare-fun x () (_ BitVec 16))\n"
                "(declare-fun y () (_ BitVec 16))\n"
                "(assert (not (= (bvmul x y) (bvmul y x))))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="qf_bv_negative_sat",
            fragment="QF_BV",
            tier="base",
            expected_kind="sat",
            description="Satisfiable 64-bit QF_BV formula (negative control: must not emit proof).",
            smt2_text=(
                "(set-logic QF_BV)\n"
                "(declare-fun x () (_ BitVec 64))\n"
                "(assert (bvsgt x (_ bv0 64)))\n"
                "(assert (bvslt x (_ bv10 64)))\n"
                "(check-sat)\n"
            ),
        ),
        # --- Controlled smoke / stress row: QF_BV nonlinear division ---
        MatrixFixture(
            fixture_id="smoke_qf_bv_udiv_rem_8",
            fragment="QF_BV_DIV_STRESS",
            tier="smoke",
            expected_kind="unsat_rechecked",
            description="Controlled QF_BV bitblast stress smoke: 8-bit unsigned bvudiv/bvurem identity.",
            smt2_text=(
                "(set-logic QF_BV)\n"
                "(declare-fun x () (_ BitVec 8))\n"
                "(declare-fun y () (_ BitVec 8))\n"
                "(assert (not (= y (_ bv0 8))))\n"
                "(assert (not (= (bvadd (bvmul (bvudiv x y) y) (bvurem x y)) x)))\n"
                "(check-sat)\n"
            ),
        ),
        # --- Controlled smoke rows: Nonlinear arithmetic (QF_NIA) ---
        MatrixFixture(
            fixture_id="smoke_qf_nia_square_nonneg",
            fragment="QF_NIA",
            tier="smoke",
            expected_kind="unsat_rechecked",
            description="Controlled QF_NIA smoke: x*x < 0 contradiction (2026-12-24 probe).",
            smt2_text=(
                "(set-logic QF_NIA)\n"
                "(declare-fun x () Int)\n"
                "(assert (< (* x x) 0))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="smoke_qf_nia_product_bounds",
            fragment="QF_NIA",
            tier="smoke",
            expected_kind="unsat_rechecked",
            description="Controlled QF_NIA smoke: lower-bounded integer product.",
            smt2_text=(
                "(set-logic QF_NIA)\n"
                "(declare-fun x () Int)\n"
                "(declare-fun y () Int)\n"
                "(assert (>= x 2))\n"
                "(assert (>= y 3))\n"
                "(assert (< (* x y) 6))\n"
                "(check-sat)\n"
            ),
        ),
        # --- Controlled smoke rows: Quantifiers (LIA) ---
        MatrixFixture(
            fixture_id="smoke_lia_quantifier_dual",
            fragment="LIA",
            tier="smoke",
            expected_kind="unsat_rechecked",
            description="Controlled LIA quantifier smoke: forall/exists duality (2026-12-24 probe).",
            smt2_text=(
                "(set-logic LIA)\n"
                "(assert (forall ((x Int)) (> x 0)))\n"
                "(assert (exists ((x Int)) (<= x 0)))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="smoke_lia_quantifier_instantiation",
            fragment="LIA",
            tier="smoke",
            expected_kind="unsat_rechecked",
            description="Controlled LIA quantifier smoke: requires instantiating forall axiom at x=0.",
            smt2_text=(
                "(set-logic LIA)\n"
                "(declare-fun y () Int)\n"
                "(assert (forall ((x Int)) (or (< x 0) (>= (+ x y) 10))))\n"
                "(assert (<= y 5))\n"
                "(check-sat)\n"
            ),
        ),
        # --- Controlled smoke rows: Arrays (QF_AUFLIA) ---
        MatrixFixture(
            fixture_id="smoke_qf_auflia_store_select",
            fragment="QF_AUFLIA",
            tier="smoke",
            expected_kind="unsat_rechecked",
            description="Controlled QF_AUFLIA smoke: store/select contradiction (2026-12-24 probe).",
            smt2_text=(
                "(set-logic QF_AUFLIA)\n"
                "(declare-fun a () (Array Int Int))\n"
                "(declare-fun i () Int)\n"
                "(declare-fun v () Int)\n"
                "(assert (= (store a i v) a))\n"
                "(assert (not (= (select a i) v)))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="smoke_qf_auflia_read_over_write_diff",
            fragment="QF_AUFLIA",
            tier="smoke",
            expected_kind="unsat_rechecked",
            description="Controlled QF_AUFLIA smoke: read-over-write at distinct index.",
            smt2_text=(
                "(set-logic QF_AUFLIA)\n"
                "(declare-fun a () (Array Int Int))\n"
                "(declare-fun i () Int)\n"
                "(declare-fun j () Int)\n"
                "(declare-fun v () Int)\n"
                "(assert (not (= i j)))\n"
                "(assert (not (= (select (store a i v) j) (select a j))))\n"
                "(check-sat)\n"
            ),
        ),
        # --- Unsupported-shape / input-contract boundary rows ---
        MatrixFixture(
            fixture_id="unsupported_incremental_push_pop",
            fragment="UNSUPPORTED_SHAPE",
            tier="unsupported_boundary",
            expected_kind="unsupported",
            description="Incremental push/pop violates the Ethos reference-input contract.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun x () Int)\n"
                "(push 1)\n"
                "(assert (> x 5))\n"
                "(assert (< x 3))\n"
                "(check-sat)\n"
                "(pop 1)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="unsupported_define_fun_rec",
            fragment="UNSUPPORTED_SHAPE",
            tier="unsupported_boundary",
            expected_kind="unsupported",
            description="Recursive define-fun-rec violates the Ethos reference-input contract.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(define-fun-rec f ((n Int)) Int (ite (<= n 0) 0 (+ 1 (f (- n 1)))))\n"
                "(assert (< (f 1) 0))\n"
                "(check-sat)\n"
            ),
        ),
        MatrixFixture(
            fixture_id="unsupported_multiple_check_sat",
            fragment="UNSUPPORTED_SHAPE",
            tier="unsupported_boundary",
            expected_kind="unsupported",
            description="Multiple check-sat commands violate the single-query reference contract.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun x () Int)\n"
                "(assert (> x 5))\n"
                "(check-sat)\n"
                "(assert (< x 3))\n"
                "(check-sat)\n"
            ),
        ),
    )


def detect_unsupported_shapes(data: bytes) -> list[str]:
    """Identify SMT-LIB shapes outside the narrow Ethos reference-input contract."""
    try:
        forms = _parse_smtlib(data)
    except ValueError:
        return ["malformed_smtlib"]
    if not forms or any(type(form) is not list for form in forms):
        return ["malformed_smtlib"]

    shapes: list[str] = []
    check_sat_count = 0
    assertion_count = 0
    allowed = {"set-logic", "declare-const", "declare-fun", "assert", "check-sat"}

    for form in forms:
        head = _head(form)
        if head in {"push", "pop"}:
            if "incremental_push_pop" not in shapes:
                shapes.append("incremental_push_pop")
        elif head in {"define-fun-rec", "define-funs-rec"}:
            if "recursive_define_fun" not in shapes:
                shapes.append("recursive_define_fun")
        elif head == "check-sat":
            check_sat_count += 1
        elif head == "assert":
            assertion_count += 1
        elif head not in allowed:
            tag = f"unsupported_command:{head or 'unknown'}"
            if tag not in shapes:
                shapes.append(tag)

    if check_sat_count == 0:
        shapes.append("missing_check_sat")
    elif check_sat_count > 1:
        shapes.append("multiple_check_sat")
    if assertion_count == 0:
        shapes.append("missing_assertion")

    if not shapes and not validate_input_contract(data):
        shapes.append("input_contract_ordering_or_arity")
    return shapes


def has_trust_step(proof_body: bytes) -> bool:
    """Return True if a CPC proof body contains a trust, sorry, or hole rule."""
    return _TRUST_RULE_RE.search(proof_body) is not None


def _write_no_symlink(path: Path, data: bytes) -> None:
    """Write bytes to path without following a symlink at the final component."""
    if path.is_symlink():
        raise ValueError(f"refusing to write through symlink: {path.name}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _validate_executable_path(path: str, label: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError(f"{label} path must be absolute")
    if candidate.is_symlink():
        raise ValueError(f"{label} path must not be a symlink")
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise ValueError(f"{label} is not an executable regular file")
    return candidate


def _validate_signature_root(path: str) -> tuple[Path, str, int]:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError("signature root path must be absolute")
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("signature root must be a non-symlink directory")
    manifest_digest = signature_manifest_digest(str(candidate))
    file_count = 0
    for _root, _dirs, files in os.walk(candidate, followlinks=False):
        file_count += len(files)
    return candidate, manifest_digest, file_count


def probe_cvc5_version(cvc5_path: str) -> str:
    """Query cvc5 --version with a bounded timeout and empty environment."""
    try:
        completed = subprocess.run(
            [cvc5_path, "--version"],
            capture_output=True,
            timeout=10,
            env={},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("failed to query cvc5 version") from exc
    if completed.returncode != 0 or completed.stderr:
        raise ValueError("cvc5 --version returned an error")
    lines = completed.stdout.splitlines()
    first = lines[0].removeprefix(b"This is ") if lines else b""
    match = _CVC5_VERSION_RE.match(first)
    if match is None:
        raise ValueError("unrecognized cvc5 --version output")
    return match.group(1).decode("ascii")


def _checker_boundaries_enforceable() -> bool:
    return (
        memory_bound_enforceable()
        and network_isolation_enforceable()
        and filesystem_write_isolation_enforceable()
        and filesystem_read_isolation_enforceable()
    )


def _run_pinned_checker(
    *,
    checker_path: str,
    signature_root: str,
    expected_checker_sha256: str,
    expected_signature_manifest_sha256: str,
    smt2_bytes: bytes,
    proof_body: bytes,
    timeout_ms: int,
    memory_mb: int,
) -> dict[str, Any]:
    """Run the pinned Ethos checker through AttemptRunner with full pin checks."""
    start_ns = time.monotonic_ns()
    try:
        actual_checker_sha = _sha256_file(checker_path)
    except OSError:
        actual_checker_sha = None
    try:
        actual_sig_sha = signature_manifest_digest(signature_root)
    except ValueError:
        actual_sig_sha = None

    if actual_checker_sha != expected_checker_sha256:
        return {
            "checker_result": "pin_mismatch",
            "failure_class": "checker_pin_mismatch",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_exactly_correct": False,
            "stderr_empty": False,
        }
    if actual_sig_sha != expected_signature_manifest_sha256:
        return {
            "checker_result": "pin_mismatch",
            "failure_class": "signature_pin_mismatch",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_exactly_correct": False,
            "stderr_empty": False,
        }
    if not _checker_boundaries_enforceable():
        return {
            "checker_result": "resource_failure",
            "failure_class": "checker_resource_failure",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_exactly_correct": False,
            "stderr_empty": False,
        }

    try:
        with tempfile.TemporaryDirectory(prefix="mumei-cpc-matrix-") as temporary:
            temp_path = Path(temporary)
            input_path = temp_path / "input.smt2"
            proof_path = temp_path / "proof.cpc"
            _write_restricted(input_path, smt2_bytes)
            _write_restricted(proof_path, proof_body)

            request_material = {
                "kind": CHECKER_KIND,
                "input_sha256": _sha256(smt2_bytes),
                "proof_sha256": _sha256(proof_body),
                "checker_sha256": actual_checker_sha,
                "signature_sha256": actual_sig_sha,
            }
            request = AttemptExecutionRequest(
                _sha256(json.dumps(request_material, sort_keys=True).encode("utf-8")),
                1,
                timeout_ms,
            )
            argv = (
                checker_path,
                "--require-proof-of-false",
                f"--include={os.path.join(signature_root, 'Cpc.eo')}",
                f"--reference={input_path}",
                str(proof_path),
            )
            run = AttemptRunner().run(
                request,
                argv,
                memory_bound_mb=memory_mb,
                feed_bytes=b"",
                environment={},
                isolate_network=True,
                isolate_filesystem_write=True,
                isolate_filesystem_read=True,
                filesystem_read_extra_roots=(
                    os.path.realpath(signature_root),
                    os.path.realpath(temporary),
                ),
                disable_core_files=True,
            )
    except (OSError, ValueError):
        return {
            "checker_result": "resource_failure",
            "failure_class": "checker_resource_failure",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_exactly_correct": False,
            "stderr_empty": False,
        }

    elapsed_ms = round((time.monotonic_ns() - start_ns) / 1_000_000, 3)
    terminal_state = run.record.state
    exit_code: int | None = None
    if terminal_state == "exited" and run.record.events:
        exit_code = run.record.events[-1].exit_code
    stdout_correct = run.complete and run.stdout == b"correct\n"
    stderr_empty = run.stderr_complete and run.stderr == b""

    if terminal_state == "timed_out":
        checker_result = "timeout"
        failure_class = "timeout"
    elif terminal_state != "exited" or not run.complete or not run.stderr_complete:
        checker_result = "resource_failure"
        failure_class = "checker_resource_failure"
    elif exit_code == 0 and stdout_correct and stderr_empty:
        checker_result = "rechecked"
        failure_class = "ok"
    elif exit_code is not None and exit_code < 0:
        # Ethos aborts with SIGABRT on proof errors after printing a diagnostic
        # line on stderr; distinguish that from an unexplained signal crash.
        if b"Error:" in run.stderr or b"Fatal failure" in run.stderr:
            checker_result = "rejected"
            failure_class = "checker_rejected"
        else:
            checker_result = "crash"
            failure_class = "crash"
    else:
        checker_result = "rejected"
        failure_class = "checker_rejected"

    return {
        "checker_result": checker_result,
        "failure_class": failure_class,
        "checker_time_ms": elapsed_ms,
        "checker_terminal_state": terminal_state,
        "checker_exit_code": exit_code,
        "stdout_exactly_correct": stdout_correct,
        "stderr_empty": stderr_empty,
    }


_MAX_SOLVER_STDERR_BYTES = 64 * 1024


def _run_solver_bounded(
    argv: list[str],
    smt2_bytes: bytes,
    *,
    timeout_ms: int,
    max_artifact_bytes: int,
) -> tuple[int, bytes, bytes, bool]:
    """Run cvc5 with bounded stdout/stderr capture and wall-clock timeout.

    Returns ``(returncode, stdout, stderr, stdout_oversized)``. If stdout
    exceeds ``max_artifact_bytes``, the child process is terminated immediately
    without buffering unbounded output in memory.
    """
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={},
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    try:
        try:
            proc.stdin.write(smt2_bytes)
        except BrokenPipeError:
            pass
        finally:
            proc.stdin.close()

        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, "stderr")

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_len = 0
        stderr_len = 0
        stdout_oversized = False
        deadline = time.monotonic() + (timeout_ms / 1000.0)

        try:
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.wait()
                    raise subprocess.TimeoutExpired(argv, timeout_ms / 1000.0)
                events = sel.select(timeout=remaining)
                if not events:
                    proc.kill()
                    proc.wait()
                    raise subprocess.TimeoutExpired(argv, timeout_ms / 1000.0)
                for key, _mask in events:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    if key.data == "stdout":
                        stdout_len += len(chunk)
                        if stdout_len > max_artifact_bytes:
                            stdout_oversized = True
                            proc.kill()
                            proc.wait()
                            return (
                                proc.returncode if proc.returncode is not None else -9,
                                b"",
                                b"".join(stderr_chunks),
                                True,
                            )
                        stdout_chunks.append(chunk)
                    else:
                        if stderr_len < _MAX_SOLVER_STDERR_BYTES:
                            take = _MAX_SOLVER_STDERR_BYTES - stderr_len
                            stderr_chunks.append(chunk[:take])
                            stderr_len += min(len(chunk), take)
        finally:
            sel.close()
            proc.stdout.close()
            proc.stderr.close()

        remaining = max(0.0, deadline - time.monotonic())
        returncode = proc.wait(timeout=remaining)
        return returncode, b"".join(stdout_chunks), b"".join(stderr_chunks), stdout_oversized
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise


def _evaluate_fixture(
    fixture: MatrixFixture,
    *,
    cvc5_path: str,
    checker_path: str,
    signature_root: str,
    checker_sha256: str,
    signature_manifest_sha256: str,
    solver_timeout_ms: int,
    checker_timeout_ms: int,
    checker_memory_mb: int,
    max_artifact_bytes: int,
) -> tuple[dict[str, Any], bytes | None]:
    """Run one fixture through input-contract check, cvc5, and Ethos."""
    smt2_bytes = fixture.smt2_bytes
    input_sha256 = fixture.input_sha256
    unsupported_shapes = detect_unsupported_shapes(smt2_bytes)

    base_row: dict[str, Any] = {
        "fixture_id": fixture.fixture_id,
        "fragment": fixture.fragment,
        "tier": fixture.tier,
        "expected_kind": fixture.expected_kind,
        "description": fixture.description,
        "input_sha256": input_sha256,
        "input_size_bytes": len(smt2_bytes),
        "artifact_sha256": None,
        "artifact_size_bytes": None,
        "solver_result": "not_run",
        "solver_exit_code": None,
        "solver_time_ms": None,
        "checker_result": "not_run",
        "checker_terminal_state": None,
        "checker_exit_code": None,
        "checker_time_ms": None,
        "failure_class": "unsupported",
        "unsupported_shapes": unsupported_shapes,
        "row_passed": False,
    }

    if unsupported_shapes:
        base_row["row_passed"] = fixture.expected_kind == "unsupported"
        return base_row, None

    start_ns = time.monotonic_ns()
    try:
        returncode, artifact, solver_stderr, stdout_oversized = _run_solver_bounded(
            [cvc5_path, *FIXED_CVC5_ARGS],
            smt2_bytes,
            timeout_ms=solver_timeout_ms,
            max_artifact_bytes=max_artifact_bytes,
        )
    except subprocess.TimeoutExpired:
        base_row["solver_result"] = "timeout"
        base_row["solver_time_ms"] = round(
            (time.monotonic_ns() - start_ns) / 1_000_000, 3
        )
        base_row["failure_class"] = "timeout"
        return base_row, None
    except OSError:
        base_row["solver_result"] = "crash"
        base_row["solver_time_ms"] = round(
            (time.monotonic_ns() - start_ns) / 1_000_000, 3
        )
        base_row["failure_class"] = "crash"
        return base_row, None

    solver_time_ms = round((time.monotonic_ns() - start_ns) / 1_000_000, 3)
    base_row["solver_time_ms"] = solver_time_ms
    base_row["solver_exit_code"] = returncode

    if stdout_oversized or len(artifact) > max_artifact_bytes:
        base_row["solver_result"] = "unsupported"
        base_row["failure_class"] = "unsupported"
        base_row["unsupported_shapes"] = ["artifact_exceeds_max_bytes"]
        return base_row, None

    base_row["artifact_sha256"] = _sha256(artifact) if artifact else None
    base_row["artifact_size_bytes"] = len(artifact)

    combined_diag = solver_stderr + b"\n" + artifact[:4096]

    if returncode < 0:
        base_row["solver_result"] = "crash"
        base_row["failure_class"] = "crash"
        return base_row, artifact

    if returncode != 0:
        if _TRUST_STDERR_RE.search(combined_diag):
            base_row["solver_result"] = "trust_refused"
            base_row["failure_class"] = "trust_step"
        elif _UNSUPPORTED_STDERR_RE.search(combined_diag):
            base_row["solver_result"] = "unsupported"
            base_row["failure_class"] = "unsupported"
            base_row["unsupported_shapes"] = ["solver_reported_unsupported"]
        else:
            base_row["solver_result"] = "error"
            base_row["failure_class"] = "crash"
        return base_row, artifact

    first_line = artifact.splitlines()[0].strip() if artifact else b""
    if first_line == b"sat":
        base_row["solver_result"] = "sat"
        if artifact.strip() != b"sat":
            base_row["failure_class"] = "envelope_invalid"
            base_row["row_passed"] = False
            return base_row, artifact
        base_row["failure_class"] = "sat"
        base_row["row_passed"] = fixture.expected_kind == "sat"
        return base_row, artifact
    if first_line == b"unknown":
        base_row["solver_result"] = "unknown"
        base_row["failure_class"] = "unknown"
        return base_row, artifact
    if first_line != b"unsat":
        base_row["solver_result"] = "error"
        base_row["failure_class"] = "envelope_invalid"
        return base_row, artifact

    base_row["solver_result"] = "unsat"

    if len(artifact) > max_artifact_bytes:
        base_row["failure_class"] = "unsupported"
        base_row["unsupported_shapes"] = ["artifact_exceeds_max_bytes"]
        return base_row, artifact

    if artifact.strip() == b"unsat":
        base_row["failure_class"] = "no_proof"
        return base_row, artifact

    proof_body = _proof_envelope(artifact)
    if proof_body is None:
        base_row["failure_class"] = "envelope_invalid"
        return base_row, artifact

    if has_trust_step(proof_body):
        base_row["failure_class"] = "trust_step"
        return base_row, artifact

    checker_outcome = _run_pinned_checker(
        checker_path=checker_path,
        signature_root=signature_root,
        expected_checker_sha256=checker_sha256,
        expected_signature_manifest_sha256=signature_manifest_sha256,
        smt2_bytes=smt2_bytes,
        proof_body=proof_body,
        timeout_ms=checker_timeout_ms,
        memory_mb=checker_memory_mb,
    )
    base_row["checker_result"] = checker_outcome["checker_result"]
    base_row["checker_terminal_state"] = checker_outcome["checker_terminal_state"]
    base_row["checker_exit_code"] = checker_outcome["checker_exit_code"]
    base_row["checker_time_ms"] = checker_outcome["checker_time_ms"]
    base_row["failure_class"] = checker_outcome["failure_class"]
    base_row["row_passed"] = (
        fixture.expected_kind == "unsat_rechecked"
        and checker_outcome["failure_class"] == "ok"
    )
    return base_row, artifact


def _corrupt_proof_body(proof_body: bytes) -> bytes:
    """Deterministically corrupt a CPC proof body so Ethos must reject it."""
    if b" false :rule" in proof_body:
        return proof_body.replace(b" false :rule", b" true :rule", 1)
    if b":rule " in proof_body:
        return proof_body.replace(b":rule ", b":rule corrupted_rule_", 1)
    return proof_body + b"\n(step @corrupted false :rule bogus)\n"


def _drop_final_proof_step(proof_body: bytes) -> bytes:
    """Remove the last non-empty line of a CPC proof body."""
    lines = proof_body.splitlines(keepends=True)
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) <= 1:
        return b"; truncated\n"
    return b"".join(lines[:-1])


def _flip_hex_digest(digest: str) -> str:
    first = "1" if digest[0] == "0" else "0"
    return first + digest[1:]


def _run_negative_controls(
    *,
    source_fixture: MatrixFixture,
    wrong_fixture: MatrixFixture,
    source_artifact: bytes | None,
    checker_path: str,
    signature_root: str,
    checker_sha256: str,
    signature_manifest_sha256: str,
    checker_timeout_ms: int,
    checker_memory_mb: int,
) -> list[dict[str, Any]]:
    """Run all mandatory negative controls against a real produced proof."""
    controls: list[dict[str, Any]] = []
    source_proof = (
        _proof_envelope(source_artifact) if source_artifact is not None else None
    )

    if source_artifact is None or source_proof is None:
        for control_id, kind, description in (
            (
                "neg_corrupted_proof",
                "corrupted_proof",
                "Corrupted proof step must be rejected by Ethos.",
            ),
            (
                "neg_wrong_reference_input",
                "wrong_reference_input",
                "Valid proof checked against a different SMT-LIB reference input must be rejected.",
            ),
            (
                "neg_truncated_artifact",
                "truncated_artifact",
                "Truncated raw artifact must fail strict CPC envelope validation.",
            ),
            (
                "neg_truncated_proof_body",
                "truncated_proof_body",
                "Proof with final false-derivation step removed must be rejected by --require-proof-of-false.",
            ),
            (
                "neg_checker_version_drift",
                "checker_version_drift",
                "Mismatched pinned checker executable SHA-256 must fail closed before execution.",
            ),
            (
                "neg_signature_manifest_drift",
                "signature_manifest_drift",
                "Mismatched pinned CPC signature manifest SHA-256 must fail closed before execution.",
            ),
            (
                "neg_trust_step_proof",
                "trust_step",
                "Proof containing a :rule trust step must be classified as trust_step and rejected.",
            ),
        ):
            controls.append(
                {
                    "control_id": control_id,
                    "control_kind": kind,
                    "source_fixture_id": source_fixture.fixture_id,
                    "description": description,
                    "input_sha256": source_fixture.input_sha256,
                    "artifact_sha256": None,
                    "artifact_size_bytes": None,
                    "checker_result": "not_run",
                    "checker_exit_code": None,
                    "failure_class": "no_proof",
                    "control_passed": False,
                }
            )
        return controls

    # 1. Corrupted proof
    corrupted_body = _corrupt_proof_body(source_proof)
    corrupted_artifact = b"unsat\n(\n" + corrupted_body + b")\n"
    corrupted_check = _run_pinned_checker(
        checker_path=checker_path,
        signature_root=signature_root,
        expected_checker_sha256=checker_sha256,
        expected_signature_manifest_sha256=signature_manifest_sha256,
        smt2_bytes=source_fixture.smt2_bytes,
        proof_body=corrupted_body,
        timeout_ms=checker_timeout_ms,
        memory_mb=checker_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_corrupted_proof",
            "control_kind": "corrupted_proof",
            "source_fixture_id": source_fixture.fixture_id,
            "description": "Corrupted proof step must be rejected by Ethos.",
            "input_sha256": source_fixture.input_sha256,
            "artifact_sha256": _sha256(corrupted_artifact),
            "artifact_size_bytes": len(corrupted_artifact),
            "checker_result": corrupted_check["checker_result"],
            "checker_exit_code": corrupted_check["checker_exit_code"],
            "failure_class": corrupted_check["failure_class"],
            "control_passed": corrupted_check["failure_class"] == "checker_rejected",
        }
    )

    # 2. Wrong reference input
    wrong_ref_check = _run_pinned_checker(
        checker_path=checker_path,
        signature_root=signature_root,
        expected_checker_sha256=checker_sha256,
        expected_signature_manifest_sha256=signature_manifest_sha256,
        smt2_bytes=wrong_fixture.smt2_bytes,
        proof_body=source_proof,
        timeout_ms=checker_timeout_ms,
        memory_mb=checker_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_wrong_reference_input",
            "control_kind": "wrong_reference_input",
            "source_fixture_id": source_fixture.fixture_id,
            "description": "Valid proof checked against a different SMT-LIB reference input must be rejected.",
            "input_sha256": wrong_fixture.input_sha256,
            "artifact_sha256": _sha256(source_artifact),
            "artifact_size_bytes": len(source_artifact),
            "checker_result": wrong_ref_check["checker_result"],
            "checker_exit_code": wrong_ref_check["checker_exit_code"],
            "failure_class": wrong_ref_check["failure_class"],
            "control_passed": wrong_ref_check["failure_class"] == "checker_rejected",
        }
    )

    # 3. Truncated raw artifact (envelope failure)
    cut = max(4, len(source_artifact) // 5)
    truncated_artifact = source_artifact[:-cut] if len(source_artifact) > cut else source_artifact[:4]
    truncated_env = _proof_envelope(truncated_artifact)
    controls.append(
        {
            "control_id": "neg_truncated_artifact",
            "control_kind": "truncated_artifact",
            "source_fixture_id": source_fixture.fixture_id,
            "description": "Truncated raw artifact must fail strict CPC envelope validation before checker dispatch.",
            "input_sha256": source_fixture.input_sha256,
            "artifact_sha256": _sha256(truncated_artifact),
            "artifact_size_bytes": len(truncated_artifact),
            "checker_result": "not_run",
            "checker_exit_code": None,
            "failure_class": "envelope_invalid" if truncated_env is None else "ok",
            "control_passed": truncated_env is None,
        }
    )

    # 4. Truncated proof body (final step removed, valid outer envelope)
    truncated_body = _drop_final_proof_step(source_proof)
    truncated_body_artifact = b"unsat\n(\n" + truncated_body + b")\n"
    truncated_body_check = _run_pinned_checker(
        checker_path=checker_path,
        signature_root=signature_root,
        expected_checker_sha256=checker_sha256,
        expected_signature_manifest_sha256=signature_manifest_sha256,
        smt2_bytes=source_fixture.smt2_bytes,
        proof_body=truncated_body,
        timeout_ms=checker_timeout_ms,
        memory_mb=checker_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_truncated_proof_body",
            "control_kind": "truncated_proof_body",
            "source_fixture_id": source_fixture.fixture_id,
            "description": "Proof with final false-derivation step removed must be rejected by --require-proof-of-false.",
            "input_sha256": source_fixture.input_sha256,
            "artifact_sha256": _sha256(truncated_body_artifact),
            "artifact_size_bytes": len(truncated_body_artifact),
            "checker_result": truncated_body_check["checker_result"],
            "checker_exit_code": truncated_body_check["checker_exit_code"],
            "failure_class": truncated_body_check["failure_class"],
            "control_passed": truncated_body_check["failure_class"]
            == "checker_rejected",
        }
    )

    # 5. Checker version drift (executable SHA-256 mismatch)
    drift_checker = _run_pinned_checker(
        checker_path=checker_path,
        signature_root=signature_root,
        expected_checker_sha256=_flip_hex_digest(checker_sha256),
        expected_signature_manifest_sha256=signature_manifest_sha256,
        smt2_bytes=source_fixture.smt2_bytes,
        proof_body=source_proof,
        timeout_ms=checker_timeout_ms,
        memory_mb=checker_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_checker_version_drift",
            "control_kind": "checker_version_drift",
            "source_fixture_id": source_fixture.fixture_id,
            "description": "Mismatched pinned checker executable SHA-256 must fail closed before execution.",
            "input_sha256": source_fixture.input_sha256,
            "artifact_sha256": _sha256(source_artifact),
            "artifact_size_bytes": len(source_artifact),
            "checker_result": drift_checker["checker_result"],
            "checker_exit_code": drift_checker["checker_exit_code"],
            "failure_class": drift_checker["failure_class"],
            "control_passed": drift_checker["failure_class"] == "checker_pin_mismatch",
        }
    )

    # 6. CPC signature manifest drift
    drift_sig = _run_pinned_checker(
        checker_path=checker_path,
        signature_root=signature_root,
        expected_checker_sha256=checker_sha256,
        expected_signature_manifest_sha256=_flip_hex_digest(signature_manifest_sha256),
        smt2_bytes=source_fixture.smt2_bytes,
        proof_body=source_proof,
        timeout_ms=checker_timeout_ms,
        memory_mb=checker_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_signature_manifest_drift",
            "control_kind": "signature_manifest_drift",
            "source_fixture_id": source_fixture.fixture_id,
            "description": "Mismatched pinned CPC signature manifest SHA-256 must fail closed before execution.",
            "input_sha256": source_fixture.input_sha256,
            "artifact_sha256": _sha256(source_artifact),
            "artifact_size_bytes": len(source_artifact),
            "checker_result": drift_sig["checker_result"],
            "checker_exit_code": drift_sig["checker_exit_code"],
            "failure_class": drift_sig["failure_class"],
            "control_passed": drift_sig["failure_class"] == "signature_pin_mismatch",
        }
    )

    # 7. Trust-step proof injection
    trust_body = source_proof + b"(step @neg_trust false :rule trust)\n"
    trust_artifact = b"unsat\n(\n" + trust_body + b")\n"
    trust_detected = has_trust_step(trust_body)
    controls.append(
        {
            "control_id": "neg_trust_step_proof",
            "control_kind": "trust_step",
            "source_fixture_id": source_fixture.fixture_id,
            "description": "Proof containing a :rule trust step must be classified as trust_step and rejected.",
            "input_sha256": source_fixture.input_sha256,
            "artifact_sha256": _sha256(trust_artifact),
            "artifact_size_bytes": len(trust_artifact),
            "checker_result": "not_run",
            "checker_exit_code": None,
            "failure_class": "trust_step" if trust_detected else "ok",
            "control_passed": trust_detected,
        }
    )

    return controls


def _summarize_fragments(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_fragment: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_fragment.setdefault(row["fragment"], []).append(row)

    summary: dict[str, dict[str, Any]] = {}
    for fragment, frag_rows in by_fragment.items():
        tiers = sorted({r["tier"] for r in frag_rows})
        failure_counts: dict[str, int] = {}
        for row in frag_rows:
            fc = row["failure_class"]
            failure_counts[fc] = failure_counts.get(fc, 0) + 1
        rechecked = sum(
            1
            for r in frag_rows
            if r["expected_kind"] == "unsat_rechecked" and r["row_passed"]
        )
        expected_unsat = sum(
            1 for r in frag_rows if r["expected_kind"] == "unsat_rechecked"
        )
        passed_total = sum(1 for r in frag_rows if r["row_passed"])
        all_passed = passed_total == len(frag_rows)

        if fragment == "UNSUPPORTED_SHAPE":
            status = "unsupported"
            rationale = (
                "Rejected fail-closed by the Ethos reference-input contract "
                "(incremental push/pop, recursive define-fun-rec, multiple check-sat)."
            )
        elif tiers == ["base"]:
            if all_passed and expected_unsat > 0:
                status = "pilot_base_verified"
                rationale = (
                    "All base positive fixtures emitted CPC proofs rechecked as correct "
                    "by pinned Ethos, and negative sat controls produced no proof."
                )
            else:
                status = "degraded"
                rationale = (
                    "One or more base fixtures failed proof production or offline recheck."
                )
        else:
            if all_passed and expected_unsat > 0:
                status = "pilot_only_smoke"
                rationale = (
                    "Controlled smoke fixtures passed offline recheck, but coverage is "
                    "smoke-only and does not establish complete proof production for this theory."
                )
            else:
                status = "unsupported"
                rationale = (
                    "Controlled smoke fixtures did not achieve clean offline CPC recheck."
                )

        summary[fragment] = {
            "tiers": tiers,
            "total_rows": len(frag_rows),
            "passed_rows": passed_total,
            "expected_unsat_rows": expected_unsat,
            "rechecked_unsat_rows": rechecked,
            "failure_class_counts": failure_counts,
            "status": status,
            "rationale": rationale,
        }
    return summary


def run_coverage_matrix(
    *,
    cvc5_path: str,
    checker_path: str,
    signature_root: str,
    fixtures: tuple[MatrixFixture, ...] | None = None,
    solver_timeout_ms: int = DEFAULT_SOLVER_TIMEOUT_MS,
    checker_timeout_ms: int = DEFAULT_CHECKER_TIMEOUT_MS,
    checker_memory_mb: int = DEFAULT_CHECKER_MEMORY_MB,
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
    cvc5_archive_sha256: str | None = None,
    cpc_signature_archive_sha256: str | None = None,
    checker_source_commit: str | None = None,
    checker_archive_sha256: str | None = None,
    artifact_output_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute the full coverage matrix and negative controls, returning the report dict."""
    if solver_timeout_ms <= 0:
        raise ValueError("solver_timeout_ms must be positive")
    if checker_timeout_ms <= 0:
        raise ValueError("checker_timeout_ms must be positive")
    if checker_memory_mb <= 0:
        raise ValueError("checker_memory_mb must be positive")
    if max_artifact_bytes <= 0:
        raise ValueError("max_artifact_bytes must be positive")
    for label, digest in (
        ("cvc5_archive_sha256", cvc5_archive_sha256),
        ("cpc_signature_archive_sha256", cpc_signature_archive_sha256),
        ("checker_archive_sha256", checker_archive_sha256),
    ):
        if digest is not None and _SHA256_RE.fullmatch(digest) is None:
            raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256")
    if (
        checker_source_commit is not None
        and _COMMIT_SHA_RE.fullmatch(checker_source_commit) is None
    ):
        raise ValueError("checker_source_commit must be a 7-40 character lowercase hex commit SHA")

    cvc5_file = _validate_executable_path(cvc5_path, "cvc5")
    checker_file = _validate_executable_path(checker_path, "checker")
    sig_dir, signature_manifest_sha256, signature_file_count = _validate_signature_root(
        signature_root
    )
    if artifact_output_dir is not None:
        if artifact_output_dir.is_symlink():
            raise ValueError("artifact_output_dir must not be a symlink")
        try:
            artifact_output_dir.resolve().relative_to(sig_dir.resolve())
        except ValueError:
            pass
        else:
            raise ValueError("artifact_output_dir must not be inside signature_root")

    cvc5_version = probe_cvc5_version(str(cvc5_file))
    cvc5_sha256 = _sha256_file(str(cvc5_file))
    checker_sha256 = _sha256_file(str(checker_file))

    selected_fixtures = fixtures if fixtures is not None else default_matrix_fixtures()
    if not selected_fixtures:
        raise ValueError("coverage matrix requires at least one fixture")

    rows: list[dict[str, Any]] = []
    artifacts_by_id: dict[str, bytes | None] = {}
    for fixture in selected_fixtures:
        row, artifact = _evaluate_fixture(
            fixture,
            cvc5_path=str(cvc5_file),
            checker_path=str(checker_file),
            signature_root=str(sig_dir),
            checker_sha256=checker_sha256,
            signature_manifest_sha256=signature_manifest_sha256,
            solver_timeout_ms=solver_timeout_ms,
            checker_timeout_ms=checker_timeout_ms,
            checker_memory_mb=checker_memory_mb,
            max_artifact_bytes=max_artifact_bytes,
        )
        rows.append(row)
        artifacts_by_id[fixture.fixture_id] = artifact

    if artifact_output_dir is not None:
        for fixture in selected_fixtures:
            artifact = artifacts_by_id.get(fixture.fixture_id)
            target = artifact_output_dir / f"{fixture.fixture_id}.cpc.out"
            if target.is_symlink():
                raise ValueError(f"refusing to overwrite symlink: {target.name}")
            if artifact:
                artifact_output_dir.mkdir(parents=True, exist_ok=True)
                _write_no_symlink(target, artifact)
            elif target.exists():
                target.unlink()

    # Pick the first passed positive fixture (preferring qf_lia_contradiction)
    # and a distinct second fixture for the wrong-reference control.
    rows_by_id = {row["fixture_id"]: row for row in rows}
    unsat_fixtures = [f for f in selected_fixtures if f.expected_kind == "unsat_rechecked"]
    source_fixture = unsat_fixtures[0] if unsat_fixtures else selected_fixtures[0]
    for candidate in unsat_fixtures:
        cand_row = rows_by_id.get(candidate.fixture_id)
        cand_artifact = artifacts_by_id.get(candidate.fixture_id)
        if (
            cand_row is not None
            and cand_row["row_passed"]
            and cand_artifact is not None
            and _proof_envelope(cand_artifact) is not None
        ):
            source_fixture = candidate
            break
    wrong_fixture = next(
        (
            f
            for f in selected_fixtures
            if f.fixture_id != source_fixture.fixture_id
            and f.expected_kind == "unsat_rechecked"
        ),
        MatrixFixture(
            fixture_id="synthetic_wrong_reference",
            fragment="QF_LIA",
            tier="base",
            expected_kind="unsat_rechecked",
            description="Synthetic distinct reference input.",
            smt2_text=(
                "(set-logic QF_LIA)\n"
                "(declare-fun z () Int)\n"
                "(assert (> z 100))\n"
                "(assert (< z 50))\n"
                "(check-sat)\n"
            ),
        ),
    )

    negative_controls = _run_negative_controls(
        source_fixture=source_fixture,
        wrong_fixture=wrong_fixture,
        source_artifact=artifacts_by_id.get(source_fixture.fixture_id),
        checker_path=str(checker_file),
        signature_root=str(sig_dir),
        checker_sha256=checker_sha256,
        signature_manifest_sha256=signature_manifest_sha256,
        checker_timeout_ms=checker_timeout_ms,
        checker_memory_mb=checker_memory_mb,
    )

    fragment_summary = _summarize_fragments(rows)
    base_rows = [r for r in rows if r["tier"] == "base"]
    base_ok = bool(base_rows) and all(r["row_passed"] for r in base_rows)
    boundary_rows = [r for r in rows if r["tier"] == "unsupported_boundary"]
    boundary_ok = all(r["row_passed"] for r in boundary_rows)
    controls_ok = bool(negative_controls) and all(
        c["control_passed"] for c in negative_controls
    )

    proceed_next_checker = base_ok and boundary_ok and controls_ok
    if proceed_next_checker:
        recommendation_rationale = (
            "Base QF_LIA and QF_BV matrix rows, unsupported-shape boundary checks, "
            "and all negative controls passed with pinned cvc5 and Ethos identities. "
            "Proceed to evaluate Logos as a stronger consumer-side reference checker "
            "candidate over the same pinned QF_LIA/QF_BV artifacts; keep QF_NIA, LIA "
            "quantifiers, and QF_AUFLIA as pilot-only smoke fragments and do not adopt "
            "any solver backend or promote proof grade."
        )
    else:
        recommendation_rationale = (
            "Do not proceed to next checker evaluation until base QF_LIA/QF_BV "
            "reproducibility, unsupported-shape boundaries, and all negative controls pass."
        )

    corpus_digest_input = "".join(
        f"{f.input_sha256}  {f.fixture_id}.smt2\n" for f in selected_fixtures
    ).encode("utf-8")

    return {
        "schema_version": REPORT_SCHEMA,
        "tool_identities": {
            "cvc5": {
                "version": cvc5_version,
                "executable_sha256": cvc5_sha256,
                "fixed_args": list(FIXED_CVC5_ARGS),
                "archive_sha256": cvc5_archive_sha256,
            },
            "cpc_signature": {
                "manifest_sha256": signature_manifest_sha256,
                "file_count": signature_file_count,
                "archive_sha256": cpc_signature_archive_sha256,
            },
            "checker": {
                "kind": CHECKER_KIND,
                "executable_sha256": checker_sha256,
                "fixed_args_template": list(FIXED_CHECKER_ARGS_TEMPLATE),
                "source_commit": checker_source_commit,
                "archive_sha256": checker_archive_sha256,
            },
        },
        "limits": {
            "solver_timeout_ms": solver_timeout_ms,
            "checker_timeout_ms": checker_timeout_ms,
            "checker_memory_mb": checker_memory_mb,
            "max_artifact_bytes": max_artifact_bytes,
        },
        "corpus_manifest_sha256": hashlib.sha256(corpus_digest_input).hexdigest(),
        "rows": rows,
        "negative_controls": negative_controls,
        "fragment_summary": fragment_summary,
        "summary": {
            "total_rows": len(rows),
            "passed_rows": sum(1 for r in rows if r["row_passed"]),
            "base_matrix_passed": base_ok,
            "unsupported_boundary_passed": boundary_ok,
            "total_negative_controls": len(negative_controls),
            "passed_negative_controls": sum(
                1 for c in negative_controls if c["control_passed"]
            ),
            "all_negative_controls_passed": controls_ok,
        },
        "recommendation": {
            "proceed_with_next_checker_evaluation": proceed_next_checker,
            "next_checker_candidate": "logos",
            "pilot_base_fragments": sorted(
                frag
                for frag, info in fragment_summary.items()
                if info["status"] == "pilot_base_verified"
            ),
            "pilot_only_fragments": sorted(
                frag
                for frag, info in fragment_summary.items()
                if info["status"] == "pilot_only_smoke"
            ),
            "unsupported_fragments": sorted(
                frag
                for frag, info in fragment_summary.items()
                if info["status"] in {"unsupported", "degraded"}
            ),
            "rationale": recommendation_rationale,
        },
        "non_claims": list(NON_CLAIMS),
    }

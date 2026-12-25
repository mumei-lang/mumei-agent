"""Reproducible evaluation of Logos as a consumer-side checker for cvc5 CPC artifacts (#1775).

Compares pinned Logos (Lean-written verified CPC reference checker) side-by-side
against pinned Ethos on the exact ``#1774`` coverage-matrix fixtures and negative
controls.

This module is comparative evaluation infrastructure only. It does not replace
Ethos by default, adopt any solver backend, change default routing, promote proof
grade, expand semantic correspondence, claim organizational independence, or make
a production CI trust decision.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.attempt_runner import AttemptRunner
from agent.cvc5_cpc_coverage_matrix import (
    DEFAULT_CHECKER_MEMORY_MB,
    DEFAULT_CHECKER_TIMEOUT_MS,
    DEFAULT_MAX_ARTIFACT_BYTES,
    DEFAULT_SOLVER_TIMEOUT_MS,
    FIXED_CHECKER_ARGS_TEMPLATE,
    FIXED_CVC5_ARGS,
    MatrixFixture,
    _checker_boundaries_enforceable,
    _run_pinned_checker as _run_ethos_checker,
    _run_solver_bounded,
    _write_no_symlink,
    default_matrix_fixtures,
    detect_unsupported_shapes,
    has_trust_step,
    probe_cvc5_version,
)
from agent.external_artifact_recheck import (
    CHECKER_KIND as ETHOS_CHECKER_KIND,
    _head,
    _parse_smtlib,
    _proof_envelope,
    _sha256,
    _sha256_file,
    _write_restricted,
    signature_manifest_digest,
)
from agent.verification_attempt import AttemptExecutionRequest

REPORT_SCHEMA = "mumei.logos-cpc-evaluation-report/v1"
LOGOS_CHECKER_KIND = "logos-cpc-reference/v1"
FIXED_LOGOS_ARGS_TEMPLATE: tuple[str, ...] = ("<tempdir>/proof.cpc",)

# Lean 4's runtime (mimalloc + worker thread stack reservation) aborts with
# SIGABRT under RLIMIT_AS <= 2048 MiB before parsing the proof file. 4096 MiB
# is the empirically observed minimum virtual-address ceiling for Logos under
# AttemptRunner on Linux x86_64; Ethos stays at 512 MiB.
DEFAULT_LOGOS_MEMORY_MB = 4096
ETHOS_BASELINE_MEMORY_MB = DEFAULT_CHECKER_MEMORY_MB

_MAX_STDERR_EXCERPT_CHARS = 400
_MAX_DEFINE_EXPANSION_DEPTH = 64
_MAX_DEFINE_EXPANSION_NODES = 50_000
_MAX_BINDING_PROOF_BYTES = 2 * 1024 * 1024

LOGOS_VERDICTS: tuple[str, ...] = (
    "rechecked",
    "rejected",
    "incomplete",
    "parse_error",
    "timeout",
    "crash",
    "pin_mismatch",
    "resource_failure",
    "input_binding_rejected",
    "not_run",
)

RECOMMENDATION_OUTCOMES: tuple[str, ...] = (
    "proceed_to_adoption_review_evidence",
    "keep_as_research_lane",
    "defer",
)

NON_CLAIMS: tuple[str, ...] = (
    "no_default_ethos_replacement",
    "no_backend_adoption",
    "no_default_routing",
    "no_proof_grade_promotion",
    "no_semantic_correspondence_expansion",
    "no_organizational_checker_independence",
    "no_production_ci_trust_decision",
    "no_logos_parser_soundness_claim",
    "no_consumer_binding_wrapper_soundness_claim",
)

_DECL_HEADS = frozenset(
    {
        "declare-const",
        "declare-fun",
        "declare-sort",
        "declare-datatype",
        "declare-datatypes",
    }
)
_PROOF_STEP_HEADS = frozenset({"step", "assume-push", "step-pop"})
_NUMERAL_RE = re.compile(r"^[0-9]+$")
_HEX_BV_RE = re.compile(r"^#x([0-9a-fA-F]+)$")
_BIN_BV_RE = re.compile(r"^#b([01]+)$")
_UNSAFE_PATH_RE = re.compile(r"/tmp/[^\s:\"')]+")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


def _validate_sha256(label: str, value: str | None) -> None:
    if value is not None and not _SHA256_RE.match(value):
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256")


def _validate_commit_sha(label: str, value: str | None) -> None:
    if value is not None and not _COMMIT_SHA_RE.match(value):
        raise ValueError(f"{label} must be a 7-40 character lowercase hex commit SHA")


@dataclass(frozen=True)
class LogosAdaptationResult:
    """Result of consumer-side input/reference binding and declaration prepending."""

    bound: bool
    reason: str
    adapted_proof_bytes: bytes | None
    declaration_count: int
    input_assert_count: int
    proof_assume_count: int


def _redact_diagnostic(stderr_bytes: bytes, temp_root: str | None = None) -> str:
    """Return a bounded, path-redacted single-line diagnostic excerpt."""
    text = stderr_bytes.decode("utf-8", errors="replace").strip()
    if temp_root:
        text = text.replace(temp_root, "<tempdir>")
        text = text.replace(os.path.realpath(temp_root), "<tempdir>")
    text = _UNSAFE_PATH_RE.sub("<tempdir>", text)
    text = " | ".join(line.strip() for line in text.splitlines() if line.strip())
    if len(text) > _MAX_STDERR_EXCERPT_CHARS:
        return text[: _MAX_STDERR_EXCERPT_CHARS - 3] + "..."
    return text


def _sexp_to_text(node: Any) -> str:
    """Serialize a parsed S-expression node back to SMT-LIB/Eunoia syntax."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "(" + " ".join(_sexp_to_text(child) for child in node) + ")"
    return str(node)


def _canonicalize_term(node: Any) -> Any:
    """Normalize surface SMT-LIB vs CPC term spellings for assumption binding.

    Normalizes:
    - ``(_ bv<N> <W>)`` and ``#x<hex>`` to ``#b<W-bit-binary>``
    - ``(- <numeral>)`` to ``-<numeral>``
    - CPC binder lists ``(forall (@list (@var "x" S) ...) body)`` to
      ``(forall ((x S) ...) body)`` (and same for ``exists``), with inner
      ``(@var "x" S)`` occurrences normalized to ``x``.
    """
    return _canonicalize_term_inner(node, bound_vars=frozenset())


def _unquote_var_name(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return raw[1:-1]
    return raw


def _canonicalize_term_inner(node: Any, *, bound_vars: frozenset[str]) -> Any:
    if isinstance(node, str):
        m_hex = _HEX_BV_RE.match(node)
        if m_hex:
            hex_digits = m_hex.group(1)
            bits = bin(int(hex_digits, 16))[2:].zfill(len(hex_digits) * 4)
            return f"#b{bits}"
        return node

    if not isinstance(node, list) or not node:
        return node

    head = node[0]

    # Indexed bitvector literal: (_ bv<val> <width>)
    if (
        head == "_"
        and len(node) == 3
        and isinstance(node[1], str)
        and node[1].startswith("bv")
        and _NUMERAL_RE.match(node[1][2:])
        and isinstance(node[2], str)
        and _NUMERAL_RE.match(node[2])
    ):
        val = int(node[1][2:])
        width = int(node[2])
        if width > 0 and val < (1 << width):
            return f"#b{val:0{width}b}"

    # Unary minus on numeral: (- 5) -> "-5"
    if (
        head == "-"
        and len(node) == 2
        and isinstance(node[1], str)
        and _NUMERAL_RE.match(node[1])
    ):
        return f"-{node[1]}"

    # CPC bound variable reference: (@var "x" Sort) or (@var x Sort) -> x
    if (
        head == "@var"
        and len(node) == 3
        and isinstance(node[1], str)
        and node[1] != ""
    ):
        return _unquote_var_name(node[1])

    # Quantifiers: normalize CPC (@list (@var "x" S) ...) -> ((x S) ...)
    if head in {"forall", "exists"} and len(node) == 3 and isinstance(node[1], list):
        raw_binders = node[1]
        norm_binders: list[Any] = []
        new_bound = set(bound_vars)
        if raw_binders and raw_binders[0] == "@list":
            for item in raw_binders[1:]:
                if (
                    isinstance(item, list)
                    and len(item) == 3
                    and item[0] == "@var"
                    and isinstance(item[1], str)
                    and item[1] != ""
                ):
                    vname = _unquote_var_name(item[1])
                    new_bound.add(vname)
                    norm_binders.append(
                        [vname, _canonicalize_term_inner(item[2], bound_vars=bound_vars)]
                    )
                else:
                    norm_binders.append(
                        _canonicalize_term_inner(item, bound_vars=bound_vars)
                    )
        else:
            for item in raw_binders:
                if (
                    isinstance(item, list)
                    and len(item) == 2
                    and isinstance(item[0], str)
                ):
                    new_bound.add(item[0])
                    norm_binders.append(
                        [item[0], _canonicalize_term_inner(item[1], bound_vars=bound_vars)]
                    )
                else:
                    norm_binders.append(
                        _canonicalize_term_inner(item, bound_vars=bound_vars)
                    )
        return [
            head,
            norm_binders,
            _canonicalize_term_inner(node[2], bound_vars=frozenset(new_bound)),
        ]

    return [_canonicalize_term_inner(child, bound_vars=bound_vars) for child in node]


def _expand_defines(
    node: Any,
    defines: dict[str, Any],
    *,
    depth: int,
    budget: list[int],
) -> Any:
    """Expand nullary CPC ``(define @tN () expr)`` aliases with bounded depth/size."""
    budget[0] -= 1
    if budget[0] < 0:
        raise ValueError("define expansion node budget exceeded")
    if depth > _MAX_DEFINE_EXPANSION_DEPTH:
        raise ValueError("define expansion depth limit exceeded")
    if isinstance(node, str):
        if node in defines:
            return _expand_defines(
                defines[node], defines, depth=depth + 1, budget=budget
            )
        return node
    if isinstance(node, list):
        return [
            _expand_defines(child, defines, depth=depth + 1, budget=budget)
            for child in node
        ]
    return node


def extract_smt2_declarations(smt2_bytes: bytes) -> list[str]:
    """Extract top-level ``declare-*`` commands from a consumer SMT-LIB input."""
    forms = _parse_smtlib(smt2_bytes)
    decls: list[str] = []
    for form in forms:
        if _head(form) in _DECL_HEADS:
            decls.append(_sexp_to_text(form))
    return decls


def bind_and_adapt_proof_for_logos(
    smt2_bytes: bytes,
    proof_body: bytes,
    *,
    max_binding_proof_bytes: int = _MAX_BINDING_PROOF_BYTES,
) -> LogosAdaptationResult:
    """Enforce consumer-side input/reference binding and prepend declarations for Logos.

    Logos intentionally ignores ``(reference ...)`` and ``(include ...)`` and has
    no ``--reference`` CLI flag. To evaluate Logos against existing ``#1774``
    ``--proof-print-reference`` artifacts while keeping input/reference binding
    consumer-owned, this helper:

    1. Parses the consumer's ``smt2_bytes`` and extracts ``declare-*`` commands
       and normalized ``(assert <formula>)`` terms.
    2. Parses ``proof_body``, expands nullary ``(define @tN () <expr>)`` aliases,
       and verifies that every top-level ``(assume <id> <formula>)`` appears
       before the first proof step and matches an ``assert`` in ``smt2_bytes``.
    3. Prepends the consumer's ``declare-*`` commands to ``proof_body`` so Logos
       receives a self-contained CPC proof file.

    Oversized proofs (above ``max_binding_proof_bytes``, e.g. the 12.4 MiB BV
    division stress proof) skip S-expression assumption binding to avoid Python
    memory blowup and prepend declarations only, explicitly recording
    ``bound=False`` with ``reason="proof_exceeds_binding_budget"``.
    """
    try:
        smt_forms = _parse_smtlib(smt2_bytes)
    except ValueError as exc:
        return LogosAdaptationResult(
            bound=False,
            reason=f"reference_input_parse_error: {exc}",
            adapted_proof_bytes=None,
            declaration_count=0,
            input_assert_count=0,
            proof_assume_count=0,
        )

    decls: list[str] = []
    assert_keys: set[str] = set()
    for form in smt_forms:
        h = _head(form)
        if h in _DECL_HEADS:
            decls.append(_sexp_to_text(form))
        elif h == "assert" and isinstance(form, list) and len(form) == 2:
            assert_keys.add(_sexp_to_text(_canonicalize_term(form[1])))

    decl_prefix = ("\n".join(decls) + "\n").encode("utf-8") if decls else b""

    if len(proof_body) > max_binding_proof_bytes:
        return LogosAdaptationResult(
            bound=False,
            reason="proof_exceeds_binding_budget",
            adapted_proof_bytes=decl_prefix + proof_body,
            declaration_count=len(decls),
            input_assert_count=len(assert_keys),
            proof_assume_count=0,
        )

    try:
        proof_forms = _parse_smtlib(proof_body)
    except ValueError as exc:
        return LogosAdaptationResult(
            bound=False,
            reason=f"proof_parse_error: {exc}",
            adapted_proof_bytes=decl_prefix + proof_body,
            declaration_count=len(decls),
            input_assert_count=len(assert_keys),
            proof_assume_count=0,
        )

    defines: dict[str, Any] = {}
    seen_step = False
    assume_count = 0
    for form in proof_forms:
        h = _head(form)
        if h in _PROOF_STEP_HEADS:
            seen_step = True
            continue
        if (
            h == "define"
            and isinstance(form, list)
            and len(form) == 4
            and isinstance(form[1], str)
            and form[2] == []
        ):
            defines[form[1]] = form[3]
            continue
        if h == "assume" and isinstance(form, list) and len(form) == 3:
            if seen_step:
                return LogosAdaptationResult(
                    bound=False,
                    reason="assume_after_proof_step",
                    adapted_proof_bytes=decl_prefix + proof_body,
                    declaration_count=len(decls),
                    input_assert_count=len(assert_keys),
                    proof_assume_count=assume_count + 1,
                )
            assume_count += 1
            try:
                expanded = _expand_defines(
                    form[2],
                    defines,
                    depth=0,
                    budget=[_MAX_DEFINE_EXPANSION_NODES],
                )
            except ValueError as exc:
                return LogosAdaptationResult(
                    bound=False,
                    reason=f"define_expansion_failed: {exc}",
                    adapted_proof_bytes=decl_prefix + proof_body,
                    declaration_count=len(decls),
                    input_assert_count=len(assert_keys),
                    proof_assume_count=assume_count,
                )
            key = _sexp_to_text(_canonicalize_term(expanded))
            if key not in assert_keys:
                return LogosAdaptationResult(
                    bound=False,
                    reason="proof_assumption_not_in_reference_input",
                    adapted_proof_bytes=decl_prefix + proof_body,
                    declaration_count=len(decls),
                    input_assert_count=len(assert_keys),
                    proof_assume_count=assume_count,
                )

    if assert_keys and assume_count == 0:
        return LogosAdaptationResult(
            bound=False,
            reason="proof_has_no_assumptions",
            adapted_proof_bytes=decl_prefix + proof_body,
            declaration_count=len(decls),
            input_assert_count=len(assert_keys),
            proof_assume_count=0,
        )

    return LogosAdaptationResult(
        bound=True,
        reason="ok",
        adapted_proof_bytes=decl_prefix + proof_body,
        declaration_count=len(decls),
        input_assert_count=len(assert_keys),
        proof_assume_count=assume_count,
    )


def _run_logos_checker(
    proof_bytes: bytes,
    *,
    logos_path: str,
    expected_logos_sha256: str,
    timeout_ms: int,
    memory_mb: int,
) -> dict[str, Any]:
    """Run pinned Logos offline in AttemptRunner with full process isolation."""
    start_ns = time.monotonic_ns()

    try:
        actual_logos_sha = _sha256_file(Path(logos_path))
    except OSError:
        return {
            "checker_result": "resource_failure",
            "failure_class": "checker_resource_failure",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_verdict": None,
            "stderr_empty": False,
            "stderr_excerpt": "failed to hash logos executable",
        }

    if actual_logos_sha != expected_logos_sha256:
        return {
            "checker_result": "pin_mismatch",
            "failure_class": "checker_pin_mismatch",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_verdict": None,
            "stderr_empty": True,
            "stderr_excerpt": "",
        }

    if not _checker_boundaries_enforceable():
        return {
            "checker_result": "resource_failure",
            "failure_class": "checker_resource_failure",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_verdict": None,
            "stderr_empty": False,
            "stderr_excerpt": "process isolation boundaries unavailable",
        }

    logos_dir = os.path.realpath(os.path.dirname(logos_path))
    temp_root: str | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="mumei-logos-eval-") as temporary:
            temp_root = temporary
            os.chmod(temporary, 0o700)
            proof_path = Path(temporary) / "proof.cpc"
            _write_restricted(proof_path, proof_bytes)

            request_material = {
                "kind": LOGOS_CHECKER_KIND,
                "proof_sha256": _sha256(proof_bytes),
                "logos_sha256": actual_logos_sha,
            }
            request = AttemptExecutionRequest(
                _sha256(json.dumps(request_material, sort_keys=True).encode("utf-8")),
                1,
                timeout_ms,
            )
            run = AttemptRunner().run(
                request,
                (logos_path, str(proof_path)),
                memory_bound_mb=memory_mb,
                feed_bytes=b"",
                environment={},
                isolate_network=True,
                isolate_filesystem_write=True,
                isolate_filesystem_read=True,
                filesystem_read_extra_roots=(
                    os.path.realpath(temporary),
                    logos_dir,
                ),
                disable_core_files=True,
            )
    except (OSError, ValueError) as exc:
        return {
            "checker_result": "resource_failure",
            "failure_class": "checker_resource_failure",
            "checker_time_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_verdict": None,
            "stderr_empty": False,
            "stderr_excerpt": _redact_diagnostic(str(exc).encode("utf-8"), temp_root),
        }

    elapsed_ms = round((time.monotonic_ns() - start_ns) / 1_000_000, 3)
    terminal_state = run.record.state
    exit_code: int | None = None
    if terminal_state == "exited" and run.record.events:
        exit_code = run.record.events[-1].exit_code

    stdout_text = run.stdout.decode("utf-8", errors="replace").strip() if run.complete else None
    stderr_empty = run.stderr_complete and run.stderr == b""
    stderr_excerpt = _redact_diagnostic(run.stderr, temp_root)

    if terminal_state == "timed_out":
        checker_result = "timeout"
        failure_class = "timeout"
    elif terminal_state != "exited" or not run.complete or not run.stderr_complete:
        checker_result = "resource_failure"
        failure_class = "checker_resource_failure"
    elif exit_code == 0 and run.stdout == b"correct\n" and stderr_empty:
        checker_result = "rechecked"
        failure_class = "ok"
    elif exit_code == 2 and run.stdout == b"incomplete\n":
        checker_result = "incomplete"
        failure_class = "logos_incomplete"
    elif exit_code == 1 and run.stdout == b"incorrect\n":
        checker_result = "rejected"
        failure_class = "checker_rejected"
    elif exit_code == 1 and b"Error parsing proof:" in run.stderr:
        checker_result = "parse_error"
        failure_class = "logos_parse_error"
    elif exit_code is not None and exit_code < 0:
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
        "stdout_verdict": stdout_text or None,
        "stderr_empty": stderr_empty,
        "stderr_excerpt": stderr_excerpt,
    }


def _not_run_checker_summary(reason: str = "") -> dict[str, Any]:
    return {
        "checker_result": "not_run",
        "failure_class": "not_run",
        "checker_time_ms": None,
        "checker_terminal_state": None,
        "checker_exit_code": None,
        "stdout_verdict": None,
        "stderr_empty": True,
        "stderr_excerpt": reason,
    }


def _evaluate_fixture_pair(
    fixture: MatrixFixture,
    *,
    cvc5_path: str,
    ethos_path: str,
    signature_root: str,
    ethos_sha256: str,
    signature_manifest_sha256: str,
    logos_path: str,
    logos_sha256: str,
    solver_timeout_ms: int,
    checker_timeout_ms: int,
    ethos_memory_mb: int,
    logos_memory_mb: int,
    max_artifact_bytes: int,
) -> tuple[dict[str, Any], bytes | None]:
    """Evaluate one fixture with cvc5, Ethos, raw Logos, and consumer-bound Logos."""
    smt2_bytes = fixture.smt2_bytes
    unsupported_shapes = detect_unsupported_shapes(smt2_bytes)

    row: dict[str, Any] = {
        "fixture_id": fixture.fixture_id,
        "fragment": fixture.fragment,
        "tier": fixture.tier,
        "expected_kind": fixture.expected_kind,
        "description": fixture.description,
        "input_sha256": fixture.input_sha256,
        "input_size_bytes": len(smt2_bytes),
        "artifact_sha256": None,
        "artifact_size_bytes": None,
        "solver_result": "not_run",
        "solver_time_ms": None,
        "unsupported_shapes": unsupported_shapes,
        "ethos": {
            "checker_result": "not_run",
            "failure_class": "unsupported" if unsupported_shapes else "not_run",
            "checker_time_ms": None,
            "checker_exit_code": None,
        },
        "logos_raw": _not_run_checker_summary(),
        "logos_bound": {
            **_not_run_checker_summary(),
            "input_binding_ok": None,
            "input_binding_reason": None,
            "declaration_count": None,
        },
        "ethos_vs_logos_bound_agreement": False,
        "logos_vs_ethos_speedup": None,
    }

    if unsupported_shapes:
        row["ethos_vs_logos_bound_agreement"] = True
        return row, None

    start_ns = time.monotonic_ns()
    try:
        returncode, artifact, _solver_stderr, stdout_oversized = _run_solver_bounded(
            [cvc5_path, *FIXED_CVC5_ARGS],
            smt2_bytes,
            timeout_ms=solver_timeout_ms,
            max_artifact_bytes=max_artifact_bytes,
        )
    except subprocess.TimeoutExpired:
        row["solver_result"] = "timeout"
        row["solver_time_ms"] = round((time.monotonic_ns() - start_ns) / 1_000_000, 3)
        return row, None

    row["solver_time_ms"] = round((time.monotonic_ns() - start_ns) / 1_000_000, 3)
    if stdout_oversized:
        row["solver_result"] = "oversized"
        return row, None

    row["artifact_sha256"] = _sha256(artifact)
    row["artifact_size_bytes"] = len(artifact)

    first_line = artifact.splitlines()[0].strip() if artifact else b""
    if returncode != 0:
        row["solver_result"] = "error"
        return row, artifact
    if first_line == b"sat":
        row["solver_result"] = "sat"
        row["ethos_vs_logos_bound_agreement"] = True
        return row, artifact
    if first_line == b"unknown":
        row["solver_result"] = "unknown"
        row["ethos_vs_logos_bound_agreement"] = True
        return row, artifact
    if first_line != b"unsat":
        row["solver_result"] = "unexpected"
        return row, artifact

    row["solver_result"] = "unsat"
    proof_body = _proof_envelope(artifact)
    if proof_body is None or has_trust_step(proof_body):
        return row, artifact

    # 1. Pinned Ethos (native --reference + runtime --include)
    ethos_res = _run_ethos_checker(
        smt2_bytes=smt2_bytes,
        proof_body=proof_body,
        checker_path=ethos_path,
        signature_root=signature_root,
        expected_checker_sha256=ethos_sha256,
        expected_signature_manifest_sha256=signature_manifest_sha256,
        timeout_ms=checker_timeout_ms,
        memory_mb=ethos_memory_mb,
    )
    row["ethos"] = {
        "checker_result": ethos_res["checker_result"],
        "failure_class": ethos_res["failure_class"],
        "checker_time_ms": ethos_res["checker_time_ms"],
        "checker_exit_code": ethos_res["checker_exit_code"],
    }

    # 2. Raw Logos directly on the exact #1774 --proof-print-reference proof body
    raw_logos_res = _run_logos_checker(
        proof_body,
        logos_path=logos_path,
        expected_logos_sha256=logos_sha256,
        timeout_ms=checker_timeout_ms,
        memory_mb=logos_memory_mb,
    )
    row["logos_raw"] = raw_logos_res

    # 3. Consumer-bound Logos (prepending consumer declarations + assumption binding)
    adaptation = bind_and_adapt_proof_for_logos(smt2_bytes, proof_body)
    if adaptation.adapted_proof_bytes is None:
        row["logos_bound"] = {
            "checker_result": "input_binding_rejected",
            "failure_class": "input_binding_rejected",
            "checker_time_ms": 0.0,
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_verdict": None,
            "stderr_empty": True,
            "stderr_excerpt": adaptation.reason,
            "input_binding_ok": False,
            "input_binding_reason": adaptation.reason,
            "declaration_count": adaptation.declaration_count,
        }
    elif not adaptation.bound and adaptation.reason != "proof_exceeds_binding_budget":
        row["logos_bound"] = {
            "checker_result": "input_binding_rejected",
            "failure_class": "input_binding_rejected",
            "checker_time_ms": 0.0,
            "checker_terminal_state": None,
            "checker_exit_code": None,
            "stdout_verdict": None,
            "stderr_empty": True,
            "stderr_excerpt": adaptation.reason,
            "input_binding_ok": False,
            "input_binding_reason": adaptation.reason,
            "declaration_count": adaptation.declaration_count,
        }
    else:
        bound_res = _run_logos_checker(
            adaptation.adapted_proof_bytes,
            logos_path=logos_path,
            expected_logos_sha256=logos_sha256,
            timeout_ms=checker_timeout_ms,
            memory_mb=logos_memory_mb,
        )
        if not adaptation.bound and bound_res["checker_result"] == "rechecked":
            bound_res = {
                **bound_res,
                "checker_result": "input_binding_rejected",
                "failure_class": "input_binding_rejected",
            }
        row["logos_bound"] = {
            **bound_res,
            "input_binding_ok": adaptation.bound,
            "input_binding_reason": adaptation.reason,
            "declaration_count": adaptation.declaration_count,
        }

    ethos_ok = row["ethos"]["checker_result"] == "rechecked"
    logos_ok = (
        row["logos_bound"]["checker_result"] == "rechecked"
        and row["logos_bound"]["input_binding_ok"] is True
    )
    row["ethos_vs_logos_bound_agreement"] = ethos_ok == logos_ok

    ethos_ms = row["ethos"]["checker_time_ms"]
    logos_ms = row["logos_bound"]["checker_time_ms"]
    if ethos_ok and logos_ok and ethos_ms and logos_ms and logos_ms > 0:
        row["logos_vs_ethos_speedup"] = round(ethos_ms / logos_ms, 2)

    return row, artifact


def _run_comparison_negative_controls(
    *,
    source_fixture: MatrixFixture,
    wrong_fixture: MatrixFixture,
    source_artifact: bytes | None,
    ethos_path: str,
    signature_root: str,
    ethos_sha256: str,
    signature_manifest_sha256: str,
    logos_path: str,
    logos_sha256: str,
    checker_timeout_ms: int,
    ethos_memory_mb: int,
    logos_memory_mb: int,
) -> list[dict[str, Any]]:
    """Run comparative negative controls against Ethos, raw Logos, and bound Logos."""
    controls: list[dict[str, Any]] = []
    source_body = _proof_envelope(source_artifact) if source_artifact is not None else None
    source_decls = extract_smt2_declarations(source_fixture.smt2_bytes)
    source_decl_prefix = (
        ("\n".join(source_decls) + "\n").encode("utf-8") if source_decls else b""
    )

    def _missing(control_id: str, kind: str, desc: str) -> dict[str, Any]:
        return {
            "control_id": control_id,
            "kind": kind,
            "description": desc,
            "ethos_result": "not_run",
            "logos_raw_result": "not_run",
            "logos_bound_result": "not_run",
            "logos_bound_stderr_excerpt": "source proof artifact unavailable",
            "control_passed": False,
        }

    # 1. Corrupted proof rule
    if source_body is None:
        controls.append(
            _missing(
                "neg_corrupted_proof",
                "corrupted_proof",
                "Corrupt first CPC :rule name; both Ethos and Logos must reject.",
            )
        )
    else:
        corrupted_body = source_body.replace(b":rule ", b":rule broken_rule_", 1)
        if corrupted_body == source_body:
            corrupted_body = source_body + b"\n(step @corrupt :rule invalid_rule)\n"
        ethos_r = _run_ethos_checker(
            smt2_bytes=source_fixture.smt2_bytes,
            proof_body=corrupted_body,
            checker_path=ethos_path,
            signature_root=signature_root,
            expected_checker_sha256=ethos_sha256,
            expected_signature_manifest_sha256=signature_manifest_sha256,
            timeout_ms=checker_timeout_ms,
            memory_mb=ethos_memory_mb,
        )
        raw_r = _run_logos_checker(
            source_decl_prefix + corrupted_body,
            logos_path=logos_path,
            expected_logos_sha256=logos_sha256,
            timeout_ms=checker_timeout_ms,
            memory_mb=logos_memory_mb,
        )
        controls.append(
            {
                "control_id": "neg_corrupted_proof",
                "kind": "corrupted_proof",
                "description": "Corrupt first CPC :rule name; both Ethos and Logos must reject.",
                "ethos_result": ethos_r["checker_result"],
                "logos_raw_result": raw_r["checker_result"],
                "logos_bound_result": raw_r["checker_result"],
                "logos_bound_stderr_excerpt": raw_r["stderr_excerpt"],
                "control_passed": (
                    ethos_r["checker_result"] == "rejected"
                    and raw_r["checker_result"] in {"rejected", "parse_error"}
                ),
            }
        )

    # 2. Semantically invalid proof step (parses cleanly, fails semantic check -> incorrect)
    invalid_step_smt = (
        b"(set-logic QF_LIA)\n"
        b"(declare-fun x () Int)\n"
        b"(assert (> x 5))\n"
        b"(assert (< x 3))\n"
        b"(check-sat)\n"
    )
    invalid_step_body = (
        b"(assume @p0 (> x 5))\n"
        b"(assume @p1 (< x 3))\n"
        b"(step @p2 false :rule contra :premises (@p0 @p1))\n"
    )
    ethos_sem = _run_ethos_checker(
        smt2_bytes=invalid_step_smt,
        proof_body=invalid_step_body,
        checker_path=ethos_path,
        signature_root=signature_root,
        expected_checker_sha256=ethos_sha256,
        expected_signature_manifest_sha256=signature_manifest_sha256,
        timeout_ms=checker_timeout_ms,
        memory_mb=ethos_memory_mb,
    )
    sem_adapt = bind_and_adapt_proof_for_logos(invalid_step_smt, invalid_step_body)
    assert sem_adapt.adapted_proof_bytes is not None
    logos_sem = _run_logos_checker(
        sem_adapt.adapted_proof_bytes,
        logos_path=logos_path,
        expected_logos_sha256=logos_sha256,
        timeout_ms=checker_timeout_ms,
        memory_mb=logos_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_semantic_incorrect_step",
            "kind": "semantic_incorrect_step",
            "description": "Well-formed CPC syntax with invalid :rule contra step; Logos emits 'incorrect' naming stuck step.",
            "ethos_result": ethos_sem["checker_result"],
            "logos_raw_result": logos_sem["checker_result"],
            "logos_bound_result": logos_sem["checker_result"],
            "logos_bound_stderr_excerpt": logos_sem["stderr_excerpt"],
            "control_passed": (
                ethos_sem["checker_result"] == "rejected"
                and logos_sem["checker_result"] == "rejected"
                and logos_sem["stdout_verdict"] == "incorrect"
            ),
        }
    )

    # 3. Wrong reference input (CRITICAL: demonstrates raw Logos ignores reference!)
    if source_body is None:
        controls.append(
            _missing(
                "neg_wrong_reference_input",
                "wrong_reference_input",
                "Check valid proof against a different SMT-LIB input; raw Logos ignores reference while Ethos and consumer-bound Logos reject.",
            )
        )
    else:
        ethos_wrong = _run_ethos_checker(
            smt2_bytes=wrong_fixture.smt2_bytes,
            proof_body=source_body,
            checker_path=ethos_path,
            signature_root=signature_root,
            expected_checker_sha256=ethos_sha256,
            expected_signature_manifest_sha256=signature_manifest_sha256,
            timeout_ms=checker_timeout_ms,
            memory_mb=ethos_memory_mb,
        )
        # Feed raw Logos a self-contained proof carrying a bogus (reference ...)
        # command to verify Logos intentionally ignores reference checking.
        raw_wrong = _run_logos_checker(
            b'(reference "wrong-input.smt2")\n' + source_decl_prefix + source_body,
            logos_path=logos_path,
            expected_logos_sha256=logos_sha256,
            timeout_ms=checker_timeout_ms,
            memory_mb=logos_memory_mb,
        )
        bound_wrong = bind_and_adapt_proof_for_logos(wrong_fixture.smt2_bytes, source_body)
        bound_wrong_result = (
            "input_binding_rejected" if not bound_wrong.bound else "unexpected_bound"
        )
        controls.append(
            {
                "control_id": "neg_wrong_reference_input",
                "kind": "wrong_reference_input",
                "description": (
                    "Check valid proof against a different SMT-LIB input; Ethos rejects "
                    "natively, raw Logos ignores reference and accepts, and consumer-side "
                    "input binding rejects fail-closed."
                ),
                "ethos_result": ethos_wrong["checker_result"],
                "logos_raw_result": raw_wrong["checker_result"],
                "logos_bound_result": bound_wrong_result,
                "logos_bound_stderr_excerpt": bound_wrong.reason,
                "control_passed": (
                    ethos_wrong["checker_result"] == "rejected"
                    and raw_wrong["checker_result"] == "rechecked"
                    and bound_wrong_result == "input_binding_rejected"
                ),
            }
        )

    # 4. Truncated proof body
    if source_body is None:
        controls.append(
            _missing(
                "neg_truncated_proof_body",
                "truncated_proof_body",
                "Truncate proof body mid-stream; both Ethos and Logos must reject.",
            )
        )
    else:
        trunc_body = source_body[: max(1, len(source_body) // 2)]
        ethos_tr = _run_ethos_checker(
            smt2_bytes=source_fixture.smt2_bytes,
            proof_body=trunc_body,
            checker_path=ethos_path,
            signature_root=signature_root,
            expected_checker_sha256=ethos_sha256,
            expected_signature_manifest_sha256=signature_manifest_sha256,
            timeout_ms=checker_timeout_ms,
            memory_mb=ethos_memory_mb,
        )
        logos_tr_raw = _run_logos_checker(
            source_decl_prefix + trunc_body,
            logos_path=logos_path,
            expected_logos_sha256=logos_sha256,
            timeout_ms=checker_timeout_ms,
            memory_mb=logos_memory_mb,
        )
        tr_adapt = bind_and_adapt_proof_for_logos(source_fixture.smt2_bytes, trunc_body)
        if tr_adapt.bound and tr_adapt.adapted_proof_bytes is not None:
            logos_tr_bound = _run_logos_checker(
                tr_adapt.adapted_proof_bytes,
                logos_path=logos_path,
                expected_logos_sha256=logos_sha256,
                timeout_ms=checker_timeout_ms,
                memory_mb=logos_memory_mb,
            )
            tr_bound_result = logos_tr_bound["checker_result"]
            tr_bound_excerpt = logos_tr_bound["stderr_excerpt"]
        else:
            tr_bound_result = "input_binding_rejected"
            tr_bound_excerpt = tr_adapt.reason
        controls.append(
            {
                "control_id": "neg_truncated_proof_body",
                "kind": "truncated_proof_body",
                "description": (
                    "Truncate proof body mid-stream; Ethos, raw Logos, and consumer-bound "
                    "Logos must all reject."
                ),
                "ethos_result": ethos_tr["checker_result"],
                "logos_raw_result": logos_tr_raw["checker_result"],
                "logos_bound_result": tr_bound_result,
                "logos_bound_stderr_excerpt": tr_bound_excerpt,
                "control_passed": (
                    ethos_tr["checker_result"] == "rejected"
                    and logos_tr_raw["checker_result"] in {"rejected", "parse_error"}
                    and tr_bound_result in {"input_binding_rejected", "rejected", "parse_error"}
                ),
            }
        )

    # 5. Checker binary pin drift (Logos)
    if source_body is None:
        controls.append(
            _missing(
                "neg_logos_pin_drift",
                "checker_version_drift",
                "Mismatch pinned Logos executable SHA-256; consumer must fail closed with pin_mismatch.",
            )
        )
    else:
        wrong_pin = ("0" if logos_sha256[0] != "0" else "1") + logos_sha256[1:]
        pin_r = _run_logos_checker(
            source_decl_prefix + source_body,
            logos_path=logos_path,
            expected_logos_sha256=wrong_pin,
            timeout_ms=checker_timeout_ms,
            memory_mb=logos_memory_mb,
        )
        controls.append(
            {
                "control_id": "neg_logos_pin_drift",
                "kind": "checker_version_drift",
                "description": "Mismatch pinned Logos executable SHA-256; consumer must fail closed before execution.",
                "ethos_result": "not_run",
                "logos_raw_result": pin_r["checker_result"],
                "logos_bound_result": pin_r["checker_result"],
                "logos_bound_stderr_excerpt": pin_r["stderr_excerpt"],
                "control_passed": pin_r["checker_result"] == "pin_mismatch",
            }
        )

    # 6. Trust step rejection
    trust_proof = (
        b"(declare-const x Int)\n"
        b"(assume @p0 (> x 5))\n"
        b"(step @p1 false :rule trust :premises (@p0))\n"
    )
    trust_detected = has_trust_step(trust_proof)
    logos_trust = _run_logos_checker(
        trust_proof,
        logos_path=logos_path,
        expected_logos_sha256=logos_sha256,
        timeout_ms=checker_timeout_ms,
        memory_mb=logos_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_trust_step",
            "kind": "trust_step",
            "description": "Proof containing :rule trust is caught by consumer trust-step gate and rejected by Logos parser.",
            "ethos_result": "not_run",
            "logos_raw_result": logos_trust["checker_result"],
            "logos_bound_result": "rejected" if trust_detected else logos_trust["checker_result"],
            "logos_bound_stderr_excerpt": logos_trust["stderr_excerpt"],
            "control_passed": (
                trust_detected
                and logos_trust["checker_result"] in {"rejected", "parse_error"}
            ),
        }
    )

    # 7. Logos-specific `incomplete` verdict (lambda outside modeled SMT-LIB fragment)
    lambda_proof = (
        b"(declare-const f (-> Int Int))\n"
        b"(assume @p0 (= f (lambda ((x Int)) x)))\n"
        b"(assume @p1 (not (= f (lambda ((x Int)) x))))\n"
        b"(step @p2 :rule contra :premises (@p0 @p1))\n"
    )
    logos_inc = _run_logos_checker(
        lambda_proof,
        logos_path=logos_path,
        expected_logos_sha256=logos_sha256,
        timeout_ms=checker_timeout_ms,
        memory_mb=logos_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_logos_incomplete_lambda",
            "kind": "logos_incomplete_verdict",
            "description": (
                "Valid CPC derivation using lambda (outside Logos's SMT-LIB model); "
                "Logos exits 2 with 'incomplete' and consumer refuses to treat it as rechecked."
            ),
            "ethos_result": "not_run",
            "logos_raw_result": logos_inc["checker_result"],
            "logos_bound_result": logos_inc["checker_result"],
            "logos_bound_stderr_excerpt": logos_inc["stderr_excerpt"],
            "control_passed": logos_inc["checker_result"] == "incomplete",
        }
    )

    # 8. Logos parser strictness: assume after step
    assume_after_step = (
        b"(declare-const x Int)\n"
        b"(assume @p0 (> x 5))\n"
        b"(step @p1 :rule refl :args ((> x 5)))\n"
        b"(assume @p2 (not (> x 5)))\n"
        b"(step @p3 :rule contra :premises (@p0 @p2))\n"
    )
    logos_aas = _run_logos_checker(
        assume_after_step,
        logos_path=logos_path,
        expected_logos_sha256=logos_sha256,
        timeout_ms=checker_timeout_ms,
        memory_mb=logos_memory_mb,
    )
    controls.append(
        {
            "control_id": "neg_assume_after_step",
            "kind": "assume_after_step",
            "description": "Logos rejects (assume ...) after the first proof step (stricter than Ethos).",
            "ethos_result": "not_run",
            "logos_raw_result": logos_aas["checker_result"],
            "logos_bound_result": logos_aas["checker_result"],
            "logos_bound_stderr_excerpt": logos_aas["stderr_excerpt"],
            "control_passed": logos_aas["checker_result"] in {"parse_error", "rejected"},
        }
    )

    return controls


def _build_fragment_matrix(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Summarize Ethos vs Raw Logos vs Bound Logos coverage per fragment."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["fragment"], []).append(row)

    summary: dict[str, dict[str, Any]] = {}
    for fragment, frows in grouped.items():
        unsat_rows = [r for r in frows if r["expected_kind"] == "unsat_rechecked"]
        ethos_ok = sum(1 for r in unsat_rows if r["ethos"]["checker_result"] == "rechecked")
        raw_ok = sum(1 for r in unsat_rows if r["logos_raw"]["checker_result"] == "rechecked")
        bound_ok = sum(
            1
            for r in unsat_rows
            if r["logos_bound"]["checker_result"] == "rechecked"
            and r["logos_bound"]["input_binding_ok"] is True
        )
        tiers = {r["tier"] for r in frows}
        if "unsupported_boundary" in tiers:
            status = "unsupported"
        elif unsat_rows and bound_ok == len(unsat_rows):
            status = (
                "covered_with_consumer_binding"
                if "base" in tiers
                else "smoke_only_with_consumer_binding"
            )
        elif unsat_rows and bound_ok == 0:
            status = "unsupported"
        else:
            status = "partial"

        ethos_times = [
            r["ethos"]["checker_time_ms"]
            for r in unsat_rows
            if r["ethos"]["checker_result"] == "rechecked"
            and r["ethos"]["checker_time_ms"] is not None
        ]
        logos_times = [
            r["logos_bound"]["checker_time_ms"]
            for r in unsat_rows
            if r["logos_bound"]["checker_result"] == "rechecked"
            and r["logos_bound"]["checker_time_ms"] is not None
        ]
        summary[fragment] = {
            "total_rows": len(frows),
            "unsat_rows": len(unsat_rows),
            "ethos_rechecked": ethos_ok,
            "logos_raw_rechecked": raw_ok,
            "logos_bound_rechecked": bound_ok,
            "ethos_median_ms": round(statistics.median(ethos_times), 3)
            if ethos_times
            else None,
            "logos_bound_median_ms": round(statistics.median(logos_times), 3)
            if logos_times
            else None,
            "logos_status": status,
        }
    return summary


def trusted_base_comparison() -> dict[str, list[str]]:
    """Return structured trusted-base comparison of Logos against Ethos."""
    return {
        "reduced": [
            (
                "CPC proof-rule checker engine: Logos's checker (Cpc/Logos.lean) is proven "
                "sound in Lean (correct___logos_check_proof in Cpc/ApiCorrect.lean) with "
                "zero sorrys and only standard Lean axioms (propext, Classical.choice, "
                "Quot.sound), replacing Ethos's unverified C++ proof-rule evaluator and "
                "unverified runtime 55-file .eo CPC signature."
            ),
            (
                "Fragment side-condition checking: Logos decides TranslatableAssumptionList "
                "and CmdListTranslationOk at runtime using the exact predicates proved in "
                "Cpc/ApiChecks.lean, reporting 'incomplete' (exit 2) instead of 'correct' "
                "when a proof steps outside the modeled SMT-LIB fragment."
            ),
        ],
        "unchanged": [
            (
                "Organizational independence: Logos (github.com/cvc5/logos) is maintained "
                "by the cvc5 organization and its Cpc/ package is generated from CPC by "
                "ethos-eoc; using Logos does not establish organizational independence."
            ),
            (
                "Unverified front-end parser: Logos's s-expression reader and CPC parser "
                "(Logos/Sexp.lean, Logos/Parser.lean, Cpc/Parser.lean; AI-generated under "
                "maintainer supervision) lie outside correct___logos_check_proof, analogous "
                "to Ethos's unverified C++ parser."
            ),
            (
                "Semantic correspondence (source.mm <-> solver-input.smt2) and solver "
                "artifact transport remain consumer-owned outside both checkers."
            ),
        ],
        "enlarged_or_shifted": [
            (
                "Input/reference binding shifted out of checker: Ethos natively checks "
                "--reference=<input.smt2>, whereas Logos intentionally ignores (reference ...) "
                "and (include ...). Any consumer wrapper that prepends declarations and "
                "matches proof (assume ...) against input (assert ...) enters the trusted base."
            ),
            (
                "Lean 4 kernel, Lean 4 compiler (v4.36.0), and C runtime enter the trusted "
                "base (replacing Ethos's C++ compiler and GMP library)."
            ),
            (
                "Formalized SMT-LIB model semantics (Cpc/SmtModel.lean, Cpc/SmtTranslate.lean, "
                "Cpc/Spec.lean generated from smt.eos/Cpc.eos) must be trusted to match "
                "SMT-LIB 2.7; documented narrowings (almost-constant arrays, uninterpreted "
                "sorts capped at |Real|, RegLan restricted to regular languages, intensional "
                "function equality) agree on quantifier-free first-order input but narrow "
                "quantified/higher-order models."
            ),
            (
                "Compile-time baked CPC signature: Logos embeds install/defs/Cpc.cached.eo "
                "at build time rather than accepting a consumer-supplied runtime --include "
                "directory, coupling signature identity to the Logos binary pin."
            ),
            (
                "Higher virtual-memory floor: Lean 4's runtime requires RLIMIT_AS >= 4096 MiB "
                "under AttemptRunner (aborts with SIGABRT at <= 2048 MiB), versus 512 MiB for Ethos."
            ),
        ],
    }


def run_logos_evaluation(
    *,
    cvc5_path: str,
    ethos_path: str,
    signature_root: str,
    logos_path: str,
    fixtures: tuple[MatrixFixture, ...] | None = None,
    solver_timeout_ms: int = DEFAULT_SOLVER_TIMEOUT_MS,
    checker_timeout_ms: int = DEFAULT_CHECKER_TIMEOUT_MS,
    ethos_memory_mb: int = ETHOS_BASELINE_MEMORY_MB,
    logos_memory_mb: int = DEFAULT_LOGOS_MEMORY_MB,
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
    cvc5_archive_sha256: str | None = None,
    cpc_signature_archive_sha256: str | None = None,
    ethos_source_commit: str | None = None,
    ethos_archive_sha256: str | None = None,
    logos_source_commit: str | None = None,
    logos_archive_sha256: str | None = None,
    logos_lean_toolchain: str | None = None,
    logos_ethos_eoc_commit: str | None = None,
    logos_cpc_cached_eo_sha256: str | None = None,
    logos_cpc_eos_sha256: str | None = None,
    logos_smt_eos_sha256: str | None = None,
) -> dict[str, Any]:
    """Run the full Logos vs Ethos consumer-side checker evaluation."""
    if solver_timeout_ms <= 0 or checker_timeout_ms <= 0:
        raise ValueError("timeouts must be positive integers")
    if ethos_memory_mb <= 0 or logos_memory_mb <= 0:
        raise ValueError("memory limits must be positive integers")
    if max_artifact_bytes <= 0:
        raise ValueError("max_artifact_bytes must be a positive integer")

    for label, digest in (
        ("cvc5_archive_sha256", cvc5_archive_sha256),
        ("cpc_signature_archive_sha256", cpc_signature_archive_sha256),
        ("ethos_archive_sha256", ethos_archive_sha256),
        ("logos_archive_sha256", logos_archive_sha256),
        ("logos_cpc_cached_eo_sha256", logos_cpc_cached_eo_sha256),
        ("logos_cpc_eos_sha256", logos_cpc_eos_sha256),
        ("logos_smt_eos_sha256", logos_smt_eos_sha256),
    ):
        _validate_sha256(label, digest)
    _validate_commit_sha("ethos_source_commit", ethos_source_commit)
    _validate_commit_sha("logos_source_commit", logos_source_commit)
    _validate_commit_sha("logos_ethos_eoc_commit", logos_ethos_eoc_commit)

    cvc5_file = Path(cvc5_path)
    ethos_file = Path(ethos_path)
    logos_file = Path(logos_path)
    sig_dir = Path(signature_root)
    for label, p in (
        ("cvc5", cvc5_file),
        ("ethos", ethos_file),
        ("logos", logos_file),
        ("signature_root", sig_dir),
    ):
        if not p.is_absolute():
            raise ValueError(f"{label} path must be absolute")
    if not cvc5_file.is_file() or not os.access(cvc5_file, os.X_OK):
        raise ValueError("cvc5 path must be an executable file")
    if not ethos_file.is_file() or not os.access(ethos_file, os.X_OK):
        raise ValueError("ethos path must be an executable file")
    if not logos_file.is_file() or not os.access(logos_file, os.X_OK):
        raise ValueError("logos path must be an executable file")
    if not sig_dir.is_dir() or not (sig_dir / "Cpc.eo").is_file():
        raise ValueError("signature_root must be a directory containing Cpc.eo")

    cvc5_sha256 = _sha256_file(cvc5_file)
    ethos_sha256 = _sha256_file(ethos_file)
    logos_sha256 = _sha256_file(logos_file)
    signature_manifest_sha256 = signature_manifest_digest(str(sig_dir))
    signature_file_count = sum(1 for p in sig_dir.rglob("*") if p.is_file())
    cvc5_version = probe_cvc5_version(str(cvc5_file))

    selected_fixtures = fixtures if fixtures is not None else default_matrix_fixtures()
    if not selected_fixtures:
        raise ValueError("fixtures must not be empty")

    rows: list[dict[str, Any]] = []
    artifacts_by_id: dict[str, bytes | None] = {}
    for fixture in selected_fixtures:
        row, artifact = _evaluate_fixture_pair(
            fixture,
            cvc5_path=str(cvc5_file),
            ethos_path=str(ethos_file),
            signature_root=str(sig_dir),
            ethos_sha256=ethos_sha256,
            signature_manifest_sha256=signature_manifest_sha256,
            logos_path=str(logos_file),
            logos_sha256=logos_sha256,
            solver_timeout_ms=solver_timeout_ms,
            checker_timeout_ms=checker_timeout_ms,
            ethos_memory_mb=ethos_memory_mb,
            logos_memory_mb=logos_memory_mb,
            max_artifact_bytes=max_artifact_bytes,
        )
        rows.append(row)
        artifacts_by_id[fixture.fixture_id] = artifact

    # Select first passing unsat fixture as baseline for negative controls & memory probe
    unsat_fixtures = [f for f in selected_fixtures if f.expected_kind == "unsat_rechecked"]
    if not unsat_fixtures:
        raise ValueError("fixtures must include at least one unsat_rechecked fixture")
    source_fixture = unsat_fixtures[0]
    for cand in unsat_fixtures:
        art = artifacts_by_id.get(cand.fixture_id)
        if art is not None and _proof_envelope(art) is not None:
            source_fixture = cand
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

    # Probe Logos at Ethos's 512 MiB RLIMIT_AS ceiling vs logos_memory_mb
    memory_floor_probe: dict[str, Any] = {
        "fixture_id": source_fixture.fixture_id,
        "ethos_baseline_memory_mb": ethos_memory_mb,
        "logos_eval_memory_mb": logos_memory_mb,
        "at_ethos_memory_mb": _not_run_checker_summary(),
        "at_logos_memory_mb": _not_run_checker_summary(),
    }
    source_art = artifacts_by_id.get(source_fixture.fixture_id)
    source_body = _proof_envelope(source_art) if source_art is not None else None
    if source_body is not None:
        adapt = bind_and_adapt_proof_for_logos(source_fixture.smt2_bytes, source_body)
        if adapt.adapted_proof_bytes is not None:
            memory_floor_probe["at_ethos_memory_mb"] = _run_logos_checker(
                adapt.adapted_proof_bytes,
                logos_path=str(logos_file),
                expected_logos_sha256=logos_sha256,
                timeout_ms=checker_timeout_ms,
                memory_mb=ethos_memory_mb,
            )
            memory_floor_probe["at_logos_memory_mb"] = _run_logos_checker(
                adapt.adapted_proof_bytes,
                logos_path=str(logos_file),
                expected_logos_sha256=logos_sha256,
                timeout_ms=checker_timeout_ms,
                memory_mb=logos_memory_mb,
            )

    negative_controls = _run_comparison_negative_controls(
        source_fixture=source_fixture,
        wrong_fixture=wrong_fixture,
        source_artifact=source_art,
        ethos_path=str(ethos_file),
        signature_root=str(sig_dir),
        ethos_sha256=ethos_sha256,
        signature_manifest_sha256=signature_manifest_sha256,
        logos_path=str(logos_file),
        logos_sha256=logos_sha256,
        checker_timeout_ms=checker_timeout_ms,
        ethos_memory_mb=ethos_memory_mb,
        logos_memory_mb=logos_memory_mb,
    )

    fragment_matrix = _build_fragment_matrix(rows)
    base_unsat_rows = [
        r for r in rows if r["tier"] == "base" and r["expected_kind"] == "unsat_rechecked"
    ]
    base_ethos_ok = bool(base_unsat_rows) and all(
        r["ethos"]["checker_result"] == "rechecked" for r in base_unsat_rows
    )
    base_logos_bound_ok = bool(base_unsat_rows) and all(
        r["logos_bound"]["checker_result"] == "rechecked"
        and r["logos_bound"]["input_binding_ok"] is True
        for r in base_unsat_rows
    )
    base_logos_raw_ok = bool(base_unsat_rows) and all(
        r["logos_raw"]["checker_result"] == "rechecked" for r in base_unsat_rows
    )
    controls_ok = bool(negative_controls) and all(
        c["control_passed"] for c in negative_controls
    )

    wrong_ref_ctrl = next(
        (c for c in negative_controls if c["kind"] == "wrong_reference_input"), None
    )
    raw_logos_ignores_reference = (
        wrong_ref_ctrl is not None and wrong_ref_ctrl["logos_raw_result"] == "rechecked"
    )
    fails_at_ethos_memory_floor = (
        memory_floor_probe["at_ethos_memory_mb"]["checker_result"] != "rechecked"
    )

    blockers: list[str] = []
    if not base_logos_raw_ok:
        blockers.append(
            "Incompatible with existing --proof-print-reference CPC artifacts as-is "
            "(omitted declarations cause parse errors unless consumer prepends declarations)."
        )
    if raw_logos_ignores_reference:
        blockers.append(
            "No native --reference / input-problem binding (Logos intentionally ignores "
            "reference/include, requiring an unverified consumer assumption-binding layer)."
        )
    if fails_at_ethos_memory_floor:
        blockers.append(
            f"Lean 4 runtime requires RLIMIT_AS >= {logos_memory_mb} MiB (aborts at "
            f"Ethos's {ethos_memory_mb} MiB pilot ceiling)."
        )
    stress_timeouts = [
        r
        for r in rows
        if r["fragment"] == "QF_BV_DIV_STRESS"
        and r["logos_bound"]["checker_result"] == "timeout"
    ]
    if stress_timeouts:
        st = stress_timeouts[0]
        size_mib = round((st["artifact_size_bytes"] or 0) / (1024 * 1024), 1)
        timeout_s = round(checker_timeout_ms / 1000.0, 1)
        blockers.append(
            f"Reference checker rather than scale checker ({size_mib} MiB BV division "
            f"proof timed out at {timeout_s:g} s) and same cvc5 organization "
            "(no organizational independence)."
        )
    else:
        blockers.append(
            "Reference checker rather than scale checker (per Logos README) and same "
            "cvc5 organization (no organizational independence)."
        )

    smoke_rechecked_frags = sorted(
        {
            r["fragment"]
            for r in rows
            if r["tier"] == "smoke"
            and r["logos_bound"]["checker_result"] == "rechecked"
            and r["logos_bound"]["input_binding_ok"] is True
        }
    )
    smoke_clause = (
        f" (plus {', '.join(smoke_rechecked_frags)} smoke rows)"
        if smoke_rechecked_frags
        else ""
    )

    if base_ethos_ok and base_logos_bound_ok and controls_ok:
        outcome = "keep_as_research_lane"
        rationale = (
            "Consumer-bound Logos rechecked all base QF_LIA and QF_BV unsat artifacts"
            f"{smoke_clause} at comparable latency to Ethos with a Lean-verified "
            "proof-rule core and clear diagnostics, and all negative controls passed. "
            "However, Logos intentionally omits native --reference checking, cannot "
            "directly parse --proof-print-reference artifacts without consumer "
            "declaration injection, requires a 4 GiB RLIMIT_AS floor for Lean 4, and "
            "is maintained by the cvc5 organization. Keep Logos as a research / "
            "reference-checker lane rather than proceeding to adoption-review evidence; "
            "track Kairos and Pathos (which inherit Logos's soundness theorem while "
            "adding native reference checking and scale performance)."
        )
    else:
        outcome = "defer"
        rationale = (
            "Base QF_LIA/QF_BV comparison or negative controls did not pass cleanly; "
            "defer Logos checker evaluation until base reproducibility is restored."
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
            "ethos": {
                "kind": ETHOS_CHECKER_KIND,
                "executable_sha256": ethos_sha256,
                "fixed_args_template": list(FIXED_CHECKER_ARGS_TEMPLATE),
                "source_commit": ethos_source_commit,
                "archive_sha256": ethos_archive_sha256,
            },
            "logos": {
                "kind": LOGOS_CHECKER_KIND,
                "executable_sha256": logos_sha256,
                "fixed_args_template": list(FIXED_LOGOS_ARGS_TEMPLATE),
                "source_commit": logos_source_commit,
                "archive_sha256": logos_archive_sha256,
                "lean_toolchain": logos_lean_toolchain,
                "ethos_eoc_commit": logos_ethos_eoc_commit,
                "cpc_cached_eo_sha256": logos_cpc_cached_eo_sha256,
                "cpc_eos_sha256": logos_cpc_eos_sha256,
                "smt_eos_sha256": logos_smt_eos_sha256,
            },
        },
        "limits": {
            "solver_timeout_ms": solver_timeout_ms,
            "checker_timeout_ms": checker_timeout_ms,
            "ethos_memory_mb": ethos_memory_mb,
            "logos_memory_mb": logos_memory_mb,
            "max_artifact_bytes": max_artifact_bytes,
        },
        "corpus_manifest_sha256": hashlib.sha256(corpus_digest_input).hexdigest(),
        "memory_floor_probe": memory_floor_probe,
        "rows": rows,
        "negative_controls": negative_controls,
        "fragment_matrix": fragment_matrix,
        "trusted_base_comparison": trusted_base_comparison(),
        "summary": {
            "total_rows": len(rows),
            "base_unsat_rows": len(base_unsat_rows),
            "base_ethos_rechecked": sum(
                1 for r in base_unsat_rows if r["ethos"]["checker_result"] == "rechecked"
            ),
            "base_logos_raw_rechecked": sum(
                1 for r in base_unsat_rows if r["logos_raw"]["checker_result"] == "rechecked"
            ),
            "base_logos_bound_rechecked": sum(
                1
                for r in base_unsat_rows
                if r["logos_bound"]["checker_result"] == "rechecked"
                and r["logos_bound"]["input_binding_ok"] is True
            ),
            "all_rows_ethos_logos_bound_agree": all(
                r["ethos_vs_logos_bound_agreement"] for r in rows
            ),
            "total_negative_controls": len(negative_controls),
            "passed_negative_controls": sum(
                1 for c in negative_controls if c["control_passed"]
            ),
            "all_negative_controls_passed": controls_ok,
        },
        "recommendation": {
            "outcome": outcome,
            "blockers_for_adoption_review": blockers,
            "next_candidates_to_watch": ["kairos", "pathos"],
            "rationale": rationale,
        },
        "non_claims": list(NON_CLAIMS),
    }


__all__ = [
    "DEFAULT_LOGOS_MEMORY_MB",
    "ETHOS_BASELINE_MEMORY_MB",
    "FIXED_LOGOS_ARGS_TEMPLATE",
    "LOGOS_CHECKER_KIND",
    "LOGOS_VERDICTS",
    "NON_CLAIMS",
    "RECOMMENDATION_OUTCOMES",
    "REPORT_SCHEMA",
    "LogosAdaptationResult",
    "_write_no_symlink",
    "bind_and_adapt_proof_for_logos",
    "extract_smt2_declarations",
    "run_logos_evaluation",
    "trusted_base_comparison",
]

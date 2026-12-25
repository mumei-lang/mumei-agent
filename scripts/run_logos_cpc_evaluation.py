#!/usr/bin/env python3
"""CLI runner for the Logos vs Ethos CPC consumer-side checker evaluation (#1775).

Example:
    PYTHONPATH=$PWD .venv/bin/python scripts/run_logos_cpc_evaluation.py \
      --cvc5 /abs/path/to/cvc5 \
      --ethos /abs/path/to/ethos \
      --checker-signature-root /abs/path/to/proofs/eo/cpc \
      --logos /abs/path/to/logos \
      --output /abs/path/to/evaluation-report.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from agent.cvc5_cpc_coverage_matrix import (
    DEFAULT_CHECKER_TIMEOUT_MS,
    DEFAULT_MAX_ARTIFACT_BYTES,
    DEFAULT_SOLVER_TIMEOUT_MS,
)
from agent.logos_cpc_evaluation import (
    DEFAULT_LOGOS_MEMORY_MB,
    ETHOS_BASELINE_MEMORY_MB,
    _write_no_symlink,
    run_logos_evaluation,
)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _validate_output_path(
    output: Path,
    *,
    cvc5: Path,
    ethos: Path,
    logos: Path,
    signature_root: Path,
) -> None:
    resolved = output.resolve()
    if resolved in {cvc5.resolve(), ethos.resolve(), logos.resolve()}:
        raise ValueError("--output must not overwrite tool binaries")
    if _is_within(resolved, signature_root):
        raise ValueError("--output must not be placed inside --checker-signature-root")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_logos_cpc_evaluation.py",
        description=(
            "Evaluate pinned Logos against pinned Ethos on the #1774 cvc5 CPC "
            "coverage-matrix fixtures and negative controls, emitting a "
            "machine-readable JSON report."
        ),
    )
    parser.add_argument(
        "--cvc5",
        required=True,
        metavar="PATH",
        help="Absolute path to pinned cvc5 executable.",
    )
    parser.add_argument(
        "--ethos",
        required=True,
        metavar="PATH",
        help="Absolute path to pinned Ethos executable.",
    )
    parser.add_argument(
        "--checker-signature-root",
        required=True,
        metavar="DIR",
        help="Absolute path to pinned CPC signature directory containing Cpc.eo.",
    )
    parser.add_argument(
        "--logos",
        required=True,
        metavar="PATH",
        help="Absolute path to pinned Logos executable.",
    )
    parser.add_argument(
        "--output",
        metavar="PATH",
        help="Write JSON report here instead of stdout.",
    )
    parser.add_argument(
        "--solver-timeout-ms",
        type=int,
        default=DEFAULT_SOLVER_TIMEOUT_MS,
        help=f"Per-fixture solver timeout in ms (default: {DEFAULT_SOLVER_TIMEOUT_MS}).",
    )
    parser.add_argument(
        "--checker-timeout-ms",
        type=int,
        default=DEFAULT_CHECKER_TIMEOUT_MS,
        help=f"Per-fixture checker timeout in ms (default: {DEFAULT_CHECKER_TIMEOUT_MS}).",
    )
    parser.add_argument(
        "--ethos-memory-mb",
        type=int,
        default=ETHOS_BASELINE_MEMORY_MB,
        help=f"Per-fixture Ethos RLIMIT_AS ceiling in MiB (default: {ETHOS_BASELINE_MEMORY_MB}).",
    )
    parser.add_argument(
        "--logos-memory-mb",
        type=int,
        default=DEFAULT_LOGOS_MEMORY_MB,
        help=f"Per-fixture Logos RLIMIT_AS ceiling in MiB (default: {DEFAULT_LOGOS_MEMORY_MB}).",
    )
    parser.add_argument(
        "--max-artifact-bytes",
        type=int,
        default=DEFAULT_MAX_ARTIFACT_BYTES,
        help=f"Maximum captured artifact size in bytes (default: {DEFAULT_MAX_ARTIFACT_BYTES}).",
    )
    parser.add_argument("--cvc5-archive-sha256", default=None)
    parser.add_argument("--cpc-signature-archive-sha256", default=None)
    parser.add_argument("--ethos-source-commit", default=None)
    parser.add_argument("--ethos-archive-sha256", default=None)
    parser.add_argument("--logos-source-commit", default=None)
    parser.add_argument("--logos-archive-sha256", default=None)
    parser.add_argument("--logos-lean-toolchain", default=None)
    parser.add_argument("--logos-ethos-eoc-commit", default=None)
    parser.add_argument("--logos-cpc-cached-eo-sha256", default=None)
    parser.add_argument("--logos-cpc-eos-sha256", default=None)
    parser.add_argument("--logos-smt-eos-sha256", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cvc5 = Path(args.cvc5)
    ethos = Path(args.ethos)
    logos = Path(args.logos)
    sig_root = Path(args.checker_signature_root)

    if args.output:
        try:
            _validate_output_path(
                Path(args.output),
                cvc5=cvc5,
                ethos=ethos,
                logos=logos,
                signature_root=sig_root,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        report = run_logos_evaluation(
            cvc5_path=os.fspath(cvc5),
            ethos_path=os.fspath(ethos),
            signature_root=os.fspath(sig_root),
            logos_path=os.fspath(logos),
            solver_timeout_ms=args.solver_timeout_ms,
            checker_timeout_ms=args.checker_timeout_ms,
            ethos_memory_mb=args.ethos_memory_mb,
            logos_memory_mb=args.logos_memory_mb,
            max_artifact_bytes=args.max_artifact_bytes,
            cvc5_archive_sha256=args.cvc5_archive_sha256,
            cpc_signature_archive_sha256=args.cpc_signature_archive_sha256,
            ethos_source_commit=args.ethos_source_commit,
            ethos_archive_sha256=args.ethos_archive_sha256,
            logos_source_commit=args.logos_source_commit,
            logos_archive_sha256=args.logos_archive_sha256,
            logos_lean_toolchain=args.logos_lean_toolchain,
            logos_ethos_eoc_commit=args.logos_ethos_eoc_commit,
            logos_cpc_cached_eo_sha256=args.logos_cpc_cached_eo_sha256,
            logos_cpc_eos_sha256=args.logos_cpc_eos_sha256,
            logos_smt_eos_sha256=args.logos_smt_eos_sha256,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    encoded = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        _write_no_symlink(output_path, encoded.encode("utf-8"))
    else:
        sys.stdout.write(encoded)

    summary = report["summary"]
    base_sat_rows = [
        r for r in report["rows"] if r["tier"] == "base" and r["expected_kind"] == "sat"
    ]
    base_sat_ok = all(
        r["solver_result"] == "sat"
        and r["ethos"]["checker_result"] == "not_run"
        and r["logos_bound"]["checker_result"] == "not_run"
        for r in base_sat_rows
    )
    ok = (
        summary["base_ethos_rechecked"] == summary["base_unsat_rows"]
        and summary["base_logos_bound_rechecked"] == summary["base_unsat_rows"]
        and base_sat_ok
        and summary["all_negative_controls_passed"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

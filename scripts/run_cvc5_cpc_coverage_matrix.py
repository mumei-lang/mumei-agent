#!/usr/bin/env python3
"""CLI runner for the cvc5 CPC proof-production coverage matrix (#1774).

Example:
    PYTHONPATH=$PWD .venv/bin/python scripts/run_cvc5_cpc_coverage_matrix.py \
      --cvc5 /abs/path/to/cvc5 \
      --checker /abs/path/to/ethos \
      --checker-signature-root /abs/path/to/proofs/eo/cpc \
      --output /abs/path/to/report.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from agent.cvc5_cpc_coverage_matrix import (
    DEFAULT_CHECKER_MEMORY_MB,
    DEFAULT_CHECKER_TIMEOUT_MS,
    DEFAULT_MAX_ARTIFACT_BYTES,
    DEFAULT_SOLVER_TIMEOUT_MS,
    _write_no_symlink,
    default_matrix_fixtures,
    run_coverage_matrix,
)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _validate_output_path(
    output: Path, *, cvc5: Path, checker: Path, signature_root: Path
) -> None:
    resolved = output.resolve()
    if resolved in {cvc5.resolve(), checker.resolve()}:
        raise ValueError("--output must not overwrite tool binaries")
    if _is_within(resolved, signature_root):
        raise ValueError("--output must not be placed inside --checker-signature-root")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_cvc5_cpc_coverage_matrix.py",
        description=(
            "Run the pinned cvc5 CPC proof-production coverage matrix and "
            "negative controls, emitting a machine-readable JSON report."
        ),
    )
    parser.add_argument(
        "--cvc5",
        required=True,
        metavar="PATH",
        help="Absolute path to pinned cvc5 executable.",
    )
    parser.add_argument(
        "--checker",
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
        "--output",
        metavar="PATH",
        help="Write JSON report here instead of stdout.",
    )
    parser.add_argument(
        "--export-inputs-dir",
        metavar="DIR",
        help="Optional directory to write exact pinned .smt2 fixture inputs.",
    )
    parser.add_argument(
        "--export-artifacts-dir",
        metavar="DIR",
        help="Optional directory to write raw cvc5 stdout .cpc.out artifacts.",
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
        "--checker-memory-mb",
        type=int,
        default=DEFAULT_CHECKER_MEMORY_MB,
        help=f"Per-fixture checker memory limit in MiB (default: {DEFAULT_CHECKER_MEMORY_MB}).",
    )
    parser.add_argument(
        "--max-artifact-bytes",
        type=int,
        default=DEFAULT_MAX_ARTIFACT_BYTES,
        help=f"Maximum captured artifact size in bytes (default: {DEFAULT_MAX_ARTIFACT_BYTES}).",
    )
    parser.add_argument("--cvc5-archive-sha256", default=None)
    parser.add_argument("--cpc-signature-archive-sha256", default=None)
    parser.add_argument("--checker-source-commit", default=None)
    parser.add_argument("--checker-archive-sha256", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cvc5 = Path(args.cvc5)
    checker = Path(args.checker)
    sig_root = Path(args.checker_signature_root)

    if args.output:
        try:
            _validate_output_path(
                Path(args.output), cvc5=cvc5, checker=checker, signature_root=sig_root
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    artifact_dir = Path(args.export_artifacts_dir) if args.export_artifacts_dir else None
    if artifact_dir is not None and _is_within(artifact_dir, sig_root):
        print(
            "error: --export-artifacts-dir must not be inside --checker-signature-root",
            file=sys.stderr,
        )
        return 2

    inputs_dir = Path(args.export_inputs_dir) if args.export_inputs_dir else None
    if inputs_dir is not None and _is_within(inputs_dir, sig_root):
        print(
            "error: --export-inputs-dir must not be inside --checker-signature-root",
            file=sys.stderr,
        )
        return 2

    try:
        report = run_coverage_matrix(
            cvc5_path=os.fspath(cvc5),
            checker_path=os.fspath(checker),
            signature_root=os.fspath(sig_root),
            solver_timeout_ms=args.solver_timeout_ms,
            checker_timeout_ms=args.checker_timeout_ms,
            checker_memory_mb=args.checker_memory_mb,
            max_artifact_bytes=args.max_artifact_bytes,
            cvc5_archive_sha256=args.cvc5_archive_sha256,
            cpc_signature_archive_sha256=args.cpc_signature_archive_sha256,
            checker_source_commit=args.checker_source_commit,
            checker_archive_sha256=args.checker_archive_sha256,
            artifact_output_dir=artifact_dir,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if inputs_dir is not None:
        if inputs_dir.is_symlink():
            print("error: --export-inputs-dir must not be a symlink", file=sys.stderr)
            return 2
        inputs_dir.mkdir(parents=True, exist_ok=True)
        for fixture in default_matrix_fixtures():
            _write_no_symlink(
                inputs_dir / f"{fixture.fixture_id}.smt2", fixture.smt2_bytes
            )

    encoded = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        _write_no_symlink(output_path, encoded.encode("utf-8"))
    else:
        sys.stdout.write(encoded)

    summary = report["summary"]
    ok = (
        summary["base_matrix_passed"]
        and summary["unsupported_boundary_passed"]
        and summary["all_negative_controls_passed"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

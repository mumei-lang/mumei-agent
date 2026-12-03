"""CLI for the specification validation artifact (mumei-agent#1483)."""
from __future__ import annotations

import argparse
import json
import sys

from agent.spec_validation import SCHEMA, validate_extracted_atoms, validate_mm_spec


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--spec-file",
        help="Path to a .mm specification file to validate.",
    )
    parser.add_argument(
        "--extraction-json",
        help=(
            "Path to a JSON extraction fixture: a list of atoms with "
            "requires/ensures clause strings, or a forge_task_spec-shaped "
            "object with an atoms list."
        ),
    )
    parser.add_argument(
        "--traceability-json",
        help="Optional mumei-agent.requirement-traceability/v1 artifact for per-requirement roll-up.",
    )
    parser.add_argument(
        "--extraction-provenance",
        choices=["deterministic", "llm"],
        default="llm",
        help=(
            "How the extraction was produced. LLM provenance is the default "
            "because it is the conservative assumption — it never promotes "
            "the result."
        ),
    )
    parser.add_argument(
        "--mumei-bin",
        default=None,
        help="Verifier binary for solver-backed checks (default: mumei on PATH).",
    )
    parser.add_argument("--solver", dest="solver", action="store_true", default=True)
    parser.add_argument(
        "--no-solver",
        dest="solver",
        action="store_false",
        help="Skip solver-backed checks; they report not_checkable explicitly.",
    )
    parser.add_argument("--output", help="Write the artifact JSON here instead of stdout.")


def _load_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"validate-spec-artifact: unreadable input {path!r}: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(2) from None
    if not isinstance(data, dict):
        print(f"validate-spec-artifact: {path!r} is not a JSON object", file=sys.stderr)
        raise SystemExit(2)
    return data


def _load_extraction_atoms(path: str) -> tuple[list[dict], str | None]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return [], f"extraction fixture unreadable: {type(exc).__name__}"
    if isinstance(data, dict):
        data = data.get("atoms") or data.get("forge_task_spec", {}).get("atoms")
    if not isinstance(data, list):
        return [], "extraction fixture has no atoms list"
    atoms = []
    for entry in data:
        if isinstance(entry, dict):
            atoms.append(entry)
    return atoms, None


def main(args: argparse.Namespace) -> None:
    if not args.spec_file and not args.extraction_json:
        print("validate-spec-artifact: --spec-file or --extraction-json is required", file=sys.stderr)
        raise SystemExit(2)
    if args.spec_file and args.extraction_json:
        print("validate-spec-artifact: --spec-file and --extraction-json are mutually exclusive", file=sys.stderr)
        raise SystemExit(2)

    if args.spec_file:
        artifact = validate_mm_spec(
            args.spec_file,
            mumei_bin=args.mumei_bin,
            solver=args.solver,
            traceability=_load_json(args.traceability_json) if args.traceability_json else None,
        )
    else:
        atoms, error = _load_extraction_atoms(args.extraction_json)
        if error is not None:
            print(f"validate-spec-artifact: {error}", file=sys.stderr)
            raise SystemExit(2)
        artifact = validate_extracted_atoms(
            atoms,
            extraction_provenance=args.extraction_provenance,
            source_description=str(args.extraction_json),
            traceability=_load_json(args.traceability_json) if args.traceability_json else None,
        )

    if artifact.get("schema") != SCHEMA:  # pragma: no cover - assembly invariant
        raise SystemExit(2)
    text = json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    else:
        print(text)
    # Invalid specifications surface in the artifact; the process exits 1 so
    # CI can gate on spec validity without parsing. Operational input errors
    # exit 2 above. unknown/not_checkable do not fail: they are missing
    # evidence, not evidence against the specification.
    worst = 0
    for atom in artifact.get("atoms", []):
        if atom.get("status") == "invalid":
            worst = 1
    raise SystemExit(worst)

"""Report-only CLI for the contract fidelity artifact (mumei-agent#1491)."""
from __future__ import annotations

import argparse
import json
import sys

from agent.contract_fidelity import assess_contracts


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--contracts-json", required=True, help="Contract fixture: list of {name, provenance, atoms}.")
    parser.add_argument("--spec-validation-json", help="mumei-agent.spec-validation/v1 artifact (optional — absence is explicit not_established).")
    parser.add_argument("--traceability-json", help="mumei-agent.requirement-traceability/v1 artifact (optional).")
    parser.add_argument("--mutations-json", help="Mutation evidence list (optional).")
    parser.add_argument("--output", help="Write artifact JSON here instead of stdout.")


def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError, ValueError):
        print(f"validate-contract-fidelity: unreadable input {path!r}", file=sys.stderr)
        raise SystemExit(2) from None


def main(args: argparse.Namespace) -> None:
    contracts = _load_json(args.contracts_json)
    if not isinstance(contracts, list):
        print("validate-contract-fidelity: contracts fixture must be a list", file=sys.stderr)
        raise SystemExit(2)
    artifact = assess_contracts(
        contracts,
        spec_validation=_load_json(args.spec_validation_json) if args.spec_validation_json else None,
        traceability=_load_json(args.traceability_json) if args.traceability_json else None,
        mutations=_load_json(args.mutations_json) if args.mutations_json else None,
    )
    text = json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    else:
        print(text)
    # report-only: findings never fail the process in this slice; input
    # errors exit 2 above. contradicted/unsupported are evidence surfaced in
    # the artifact for consumers, not a process gate.
    raise SystemExit(0)

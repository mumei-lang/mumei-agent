"""Consumer CLI for audit evidence trust-tier validation."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent.audit_tier_validation import validate_audit_payload


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(
        description=(
            "Validate internal consistency of evidence-tier metadata in a "
            "mumei audit JSON artifact. Validation never establishes defect truth or approval."
        )
    )
    parser.add_argument("--input", required=True, metavar="PATH", help="Audit JSON artifact to validate.")
    parser.add_argument(
        "--format",
        choices=["json", "human"],
        default="json",
        help="Validation output format (default: json).",
    )
    return parser


def main(args: argparse.Namespace) -> int:
    path = Path(args.input)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"validate-audit-tiers: input error ({type(exc).__name__})", file=sys.stderr)
        return 2
    verdict = validate_audit_payload(payload)
    if verdict["status"] == "input_shape_error":
        print(f"validate-audit-tiers: input shape error: {verdict['problems'][0]}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(verdict, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"status: {verdict['status']}")
        print(f"reports: {verdict['report_count']}")
        for problem in verdict["problems"]:
            print(f"problem: {problem}")
    return 0 if verdict["status"] == "validated" else 1

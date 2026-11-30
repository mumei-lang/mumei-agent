#!/usr/bin/env python3
"""Independent consumer-side execution-chain verifier, bundled with the audit action.

Canonical implementation lives in mumei-demo (scripts/check_execution_chain.py);
this copy is the packaged distribution so consumers can fetch it at the
action-reported evidence_verifier_ref, keeping the checker revision in lockstep
with the action revision. It never invokes mumei: chain math is reimplemented
in stdlib Python, which is what makes it independent verification rather than
producer self-testimony. Format skew is detectable, not silent: entries carry
schema mumei.execution-log-entry/v1. Keep this file byte-identical with the
mumei-demo original except for this docstring.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

SCHEMA = "mumei.execution-log-entry/v1"
REQUIRED_KEYS = {"schema", "prev_chain_digest", "input_digest", "verdict_digest",
                 "verifier_build", "declared_at", "chain_digest"}
GENESIS = "genesis"


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _canonical_array(values: list) -> bytes:
    """Compact JSON array serialization matching serde_json::to_vec byte-for-byte.

    serde_json emits the most compact form: no whitespace, non-ASCII as raw
    UTF-8.  Python's json.dumps matches with these exact separators and
    ensure_ascii=False.
    """
    return json.dumps(values, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def entry_digest(entry: dict) -> str:
    """The chain digest an honest producer computes for this entry."""
    payload = _canonical_array([
        entry["schema"],
        entry["prev_chain_digest"],
        entry["input_digest"],
        entry["verdict_digest"],
        entry["verifier_build"],
        entry["declared_at"],
    ])
    return hashlib.sha256(payload).hexdigest()


def verify_chain(records: list[dict]) -> tuple[str | None, list[str]]:
    """Recompute every entry digest and the linkage.  Returns (head digest or None, problems)."""
    problems: list[str] = []
    expected_prev = GENESIS
    head: str | None = None
    for index, record in enumerate(records):
        label = f"record {index}"
        keys = set(record)
        if keys != REQUIRED_KEYS:
            problems.append(f"{label}: keys must be exactly {sorted(REQUIRED_KEYS)}, got {sorted(keys)}")
            continue
        if record["schema"] != SCHEMA:
            problems.append(f"{label}: schema must be {SCHEMA}, got {record['schema']!r}")
        if record["prev_chain_digest"] != expected_prev:
            problems.append(f"{label}: prev_chain_digest does not match the running chain (removal, insertion or reordering)")
        for field in ("input_digest", "verdict_digest", "chain_digest"):
            if not _valid_digest(record[field]):
                problems.append(f"{label}: {field} is not a lowercase sha256 hex digest")
        if index > 0 and not _valid_digest(record["prev_chain_digest"]):
            problems.append(f"{label}: prev_chain_digest is not a lowercase sha256 hex digest")
        if not isinstance(record["verifier_build"], str) or not record["verifier_build"]:
            problems.append(f"{label}: verifier_build must be a non-empty string")
        if not isinstance(record["declared_at"], str) or not record["declared_at"]:
            problems.append(f"{label}: declared_at must be a non-empty string (declared, not witnessed)")
        # Recompute regardless of field-level problems where possible, so one
        # malformed record does not mask later linkage problems.
        try:
            recomputed = entry_digest(record)
        except (TypeError, KeyError):
            expected_prev = record.get("chain_digest", expected_prev) if isinstance(record.get("chain_digest"), str) else expected_prev
            continue
        if _valid_digest(record["chain_digest"]) and recomputed != record["chain_digest"]:
            problems.append(f"{label}: chain_digest does not match the recomputed payload digest (tampered fields)")
        expected_prev = record["chain_digest"] if isinstance(record["chain_digest"], str) else expected_prev
        head = record["chain_digest"] if isinstance(record["chain_digest"], str) else head
    if not records:
        problems.append("the chain is empty")
        return None, problems
    return (head if not problems else None), problems


def load_chain(path: Path) -> tuple[list[dict], list[str]]:
    records, problems = [], []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"line {lineno}: not valid JSON")
            continue
        if not isinstance(record, dict):
            problems.append(f"line {lineno}: each line must be a JSON object")
            continue
        records.append(record)
    return records, problems


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("chain", type=Path, help="execution chain log (JSONL)")
    parser.add_argument("--expect-head", help="head chain digest the distribution claims; verified against the recomputed fold")
    parser.add_argument("--input", type=Path, action="append", default=[],
                        help="input source file whose sha256 must appear as some entry's input_digest (repeatable)")
    parser.add_argument("--json", action="store_true", help="machine-readable verdict")
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)

    if not args.chain.is_file():
        print(f"error: {args.chain} not found", file=sys.stderr)
        return 2
    records, problems = load_chain(args.chain)
    digest, fold_problems = verify_chain(records)
    problems.extend(fold_problems)
    if digest and args.expect_head and digest != args.expect_head:
        problems.append(f"head chain digest {digest} does not match the claimed {args.expect_head}")

    input_digests = {r.get("input_digest") for r in records}
    for input_path in args.input:
        if not input_path.is_file():
            problems.append(f"--input {input_path} not found")
            continue
        actual = hashlib.sha256(input_path.read_bytes()).hexdigest()
        if actual not in input_digests:
            problems.append(f"{input_path}: no chain entry carries this input's digest — the execution is not in this log")

    verdict = {"chain_head": digest, "records": len(records), "consistent": not problems, "problems": problems,
               "witnessed": False,
               "reading": "internally consistent history; ordering only, not witnessed time, not forgery-proof"}
    if args.json:
        print(json.dumps(verdict, indent=2))
    elif problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
    else:
        print(f"chain consistent: {len(records)} record(s), head {digest} (witnessless — ordering only)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

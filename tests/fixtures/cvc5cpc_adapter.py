#!/usr/bin/env python3
"""cvc5 CPC proof artifact pilot adapter fixture.

This adapter is a feasibility fixture, not an adopted proof backend. It
extracts the strict embedded SMT-LIB block from the declared source stdin,
feeds exactly those bytes to cvc5 with fixed proof-production arguments,
writes cvc5's complete stdout to the host artifact fd, and emits one
bounded verification-evidence record on stdout only when cvc5 exits zero
with the expected CPC stdout envelope. Semantic correspondence stays
``assumed``; nothing here validates the `.mm` meaning of the embedded
block.

    argv: cvc5cpc_adapter.py <path-to-cvc5> <artifact-fd>

The artifact fd is appended by the `fd-append-argv/v1` host transport.
"""

import hashlib
import json
import os
import re
import subprocess
import sys

from agent.external_artifact_recheck import (
    _extract_marked_input,
    _proof_envelope,
    validate_input_contract,
)

BEGIN = "// external-smtlib2-begin"
END = "// external-smtlib2-end"
WITNESS_TYPE = "cvc5.cpc-proof/v1"
ADAPTER_ID = "cvc5cpc"
FIXED_CVC5_ARGS = (
    "--produce-proofs",
    "--no-proof-allow-trust",
    "--dump-proofs",
    "--proof-format-mode=cpc",
    "--proof-print-reference",
)

_CONFIGURATION = {
    "cvc5_argv": list(FIXED_CVC5_ARGS),
    "input_extraction": {
        "kind": "line-delimited-smtlib2-block/v1",
        "begin_marker": BEGIN,
        "end_marker": END,
    },
}
_CONFIGURATION_FINGERPRINT = hashlib.sha256(
    json.dumps(
        _CONFIGURATION, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
).hexdigest()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_all(fd: int, data: bytes) -> bool:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        try:
            offset += os.write(fd, view[offset:])
        except (BrokenPipeError, OSError, ValueError):
            return False
    return True


_VERSION_OUTPUT = re.compile(rb"^cvc5 ([A-Za-z0-9][A-Za-z0-9.+_-]{0,63})(?:\s|$)")


def _cvc5_version(cvc5: str) -> str | None:
    try:
        completed = subprocess.run(
            [cvc5, "--version"], capture_output=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or completed.stderr:
        return None
    first_line = completed.stdout.splitlines()[0] if completed.stdout else b""
    match = _VERSION_OUTPUT.match(first_line)
    if match is None:
        return None
    return match.group(1).decode("ascii")


def _evidence(source: bytes, problem: bytes, artifact: bytes, tool_version: str) -> bytes:
    record = {
        "schema_version": "mumei.verification-evidence/v1",
        "subject": {
            "id": "declared-source",
            "kind": "foreign_source",
            "sha256": _sha256(source),
        },
        "specification": {
            "id": "embedded-smtlib2-block",
            "sha256": _sha256(problem),
        },
        "obligation_id": "embedded_smtlib2_unsat",
        "semantics": {
            "profile": "cvc5cpc.pilot-qf-lia/v1",
            "integer_model": "mathematical_integer",
            "target_triple": None,
        },
        "method": "deductive_proof",
        "execution": "completed",
        "result": "established",
        "scope": {"kind": "unbounded", "bounds": []},
        "correspondence": {
            "relation": "exact_model",
            "status": "assumed",
            "notes": ["embedded_solver_input_semantics_not_validated"],
        },
        "assumptions": ["producer_output_is_self_reported_dispatch_observation"],
        "exclusions": [],
        "provenance": {
            "adapter": {
                "id": ADAPTER_ID,
                "version": "0.1.0",
                "protocol_version": "1",
            },
            "tool": {"name": "cvc5", "version": tool_version},
            "configuration_fingerprint": _CONFIGURATION_FINGERPRINT,
        },
        "artifact_paths": [],
        "external_witnesses": [
            {
                "witness_type": WITNESS_TYPE,
                "statement_digest": _sha256(artifact),
            }
        ],
    }
    return (
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        return 64
    cvc5 = argv[1]
    try:
        artifact_fd = int(argv[2])
    except ValueError:
        return 64
    source = sys.stdin.buffer.read()
    try:
        problem = _extract_marked_input(
            source, BEGIN.encode("utf-8"), END.encode("utf-8")
        )
    except ValueError:
        return 65
    if not validate_input_contract(problem):
        return 65
    tool_version = _cvc5_version(cvc5)
    if tool_version is None:
        return 69
    try:
        completed = subprocess.run(
            [cvc5, *FIXED_CVC5_ARGS],
            input=problem,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 69
    artifact = completed.stdout
    if completed.stderr:
        sys.stderr.buffer.write(completed.stderr)
    if not _write_all(artifact_fd, artifact):
        return 70
    if completed.returncode != 0 or _proof_envelope(artifact) is None:
        return 65
    sys.stdout.buffer.write(_evidence(source, problem, artifact, tool_version))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

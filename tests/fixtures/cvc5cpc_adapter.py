#!/usr/bin/env python3
"""cvc5 CPC proof artifact pilot solver adapter fixture.

This adapter is a feasibility fixture, not an adopted proof backend. It
receives the canonical solver input bytes on stdin, feeds exactly those
bytes to cvc5 with fixed proof-production arguments, writes cvc5's complete
stdout to the host artifact fd and, only when cvc5 exits zero with the
expected CPC stdout envelope, reports the cvc5 version on stdout. It emits no
Evidence: `cvc5cpc_two_stage.py` assembles that after semantic
correspondence validation.

    argv: cvc5cpc_adapter.py <path-to-cvc5> <artifact-fd>

The artifact fd is appended by the `fd-append-argv/v1` host transport.
"""

import json
import os
import re
import subprocess
import sys

from agent.external_artifact_recheck import _proof_envelope, validate_input_contract

ADAPTER_ID = "cvc5cpc"
ADAPTER_VERSION = "0.2.0"
FIXED_CVC5_ARGS = (
    "--produce-proofs",
    "--no-proof-allow-trust",
    "--dump-proofs",
    "--proof-format-mode=cpc",
    "--proof-print-reference",
)


def _write_all(fd: int, data: bytes) -> bool:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        try:
            offset += os.write(fd, view[offset:])
        except (BrokenPipeError, OSError, ValueError):
            return False
    return True


_VERSION_OUTPUT = re.compile(rb"^cvc5 (?:version )?([0-9][A-Za-z0-9.+_-]{0,63})(?:\s|$)")


def _cvc5_version(cvc5: str) -> str | None:
    try:
        completed = subprocess.run(
            [cvc5, "--version"], capture_output=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or completed.stderr:
        return None
    lines = completed.stdout.splitlines()
    match = _VERSION_OUTPUT.match(lines[0].removeprefix(b"This is ") if lines else b"")
    if match is None:
        return None
    return match.group(1).decode("ascii")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        return 64
    cvc5 = argv[1]
    try:
        artifact_fd = int(argv[2])
    except ValueError:
        return 64
    problem = sys.stdin.buffer.read()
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
    sys.stdout.write(json.dumps({"tool_version": tool_version}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

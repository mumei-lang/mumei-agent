#!/usr/bin/env python3
"""Z3-CLI pilot adapter for the verify-schedule E2E lane.

Execution-boundary pilot only (docs/EXTERNAL_VERIFIER_PILOT.md): this
wrapper is the thinnest honest adapter that lets the schedule lane
drive a real external solver process end-to-end. It does NOT claim any
semantic correspondence between mumei source and the solver input —
the manifest's correspondence_status stays "assumed" and nothing here
is promotable to Evidence.

Behavior: reads the declared source bytes on stdin (the host's only
supported stdin feed), extracts the embedded smtlib2 block delimited
by pilot marker lines, feeds exactly those bytes to the real z3 binary
as a child process, and forwards z3's stdout verbatim so the declared
verdict markers match real solver output rather than a stub self-report.

    argv: z3cli_adapter.py <path-to-z3-binary>

The embedded block format inside the (valid) mumei source file:

    // z3cli-pilot-smtlib2-begin
    (assert false)
    (check-sat)
    // z3cli-pilot-smtlib2-end

Bytes outside the markers never reach the solver. If no complete block
is present the adapter exits 65 (data error) without spawning z3 — the
input contract violation must stay visible, never silently vacuous.
"""

import subprocess
import sys

BEGIN = b"// z3cli-pilot-smtlib2-begin\n"
END = b"// z3cli-pilot-smtlib2-end"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        return 64
    z3 = argv[1]
    source = sys.stdin.buffer.read()
    start = source.find(BEGIN)
    if start < 0:
        return 65
    start += len(BEGIN)
    end = source.find(END, start)
    if end < 0:
        return 65
    problem = source[start:end]
    if not problem.strip():
        return 65
    out = subprocess.run(
        [z3, "-in"],
        input=problem,
        capture_output=True,
        timeout=30,
    )
    sys.stdout.write(out.stdout.decode("utf-8", "replace"))
    sys.stdout.flush()
    if out.stderr:
        sys.stderr.write(out.stderr.decode("utf-8", "replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

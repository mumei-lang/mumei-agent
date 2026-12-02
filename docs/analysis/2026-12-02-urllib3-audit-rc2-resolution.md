# urllib3 audit rc=2 investigation — resolution (2026-12-02)

## Question

Earlier measurements recorded a urllib3 directory audit exiting rc=2.
Was this a contract bug in the audit pipeline (per-file extraction
breakage), or an environment artifact?

## Method

Re-ran the audit at current revisions (urllib3 HEAD, current mumei-agent
and mumei binary) in two configurations:

1. mumei binary on PATH
2. mumei binary absent (neither PATH nor MUMEI_BIN)

## Findings

- **The rc=2 does not reproduce with the binary present**: a clean audit
  of urllib3 sources completes rc=0. The original oddity was preflight
  absence — the mumei binary was not resolvable in that environment —
  not a contract bug.
- **The UX made that truth invisible**: with the binary missing, the
  audit printed only `audit: operational error (FileNotFoundError)` —
  type only, no detail — because the output contract keeps third-party
  exception text out of stderr. Across a directory audit this reads as
  per-file extraction breakage. The consumer cannot tell "verification
  never ran at all" from "these files failed to parse".

## Resolution

PR #1474 routes every mumei spawn through one choke point that rewrites
FileNotFoundError into `MumeiBinaryNotFoundError` with an actionable
message (install mumei / point MUMEI_BIN at the binary). The dedicated
subclass is the precision mechanism: the top-level dispatch prints that
message in full while generic FileNotFoundError stays type-only, because
raw errno text can carry machine-local paths which the output contract
redacts (the existing redaction pin in test_audit_sarif.py is preserved).

## Standing note

Exit code 2 with the actionable missing-binary line is correct
fail-closed behavior: verification never ran, so the audit must not
pass. Consumers should treat the message as an environment fix
instruction, not a finding.

"""Epistemically typed verifier provenance (#1598).

Shared resolution logic for replacement escape and witness evidence. The
trust-boundary decision, in one paragraph: binary presence, resolved path,
and binary sha256 are *established* facts — the bytes were read and hashed
here. A source commit derived from the binary's path layout
(``binary.parent.parent.parent`` plus ``git rev-parse``) is *inferred*:
a copied binary inside a repository-shaped directory produces exactly the
same shape, so the value is a convenience heuristic for reproduction,
never a verified trust root. Consumers must not treat it as evidence that
the binary was built from that commit. When the layout yields nothing, the
honest value is ``not_established`` — never zero, never fabricated, never
upgraded.

Schema (machine-readable, nested so consumers cannot over-read):

    "verifier_provenance": {
      "epistemic_typing": "mumei-agent.verifier-provenance/v2",
      "established": {
        "mumei_bin_present": bool,
        "mumei_bin_sha256": "<64-hex>" | "not_established — …",
        "mumei_bin_resolved_path": "<path>" | "not_established — …"
      },
      "inferred": {
        "mumei_source_commit": "<40-hex>" | "not_established — …",
        "mumei_source_commit_basis": "inferred_from_binary_path_layout" | "not_established",
        "inference_ceiling": "<exact pinned text>"
      }
    }
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

TYPING_SCHEMA = "mumei-agent.verifier-provenance/v2"

INFERENCE_BASIS = "inferred_from_binary_path_layout"

INFERENCE_CEILING = (
    "path-layout-derived inference: the commit was read from a git repository found by "
    "walking up from the binary's location — a copied binary inside a repository-shaped "
    "directory produces the same shape, so this value is a reproduction convenience only "
    "and never a verified trust root, never evidence the binary was built from this commit"
)

ESTABLISHED_KEYS = frozenset({"mumei_bin_present", "mumei_bin_sha256", "mumei_bin_resolved_path"})
INFERRED_KEYS = frozenset({"mumei_source_commit", "mumei_source_commit_basis", "inference_ceiling"})

# labels that would imply stronger provenance than path-layout inference can
# ever establish — any of these in the inferred block is structural failure
UPGRADED_LABEL_TOKENS = ("verified", "trust_root", "trusted", "attested", "verified_source", "build_provenance")


def resolve_verifier_provenance(mumei_bin: str | None) -> dict:
    """Resolve verifier provenance with epistemic typing. Never fabricates;
    absent components are honest ``not_established``."""
    established: dict = {
        "mumei_bin_present": False,
        "mumei_bin_sha256": "not_established — no verifier binary",
        "mumei_bin_resolved_path": "not_established — no verifier binary",
    }
    inferred: dict = {
        "mumei_source_commit": "not_established — no verifier binary",
        "mumei_source_commit_basis": "not_established",
        "inference_ceiling": INFERENCE_CEILING,
    }
    if mumei_bin:
        try:
            binary = Path(mumei_bin)
            data = binary.read_bytes()
        except (OSError, PermissionError):
            established["mumei_bin_sha256"] = "not_established — binary unreadable"
            established["mumei_bin_resolved_path"] = "not_established — binary unreadable"
            inferred["mumei_source_commit"] = "not_established — binary unreadable"
        else:
            established["mumei_bin_present"] = True
            established["mumei_bin_sha256"] = hashlib.sha256(data).hexdigest()
            try:
                established["mumei_bin_resolved_path"] = str(binary.resolve())
            except OSError:
                established["mumei_bin_resolved_path"] = str(binary)
            # inferred tier: convenience heuristic, honestly labeled — a copied
            # binary in a repository-shaped directory yields the same shape
            try:
                result = subprocess.run(
                    ["git", "-C", str(binary.parent.parent.parent), "rev-parse", "HEAD"],
                    capture_output=True, text=True, timeout=10,
                )
                commit = result.stdout.strip()
                if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", commit):
                    inferred["mumei_source_commit"] = commit
                    inferred["mumei_source_commit_basis"] = INFERENCE_BASIS
                else:
                    inferred["mumei_source_commit"] = "not_established — source repo not resolvable from binary path"
            except (OSError, subprocess.TimeoutExpired):
                inferred["mumei_source_commit"] = "not_established — source repo not resolvable from binary path"
    return {
        "epistemic_typing": TYPING_SCHEMA,
        "established": established,
        "inferred": inferred,
    }


def validate_verifier_provenance(prov: object) -> list[str]:
    """Fail-closed validation of the epistemically typed provenance block.

    Rejects missing structure, non-bool presence, commit claims without the
    inference basis, and any label implying stronger provenance than recorded
    (upgraded provenance is structural failure, never a softer warning)."""
    problems: list[str] = []
    if not isinstance(prov, dict):
        return ["verifier_provenance missing or not an object — reproduction impossible"]
    if prov.get("epistemic_typing") != TYPING_SCHEMA:
        problems.append(f"epistemic_typing must be exactly {TYPING_SCHEMA} — flat/untyped provenance is ambiguous and rejected")
    established = prov.get("established")
    if not isinstance(established, dict):
        problems.append("established block missing — strong facts must be structurally separated from inference")
    else:
        missing = ESTABLISHED_KEYS - established.keys()
        if missing:
            problems.append(f"established block missing keys: {sorted(missing)}")
        if not isinstance(established.get("mumei_bin_present"), bool):
            problems.append("established.mumei_bin_present not a strict bool")
        sha = established.get("mumei_bin_sha256")
        if isinstance(sha, str) and not sha.startswith("not_established") and not (
            len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)
        ):
            problems.append("established.mumei_bin_sha256 must be lowercase 64-hex or honest not_established")
    inferred = prov.get("inferred")
    if not isinstance(inferred, dict):
        problems.append("inferred block missing — source metadata must never sit in the established tier")
    else:
        missing = INFERRED_KEYS - inferred.keys()
        if missing:
            problems.append(f"inferred block missing keys: {sorted(missing)}")
        if inferred.get("inference_ceiling") != INFERENCE_CEILING:
            problems.append("inference_ceiling must be the exact pinned text — a weakened ceiling is structural failure")
        basis = inferred.get("mumei_source_commit_basis")
        commit = inferred.get("mumei_source_commit")
        if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit or ""):
            if basis != INFERENCE_BASIS:
                problems.append(
                    "a concrete source commit without the exact inferred basis label reads as a verified "
                    "trust root — upgraded provenance is structural failure"
                )
        blob = str(inferred.get("mumei_source_commit_basis", "")) + str(inferred.get("inference_ceiling", ""))
        # the pinned ceiling itself says "never a verified trust root" — scan only
        # the basis label and any extra keys, not the pinned text
        extra = {k: v for k, v in inferred.items() if k not in INFERRED_KEYS}
        scan = json_blob = str(basis) + str(extra)
        for token in UPGRADED_LABEL_TOKENS:
            if token in scan:
                problems.append(f"upgraded provenance label token {token!r} in inferred block — inference is never a trust root")
                break
    return problems

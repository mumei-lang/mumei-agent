"""Core trust gate and independent inventory cross-check for repair candidates."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_INVENTORY_SCHEMA = "mumei.trust-inventory/v1"
_GATE_SCHEMA = "mumei.trust-gate/v1"
_SOURCE_TOKENS = re.compile(r'//[^\n]*|"(?:\\.|[^"\\])*"|\w+|[^\s]')


def _source_tokens(source: str) -> list[re.Match[str]]:
    return [
        token for token in _SOURCE_TOKENS.finditer(source)
        if not token.group().startswith("//")
    ]


def _generic_declarations(path: str | Path) -> set[str]:
    tokens = [token.group() for token in _source_tokens(Path(path).read_text(encoding="utf-8"))]
    return {
        name for keyword, name, marker in zip(tokens, tokens[1:], tokens[2:])
        if keyword == "atom" and marker == "<" and name.isidentifier()
    }


def without_approved_trust(source: str, kinds: set[str]) -> str:
    """Remove trust syntax, not contract expressions, for Core's second erosion check."""
    tokens = _source_tokens(source)
    chunks = list(source)
    for i, token in enumerate(tokens[:-1]):
        following = i + 1
        if "trusted_atom" in kinds and token.group() == "trusted":
            while following < len(tokens) and tokens[following].group() in {"async", "unverified", "trusted"}:
                following += 1
            if following < len(tokens) and tokens[following].group() == "atom":
                chunks[token.start():token.end()] = " " * len(token.group())
        if "assumed_clause" in kinds and token.group() in {"requires", "ensures"}:
            mode = tokens[following]
            if mode.group() in {"assume", "check"}:
                chunks[mode.start():mode.end()] = " " * len(mode.group())
    return "".join(chunks)


def _boundary(entry: dict) -> tuple[str, str, str, str | None]:
    module, kind, atom = (entry[key] for key in ("module", "kind", "atom"))
    detail = entry.get("detail")
    if not all(isinstance(value, str) for value in (module, kind, atom)):
        raise ValueError("Invalid trust boundary")
    if detail is not None and not isinstance(detail, str):
        raise ValueError("Invalid trust boundary detail")
    module = re.sub(r"^(?:\./+)+", "", module) or module
    return module, kind, atom, detail


def _inventory(report: dict) -> tuple[dict, set, set]:
    inventory = report["trust_inventory"]
    if inventory["schema"] != _INVENTORY_SCHEMA:
        raise ValueError("Unsupported trust inventory")
    entries = inventory["entries"]
    claims = report["claims"]
    if not isinstance(entries, list) or not isinstance(claims, list):
        raise ValueError("Malformed Claim Book")
    atoms = {claim["atom"] for claim in claims}
    if not all(isinstance(atom, str) for atom in atoms):
        raise ValueError("Invalid Claim Book atom")
    return inventory, {_boundary(entry) for entry in entries}, atoms


class TrustEditCheck:
    def __init__(self, client: Any, source_file: str | Path, work: Path) -> None:
        self.work = work
        self.baseline = work / "review-baseline.json"
        self.approvals: Path | None = None
        self.snapshot: tuple[set, set] | None = None
        self.generic_atoms: set[str] = set()
        try:
            result = client.claims(str(source_file), None, work / "original", trust_inventory=True)
            if result["returncode"] != 0:
                return
            inventory, boundaries, atoms = _inventory(result["report"])
            self.baseline.write_text(json.dumps(inventory), encoding="utf-8")
            approval_file = Path(source_file).with_suffix(".trust-approvals.json")
            if approval_file.is_symlink() or approval_file.exists():
                self.approvals = approval_file
            self.generic_atoms = _generic_declarations(source_file)
            self.snapshot = boundaries, atoms
        except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError):
            return

    def check(self, client: Any, source_file: str | Path) -> tuple[str | None, set[str]]:
        if self.snapshot is None:
            return "Core trust baseline is unavailable; repair not accepted", set()
        before, old_atoms = self.snapshot
        try:
            candidate_dir = self.work / "proposed"
            (candidate_dir / "claimbook.json").unlink(missing_ok=True)
            result = client.claims(
                str(source_file), None, candidate_dir,
                trust_baseline=self.baseline, trust_approvals=self.approvals,
            )
            report = result["report"]
            gate = report["trust_gate"]
            if gate["schema"] != _GATE_SCHEMA:
                raise ValueError("Unsupported trust gate")
            if result["returncode"] == 1 and gate["accepted"] is False:
                return "Core trust gate rejected new trust boundaries", set()
            if result["returncode"] != 0 or gate["accepted"] is not True:
                raise ValueError("Inconsistent trust gate result")
            _, after, new_atoms = _inventory(report)
            added = gate["added"]
            if not isinstance(added, list) or not all(item["approved"] is True for item in added):
                raise ValueError("Unapproved trust boundary")
            if added and self.approvals is None:
                raise ValueError("Trust gate accepted without an approval file")
            if {_boundary(item) for item in added} != after - before:
                raise ValueError("Trust gate additions disagree with inventories")
            removed = old_atoms - new_atoms
            new_generics = _generic_declarations(source_file)
            removed_instances = {
                atom for atom in removed
                if "<" in atom and atom.endswith(">") and atom.split("<", 1)[0] in new_generics
            }
            if removed - removed_instances or self.generic_atoms - new_generics - new_atoms:
                return "Repair deleted an existing atom or its specification", set()
        except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError):
            return "Core trust gate is unavailable or inconsistent; repair not accepted", set()
        return None, {item["kind"] for item in added}

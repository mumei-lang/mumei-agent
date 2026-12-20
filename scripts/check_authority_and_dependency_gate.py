#!/usr/bin/env python3
"""Mechanical gate for mumei-agent evidence authority and dependency allowlists (#2073).

Enforces three AST-checked invariants across `agent/`:
1. Verifier-boundary modules (`VERIFIER_BOUNDARY_MODULES`) must not import
   LLM/prompt/orchestrator/network modules (`VERIFIER_BOUNDARY_FORBIDDEN_IMPORTS`).
2. `agent/evidence_producer.py` must stay a pure declared-provenance comparator
   (no `subprocess` or `agent.core_evidence` imports).
3. Constructor/schema ownership allowlists:
   - `EvidenceAcceptancePermit(` and `EvidenceAcceptanceAuthority(` may only be
     instantiated in `agent/evidence_authority.py`.
   - `mumei.evidence-producer-identity/v1` descriptor literals may only appear
     in `agent/evidence_producer.py` and `agent/evidence_authority.py`.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Explicit allowlists (single source for Issue #2073; referenced by #2075/#2082)
# ---------------------------------------------------------------------------

VERIFIER_BOUNDARY_MODULES: frozenset[str] = frozenset(
    {
        "agent/evidence_authority.py",
        "agent/evidence_producer.py",
        "agent/core_evidence.py",
        "agent/evidence_check.py",
        "agent/evidence_check_route.py",
        "agent/evidence_check_attempt_acceptance.py",
        "agent/verify_recheck.py",
    }
)

VERIFIER_BOUNDARY_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "agent.llm_provider",
        "agent.llm_provenance",
        "agent.prompts",
        "agent.forge",
        "agent.forge_discovery",
        "agent.self_healing",
        "agent.self_healing_repair",
        "agent.self_correction",
        "agent.generate",
        "agent.proliferate",
        "agent.proliferate_healing",
        "agent.mcp_server",
        "agent.mcp_server_helpers",
        "agent.mcp_client",
        "openai",
        "anthropic",
        "httpx",
        "requests",
    }
)

PRODUCER_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "subprocess",
        "agent.core_evidence",
        "agent.attempt_runner",
    }
)

AUTHORITY_CONSTRUCTOR_OWNER_ALLOWLIST: frozenset[str] = frozenset(
    {
        "agent/evidence_authority.py",
    }
)

PRODUCER_DESCRIPTOR_SCHEMA_ALLOWLIST: frozenset[str] = frozenset(
    {
        "agent/evidence_producer.py",
        "agent/evidence_authority.py",
    }
)

PRODUCER_DESCRIPTOR_SCHEMA = "mumei.evidence-producer-identity/v1"


@dataclass(frozen=True)
class GateViolation:
    rule: str
    path: str
    line: int
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "rule": self.rule,
            "path": self.path,
            "line": self.line,
            "detail": self.detail,
        }


def _imported_targets(tree: ast.AST, rel_path: str) -> list[tuple[int, str]]:
    parts = Path(rel_path).with_suffix("").parts
    package_parts = parts[:-1]
    targets: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                base = package_parts[: max(0, len(package_parts) - (node.level - 1))]
                mod = ".".join((*base, *([mod] if mod else [])))
            if mod:
                targets.append((node.lineno, mod))
                for alias in node.names:
                    targets.append((node.lineno, f"{mod}.{alias.name}"))
    return targets


def _matches_forbidden(target: str, forbidden: frozenset[str]) -> str | None:
    for item in forbidden:
        if target == item or target.startswith(item + "."):
            return item
    return None


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def check_agent_directory(repo_root: Path) -> list[GateViolation]:
    violations: list[GateViolation] = []
    agent_dir = repo_root / "agent"
    if not agent_dir.is_dir():
        return [
            GateViolation(
                rule="agent_dir_missing",
                path="agent",
                line=1,
                detail="agent/ directory not found",
            )
        ]

    for py_file in sorted(agent_dir.rglob("*.py")):
        rel = py_file.relative_to(repo_root).as_posix()
        source = py_file.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as exc:
            violations.append(
                GateViolation(
                    rule="syntax_error",
                    path=rel,
                    line=exc.lineno or 1,
                    detail=f"failed to parse Python file: {exc.msg}",
                )
            )
            continue

        # 1. Verifier-boundary import allowlist
        if rel in VERIFIER_BOUNDARY_MODULES:
            for lineno, target in _imported_targets(tree, rel):
                hit = _matches_forbidden(target, VERIFIER_BOUNDARY_FORBIDDEN_IMPORTS)
                if hit is not None:
                    violations.append(
                        GateViolation(
                            rule="disallowed_verifier_boundary_import",
                            path=rel,
                            line=lineno,
                            detail=f"verifier-boundary module '{rel}' must not import '{hit}' (found '{target}')",
                        )
                    )

        # 2. Pure provenance comparator rule for evidence_producer.py
        if rel == "agent/evidence_producer.py":
            for lineno, target in _imported_targets(tree, rel):
                hit = _matches_forbidden(target, PRODUCER_FORBIDDEN_IMPORTS)
                if hit is not None:
                    violations.append(
                        GateViolation(
                            rule="disallowed_producer_import",
                            path=rel,
                            line=lineno,
                            detail=f"evidence_producer.py must not import '{hit}' (found '{target}')",
                        )
                    )

        # 3. Direct constructor ownership for EvidenceAcceptancePermit / EvidenceAcceptanceAuthority
        if rel not in AUTHORITY_CONSTRUCTOR_OWNER_ALLOWLIST:
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = _call_name(node)
                    if name in ("EvidenceAcceptancePermit", "EvidenceAcceptanceAuthority"):
                        violations.append(
                            GateViolation(
                                rule="unauthorized_authority_construction",
                                path=rel,
                                line=node.lineno,
                                detail=(
                                    f"direct construction of '{name}' is only allowed in "
                                    f"{sorted(AUTHORITY_CONSTRUCTOR_OWNER_ALLOWLIST)}; "
                                    "use EvidenceAcceptanceAuthority.for_policy(...)"
                                ),
                            )
                        )

        # 4. Producer descriptor schema ownership
        if rel not in PRODUCER_DESCRIPTOR_SCHEMA_ALLOWLIST:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value == PRODUCER_DESCRIPTOR_SCHEMA
                ):
                    violations.append(
                        GateViolation(
                            rule="unauthorized_producer_descriptor_schema",
                            path=rel,
                            line=node.lineno,
                            detail=(
                                f"schema '{PRODUCER_DESCRIPTOR_SCHEMA}' is owned by "
                                f"{sorted(PRODUCER_DESCRIPTOR_SCHEMA_ALLOWLIST)}"
                            ),
                        )
                    )

    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check mumei-agent evidence authority and dependency allowlists."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON summary.",
    )
    args = parser.parse_args(argv)
    violations = check_agent_directory(args.repo_root.resolve())

    if args.json:
        payload = {
            "status": "passed" if not violations else "failed",
            "violation_count": len(violations),
            "violations": [v.to_dict() for v in violations],
        }
        print(json.dumps(payload, indent=2))
    else:
        if not violations:
            print("agent-authority-and-dependency-gate: PASSED (0 violations)")
        else:
            print(
                f"agent-authority-and-dependency-gate: FAILED ({len(violations)} violation(s))",
                file=sys.stderr,
            )
            for v in violations:
                print(f"  - [{v.rule}] {v.path}:{v.line}: {v.detail}", file=sys.stderr)
    return 0 if not violations else 1


if __name__ == "__main__":
    raise SystemExit(main())

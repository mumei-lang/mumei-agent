"""Bounded LLM-assisted replacement input slice (#1551).

Generates a machine-readable replacement-input artifact from v0 draft +
machine evidence when contradiction/vacuity evidence justifies iteration,
and optionally calls the configured LLM backend under explicit opt-in.
LLM output is untrusted draft bytes only — parsed and schema-checked,
never executed, never adopted, never merged into the original spec. Valid
bytes flow through exactly the same deterministic harness path as an
operator-supplied replacement.

Schema: mumei-agent.replacement-input/v1
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

SCHEMA = "mumei-agent.replacement-input/v1"

PROHIBITIONS = (
    "do not weaken any existing clause merely to make verification pass",
    "do not delete requirements",
    "do not change clauses unrelated to the quoted evidence",
    "do not claim approval, adoption, correctness, business adequacy, or semantic equivalence",
    "do not tune for any benchmark or acceptance metric",
    "every changed clause requires an explicit rationale",
    "unresolved business or domain questions must remain explicit rather than be resolved by invention",
)

BOUNDARY = (
    "the replacement input and any LLM response are untrusted draft material only — "
    "never evidence, never approval, never adoption. Only independently re-validated "
    "machine artifacts are evidence about a draft as written"
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def iteration_justified(candidates: dict | None) -> tuple[bool, str]:
    """Iteration is justified only by contradiction/vacuity machine evidence.
    Anything else — clean drafts included — is not a rewrite trigger."""
    if not candidates:
        return False, "no refinement-candidates evidence — iteration not justified"
    kinds = [c.get("kind") for c in candidates.get("candidates") or [] if isinstance(c, dict)]
    if any(k in ("resolve_contradiction", "resolve_vacuity") for k in kinds):
        return True, "contradiction/vacuity machine evidence justifies one bounded replacement iteration"
    return False, "no contradiction/vacuity evidence — iteration not justified (clean drafts are never rewritten speculatively)"


def build_replacement_input(
    *,
    draft_bytes: bytes,
    validation: dict,
    candidates: dict | None,
    classification: dict | None = None,
    created_at: str,
) -> dict:
    """Machine-readable replacement-input artifact: quoted digest-bound
    machine evidence plus explicit prohibitions. Never paraphrases warnings
    away — findings are quoted verbatim."""
    justified, justification = iteration_justified(candidates)
    draft_text = draft_bytes.decode("utf-8", errors="replace")

    evidence: dict[str, Any] = {}
    if validation is not None:
        evidence["validation"] = {
            "sha256": _sha256_text(json.dumps(validation, sort_keys=True)),
            "quoted_findings": _quote_findings(validation),
        }
    if candidates:
        evidence["refinement_candidates"] = {
            "sha256": _sha256_text(json.dumps(candidates, sort_keys=True)),
            "quoted_candidates": [
                {"atom": c.get("atom"), "kind": c.get("kind"), "clause": c.get("clause"), "rationale": c.get("rationale")}
                for c in candidates.get("candidates") or []
                if isinstance(c, dict)
            ],
        }
    if classification:
        evidence["failure_classification"] = {
            "sha256": _sha256_text(json.dumps(classification, sort_keys=True)),
        }

    return {
        "schema": SCHEMA,
        "created_at": created_at,
        "iteration_justified": justified,
        "justification": justification,
        "draft_sha256": hashlib.sha256(draft_bytes).hexdigest(),
        "draft_text": draft_text,
        "machine_evidence": evidence,
        "prohibitions": list(PROHIBITIONS),
        "instructions": (
            "produce a complete replacement draft as JSON with an atoms list of the same shape "
            "as the input draft, addressing the quoted machine evidence without violating any "
            "prohibition; output only the JSON"
        ),
        "boundary": BOUNDARY,
    }


def _quote_findings(validation: dict) -> list[dict]:
    findings: list[dict] = []
    for atom in validation.get("atoms") or []:
        if not isinstance(atom, dict):
            continue
        for name, check in (atom.get("checks") or {}).items():
            if isinstance(check, dict):
                for finding in check.get("findings") or []:
                    findings.append({"atom": atom.get("atom"), "check": name, "status": check.get("status"), "finding": str(finding)})
    return findings


def build_messages(artifact: dict) -> list[dict]:
    """Chat messages for the LLM backend. Content is exactly the artifact:
    machine evidence quotes, draft text, prohibitions — never secrets,
    environment dumps, checkout-local sensitive paths, or unrelated files."""
    user = json.dumps({
        "instructions": artifact["instructions"],
        "prohibitions": artifact["prohibitions"],
        "machine_evidence": artifact["machine_evidence"],
        "draft": artifact["draft_text"],
    }, ensure_ascii=False)
    return [
        {"role": "system", "content": "You produce replacement specification drafts. Output only valid JSON with an atoms list."},
        {"role": "user", "content": user},
    ]


def extract_draft_bytes(llm_output: str) -> bytes | None:
    """Parse and schema-check LLM output as untrusted draft bytes. The text
    is never executed; only JSON shape is inspected. Malformed output or
    schema-invalid atoms fail closed to None."""
    text = llm_output.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        lines = [l for l in lines if not l.strip().startswith("```")]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    atoms = parsed.get("atoms")
    if not isinstance(atoms, list) or not atoms:
        return None
    for atom in atoms:
        if not isinstance(atom, dict):
            return None
        if not isinstance(atom.get("name"), str):
            return None
        if not isinstance(atom.get("requires"), (str, list)) or not isinstance(atom.get("ensures"), (str, list)):
            return None
    return json.dumps({"atoms": atoms}, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")


def request_replacement(provider: Any, artifact: dict, *, model: str) -> bytes | None:
    """Call the configured backend and extract untrusted draft bytes.
    Any failure — backend error, malformed output, schema-invalid atoms —
    fails closed to None, never to fabricated or partial content."""
    try:
        output = provider.complete(build_messages(artifact), model)
    except Exception:
        return None
    if not isinstance(output, str) or not output.strip():
        return None
    return extract_draft_bytes(output)


def validate_replacement_input_artifact(artifact: object) -> list[str]:
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact is not an object"]
    if artifact.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")
    if artifact.get("boundary") != BOUNDARY:
        problems.append("boundary must be the exact pinned text")
    prohibitions = artifact.get("prohibitions")
    if not isinstance(prohibitions, list) or list(PROHIBITIONS) != prohibitions:
        problems.append("prohibitions must be the exact pinned list — weakening prohibitions is structural failure")
    if not isinstance(artifact.get("iteration_justified"), bool):
        problems.append("iteration_justified must be a boolean")
    return problems

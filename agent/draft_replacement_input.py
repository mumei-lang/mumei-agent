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
from pathlib import Path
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
    "machine artifacts are evidence about a draft as written. When the LLM backend is "
    "called, the full artifact including the draft text is transmitted to the configured "
    "endpoint — no environment variables or credentials are intentionally included, but "
    "the draft text itself is sent, so never use this flow on secret-bearing drafts"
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


def _evidence_ref(path: Path, stable_name: str) -> dict:
    """Reference to a machine artifact by stable output-relative path and the
    sha256 of its exact bytes — the same binding vocabulary as the rest of
    the evidence chain."""
    return {
        "path": stable_name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def build_replacement_input(
    *,
    draft_bytes: bytes,
    validation: dict,
    candidates: dict | None,
    classification: dict | None = None,
    created_at: str,
    validation_path: Path | None = None,
    candidates_path: Path | None = None,
    classification_path: Path | None = None,
) -> dict:
    """Machine-readable replacement-input artifact. Machine evidence is
    digest-bound by stable output-relative path and exact-bytes sha256 of
    the real artifacts; the quoted findings/candidates are prompt
    auxiliaries only — the digest-bound references are the evidence."""
    justified, justification = iteration_justified(candidates)
    draft_text = draft_bytes.decode("utf-8", errors="replace")

    evidence: dict[str, Any] = {}
    if validation is not None:
        entry: dict[str, Any] = {}
        if validation_path is not None:
            entry["artifact_ref"] = _evidence_ref(validation_path, "spec-validation.json")
        entry["quoted_findings"] = _quote_findings(validation)
        entry["role"] = "quoted findings are a prompt auxiliary — the artifact_ref bytes digest is the evidence"
        evidence["validation"] = entry
    if candidates:
        entry = {}
        if candidates_path is not None:
            entry["artifact_ref"] = _evidence_ref(candidates_path, "spec-refinement-candidates.json")
        entry["quoted_candidates"] = [
            {"atom": c.get("atom"), "kind": c.get("kind"), "clause": c.get("clause"), "rationale": c.get("rationale")}
            for c in candidates.get("candidates") or []
            if isinstance(c, dict)
        ]
        entry["role"] = "quoted candidates are a prompt auxiliary — the artifact_ref bytes digest is the evidence"
        evidence["refinement_candidates"] = entry
    if classification:
        entry = {}
        if classification_path is not None:
            entry["artifact_ref"] = _evidence_ref(classification_path, "failure-classification.json")
        evidence["failure_classification"] = entry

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
    """Chat messages for the LLM backend. Content is exactly the full
    replacement-input artifact — machine evidence references and quotes,
    draft text, prohibitions, boundary. No environment variables or
    credentials are ever intentionally included, but the draft text itself
    is transmitted: do not use this on secret-bearing drafts."""
    user = json.dumps(artifact, ensure_ascii=False, sort_keys=True)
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


def request_replacement(provider: Any, artifact: dict, *, model: str) -> dict:
    """Call the configured backend and extract untrusted draft bytes.

    Returns a structured result — ``{"status": ..., "bytes": ...}`` — so the
    caller can record an honest machine-readable outcome instead of guessing:
    - ``bytes_obtained``: output parsed and shape-valid (still untrusted)
    - ``backend_failure``: the provider call itself raised or returned no text
    - ``malformed_or_schema_invalid_output``: text returned but unusable

    Failures never produce fabricated or partial bytes."""
    try:
        output = provider.complete(build_messages(artifact), model)
    except Exception as exc:
        return {"status": "backend_failure", "detail": type(exc).__name__, "bytes": None}
    if not isinstance(output, str) or not output.strip():
        return {"status": "backend_failure", "detail": "empty_response", "bytes": None}
    draft = extract_draft_bytes(output)
    if draft is None:
        return {"status": "malformed_or_schema_invalid_output", "bytes": None}
    return {"status": "bytes_obtained", "bytes": draft}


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
    draft_sha = artifact.get("draft_sha256")
    if not (isinstance(draft_sha, str) and len(draft_sha) == 64 and draft_sha == draft_sha.lower() and all(c in "0123456789abcdef" for c in draft_sha)):
        problems.append("draft_sha256 must be a lowercase 64-hex digest")
    evidence = artifact.get("machine_evidence")
    if isinstance(evidence, dict):
        for name, entry in evidence.items():
            if not isinstance(entry, dict):
                problems.append(f"machine_evidence.{name} must be an object")
                continue
            ref = entry.get("artifact_ref")
            if ref is None:
                continue  # absence is honest — never fabricated
            if not isinstance(ref, dict):
                problems.append(f"machine_evidence.{name}.artifact_ref must be an object")
                continue
            path = ref.get("path")
            if not isinstance(path, str) or not path:
                problems.append(f"machine_evidence.{name}.artifact_ref.path missing")
            elif path.startswith("/") or ".." in path.split("/") or "discover-spec-" in path or path.startswith("staging"):
                problems.append(f"machine_evidence.{name}.artifact_ref.path must be a stable relative output path — no absolute, staging, or traversal")
            sha = ref.get("sha256")
            if not (isinstance(sha, str) and len(sha) == 64 and sha == sha.lower() and all(c in "0123456789abcdef" for c in sha)):
                problems.append(f"machine_evidence.{name}.artifact_ref.sha256 must be a lowercase 64-hex digest")
    return problems

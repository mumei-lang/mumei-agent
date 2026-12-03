"""Specification-quality evidence assessment for additive audit reporting.

Assesses which specification-quality evidence layers are established,
weak, unsupported or not established for a given audit subject, reading
the versioned artifacts produced by the discovery/refinement pipeline
(#1477/#1493/#1497). The output schema is
``mumei-agent.spec-quality-evidence/v1``.

Consumer interpretation: this is report-only evidence about
specification process quality — it is not business/domain adequacy
evidence, it does not change verdicts, and it must never be read as a
proof claim. Absent evidence is explicit ``not_established``: missing
input must never look like success.

Tier semantics (deliberately conservative):

- ``requirement_traceability``
  - ``not_established``: artifact missing or failing validation
  - ``unsupported``: valid but zero ``formalized`` requirements — no
    clause linkage exists at all
  - ``weak``: formalized entries exist but none carry independent
    evidence paths — an LLM-produced contract linkage alone never rises
    above this tier without corroboration
  - ``established``: at least one formalized entry carries evidence
    paths referencing independent evidence
- ``spec_refinement_review``
  - ``not_established``: artifact missing or failing validation
  - ``weak``: valid but any ``weakening``/``dropped`` entry is not
    ``human_reviewed``, or no entry is human-reviewed at all — unreviewed
    refinement evidence never looks established
  - ``established``: valid, every weakening/dropped entry is
    human-reviewed with an actor, and at least one entry is reviewed
- ``spec_validation`` / ``contract_fidelity``: the pipeline does not yet
  emit these artifact types; they are always ``not_established`` in this
  slice with the reason recorded, so consumers see the gap explicitly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent.requirement_traceability import validate_artifact
from agent.spec_refinement_review import validate_refinement_artifact

SCHEMA_VERSION = "mumei-agent.spec-quality-evidence/v1"

LAYERS = ("requirement_traceability", "spec_refinement_review", "spec_validation", "contract_fidelity")


def _load(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"unreadable: {exc}"
    if not isinstance(data, dict):
        return None, "not a JSON object"
    return data, None


def assess_traceability(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {"status": "not_established", "reason": "artifact not supplied"}
    data, error = _load(path)
    if error:
        return {"status": "not_established", "reason": error}
    problems = validate_artifact(data)
    if problems:
        return {"status": "not_established", "reason": f"artifact invalid: {problems[0]}"}
    entries = data.get("requirements", [])
    formalized = [e for e in entries if e.get("status") == "formalized"]
    coverage = data.get("coverage", {})
    detail = {"total": coverage.get("total", len(entries)), "formalized": len(formalized)}
    if not formalized:
        return {"status": "unsupported", "reason": "no formalized requirements — no clause linkage established", **detail}
    corroborated = [e for e in formalized if e.get("evidence_paths")]
    detail["formalized_with_evidence"] = len(corroborated)
    if corroborated:
        return {"status": "established", "reason": "formalized requirements carry independent evidence paths", **detail}
    return {
        "status": "weak",
        "reason": "formalized linkage without independent evidence paths — LLM-produced contract linkage is not corroborated",
        **detail,
    }


def assess_refinement_review(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {"status": "not_established", "reason": "artifact not supplied"}
    data, error = _load(path)
    if error:
        return {"status": "not_established", "reason": error}
    problems = validate_refinement_artifact(data)
    if problems:
        return {"status": "not_established", "reason": f"artifact invalid: {problems[0]}"}
    entries = data.get("refinements", [])
    reviewed = [e for e in entries if isinstance(e.get("approval"), dict) and e["approval"].get("state") == "human_reviewed"]
    risky = [e for e in entries if e.get("weakening") or e.get("change_type") == "dropped"]
    unreviewed_risky = [e for e in risky if not (isinstance(e.get("approval"), dict) and e["approval"].get("state") == "human_reviewed")]
    detail = {"total": len(entries), "human_reviewed": len(reviewed), "weakening_or_dropped": len(risky)}
    if unreviewed_risky:
        return {
            "status": "weak",
            "reason": "weakening/dropped refinements without human review — unreviewed refinement evidence",
            **detail,
        }
    if not reviewed:
        return {"status": "weak", "reason": "no human-reviewed entries — review evidence exists but review has not happened", **detail}
    return {"status": "established", "reason": "weakening/dropped entries are human-reviewed", **detail}


def assess_spec_quality(evidence_dir: str | Path) -> dict[str, Any]:
    """Assess all layers from a directory of evidence artifacts.

    Looks for ``traceability.json`` and ``refinement-review.json`` — the
    names the discovery pipeline writes — inside the directory.
    """
    base = Path(evidence_dir)
    layers: dict[str, Any] = {
        "requirement_traceability": assess_traceability(base / "traceability.json"),
        "spec_refinement_review": assess_refinement_review(base / "refinement-review.json"),
    }
    for layer in ("spec_validation", "contract_fidelity"):
        layers[layer] = {"status": "not_established", "reason": "artifact type not yet produced by the pipeline"}
    worst_order = ("not_established", "unsupported", "weak", "established")
    statuses = [layer["status"] for layer in layers.values()]
    overall = "established"
    for status in worst_order:
        if status in statuses:
            overall = status
            break
    return {
        "schema": SCHEMA_VERSION,
        "evidence_dir": str(base),
        "layers": layers,
        "overall": overall,
        "interpretation": "specification process quality evidence — not business/domain adequacy evidence, not a proof claim",
    }

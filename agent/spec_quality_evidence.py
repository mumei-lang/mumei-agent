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


def assess_spec_validation(path: Path | None) -> dict[str, Any]:
    """Consume a ``mumei-agent.spec-validation/v1`` artifact.

    Tier mapping: invalid atoms are positive contradiction evidence
    (``contradicted``); warning/unknown atoms cap at ``weak``; all-valid
    atoms are ``established`` — internal consistency only, never adequacy,
    per the artifact's own trust boundary.
    """
    if path is None or not path.exists():
        return {"status": "not_established", "reason": "artifact not supplied"}
    data, error = _load(path)
    if error:
        return {"status": "not_established", "reason": error}
    if data.get("schema") != "mumei-agent.spec-validation/v1" or not isinstance(data.get("atoms"), list):
        return {"status": "not_established", "reason": "not a valid mumei-agent.spec-validation/v1 artifact"}
    atoms = data["atoms"]
    if not atoms:
        return {"status": "not_established", "reason": "artifact covers no atoms"}
    statuses = [atom.get("status", "unknown") for atom in atoms if isinstance(atom, dict)]
    detail = {"atoms": len(statuses)}
    if "invalid" in statuses:
        return {"status": "contradicted", "reason": "atoms contradictory per spec-validation solver evidence", **detail}
    if "warning" in statuses or "unknown" in statuses:
        return {"status": "weak", "reason": "atoms weak/vacuous or without positive solver evidence", **detail}
    if all(status == "valid" for status in statuses):
        return {"status": "established", "reason": "internal consistency established — not business/domain adequacy", **detail}
    return {"status": "weak", "reason": "atoms not positively validated", **detail}


def assess_contract_fidelity(path: Path | None) -> dict[str, Any]:
    """Consume a ``mumei-agent.contract-fidelity/v1`` artifact.

    The artifact's own vocabulary is mapped onto the layer tiers; its
    internal LLM cap is preserved — ``supported`` already requires
    deterministic extraction plus solver validation plus complete mutation
    evidence, so an LLM-produced contract alone can never read as
    established here.
    """
    if path is None or not path.exists():
        return {"status": "not_established", "reason": "artifact not supplied"}
    data, error = _load(path)
    if error:
        return {"status": "not_established", "reason": error}
    if data.get("schema") != "mumei-agent.contract-fidelity/v1" or not isinstance(data.get("summary"), dict):
        return {"status": "not_established", "reason": "not a valid mumei-agent.contract-fidelity/v1 artifact"}
    summary = data["summary"]
    total = summary.get("contracts", 0)
    detail = {"contracts": total, "summary": {k: v for k, v in summary.items() if k != "contracts"}}
    if not total:
        return {"status": "not_established", "reason": "artifact covers no contracts", **detail}
    if summary.get("contradicted"):
        return {"status": "contradicted", "reason": "contracts contradicted by sensitivity/coverage evidence", **detail}
    if summary.get("unsupported"):
        return {"status": "unsupported", "reason": "contracts unsupported by the evidence layers", **detail}
    if summary.get("weak") or summary.get("needs_review"):
        return {"status": "weak", "reason": "contracts weak or needing review — LLM-produced contracts cap here without independent evidence", **detail}
    return {"status": "established", "reason": "contracts supported — sensitivity evidence, not semantic equivalence", **detail}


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
    layers["spec_validation"] = assess_spec_validation(base / "spec-validation.json")
    layers["contract_fidelity"] = assess_contract_fidelity(base / "contract-fidelity.json")
    worst_order = ("contradicted", "not_established", "unsupported", "weak", "established")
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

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

from agent.failure_classification import validate_classification_artifact
from agent.draft_refinement_loop import validate_loop_report
from agent.requirement_traceability import validate_artifact
from agent.spec_refinement_review import validate_refinement_artifact

SCHEMA_VERSION = "mumei-agent.spec-quality-evidence/v1"

LAYERS = ("requirement_traceability", "spec_refinement_review", "spec_validation", "contract_fidelity", "failure_classification", "draft_refinement_loop")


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


def assess_draft_refinement_loop(path: Path | None) -> dict[str, Any]:
    """Consume a ``mumei-agent.draft-refinement-loop/v1`` loop report.

    Report-only reviewer-consumption integration (#1553): surfaces the
    terminal draft package exactly as emitted — terminal state and reason,
    iterations, draft versions, reviewer-burden dimensions — verbatim,
    never reinterpreted as acceptance, adoption, correctness, adequacy,
    intent fidelity, extraction fidelity, or semantic equivalence. Review
    evidence exists only through externally inspectable references: the
    layer binds itself to exact artifact bytes and re-verifies embedded
    input digest bindings against the referenced input files — a stale or
    unresolvable binding degrades the layer to ``not_established``.
    Version scoping is preserved exactly: v0 and v1 candidates/validation
    are reported under separate keys and never mixed. No gate, verdict, or
    exit-code semantics change.
    """
    import hashlib

    if path is None or not path.exists():
        return {"status": "not_established", "reason": "artifact not supplied"}
    data, error = _load(path)
    if error:
        return {"status": "not_established", "reason": error}
    problems = validate_loop_report(data)
    if problems:
        return {"status": "not_established", "reason": f"artifact invalid: {problems[0]}"}

    try:
        artifact_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return {"status": "not_established", "reason": "artifact unreadable for digest binding"}

    base = path.parent
    inputs = data.get("inputs") or {}
    bindings: dict[str, Any] = {}
    unresolvable: list[str] = []

    # Content-addressed draft bytes re-verification: the terminal package is
    # inspectable only when every draft version's bytes re-hash to its pin.
    draft_versions = data.get("draft_versions") or []
    draft_bindings: list[dict[str, Any]] = []
    for index, version in enumerate(draft_versions):
        if not isinstance(version, dict):
            continue
        vpath = version.get("path")
        vsha = version.get("sha256")
        entry: dict[str, Any] = {"version": version.get("version"), "path": vpath, "source": version.get("source")}
        if not isinstance(vpath, str) or not isinstance(vsha, str):
            unresolvable.append(f"draft_versions[{index}]: binding shape incomplete")
            entry["verified"] = False
            draft_bindings.append(entry)
            continue
        # consumption-side fail-closed: never read outside the evidence dir,
        # even if a malformed or malicious report slipped past production
        if vpath.startswith("/") or ".." in vpath.split("/") or "discover-spec-" in vpath:
            unresolvable.append(f"draft_versions[{index}]: path {vpath!r} is not a stable output-relative path — refusing to read outside the evidence directory")
            entry["verified"] = False
            draft_bindings.append(entry)
            continue
        try:
            actual = hashlib.sha256((base / vpath).read_bytes()).hexdigest()
        except OSError:
            unresolvable.append(f"draft_versions[{index}]: draft bytes {vpath} unresolvable after publication — package not fully inspectable")
            entry["verified"] = False
            draft_bindings.append(entry)
            continue
        entry["verified"] = actual == vsha
        if actual != vsha:
            unresolvable.append(f"draft_versions[{index}]: draft bytes digest mismatch — content-addressed store provably stale or tampered")
        draft_bindings.append(entry)

    for name, ref in inputs.items():
        if not isinstance(ref, dict):
            continue
        ref_path = ref.get("path")
        ref_sha = ref.get("sha256")
        if not isinstance(ref_path, str) or not isinstance(ref_sha, str):
            unresolvable.append(f"{name}: binding shape incomplete")
            continue
        target = base / ref_path
        try:
            actual = hashlib.sha256(target.read_bytes()).hexdigest()
        except OSError:
            unresolvable.append(f"{name}: referenced input {ref_path} unresolvable — bytes cannot be re-verified")
            continue
        bindings[name] = {"path": ref_path, "sha256_matches": actual == ref_sha}
        if actual != ref_sha:
            unresolvable.append(f"{name}: digest mismatch — binding provably stale")

    def _candidates_burden(ref_key: str) -> dict[str, Any]:
        """v0/v1 candidates burden from the underlying artifacts when
        resolvable — counts are evidence about reviewer work, never defect
        verdicts. Unresolvable artifacts degrade to absent, never invented."""
        ref = inputs.get(ref_key)
        if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
            return {"present": False}
        target = base / ref["path"]
        try:
            doc = json.loads(target.read_bytes())
        except (OSError, ValueError):
            return {"present": True, "resolvable": False, "path": ref["path"]}
        # fail-closed malformed input handling: burden counts are evidence only
        # from canonically valid candidates artifacts — never from wrong-schema
        # or malformed-shape content
        from agent.spec_refinement_candidates import validate_candidates_artifact

        validation_problems = validate_candidates_artifact(doc)
        if validation_problems:
            return {
                "present": True,
                "resolvable": False,
                "path": ref["path"],
                "validation_failure": validation_problems[0],
            }
        candidates = doc.get("candidates") or []
        kinds = [c.get("kind") for c in candidates if isinstance(c, dict)]
        return {
            "present": True,
            "resolvable": True,
            "path": ref["path"],
            "sha256": ref.get("sha256"),
            "candidate_count": len(candidates),
            "human_decision_items": sum(1 for k in kinds if k == "human_decision_required"),
            "unresolved_items": sum(
                1 for c in candidates
                if isinstance(c, dict) and c.get("kind") in ("resolve_contradiction", "resolve_vacuity", "add_missing_precondition", "strengthen_postcondition")
            ),
        }

    detail: dict[str, Any] = {
        "artifact_sha256": artifact_sha256,
        "terminal_state": data.get("terminal_state"),
        "terminal_reason": data.get("terminal_reason"),
        "iterations": data.get("iterations"),
        "iteration_bound": data.get("iteration_bound"),
        # validation transitions are version-to-version evidence — verbatim,
        # never reinterpreted, never recomputed here
        "validation_transitions": data.get("validation_transitions"),
        "validation_transitions_present": data.get("validation_transitions") is not None,
        "reviewer_burden": {
            "draft_versions": len(data.get("draft_versions") or []),
            "versions_detail": [
                {"version": v.get("version"), "source": v.get("source"), "sha256": v.get("sha256")}
                for v in (data.get("draft_versions") or []) if isinstance(v, dict)
            ],
            "draft_byte_verification": draft_bindings,
            "v0_candidates": _candidates_burden("refinement_candidates"),
            "v1_candidates": _candidates_burden("replacement_candidates"),
        },
        "version_scoping": {
            "v0_candidates_evidence": "refinement_candidates" in inputs,
            "v1_candidates_evidence": "replacement_candidates" in inputs,
            "v1_validation_evidence": "replacement_validation" in inputs,
            "note": "v0 and v1 evidence are reported under separate keys exactly as scoped — never mixed in control flow",
        },
        "input_bindings": bindings,
        "replacement_generation": data.get("replacement_generation"),
        "approval": data.get("approval"),
    }

    if unresolvable:
        return {
            "status": "not_established",
            "reason": f"input bindings cannot be re-verified: {unresolvable[0]}",
            **detail,
        }
    return {
        "status": "established",
        "reason": (
            "loop report internally valid and input bindings re-verified — "
            "established means the review evidence package is inspectable, "
            "never acceptance, approval, correctness, or adequacy of any draft"
        ),
        **detail,
    }


def assess_failure_classification(path: Path | None) -> dict[str, Any]:
    """Consume a ``mumei-agent.failure-classification/v1`` artifact.

    Report-only: surfaces the classification taxonomy exactly as emitted —
    categories are never reinterpreted, merged, or invented here. The audit
    layer binds itself to the exact artifact bytes (``artifact_sha256``) and
    re-verifies embedded input digests against the referenced input files:
    a digest mismatch proves the binding stale, and an unresolvable input
    means the evidence cannot be independently re-verified at all — both
    degrade the layer to ``not_established``. Producer self-report is never
    trusted: internal validity alone never reads as established evidence.

    Tier semantics:
    - ``not_established``: artifact missing, malformed, invalid, covering
      no atoms, provably stale input binding, or input bytes that cannot
      be re-verified (unresolvable)
    - ``unsupported``: every atom is ``inconclusive``/``not_established`` —
      no machine-checkable classification evidence exists at all
    - ``weak``: evidence-backed categories exist for some atoms but others
      are inconclusive/not established — partial evidence never reads as
      established
    - ``established``: every atom carries an evidence-backed category —
      meaning classification evidence is established, never that the
      implementation is correct; candidates remain bounded by the
      specification-as-oracle assumption
    """
    import hashlib

    if path is None or not path.exists():
        return {"status": "not_established", "reason": "artifact not supplied"}
    data, error = _load(path)
    if error:
        return {"status": "not_established", "reason": error}
    problems = validate_classification_artifact(data)
    if problems:
        return {"status": "not_established", "reason": f"artifact invalid: {problems[0]}"}
    classifications = data.get("classifications", [])
    if not classifications:
        return {"status": "not_established", "reason": "artifact covers no atoms"}

    try:
        artifact_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return {"status": "not_established", "reason": "artifact unreadable for digest binding"}

    detail: dict[str, Any] = {"artifact_sha256": artifact_sha256, "atoms": len(classifications)}
    counts: dict[str, int] = {}
    per_atom: dict[str, str] = {}
    for entry in classifications:
        category = entry.get("category", "not_established")
        counts[category] = counts.get(category, 0) + 1
        if isinstance(entry.get("atom"), str):
            per_atom[entry["atom"]] = category
    detail["category_counts"] = counts
    detail["per_atom"] = per_atom

    # input binding re-verification: mismatch is provable staleness
    inputs = data.get("inputs", {})
    binding_notes = []
    stale = False
    unverifiable = False
    if isinstance(inputs, dict):
        for kind in ("validation", "verification"):
            ref = inputs.get(kind)
            if not isinstance(ref, dict):
                continue
            ref_path = ref.get("path")
            recorded = ref.get("sha256")
            if not isinstance(ref_path, str) or not isinstance(recorded, str):
                unverifiable = True
                binding_notes.append(f"{kind} input reference lacks path/digest — evidence cannot be independently re-verified")
                continue
            candidate = Path(ref_path)
            if not candidate.is_absolute():
                candidate = path.parent / candidate
            try:
                actual = hashlib.sha256(candidate.read_bytes()).hexdigest()
            except OSError:
                unverifiable = True
                binding_notes.append(f"{kind} input not resolvable — evidence cannot be independently re-verified")
                continue
            if actual != recorded:
                stale = True
                binding_notes.append(f"{kind} input digest mismatch — artifact binding is stale")
    if binding_notes:
        detail["binding_notes"] = binding_notes
    if stale:
        return {"status": "not_established", "reason": "input digest mismatch — classification evidence is stale", **detail}
    if unverifiable:
        return {"status": "not_established", "reason": "input bytes unresolvable — classification evidence cannot be independently re-verified, producer self-report never trusted", **detail}

    evidence_backed = {
        "implementation_defect_candidate",
        "specification_defect_candidate",
        "missing_assumption_candidate",
        "weak_or_vacuous_specification",
        "solver_limitation",
    }
    backed = sum(counts.get(c, 0) for c in evidence_backed)
    total = len(classifications)
    if backed == 0:
        return {"status": "unsupported", "reason": "no machine-checkable classification evidence — atoms inconclusive or not established", **detail}
    if backed < total:
        return {"status": "weak", "reason": "classification evidence partial — some atoms inconclusive or not established", **detail}
    return {
        "status": "established",
        "reason": "classification evidence established for all atoms — evidence of failure taxonomy, never implementation correctness or approval",
        **detail,
    }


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
    layers["failure_classification"] = assess_failure_classification(base / "failure-classification.json")
    layers["draft_refinement_loop"] = assess_draft_refinement_loop(base / "loop-report.json")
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

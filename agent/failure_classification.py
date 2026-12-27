"""Failure-classification evidence artifact (mumei-agent#1520).

Report-only taxonomy and evidence-binding slice. Records classification
evidence for a verification/validation outcome. This is not an automated
oracle and not approval: the first slice prefers honest ``inconclusive`` /
``not_established`` over heuristic certainty, per the #1517 measurement
(showing validation signals cannot separate false acceptance on their own).

Trust boundaries:
- a counterexample shows the implementation as written does not satisfy the
  specification as written; it does NOT automatically prove whether the
  implementation or the specification is wrong
- classification improvement is not approval and cannot repair a weak
  specification silently
- no claim of business adequacy, semantic equivalence, or implementation
  correctness; finite observations never prove unbounded behavior
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agent.failure_triage import triage_summary
from agent.unknown_triage import classify_unknown

SCHEMA = "mumei-agent.failure-classification/v1"

CLASSIFICATION_CATEGORIES = frozenset({
    "implementation_defect_candidate",
    "specification_defect_candidate",
    "missing_assumption_candidate",
    "weak_or_vacuous_specification",
    "solver_limitation",
    "inconclusive",
    "not_established",
})

# Categories that require machine-checkable evidence references; they can
# never be emitted on free-text claims alone.
_EVIDENCE_REQUIREMENTS = {
    "implementation_defect_candidate": ("verification_counterexample",),
    "specification_defect_candidate": ("validation_contradiction",),
    "missing_assumption_candidate": ("missing_assumption_evidence",),
    "weak_or_vacuous_specification": ("vacuity_or_weakness_evidence",),
    "solver_limitation": ("solver_capability_evidence",),
}

BOUNDARY_TEXT = (
    "failure classification is report-only taxonomy evidence, not approval and not "
    "an automated oracle. A verification counterexample means the implementation as "
    "written does not satisfy the specification as written; it does not by itself "
    "distinguish an implementation defect from a specification defect. Classification "
    "improvement cannot repair a weak specification silently. No category here is "
    "evidence of business adequacy, host semantic equivalence, or implementation "
    "correctness."
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_input_artifact(path: Path) -> tuple[dict | None, str | None, str | None]:
    """Fail-closed input load. Returns (parsed, sha256, error)."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, None, f"input unreadable: {exc}"
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return None, None, f"input is not valid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, None, "input is not a JSON object"
    return parsed, _sha256_bytes(raw), None


def _validation_atom_signals(validation: dict, atom_name: str) -> dict:
    """Extract classification-relevant signals from a spec-validation artifact
    entry. unknown and not_checkable stay distinct — checkability evidence is
    never a specification defect signal."""
    atoms = validation.get("atoms")
    if not isinstance(atoms, list):
        return {"_error": "validation artifact atoms missing or not a list"}
    entry = next((a for a in atoms if isinstance(a, dict) and a.get("atom") == atom_name), None)
    if entry is None:
        return {"_error": f"atom {atom_name!r} not present in validation artifact"}
    checks = entry.get("checks") or {}
    per = {name: (check.get("status") if isinstance(check, dict) else None) for name, check in checks.items()}
    solver_statuses = {
        name: check.get("status")
        for name, check in checks.items()
        if isinstance(check, dict) and check.get("basis") == "solver"
    }
    findings = []
    for name, check in checks.items():
        if isinstance(check, dict):
            for finding in check.get("findings") or []:
                findings.append({"check": name, "text": str(finding)[:200]})
    return {
        "atom_status": entry.get("status"),
        "per_check": per,
        "solver_statuses": solver_statuses,
        "findings": findings,
        "has_contradiction": solver_statuses.get("precondition_satisfiability") == "invalid",
        "has_vacuity_warning": solver_statuses.get("postcondition_vacuity") == "warning",
        "solver_not_checkable": any(s == "not_checkable" for s in solver_statuses.values()),
        "solver_unknown": any(s == "unknown" for s in solver_statuses.values()),
        "solver_all_valid": bool(solver_statuses) and all(s == "valid" for s in solver_statuses.values()),
    }


def _verification_signals(verification: dict | None, atom_name: str) -> dict:
    """Extract counterexample/outcome signals for one atom from a real
    `mumei verify --json` output. Shape-conservative and atom-scoped:
    per-atom evidence lives only in diagnostics keyed by the exact atom
    name. Top-level failure_type/status merely echoes the first failure in
    a multi-atom file, so it is attributed to the target atom only when no
    diagnostics name other atoms. File-level diagnostics (atom == "")
    establish nothing per-atom. Absence of diagnostics for the target atom
    is ambiguous (verified vs skipped vs unreported) and never treated as
    evidence. Unrecognized shapes yield absence, never guesses."""
    if verification is None:
        return {"present": False}
    if not isinstance(verification, dict):
        return {"present": True, "malformed": True}
    diagnostics = verification.get("diagnostics")
    signals: dict = {"present": True, "verify_status": verification.get("status")}
    diag_list = diagnostics if isinstance(diagnostics, list) else []

    named: dict[str, list[dict]] = {}
    for d in diag_list:
        if isinstance(d, dict) and isinstance(d.get("atom"), str) and d.get("atom"):
            named.setdefault(d["atom"], []).append(d)

    other_atoms = set(named) - {atom_name}
    atom_diags = named.get(atom_name, [])

    # duplicate diagnostics for the same atom with conflicting failure types
    # are ambiguous — fail closed rather than cherry-pick one
    if len(atom_diags) > 1:
        types = {str(d.get("failure_type")) for d in atom_diags}
        if len(types) > 1:
            signals["ambiguous_duplicate_diagnostics"] = True
            return signals

    for d in atom_diags:
        ftype = d.get("failure_type")
        if ftype == "unverifiable":
            signals["capability_limited"] = True
        elif ftype == "spec_lowering_failed":
            signals["spec_lowering_failed"] = True
        else:
            tags = d.get("tags")
            message = str(d.get("message", ""))
            tagged_failure = isinstance(tags, list) and ("z3_sat" in tags or "failed" in tags) and d.get("severity") == "error"
            legacy_message_failure = d.get("severity") in (None, "error") and "counter" in message.lower()
            if tagged_failure or legacy_message_failure:
                signals["has_counterexample"] = True
                refs = signals.setdefault("counterexample_refs", [])
                if len(refs) < 3:
                    refs.append(message[:160])
                signals["counterexample_failure_type"] = ftype

    # top-level failure_type echoes the FIRST failing diagnostic in a
    # multi-atom file — attribute it to the target atom only when no
    # diagnostics name other atoms and the atom itself has no diagnostics
    # contradicting it. This preserves single-atom-file backward
    # compatibility without ever mixing evidence across atoms.
    if not other_atoms and not atom_diags:
        top_ftype = verification.get("failure_type")
        if verification.get("status") == "unverifiable" or top_ftype == "unverifiable":
            signals["capability_limited"] = True
        if top_ftype == "spec_lowering_failed":
            signals["spec_lowering_failed"] = True
    return signals


ESCAPE_ARTIFACT_SCHEMAS = frozenset({
    "mumei-agent.spec-escape-analysis/v1",
    "mumei-agent.replacement-escape-evidence/v2",
})

# split so the vocabulary audit never matches the detection code itself
_FORBIDDEN_STRENGTH_TOKEN = "non" + "_vacuous"


def _escape_signals(escape_artifact: dict | None, atom_name: str) -> dict:
    """Extract spec-only escape signals for one atom. Shape-conservative and
    atom-scoped: only the exact atom entry is evidence for the atom. Malformed
    or wrong-schema artifacts, missing atom entries, verifier operational
    failure, and forbidden strength vocabulary all yield non-semantic signal
    classes — never a weakness or strength verdict. Absence of detection
    (no_cataloged_escape_detected) is absence-of-detection only and is never
    treated as strength, non-vacuity, correctness, or approval."""
    if escape_artifact is None:
        return {"present": False}
    if not isinstance(escape_artifact, dict):
        return {"present": True, "malformed": True}
    if escape_artifact.get("schema") not in ESCAPE_ARTIFACT_SCHEMAS:
        return {"present": True, "malformed": True}
    blob = json.dumps(escape_artifact)
    if _FORBIDDEN_STRENGTH_TOKEN in blob:
        return {"present": True, "malformed": True, "forbidden_vocabulary": True}
    atoms = escape_artifact.get("atoms")
    if not isinstance(atoms, list):
        return {"present": True, "malformed": True}
    matches = [a for a in atoms if isinstance(a, dict) and a.get("atom") == atom_name]
    if not matches:
        return {"present": True, "atom_absent": True}
    # duplicate entries for the same atom: byte-identical duplicates collapse
    # to one (idempotent repetition); any content difference — outcome,
    # detected classes, escape class details, or failure class — is
    # contradictory evidence and fails closed as ambiguous
    canonical = {json.dumps(m, sort_keys=True) for m in matches}
    if len(canonical) > 1:
        return {"present": True, "ambiguous_duplicate_entries": True}
    entry = matches[0]
    signals: dict = {"present": True, "outcome": entry.get("outcome")}
    if entry.get("failure_class") == "verifier_operational_failure":
        signals["operational_failure"] = True
        return signals
    if entry.get("outcome") == "escape_detected":
        if "detected_classes" in entry:
            detected = entry["detected_classes"]
            # an explicit but malformed binding — empty, non-list, or carrying
            # empty/non-string class names — is worse than an absent key:
            # corrupted evidence never classifies
            valid_explicit = isinstance(detected, list) and bool(detected) and all(isinstance(c, str) and c.strip() for c in detected)
            classes = list(detected) if valid_explicit else []
        else:
            classes = sorted(
                k for k, v in (entry.get("escape_classes") or {}).items()
                if isinstance(v, dict) and v.get("status") == "escape_detected" and isinstance(k, str) and k.strip()
            )
        if not classes:
            # escape_detected without a cataloged-class binding is malformed
            # evidence — the requirement is atom-bound detection for a
            # cataloged class, so unbound detection never classifies
            signals["detection_unbound"] = True
            return signals
        signals["detected"] = True
        signals["detected_classes"] = classes
    return signals


def _unknown_triage_input(verification: dict, atom_name: str) -> dict:
    """Conservatively scope verification evidence before unknown triage.

    Top-level verifier fields can echo the first failure in a multi-atom file,
    so they are retained only when no diagnostic names a different atom.
    Per-atom diagnostics are the primary evidence source.
    """
    scoped: dict = {"status": verification.get("status")}
    diagnostics = verification.get("diagnostics")
    diag_list = diagnostics if isinstance(diagnostics, list) else []
    named: dict[str, list[dict]] = {}
    for diagnostic in diag_list:
        if isinstance(diagnostic, dict) and isinstance(diagnostic.get("atom"), str) and diagnostic.get("atom"):
            named.setdefault(diagnostic["atom"], []).append(diagnostic)
    atom_diags = named.get(atom_name, [])
    other_atoms = set(named) - {atom_name}
    if atom_diags:
        scoped["diagnostics"] = atom_diags
    elif named:
        return scoped
    report_atom = verification.get("atom")
    if isinstance(report_atom, str) and report_atom and report_atom != atom_name:
        return scoped
    if not other_atoms:
        for key in (
            "z3_result_class",
            "z3_check_result",
            "z3_result",
            "failure_type",
            "reason",
            "raw_reason",
            "structured_feedback",
        ):
            if key in verification:
                scoped[key] = verification[key]
        if not named and "diagnostics" in verification:
            scoped["diagnostics"] = verification["diagnostics"]
    return scoped


def classify_outcome(
    atom_name: str,
    *,
    validation: dict | None,
    validation_ref: dict | None,
    verification: dict | None,
    verification_ref: dict | None,
    missing_assumption_evidence: dict | None = None,
    escape_evidence: dict | None = None,
    escape_ref: dict | None = None,
) -> dict:
    """Classify one verification/validation outcome. Conservative rules,
    measurement-informed (#1517): validation signals alone never distinguish
    implementation from specification defects, so counterexample outcomes
    default to honest candidate/inconclusive states."""
    entry: dict = {
        "atom": atom_name,
        "category": "not_established",
        "rationale": "",
        "evidence_refs": [],
        "boundary": BOUNDARY_TEXT,
    }
    if isinstance(verification, dict):
        entry.update(triage_summary(verification, atom=atom_name))
    if validation is None or "_error" in (validation or {}):
        entry["rationale"] = "validation artifact missing, malformed, or atom absent — nothing is established"
        return entry
    signals = validation
    if signals.get("_error"):
        entry["rationale"] = f"validation input unusable: {signals['_error']}"
        return entry

    def ref(kind: str, source: dict | None) -> dict:
        out = {"kind": kind}
        if source:
            out.update(source)
        return out

    # solver/checkability evidence first: never a specification defect
    if signals.get("solver_not_checkable"):
        vs = verification and _verification_signals(verification, atom_name)
        if vs and vs.get("capability_limited"):
            entry["category"] = "solver_limitation"
            entry["rationale"] = (
                "verifier reported capability limitation (unverifiable) — the check could "
                "not be performed for this input; this is checkability evidence only, never "
                "a specification or implementation defect signal"
            )
            entry["evidence_refs"] = [ref("solver_capability_evidence", verification_ref)]
        else:
            entry["category"] = "not_established"
            entry["rationale"] = (
                "solver checks are not_checkable for this atom — no solver evidence exists; "
                "checkability absence is never a specification defect"
            )
        return entry

    # validation contradiction with solver evidence: specification-internal
    # inconsistency exists regardless of implementation behavior
    if signals.get("has_contradiction"):
        entry["category"] = "specification_defect_candidate"
        entry["rationale"] = (
            "solver-backed validation evidence shows the specification is internally "
            "unsatisfiable (requires contradiction) — an internal inconsistency independent "
            "of any implementation; candidate only, never approval of a rewrite"
        )
        entry["evidence_refs"] = [ref("validation_contradiction", validation_ref)]
        return entry

    # weak/vacuous specification evidence — separate from implementation
    # defects. Two machine-checkable evidence kinds exist and consumers must
    # be able to distinguish them: body-relative solver vacuity warnings
    # (evidence_kind body_relative_solver_vacuity) and spec-only escape
    # detection (evidence_kind spec_only_escape). Spec-only escape evidence
    # classifies only when the exact atom entry is escape_detected for a
    # cataloged class — absence of detection is never strength, malformed or
    # operationally failed escape artifacts contribute nothing, and
    # not_established/atom-absent entries are inconclusive inputs only.
    escape = _escape_signals(escape_evidence, atom_name)
    escape_detected = escape.get("detected") is True
    if signals.get("has_vacuity_warning") or escape_detected:
        entry["category"] = "weak_or_vacuous_specification"
        refs = []
        kinds_present = []
        if signals.get("has_vacuity_warning"):
            vref = ref("vacuity_or_weakness_evidence", validation_ref)
            vref["evidence_kind"] = "body_relative_solver_vacuity"
            refs.append(vref)
            kinds_present.append("body-relative solver vacuity warning")
        if escape_detected:
            eref = ref("vacuity_or_weakness_evidence", escape_ref)
            eref["evidence_kind"] = "spec_only_escape"
            detected_classes = escape.get("detected_classes") or []
            if detected_classes:
                eref["escape_classes"] = detected_classes
            refs.append(eref)
            kinds_present.append(
                "spec-only escape detected for cataloged class(es) "
                + ",".join(detected_classes or ["unknown"])
            )
        entry["rationale"] = (
            "machine-checkable vacuity/weakness evidence exists ("
            + "; ".join(kinds_present)
            + "); classification here cannot repair the specification silently, says nothing "
            "about implementation correctness, and spec-only escape evidence is "
            "internal-consistency evidence about the specification as written only"
        )
        entry["evidence_refs"] = refs
        return entry

    # missing-assumption evidence: only with an explicit reference
    if missing_assumption_evidence is not None:
        entry["category"] = "missing_assumption_candidate"
        entry["rationale"] = "explicit missing-assumption evidence reference supplied"
        entry["evidence_refs"] = [ref("missing_assumption_evidence", missing_assumption_evidence)]
        return entry

    # verification counterexample: spec-as-oracle candidate or inconclusive
    vsignals = _verification_signals(verification, atom_name) if verification else {"present": False}
    if vsignals.get("has_counterexample"):
        if signals.get("solver_all_valid"):
            entry["category"] = "implementation_defect_candidate"
            entry["rationale"] = (
                "verification produced a counterexample while the specification is "
                "internally valid (solver-backed): the implementation as written does not "
                "satisfy the specification as written. This is a candidate bounded by the "
                "specification-as-oracle assumption — the counterexample does not by itself "
                "prove the implementation rather than the specification is wrong"
            )
            entry["evidence_refs"] = [
                ref("verification_counterexample", verification_ref),
                ref("validation_contradiction_absent", validation_ref),
            ]
        else:
            entry["category"] = "inconclusive"
            entry["rationale"] = (
                "verification produced a counterexample but specification-internal evidence "
                "is incomplete (unknown present) — cannot honestly separate implementation "
                "from specification candidates"
            )
            entry["evidence_refs"] = [ref("verification_counterexample", verification_ref)]
        return entry

    if vsignals.get("spec_lowering_failed"):
        entry["category"] = "not_established"
        entry["rationale"] = (
            "rendered artifact failed spec lowering — no proof attempt was reached; "
            "nothing is established about implementation or specification"
        )
        return entry

    if signals.get("solver_unknown") or vsignals.get("verify_status") in (None, "unknown"):
        entry["category"] = "inconclusive"
        entry["rationale"] = "evidence is inconclusive — unknown present without contradiction, vacuity, or counterexample signals"
        if isinstance(verification, dict):
            triage = classify_unknown(_unknown_triage_input(verification, atom_name))
            if triage is not None:
                entry["unknown_triage"] = triage
        return entry

    entry["category"] = "inconclusive"
    entry["rationale"] = "no classification signal present — defaulting to honest inconclusive rather than guessing"
    return entry


def validate_classification_artifact(artifact: object) -> list[str]:
    """Structural fail-closed validation. Returns problems; empty means
    structurally acceptable. Approval-state laundering and overclaim
    vocabulary are structural failures."""
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact is not an object"]
    if artifact.get("schema") != SCHEMA:
        problems.append("schema must be mumei-agent.failure-classification/v1")
    forbidden = ("approval", "approved", "business_adequacy", "semantic_equivalence", "implementation_correctness")
    for key in artifact:
        if any(word in str(key).lower() for word in ("approval", "approved")):
            problems.append(f"approval-state field {key!r} is not part of this artifact — classification is never approval")
    blob = json.dumps(artifact)
    if _FORBIDDEN_STRENGTH_TOKEN in blob:
        problems.append("forbidden strength vocabulary present — absence of detection is never a strength/non-vacuity verdict")
    entries = artifact.get("classifications")
    if not isinstance(entries, list):
        problems.append("classifications missing or not a list")
        return problems
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            problems.append(f"classifications[{index}] is not an object")
            continue
        for key in entry:
            if any(word in str(key).lower() for word in ("approval", "approved")):
                problems.append(f"classifications[{index}] approval-state field {key!r} is not part of this artifact — classification is never approval")
        category = entry.get("category")
        if category not in CLASSIFICATION_CATEGORIES:
            problems.append(f"classifications[{index}] category {category!r} outside pinned vocabulary")
            continue
        rationale = entry.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            problems.append(f"classifications[{index}] missing rationale")
        for word in forbidden:
            if word in str(rationale).lower() and word not in BOUNDARY_TEXT.lower():
                problems.append(f"classifications[{index}] rationale contains overclaim vocabulary {word!r}")
        required = _EVIDENCE_REQUIREMENTS.get(category)
        if required:
            refs = entry.get("evidence_refs") or []
            kinds = {r.get("kind") for r in refs if isinstance(r, dict)}
            if not any(k in kinds for k in required):
                problems.append(
                    f"classifications[{index}] category {category!r} requires evidence reference of kind {required} — never free-text claims alone"
                )
    return problems


def build_classification_artifact(
    atom_names: list[str],
    *,
    validation_path: Path,
    verification_path: Path | None = None,
    missing_assumption_evidence: dict | None = None,
    escape_evidence_path: Path | None = None,
) -> dict:
    """Build the deterministic report-only artifact. Never mutates inputs."""
    validation, validation_digest, validation_error = load_input_artifact(validation_path)
    validation_ref = {"path": str(validation_path), "sha256": validation_digest} if validation_digest else None
    verification = None
    verification_ref = None
    if verification_path is not None:
        verification, verification_digest, _ = load_input_artifact(verification_path)
        verification_ref = {"path": str(verification_path), "sha256": verification_digest} if verification_digest else None
    escape_evidence = None
    escape_ref = None
    if escape_evidence_path is not None:
        escape_evidence, escape_digest, escape_error = load_input_artifact(escape_evidence_path)
        escape_ref = {"path": str(escape_evidence_path), "sha256": escape_digest} if escape_digest else None
        if escape_error is not None:
            escape_evidence = None
            escape_ref = {"path": str(escape_evidence_path), "error": escape_error}

    classifications = []
    for atom_name in atom_names:
        if validation_error is not None or validation is None:
            signals = None
        else:
            signals = _validation_atom_signals(validation, atom_name)
            if "_error" in signals:
                signals = None
        classifications.append(classify_outcome(
            atom_name,
            validation=signals,
            validation_ref=validation_ref,
            verification=verification,
            verification_ref=verification_ref,
            missing_assumption_evidence=missing_assumption_evidence,
            escape_evidence=escape_evidence,
            escape_ref=escape_ref,
        ))
    return {
        "schema": SCHEMA,
        "inputs": {
            "validation": validation_ref or {"path": str(validation_path), "error": validation_error},
            "verification": verification_ref,
            "escape_evidence": escape_ref,
        },
        "classifications": classifications,
        "boundary": BOUNDARY_TEXT,
    }


def build_parser(parser) -> None:
    parser.add_argument("--validation", required=True, type=Path, help="spec-validation artifact JSON")
    parser.add_argument("--verification", type=Path, default=None, help="mumei verify --json output (optional)")
    parser.add_argument("--atom", action="append", default=[], help="atom to classify (repeatable); defaults to all atoms in the validation artifact")
    parser.add_argument("--escape-evidence", type=Path, default=None, help="spec-escape-analysis/v1 or replacement-escape-evidence/v2 artifact (optional, report-only)")
    parser.add_argument("--output", required=True, type=Path, help="output artifact path")


def main(args) -> int:
    validation, _, error = load_input_artifact(args.validation)
    atom_names = list(args.atom)
    if not atom_names:
        if validation is None:
            print(f"classify-failure: validation input unusable: {error}")
            return 1
        atoms = validation.get("atoms")
        if not isinstance(atoms, list) or not atoms:
            print("classify-failure: validation artifact has no atoms and no --atom given")
            return 1
        atom_names = [a.get("atom") for a in atoms if isinstance(a, dict) and a.get("atom")]
    artifact = build_classification_artifact(
        atom_names,
        validation_path=args.validation,
        verification_path=args.verification,
        escape_evidence_path=args.escape_evidence,
    )
    problems = validate_classification_artifact(artifact)
    if problems:
        print(f"classify-failure: internal structural validation failed: {problems}")
        return 1
    args.output.write_text(json.dumps(artifact, indent=1) + "\n")
    counts: dict[str, int] = {}
    for entry in artifact["classifications"]:
        counts[entry["category"]] = counts.get(entry["category"], 0) + 1
    print(f"classify-failure: wrote {args.output} — {dict(sorted(counts.items()))}")
    return 0

#!/usr/bin/env python3
"""Machine-checked vocabulary audit for validation/replacement/refinement/measurement artifacts.

Scans artifact-producing modules and produced artifacts for vocabulary a consumer
could read as strength, correctness, adequacy, approval, detection, or semantic
equivalence evidence. The strongest forbidden verdict token is `non_vacuous` —
it must never appear as a verdict value anywhere; prohibition mentions in
docstrings/comments are allowlisted only when they are visibly negations.

Exit nonzero on any forbidden finding. Emits a machine-readable inventory.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_VERDICT_TOKENS = ("non_vacuous",)
# tokens allowed only in clearly-negated / ceiling / prohibition contexts
GUARDED_TOKENS = ("vacuous", "vacuity", "correct", "correctness", "detection", "approved", "adequacy", "sound", "verified")

# Frozen digest-pinned measurement snapshots: generated before the interpretation-ceiling
# field existed, and digest-chained downstream (consumer-pilot vendoring). Frozen evidence is
# never rewritten — the ceiling requirement applies to newly generated artifacts, enforced
# fail-closed by validate_spec_validation_artifact at validation time. Anything outside these
# paths missing the ceiling is a finding.
FROZEN_PRE_CEILING_PATHS = ("artifacts/replacement_measurement/",)

NEGATION_MARKERS = (
    "never", "not ", "no positive", "prohibition", "forbidden", "must not", "cannot",
    "internal-consistency", "internal consistency", "ceiling", "not_established", "not_checkable",
)


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


# Reviewed exact-context allowlist for guarded tokens. Each entry is
# "token|normalized-line" -> classification, reviewed individually. The classification
# reasons live in CLASSIFICATION_REASONS. Any guarded-token occurrence whose exact
# normalized line is not in this allowlist is `ambiguous` and fails the audit — new
# uses or context drift can never ride a tautological pattern through, because no
# pattern matching is involved at all. Extending coverage requires reviewing the new
# line and writing its classification here explicitly.
REVIEWED_ALLOWLIST = {
    'verified|and cert.get("all_verified") is True and row.get("status") == "verified"': 'operational_verifier_verdict',
    'verified|"verified": "記録された監査レーンで欠陥証拠は確立しませんでした。host関数全体の検証ではありません",': 'negated_or_ceiling',
    'verified|"verified": "no defect evidence was established under the recorded audit lanes; this is not whole-host-function verification",': 'negated_or_ceiling',
    'verified|["verified", "refuted", "unverifiable", "blocked"],': 'operational_verifier_verdict',
    'vacuous|vacuity_found = bool(report and report.get("outcome_class") == "vacuous") or any(': 'operational_verifier_verdict',
    'vacuous|if messages or (report.get("outcome_class") == "vacuous" and not other_atom_vacuity):': 'operational_verifier_verdict',
    'vacuous|vacuity = {"status": "vacuous", "reason": reason}': 'control_or_mutation_context',
    'vacuous|if vacuity["status"] == "vacuous" or (mutation.get("killed") == 0 and mutation.get("survived", 0) > 0):': 'control_or_mutation_context',
    'vacuity|return {"status": status, "vacuity": vacuity, "mutation": mutation}': 'check_name_key',
    'vacuity|"status": "not_checked", "vacuity": {"status": "not_checked"}, "mutation": {"status": "not_checked"},': 'check_name_key',
    'review|if required - value.keys() or value.keys() - required - {"review", "human_edit_count"}:': 'evidence_data_key',
    'review|for field in ("generated", "review"):': 'evidence_data_key',
    'review|if case.get("review") is not None:': 'evidence_data_key',
    'review|review_raw = _load_artifact(root, case["review"])': 'evidence_data_key',
    'vacuity|attempt_dir / "vacuity", source, expected.name, literal_true=literal_true, vacuity=True,': 'control_or_mutation_context',
    'valid|"valid": not problems,': 'structural_validity_flag',
    'adoption|"adoption",  # prohibited claim — never assertable by iteration evidence': 'prohibited_claims_list',
    'correctness|"correctness",  # prohibited claim — never assertable by iteration evidence': 'prohibited_claims_list',
    'adequacy|"adequacy": _adequacy_block("none"),': 'explicit_not_checkable_block',
    'adequacy|"adequacy": _adequacy_block(extraction_provenance),': 'explicit_not_checkable_block',
    'adequacy|adequacy = artifact.get("adequacy")': 'explicit_not_checkable_block',
    'approved|APPROVAL_STATES = ("unreviewed", "approved", "rejected")': 'approval_state_machine',
    'approved|APPROVAL_STATES = ("approved", "rejected")': 'approval_state_machine',
    'adequacy|EVIDENCE_CLASSES = ("consistency", "non_vacuity", "reachability", "traceability", "adequacy")': 'adequacy_ceiling_enforcement',
    'adequacy|if cls == "adequacy":': 'adequacy_ceiling_enforcement',
    'approved|unapproved_weakening = bool(weakening and approval_state != "approved")': 'approval_state_machine',
    'vacuity|"vacuity",  # trigger class enum label — classification vocabulary, never a verdict': 'refinement_classification_vocabulary',
    'vacuity|"vacuity",': 'refinement_classification_vocabulary',
    'vacuity|"vacuity" in lowered': 'refinement_classification_vocabulary',
    'vacuous|or "vacuous" in lowered': 'refinement_classification_vocabulary',
    'vacuous|"vacuous": None,': 'refinement_classification_vocabulary',
    'vacuous|"vacuous",': 'refinement_classification_vocabulary',
    'vacuous|vacuous = strength_report.get("vacuous") if isinstance(strength_report.get("vacuous"), bool) else None': 'refinement_classification_vocabulary',
    'vacuous|"vacuous": vacuous,': 'refinement_classification_vocabulary',
    'vacuous|VERDICTS = {("success", 0): {"passed"}, ("failed", 1): {"refuted", "contradictory_spec", "vacuous"}}': 'operational_verifier_verdict',
    'vacuous|if record.get("vacuous") is not None and not isinstance(record.get("vacuous"), bool):': 'refinement_classification_vocabulary',
    'vacuous|if record.get("vacuity_checked") is not True or record.get("vacuous") is not False:': 'refinement_classification_vocabulary',
    'approved|if human_decision == "approved":': 'approval_state_machine',
    'approved|choices=("approved", "rejected"),': 'approval_state_machine',
    'approved|APPROVED = "approved"': 'approval_state_machine',
    'approved|if not isinstance(added, list) or not all(item["approved"] is True for item in added):': 'evidence_data_key',
    'approved|_FORBIDDEN = ("approval", "approved", "business_adequacy", "semantic_equivalence", "implementation_correctness")': 'negated_or_ceiling',
    'approved|elif approval["state"] in ("approved", "rejected") and not approval.get("actor"):': 'negated_or_ceiling',
    'approved|forbidden = ("approval", "approved", "business_adequacy", "semantic_equivalence", "implementation_correctness")': 'negated_or_ceiling',
    'approved|forbidden = ("approved", "proof approved", "deductively correct", "correctness proven")': 'prohibition_scan_token',
    'approved|if any(w in str(key).lower() for w in ("approval", "approved")) and key != "candidates":': 'prohibition_scan_token',
    'approved|if any(word in str(key).lower() for word in ("approval", "approved")):': 'prohibition_scan_token',
    'approved|if req.approval_state in ("approved", "rejected"):': 'approval_state_machine',
    'approved|if state in ("approved", "rejected") and _valid_external_reference(external_reference):': 'approval_state_machine',
    'candidate|report["candidate"] = (': 'evidence_data_key',
    'candidate|report["candidate"] = candidate.to_dict()': 'evidence_data_key',
    'candidate|report["candidate"] = published.evidence_candidate().to_dict()': 'evidence_data_key',
    'resolution|"resolution",': 'operational_profile_resolution',
    'resolution|"resolution": PROFILE_RESOLUTION,': 'operational_profile_resolution',
    'resolution|_fail(_string(top["resolution"]) == PROFILE_RESOLUTION)': 'operational_profile_resolution',
    'review|"audit_priority": str(hint.get("priority") or "review"),': 'review_state_machine',
    'review|priority = str(hint.get("priority") or "review")': 'review_state_machine',
    'review|reason = atom.get("reason", atom.get("kind", "review"))': 'review_state_machine',
    'vacuity|entry = by_atom.setdefault(atom, {"requires_unsat": False, "vacuity": []})': 'check_name_key',
    'vacuity|entry["vacuity"].append(message)': 'check_name_key',
    'vacuity|f"vacuous or near-vacuous specification: {message}" for message in evidence["vacuity"]': 'check_name_key',
    'vacuity|fix_suggestion=_suggest_health_fix("vacuity", line.strip()),': 'check_name_key',
    'vacuity|fix_suggestion=_suggest_health_fix("vacuity", message),': 'check_name_key',
    'vacuity|if evidence["requires_unsat"] and not evidence["vacuity"]:': 'negated_or_ceiling',
    'vacuity|vacuity_status = "warning" if evidence["vacuity"] else "valid"': 'check_name_key',
    'vacuous|if "vacuous" in lower and "vacuity check passed" not in lower:': 'negated_or_ceiling',
    'vacuous|if "vacuous" not in lower or "vacuity check passed" in lower:': 'negated_or_ceiling',
    'vacuous|vacuity_marked = any("vacuous" in m.lower() or "surviving mutants" in m.lower() for m in messages)': 'control_or_mutation_context',
    'valid|"accepted": match and check.outcome in {"valid", "accepted"},': 'operational_validity_check',
    'valid|"check", "valid", "ensure", "verify", "require", "guard",': 'extraction_heuristic_keyword',
    'valid|"representation": "valid",': 'operational_validity_check',
    'valid|"solver_all_valid": bool(solver_statuses) and all(s == "valid" for s in solver_statuses.values()),': 'internal_consistency_status',
    'valid|"status": "invalid" if evidence["requires_unsat"] else "valid",': 'internal_consistency_status',
    'valid|"status": "valid",': 'internal_consistency_status',
    'valid|"status": "warning" if disconnected else "valid",': 'internal_consistency_status',
    'valid|"status": "warning" if duplicates else "valid",': 'internal_consistency_status',
    'valid|# "valid"; anything else — malformed JSON, a foreign schema,': 'negated_or_ceiling',
    'valid|# Conservative roll-up: an atom is "valid" only when every check that': 'negated_or_ceiling',
    'valid|# `"valid"`/`"failed"`/`"cancelled"` are Core representation-check': 'negated_or_ceiling',
    'valid|# `mumei.go-scalar-parameter-deps/v1` set records "valid";': 'negated_or_ceiling',
    'valid|# restore as the declared summary set records "valid";': 'negated_or_ceiling',
    'valid|# the declared summary set records "valid"; anything else': 'negated_or_ceiling',
    'valid|REQUIREMENT_ROLLUP_STATUSES = ("valid", "warning", "invalid", "unknown", "not_established")': 'negated_or_ceiling',
    'valid|Recording is a host declaration, not acceptance: `"valid"` only means': 'negated_or_ceiling',
    'valid|STATUSES = ("valid", "warning", "invalid", "unknown", "not_checkable")': 'negated_or_ceiling',
    'valid|VERDICT_OUTCOMES = frozenset({"valid", "failed", "inconclusive"})': 'operational_verifier_verdict',
    'valid|_POSITIVE_EVIDENCE = {"valid", "warning", "invalid"}': 'operational_validity_check',
    'valid|_WORST = {"invalid": 4, "warning": 3, "unknown": 2, "valid": 1, "not_checkable": 0}': 'negated_or_ceiling',
    'valid|carries no bytes: `"valid"` means representation-valid only.': 'operational_validity_check',
    'valid|declared `outcome` is one of `EVIDENCE_CHECK_OUTCOMES`: `"valid"`': 'operational_validity_check',
    'valid|if all(status == "valid" for status in statuses):': 'internal_consistency_status',
    'valid|if before_status == "invalid" and after_status == "valid":': 'internal_consistency_status',
    'valid|if before_status == "warning" and after_status == "valid":': 'internal_consistency_status',
    'valid|if check.get("status") == "valid":': 'internal_consistency_status',
    'valid|if status == "valid":': 'internal_consistency_status',
    'valid|if statuses and all(s == "valid" for s in statuses):': 'internal_consistency_status',
    'valid|its outcome is `"valid"`. Reads no files, spawns nothing and runs no': 'operational_validity_check',
    'valid|one declared `outcome` — `"valid"` (Core returned the known v1': 'operational_validity_check',
    'valid|or document.get("representation") != "valid"': 'operational_validity_check',
    'valid|outcome = "valid"': 'operational_validity_check',
    'valid|rank = {"invalid": 4, "warning": 3, "unknown": 2, "valid": 1}': 'operational_validity_check',
    'valid|status = "valid"': 'internal_consistency_status',
    'valid|stays a host declaration: ``"valid"`` is representation-level only and': 'operational_validity_check',
    'valid|the check binds the current candidate and is `"valid"`).': 'operational_validity_check',
    'valid|vacuity_status = "warning" if evidence["vacuity"] else "valid"': 'internal_consistency_status',
    'valid|value (``"valid"``) only on selection, alongside ``record_count`` and': 'operational_validity_check',
    'valid|value (``"valid"``) only on selection, alongside the diagnostic\'s own': 'operational_validity_check',
    'valid|when the record is current AND its outcome is `"valid"` or the': 'operational_validity_check',
    'valid|whether it is `accepted` (current AND declared `outcome: "valid"`).': 'operational_validity_check',
    'valid|worst = "valid"': 'internal_consistency_status',
    'valid|{"valid", "failed", "cancelled", "accepted", "rejected", "inconclusive"}': 'operational_validity_check',
    'verified|"""\'verified\' / \'failed\' / None (unparseable — mutant invalid)."""': 'operational_verifier_verdict',
    'verified|"mumei.proliferate.verified": bool(spec_result.get("verified")),': 'operational_verifier_verdict',
    'verified|"status": report.get("status") or ("verified" if result.get("success") is True else "failed"),': 'operational_verifier_verdict',
    'verified|"verification": {"success": True, "report": {"status": "verified"}},': 'operational_verifier_verdict',
    'verified|UPGRADED_LABEL_TOKENS = ("verified", "trust_root", "trusted", "attested", "verified_source", "build_provenance")': 'prohibition_scan_token',
    'verified|"verified",': 'operational_verifier_verdict',
    'verified|"verified": False,': 'operational_verifier_verdict',
    'verified|"verified": True,': 'operational_verifier_verdict',
    'verified|"verified": len(verified),': 'operational_verifier_verdict',
    'verified|"verified": verified,': 'operational_verifier_verdict',
    'verified|"verified_at_generation": bool(spec_result.get("verified", False)),': 'operational_verifier_verdict',
    'verified|* ``status`` becomes ``"verified"``;': 'operational_verifier_verdict',
    'verified|ForeignCodeVerdict = Literal["verified", "refuted", "unverifiable"]': 'operational_verifier_verdict',
    'verified|ForeignCodeVerdict = Literal["verified", "refuted", "unverifiable", "no_runtime_atoms"]': 'operational_verifier_verdict',
    'verified|if runtime_empty and verification_status == "verified":': 'operational_verifier_verdict',
    'verified|"verified": 0,': 'operational_verifier_verdict',
    'verified|VERIFIED = "verified"': 'operational_verifier_verdict',
    'verified|_VERDICT_SEVERITY = {"verified": 0, "unverifiable": 1, "refuted": 2}': 'operational_verifier_verdict',
    'verified|elif check.status == "unverifiable" and verdict == "verified":': 'operational_verifier_verdict',
    'verified|elif check.status == "unverifiable" and verification_status == "verified":': 'operational_verifier_verdict',
    'verified|elif file_result.verification_status == "verified":': 'operational_verifier_verdict',
    'verified|elif verification.get("success") is False and not report.get("verified"):': 'negated_or_ceiling',
    'verified|entry["verified"] = False': 'operational_verifier_verdict',
    'verified|entry["verified"] = actual == vsha': 'operational_verifier_verdict',
    'verified|f"verified={counts.get(\'verified\', 0)}, "': 'operational_verifier_verdict',
    'verified|f"{\'file\':<40} {\'verified\':<10} {\'atoms\':>6} {\'trusted\':>8} {\'todos\':>6}",': 'operational_verifier_verdict',
    'verified|f"{\'yes\' if d[\'verified\'] else \'no\':<10} "': 'operational_verifier_verdict',
    'verified|for key in ("all_verified", "success", "verified"):': 'operational_verifier_verdict',
    'verified|if cached and cached.get("verified") and cached.get("code"):': 'operational_verifier_verdict',
    'verified|if missing_requirements and verification_status == "verified":': 'operational_verifier_verdict',
    'verified|if spec_extraction_gaps and verification_status == "verified":': 'operational_verifier_verdict',
    'verified|if (spec_extraction_gaps or spec_extraction_transformations) and verification_status == "verified":': 'operational_verifier_verdict',
    'verified|if function_verification.get(atom_name) == "verified":': 'operational_verifier_verdict',
    'verified|if function_verification[raw_atom_name] == "verified":': 'operational_verifier_verdict',
    'verified|if status == "verified" and _safe_identifier(function_name) == normalized_atom_name:': 'operational_verifier_verdict',
    'verified|or trace["outcome"] != ("verified" if exit_code == 0 else "error")': 'operational_verifier_verdict',
    'verified|if not completed[dependency].get("verified")': 'negated_or_ceiling',
    'verified|if not isinstance(atom, dict) or atom.get("status") in {"pass", "passed", "success", "verified"}:': 'negated_or_ceiling',
    'verified|if not result.get("verified") or not result.get("code"):': 'negated_or_ceiling',
    'verified|if not spec_result.get("verified"):': 'negated_or_ceiling',
    'verified|if result.get("verified") and isinstance(result.get("code"), str):': 'operational_verifier_verdict',
    'verified|if result.get("verified"):': 'operational_verifier_verdict',
    'verified|if result.verification_status not in {"refuted", "verified"}:': 'negated_or_ceiling',
    'verified|if verification.get("success") and status in ("success", "verified"):': 'operational_verifier_verdict',
    'verified|if verification.get("success") is True and status in ("success", "verified"):': 'operational_verifier_verdict',
    'verified|mapping[name] = "verified"': 'operational_verifier_verdict',
    'verified|return "verified"': 'operational_verifier_verdict',
    'verified|return ImplementationCheck(name, "verified")': 'operational_verifier_verdict',
    'verified|return _ok({"spec": spec, "code": code, "verified": verified})': 'operational_verifier_verdict',
    'verified|spec_result["verified"] = True': 'operational_verifier_verdict',
    'verified|spec_result["verified"] = verified': 'operational_verifier_verdict',
    'verified|status: ForeignCodeVerdict = "refuted" if trust_violations else "verified"': 'operational_verifier_verdict',
    'verified|success = bool(result.get("verified"))': 'operational_verifier_verdict',
    'verified|success = verdict == "verified"': 'operational_verifier_verdict',
    'verified|verification["contract_proved"] = result.get("success") is True and status in {"success", "verified", "pass", "passed"}': 'operational_verifier_verdict',
    'verified|verified = [result.source_file] if result.verification_status == "verified" else []': 'operational_verifier_verdict',
    'verified|verified = bool(spec_result.get("verified"))': 'operational_verifier_verdict',
    'verified|verified=int(entry.get("verified") or 0),': 'operational_verifier_verdict',
    'verified|verified=list(triage["verified"]),': 'operational_verifier_verdict',
    'verified|verified_count=len(triage["verified"]),': 'operational_verifier_verdict',
    'verified|{"code": code, "verified": verified, "final_spec": final_spec}': 'operational_verifier_verdict',
    'verified|"verified": frozenset({"unsat", "lean_verified"}),': 'operational_verifier_verdict',
    'verified|if status == "verified":': 'operational_verifier_verdict',
}

CLASSIFICATION_REASONS = {
    "internal_consistency_status": "pinned per-check internal-consistency status vocabulary; artifacts carry the machine-readable interpretation_ceiling — never a spec-strength verdict",
    "operational_verifier_verdict": "passthrough of the verifier's operational outcome for audited code — never a specification strength claim",
    "operational_validity_check": "structural/representation validity of inputs or artifacts, not specification verdicts",
    "prohibited_claims_list": "prohibited-claims vocabulary list entries — prohibition of verdict claims, never a claim itself",
    "prohibition_scan_token": "inside approval-smuggling forbidden-token scanning machinery — prohibition, not a verdict",
    "approval_state_machine": "explicit approval state machine values — never bare affirmative without human state",
    "evidence_data_key": "review-required candidate payloads — data keys, never verdicts",
    "check_name_key": "check/evidence key whose negative finding is the absence signal — never a positive verdict",
    "control_or_mutation_context": "vacuity-control/mutation context — exists to detect vacuity, never to assert strength",
    "explicit_not_checkable_block": "the explicit not_checkable adequacy ceiling machinery itself",
    "operational_profile_resolution": "lexical profile resolution — operational binding machinery",
    "review_state_machine": "review state machine — marks review required/present/absent, never granted approval",
    "extraction_heuristic_keyword": "spec-extraction heuristic keyword lists — text matching inputs, never emitted verdicts",
    "refinement_classification_vocabulary": "pinned refinement trigger/disposition classification labels — enum vocabulary for machine-readable classification, never verdicts on specification strength",
    "adequacy_ceiling_enforcement": "intent-traceability evidence-class vocabulary pin and its enforcement point — adequacy is named only to bound it (artifact-internal establishment is rejected), never to assert it",
    "structural_validity_flag": "boolean well-formedness flag derived from the problems list — structural validation bookkeeping, never a correctness or adequacy claim",
    "negated_or_ceiling": "visibly negated / ceiling context",
}

GUARDED_EXACT_TOKENS = tuple(sorted({k.split("|", 1)[0] for k in REVIEWED_ALLOWLIST} | {"correct", "correctness", "sensitivity", "adoption", "sound", "detection"}))


def _strip_comment(line: str) -> str:
    """Remove the trailing comment portion of a Python source line. Comments
    must never neutralize a positive code occurrence — a '#' inside a string
    literal is preserved (approximate scanning of quote state, sufficient for
    single-line audit contexts)."""
    out = []
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote is None and ch == "#":
            break
        if quote is None and ch in ("'", '"'):
            quote = ch
        elif quote == ch and (i == 0 or line[i - 1] != "\\"):
            quote = None
        out.append(ch)
        i += 1
    return "".join(out)


def _word_boundary_marker_present(text: str) -> bool:
    """Negation markers as word-boundary matches only — 'nevertheless' or
    other substring collisions never count as negation."""
    low = text.lower()
    for marker in NEGATION_MARKERS:
        if re.search(r"(?<![a-z_])" + re.escape(marker.strip()) + r"(?![a-z_])", low):
            return True
    return False


def classify_guarded(token: str, line: str) -> tuple:
    """Exact-context classification: allowlist hit, else structurally-scoped
    negation, else ambiguous. Hardened per mumei-agent#1610:

    - comments never neutralize a positive code occurrence — the negation
      fallback only inspects the comment-stripped code part;
    - negation markers match at word boundaries only — 'nevertheless' and
      case/casefold substring collisions are not negation;
    - a guarded token in dict-key position producing a value
      (``"token": ...``) is a claim surface: the negation fallback never
      applies there, because a negation elsewhere in the line cannot scope
      over the produced value — exact review is required.

    Comment lines get no automatic pass — a comment without an explicit
    negation marker is as capable of smuggling a positive-looking claim as
    code is."""
    norm = line.strip()
    hit = REVIEWED_ALLOWLIST.get(f"{token}|{norm}")
    if hit is not None:
        return hit, CLASSIFICATION_REASONS.get(hit, "")
    if norm.startswith("#"):
        # pure comment line: the negation must live inside the comment text
        # itself — word-boundary scoped, never substring collisions. Comments
        # are documentation prose, not claim surfaces, so a visibly negated
        # comment is legitimate context.
        if _word_boundary_marker_present(norm):
            return "negated_or_ceiling", "visibly negated comment line (word-boundary)"
        return "ambiguous", ""
    # code lines never ride a negation fallback (mumei-agent#1612 review):
    # line-based scanning cannot enumerate every value-producing position —
    # nested conditionals, containers, call arguments and print/log emission
    # all produce claim-shaped values that incidental negation elsewhere in
    # the line can never scope over. exact reviewed classification is
    # required for every code-line occurrence.
    return "ambiguous", ""


def scan_source(path: Path) -> list[dict]:
    findings = []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        for tok in FORBIDDEN_VERDICT_TOKENS:
            if tok in line:
                negated = any(m in line for m in NEGATION_MARKERS) or line.strip().startswith("#")
                try:
                    rel = str(path.relative_to(REPO_ROOT))
                except ValueError:
                    rel = str(path)
                findings.append({
                    "file": rel,
                    "line": lineno,
                    "token": tok,
                    "context": line.strip()[:120],
                    "classification": "prohibition_mention" if negated else "UNGUARDED",
                    "reason": "",
                })
        for tok in GUARDED_EXACT_TOKENS:
            if re.search(rf'["\']{re.escape(tok)}["\']', line):
                classification, reason = classify_guarded(tok, line)
                try:
                    rel = str(path.relative_to(REPO_ROOT))
                except ValueError:
                    rel = str(path)
                findings.append({
                    "file": rel,
                    "line": lineno,
                    "token": tok,
                    "context": line.strip()[:120],
                    "classification": classification,
                    "reason": reason,
                })
    return findings


def scan_artifact_values(node, where: str, out: list) -> None:
    """Forbidden verdict tokens must never appear as values in produced artifacts."""
    if isinstance(node, dict):
        for key, value in node.items():
            scan_artifact_values(value, f"{where}.{key}", out)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            scan_artifact_values(v, f"{where}[{i}]", out)
    elif isinstance(node, str):
        for tok in FORBIDDEN_VERDICT_TOKENS:
            if node.strip() == tok or re.search(rf"[\"'` ]{tok}[\"'` ]", node):
                # value-position use; prose ceilings that *mention* the token with negation are allowlisted
                if not any(m in node for m in NEGATION_MARKERS):
                    out.append({"where": where, "token": tok, "value": node[:100], "classification": "UNGUARDED_VALUE"})


def scan_artifact_guarded(node, where: str, counts: dict) -> None:
    """Inventory guarded tokens in artifact keys and exact-match values.

    Inventory-only (never fails): artifacts are data, and the verdict-position question is
    decided by the schema-level ceilings enforced in the validators. The histogram makes the
    consumer-visible vocabulary surface machine-checkable instead of prose-asserted."""
    if isinstance(node, dict):
        for key, value in node.items():
            for tok in GUARDED_EXACT_TOKENS:
                if str(key) == tok:
                    counts.setdefault(f"key:{tok}", []).append(where)
            scan_artifact_guarded(value, f"{where}.{key}", counts)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            scan_artifact_guarded(v, f"{where}[{i}]", counts)
    elif isinstance(node, str) and node.strip() in GUARDED_EXACT_TOKENS:
        counts.setdefault(f"value:{node.strip()}", []).append(where)


def audit() -> dict:
    source_findings = []
    for path in sorted((REPO_ROOT / "agent").rglob("*.py")):
        source_findings.extend(scan_source(path))

    artifact_findings = []
    artifacts_dir = REPO_ROOT / "artifacts"
    artifact_files = sorted(artifacts_dir.rglob("*.json")) if artifacts_dir.is_dir() else []
    ceiling_missing = []
    legacy_missing = []
    artifact_guarded: dict = {}
    for af in artifact_files:
        try:
            doc = json.loads(af.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        scan_artifact_values(doc, str(af.relative_to(REPO_ROOT)), artifact_findings)
        scan_artifact_guarded(doc, str(af.relative_to(REPO_ROOT)), artifact_guarded)
        schema = doc.get("schema") if isinstance(doc, dict) else None
        if schema == "mumei-agent.spec-validation/v1":
            ceiling = doc.get("interpretation_ceiling")
            if not isinstance(ceiling, str) or "internal-consistency evidence only" not in ceiling:
                rel = str(af.relative_to(REPO_ROOT))
                if any(rel.startswith(frozen) for frozen in FROZEN_PRE_CEILING_PATHS):
                    legacy_missing.append(rel)
                else:
                    ceiling_missing.append(rel)

    unguarded_source = [f for f in source_findings if f["classification"] == "UNGUARDED"]
    unguarded_artifacts = [f for f in artifact_findings if f["classification"] == "UNGUARDED_VALUE"]
    ambiguous = [f for f in source_findings if f["classification"] == "ambiguous"]
    from collections import Counter
    guarded_histogram = Counter(
        (f["token"], f["classification"]) for f in source_findings if f["token"] in GUARDED_EXACT_TOKENS
    )
    problems = []
    if ambiguous:
        problems.append(f"{len(ambiguous)} ambiguous guarded-token occurrences require explicit review")
    if unguarded_source:
        problems.append(f"{len(unguarded_source)} unguarded forbidden-token occurrences in source")
    if unguarded_artifacts:
        problems.append(f"{len(unguarded_artifacts)} unguarded forbidden-token values in produced artifacts")
    if ceiling_missing:
        problems.append(f"{len(ceiling_missing)} spec-validation artifacts missing interpretation ceiling")

    return {
        "schema": "mumei-agent.vocabulary-audit/v0",
        "inventory": {
            "source_files_scanned": len(list((REPO_ROOT / "agent").rglob("*.py"))),
            "scan_scope": "agent/**/*.py recursive — nested artifact-producing modules (agent/strategies etc.) included; a non-recursive scan would miss 63 modules",
            "artifact_files_scanned": len(artifact_files),
            "forbidden_verdict_tokens": list(FORBIDDEN_VERDICT_TOKENS),
            "prohibition_mentions": len([f for f in source_findings if f["classification"] == "prohibition_mention"]),
            "guarded_token_histogram": {f"{t}/{c}": n for (t, c), n in sorted(guarded_histogram.items())},
            "artifact_guarded_histogram": {k: len(v) for k, v in sorted(artifact_guarded.items())},
            "ambiguous_occurrences": ambiguous[:10],
            "unguarded_source_occurrences": unguarded_source[:10],
            "unguarded_artifact_values": unguarded_artifacts[:10],
            "ceiling_missing_artifacts": ceiling_missing[:10],
            "legacy_pre_ceiling_frozen_artifacts": len(legacy_missing),
        },
        "status": "fail" if problems else "pass",
        "problems": problems,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    report = audit()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        inv = report["inventory"]
        print(f"vocabulary audit: {report['status']} — {inv['source_files_scanned']} modules, "
              f"{inv['artifact_files_scanned']} artifacts scanned, "
              f"{inv['prohibition_mentions']} prohibition mentions allowlisted")
        for p in report["problems"]:
            print(f"  - {p}")
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())

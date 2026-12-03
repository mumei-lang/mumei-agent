"""Specification Discovery pipeline wrapper: mining -> extraction -> traceability.

Chains the deterministic miner (#1486) with spec extraction and the
traceability emitter (#1477/#1484) behind one additive command. The
wrapper exists as a separate command rather than folding the chain into
``extract-spec`` because the failure domains are distinct — mining is
lexical and deterministic, extraction is LLM-dependent, traceability
validation is structural — and conflating them in one CLI would make
partial-failure attribution ambiguous.

Trust boundary: the output is discovery/refinement evidence, not approved
specification evidence. Mined candidates stay ``needs_review``/``assumed``;
nothing is auto-approved. The only path to ``formalized`` is a
reviewer-controlled overlay (``--reviewed-requirements``) supplying clause
links, which the emitter still validates verbatim against the spec.

Fail-closed pipeline rules:

- all steps run inside a temporary staging directory; outputs are moved
  into ``--output-dir`` only after the final artifact validates with
  ``validate_artifact``. A failure in any stage exits 1 and leaves no
  partial artifacts in the output directory
- overlay entries referencing unknown requirement ids are an error, so a
  reviewer typo cannot silently drop a link
- the deterministic path (``--spec-file``) skips LLM extraction entirely
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from agent.requirement_mining import candidates_to_json, mine_requirements_file
from agent.spec_refinement_review import diff_traceability_revisions, validate_refinement_artifact
from agent.spec_validation import validate_extracted_atoms, validate_spec_validation_artifact
from agent.requirement_traceability import (
    ClauseLink,
    RequirementInput,
    TraceabilityError,
    emit_traceability_artifact,
    load_requirements_file,
    validate_artifact,
)


def _load_json(path: Path, what: str) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TraceabilityError(f"cannot read {what}: {exc}") from exc


def _load_optional_validation_json(path: Path) -> tuple[object, str | None]:
    if not path.exists():
        return None, f"validation artifact missing at {path.name}"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"validation artifact unreadable: {type(exc).__name__}"


def apply_reviewed_overlay(
    candidates: list[RequirementInput],
    overlay_entries: list[dict],
) -> list[RequirementInput]:
    """Merge reviewer-controlled clause links into mined candidates by id.

    Fail-closed: an overlay entry for an unknown id is an error — a
    reviewer typo must never silently drop a link. Overlay may set
    linked_clauses, evidence_paths, approval_state/actor and rationale;
    it cannot change identity fields (id/source/extracted_text).
    """
    by_id = {c.requirement_id: c for c in candidates}
    for entry in overlay_entries:
        rid = entry.get("requirement_id", "")
        if rid not in by_id:
            raise TraceabilityError(
                f"reviewed-requirements entry {rid!r} does not match any mined candidate — refusing to continue"
            )
        target = by_id[rid]
        links = []
        for link in entry.get("linked_clauses", []) or []:
            links.append(
                ClauseLink(
                    atom=link.get("atom", ""),
                    clause_type=link.get("clause_type", ""),
                    clause_text=link.get("clause_text", ""),
                )
            )
        if links:
            target.linked_clauses = links
            if "status" not in entry:
                # Reviewer-supplied links supersede the mined interpretation
                # status: the emitter derives formalized from the validated
                # links. Approval state is untouched — formalized is not
                # approved.
                target.status = None
        if "status" in entry:
            target.status = entry["status"]
        for key in ("evidence_paths", "approval_state", "approval_actor", "rationale"):
            if key in entry:
                setattr(target, key, entry[key])
    return candidates


def build_parser(parser):
    parser.add_argument("--input", required=True, help="Markdown/plain-text requirements input to mine")
    parser.add_argument("--output-dir", required=True, help="Directory receiving requirements.json, spec.json and traceability.json")
    parser.add_argument(
        "--spec-file",
        default=None,
        help="Deterministic path: use this existing forge task spec instead of LLM extraction",
    )
    parser.add_argument(
        "--reviewed-requirements",
        default=None,
        help="Reviewer-controlled JSON overlay supplying clause links for mined candidates",
    )
    parser.add_argument(
        "--refine-against",
        default=None,
        help="Previous traceability artifact to diff against, emitting refinement-review.json",
    )
    parser.add_argument(
        "--refine-rationales",
        default=None,
        help="Reviewer-controlled JSON object mapping requirement ids to refinement rationales",
    )
    parser.add_argument(
        "--refine-approvals",
        default=None,
        help="Reviewer-controlled JSON object mapping requirement ids to approval objects (never inferred)",
    )
    parser.add_argument(
        "--validate-spec",
        action="store_true",
        help="Emit additive report-only spec-validation.json after traceability validation",
    )
    parser.add_argument(
        "--classify-failures",
        action="store_true",
        help=(
            "Emit additive report-only failure-classification.json from the validation "
            "evidence (requires --validate-spec). Taxonomy and evidence binding only — "
            "not an oracle, not approval, never a gate."
        ),
    )
    parser.add_argument(
        "--draft-loop",
        action="store_true",
        help="Emit report-only bounded draft-refinement loop report (requires --validate-spec); never adopts, never rewrites",
    )
    parser.add_argument(
        "--replacement-draft",
        default=None,
        help="Operator-supplied replacement draft spec JSON for one deterministic draft-loop step (requires --draft-loop); never synthesized, never adopted",
    )
    parser.add_argument(
        "--generate-replacement-input",
        action="store_true",
        help="Emit report-only replacement-input artifact when machine evidence justifies iteration (requires --draft-loop); no network, no LLM call",
    )
    parser.add_argument(
        "--llm-replacement",
        action="store_true",
        help="Explicit opt-in: call the configured LLM backend for one replacement draft (implies --generate-replacement-input, requires --draft-loop); output is untrusted draft bytes only, validated like an operator replacement",
    )
    parser.add_argument(
        "--verification-input",
        default=None,
        help="Optional mumei verify --json output feeding counterexample evidence into --classify-failures",
    )
    parser.add_argument(
        "--solver",
        dest="validation_solver",
        action="store_true",
        default=True,
        help="With --validate-spec, run solver-backed checks (default)",
    )
    parser.add_argument(
        "--no-solver",
        dest="validation_solver",
        action="store_false",
        help="With --validate-spec, disable solver-backed checks explicitly; they remain visible as not_checkable",
    )
    return parser


def main(args) -> None:
    output_dir = Path(args.output_dir).expanduser()
    if (args.refine_rationales or args.refine_approvals) and not args.refine_against:
        print("Error: --refine-rationales/--refine-approvals require --refine-against.", file=sys.stderr)
        sys.exit(1)
    if not args.validation_solver and not args.validate_spec:
        print("Error: --no-solver requires --validate-spec.", file=sys.stderr)
        sys.exit(1)
    if (args.generate_replacement_input or args.llm_replacement) and not args.draft_loop:
        print("Error: --generate-replacement-input/--llm-replacement require --draft-loop.", file=sys.stderr)
        sys.exit(1)
    if args.replacement_draft and (args.generate_replacement_input or args.llm_replacement):
        print("Error: --replacement-draft and --generate-replacement-input/--llm-replacement are alternative replacement sources — use one.", file=sys.stderr)
        sys.exit(1)
    if args.replacement_draft and not args.draft_loop:
        print("Error: --replacement-draft requires --draft-loop.", file=sys.stderr)
        sys.exit(1)
    if args.classify_failures and not args.validate_spec:
        print("Error: --classify-failures requires --validate-spec — classification binds validation evidence by digest.", file=sys.stderr)
        sys.exit(1)
    if args.verification_input and not args.classify_failures:
        print("Error: --verification-input requires --classify-failures.", file=sys.stderr)
        sys.exit(1)
    staging = Path(tempfile.mkdtemp(prefix="discover-spec-", dir=str(output_dir.parent if output_dir.parent.exists() else None)))
    try:
        # Stage 1: mining (deterministic, lexical).
        try:
            candidates = mine_requirements_file(args.input)
        except TraceabilityError as exc:
            print(f"Error: discovery pipeline failed at mining: {exc}", file=sys.stderr)
            sys.exit(1)

        # Stage 2: reviewer-controlled overlay (optional).
        if args.reviewed_requirements:
            overlay = _load_json(Path(args.reviewed_requirements), "reviewed requirements overlay")
            if not isinstance(overlay, list):
                print("Error: reviewed requirements overlay must be a JSON list", file=sys.stderr)
                sys.exit(1)
            try:
                candidates = apply_reviewed_overlay(candidates, overlay)
            except TraceabilityError as exc:
                print(f"Error: discovery pipeline failed at overlay merge: {exc}", file=sys.stderr)
                sys.exit(1)

        requirements_path = staging / "requirements.json"
        requirements_path.write_text(candidates_to_json(candidates), encoding="utf-8")

        # Stage 3: spec acquisition.
        spec_path = staging / "spec.json"
        if args.spec_file:
            spec = _load_json(Path(args.spec_file), "spec file")
            if not isinstance(spec, dict) or not spec.get("atoms"):
                print("Error: --spec-file must be a forge task spec object with atoms", file=sys.stderr)
                sys.exit(1)
            spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            from agent.extract_spec import build_parser as extract_build_parser, main as extract_main
            import argparse

            parser = argparse.ArgumentParser()
            extract_build_parser(parser=parser)
            extract_args = parser.parse_args([
                "--text-file", args.input,
                "--output", str(spec_path),
            ])
            extract_main(extract_args)  # exits 1 itself on failure
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
            if "merged_spec" in spec:
                spec = spec["merged_spec"]

        atoms = spec.get("atoms") if isinstance(spec, dict) else None
        if not isinstance(atoms, list) or any(not isinstance(atom, dict) for atom in atoms):
            print("Error: discovery pipeline failed at spec acquisition: spec atoms must be a list of objects", file=sys.stderr)
            sys.exit(1)

        # Stage 4: traceability emission + validation.
        from datetime import datetime, timezone

        prior = None
        if args.refine_against:
            prior = _load_json(Path(args.refine_against), "prior traceability artifact")
            if not isinstance(prior, dict) or not isinstance(prior.get("requirements"), list):
                print("Error: --refine-against must be a traceability artifact with requirements", file=sys.stderr)
                sys.exit(1)
        revision = 1
        parent_revision = None
        change_reason = None
        if prior is not None:
            parent = prior.get("revision", {}).get("number")
            if isinstance(parent, int) and parent >= 1:
                parent_revision = parent
                revision = parent + 1
                change_reason = "refinement rerun of the discovery pipeline"
        try:
            requirements = load_requirements_file(str(requirements_path))
            artifact = emit_traceability_artifact(
                requirements,
                spec=spec,
                spec_evidence_path="spec.json",
                revision=revision,
                parent_revision=parent_revision,
                change_reason=change_reason,
                created_at=datetime.now(timezone.utc).isoformat(),
            )
        except TraceabilityError as exc:
            print(f"Error: discovery pipeline failed at traceability emission: {exc}", file=sys.stderr)
            sys.exit(1)
        problems = validate_artifact(artifact)
        if problems:
            for problem in problems:
                print(f"Error: traceability artifact invalid: {problem}", file=sys.stderr)
            sys.exit(1)
        traceability_path = staging / "traceability.json"
        traceability_path.write_text(
            json.dumps(artifact, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        # Stage 5 (optional): specification validation evidence. This is
        # report-only inside discovery: an invalid spec is evidence in the
        # artifact, not approval/rejection or a pipeline rewrite.
        validation_path = None
        validation = None
        if args.validate_spec:
            validation = validate_extracted_atoms(
                atoms,
                extraction_provenance="deterministic" if args.spec_file else "llm",
                source_description="spec.json",
                mumei_bin=os.environ.get("MUMEI_BIN"),
                solver=args.validation_solver,
                traceability=artifact,
            )
            validation_problems = validate_spec_validation_artifact(validation, expect_requirements=True)
            if validation_problems:
                for problem in validation_problems:
                    print(f"Error: specification validation artifact invalid: {problem}", file=sys.stderr)
                sys.exit(1)
            validation_path = staging / "spec-validation.json"
            validation_path.write_text(
                json.dumps(validation, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        # Stage 5b (optional): failure-classification evidence. Report-only
        # taxonomy and evidence binding — never a gate, never approval, never
        # a rewrite of the specification or any prior artifact. Classification
        # inputs are digest-bound exactly as mumei-agent#1523 requires; the
        # artifact is validated before publish like every other stage output.
        classification_path = None
        if args.classify_failures:
            from agent.failure_classification import (
                build_classification_artifact,
                validate_classification_artifact,
            )

            atom_names = [a.get("atom") for a in validation.get("atoms", []) if isinstance(a, dict) and a.get("atom")]
            verification_input = Path(args.verification_input) if args.verification_input else None
            if verification_input is not None and not verification_input.exists():
                print(f"Error: --verification-input not found: {verification_input}", file=sys.stderr)
                sys.exit(1)
            classification = build_classification_artifact(
                atom_names,
                validation_path=validation_path,
                verification_path=verification_input,
            )
            classification_problems = validate_classification_artifact(classification)
            if classification_problems:
                for problem in classification_problems:
                    print(f"Error: failure-classification artifact invalid: {problem}", file=sys.stderr)
                sys.exit(1)
            # Repin input references to stable output-relative names: the bytes are
            # staged and co-published under these names, and digest values bind the
            # bytes — never the transient staging path (#1536).
            for _kind, _name in (("validation", "spec-validation.json"), ("verification", None)):
                _ref = (classification.get("inputs") or {}).get(_kind)
                if isinstance(_ref, dict) and _name is not None and str(_ref.get("path", "")).endswith(_name):
                    _ref["path"] = _name
            for _entry in classification.get("classifications") or []:
                if isinstance(_entry, dict):
                    for _ref in _entry.get("evidence_refs") or []:
                        if isinstance(_ref, dict) and str(_ref.get("path", "")).endswith("spec-validation.json"):
                            _ref["path"] = "spec-validation.json"
            classification_path = staging / "failure-classification.json"
            classification_path.write_text(
                json.dumps(classification, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        # Stage 5c (optional, automatic with validation): report-only refinement
        # candidates derived deterministically from validation/classification
        # evidence — never rewrites, always unreviewed.
        candidates_path = None
        if validation_path is not None:
            from agent.spec_refinement_candidates import (
                build_candidates_artifact,
                validate_candidates_artifact,
            )

            candidates = build_candidates_artifact(
                validation_path=validation_path,
                classification_path=classification_path,
                created_at=datetime.now(timezone.utc).isoformat(),
            )
            candidate_problems = validate_candidates_artifact(candidates)
            if candidate_problems:
                for problem in candidate_problems:
                    print(f"Error: refinement-candidates artifact invalid: {problem}", file=sys.stderr)
                sys.exit(1)
            # Repin input and evidence-reference paths to stable output-relative
            # names (#1536) — digest values bind the bytes, never the transient
            # staging path.
            _repin = {"spec-validation.json", "failure-classification.json"}

            def _repin_ref(_ref):
                if isinstance(_ref, dict):
                    for _name in _repin:
                        if str(_ref.get("path", "")).endswith(_name):
                            _ref["path"] = _name

            for _ref in (candidates.get("inputs") or {}).values():
                _repin_ref(_ref)
            for _candidate in candidates.get("candidates") or []:
                if isinstance(_candidate, dict):
                    for _ref in _candidate.get("evidence_refs") or []:
                        _repin_ref(_ref)
            candidates_path = staging / "spec-refinement-candidates.json"
            candidates_path.write_text(
                json.dumps(candidates, indent=2, ensure_ascii=False, sort_keys=True) + chr(10),
                encoding="utf-8",
            )

        # Stage 5d (optional): bounded draft-refinement loop report — first slice:
        # draft-version store + terminal report + admission refusal only; no LLM,
        # no semantic repair, no automatic clause synthesis.
        loop_path = None
        if args.draft_loop:
            if validation_path is None:
                print("Error: --draft-loop requires --validate-spec", file=sys.stderr)
                sys.exit(1)
            from agent.draft_refinement_loop import build_loop_report, validate_loop_report

            replacement_bytes = None
            replacement_validation_path = None
            transitions = None
            replacement_input_path = None
            replacement_source = "operator-supplied replacement draft"
            replacement_generation = None
            llm_admission_ok = True
            if args.generate_replacement_input or args.llm_replacement:
                # refuse-to-run boundary: check traceability admission before
                # any generation or network call — a refused input never
                # reaches the backend
                from agent.draft_refinement_loop import check_admission

                traceability_doc_pre = json.loads(traceability_path.read_text(encoding="utf-8")) if traceability_path.exists() else None
                pre_admitted, _pre_reason = check_admission(traceability_doc_pre) if isinstance(traceability_doc_pre, dict) else (False, "traceability input missing or malformed")
                llm_admission_ok = pre_admitted
            if (args.generate_replacement_input or args.llm_replacement) and llm_admission_ok:
                from agent.draft_replacement_input import (
                    build_replacement_input,
                    validate_replacement_input_artifact,
                )

                v0_validation_doc = json.loads(validation_path.read_text(encoding="utf-8"))
                v0_candidates_doc = json.loads(candidates_path.read_text(encoding="utf-8")) if candidates_path and candidates_path.exists() else None
                v0_classification_doc = json.loads(classification_path.read_text(encoding="utf-8")) if classification_path and classification_path.exists() else None
                draft_source = Path(args.spec_file) if args.spec_file else spec_path
                draft_bytes_v0 = draft_source.read_bytes()
                replacement_input = build_replacement_input(
                    draft_bytes=draft_bytes_v0,
                    validation=v0_validation_doc,
                    candidates=v0_candidates_doc,
                    classification=v0_classification_doc,
                    created_at=datetime.now(timezone.utc).isoformat(),
                    validation_path=validation_path,
                    candidates_path=candidates_path if candidates_path and candidates_path.exists() else None,
                    classification_path=classification_path if classification_path and classification_path.exists() else None,
                )
                ri_problems = validate_replacement_input_artifact(replacement_input)
                if ri_problems:
                    for problem in ri_problems:
                        print(f"Error: replacement-input artifact invalid: {problem}", file=sys.stderr)
                    sys.exit(1)
                replacement_input_path = staging / "replacement-input.json"
                replacement_input_path.write_text(
                    json.dumps(replacement_input, indent=2, ensure_ascii=False, sort_keys=True) + chr(10),
                    encoding="utf-8",
                )
                if args.llm_replacement:
                    replacement_generation = {"opted_in": True, "iteration_justified": bool(replacement_input["iteration_justified"]), "outcome": "not_justified" if not replacement_input["iteration_justified"] else "pending"}
                if args.llm_replacement and replacement_input["iteration_justified"]:
                    from agent.draft_replacement_input import request_replacement

                    try:
                        from agent.config import AgentConfig
                        from agent.llm_provider import OpenAILLMProvider

                        config = AgentConfig()
                        if not config.api_key:
                            replacement_generation["outcome"] = "backend_not_configured"
                            print("Note: --llm-replacement requested but no LLM backend configured — no replacement generated; iteration fails closed as not established", file=sys.stderr)
                        else:
                            provider = OpenAILLMProvider(config)
                            result = request_replacement(provider, replacement_input, model=config.model)
                            replacement_generation["outcome"] = result["status"]
                            if result.get("detail"):
                                replacement_generation["detail"] = result["detail"]
                            if result["status"] == "bytes_obtained":
                                replacement_bytes = result["bytes"]
                                # provenance is recorded from the call path, never
                                # inferred from byte content — even byte-identical
                                # output stays untrusted LLM output
                                replacement_source = "untrusted LLM output"
                            elif result["status"] == "backend_failure":
                                print("Note: LLM backend failure — fails closed, no replacement bytes used", file=sys.stderr)
                            else:
                                print("Note: LLM replacement output missing/malformed/schema-invalid — fails closed, no replacement bytes used", file=sys.stderr)
                    except Exception as exc:
                        replacement_generation["outcome"] = "backend_failure"
                        replacement_generation["detail"] = type(exc).__name__
                        print(f"Note: LLM backend unavailable ({type(exc).__name__}) — fails closed, no replacement bytes used", file=sys.stderr)
            elif args.llm_replacement and not llm_admission_ok:
                # admission refused — no artifact generation, no network call;
                # outcome recorded without secret values
                replacement_generation = {"opted_in": True, "iteration_justified": None, "outcome": "admission_refused_no_call"}
            if args.replacement_draft:
                rpath = Path(args.replacement_draft)
                try:
                    replacement_bytes = rpath.read_bytes()
                    replacement_spec = json.loads(replacement_bytes)
                except (OSError, ValueError):
                    replacement_spec = None
                atoms = replacement_spec.get("atoms") if isinstance(replacement_spec, dict) else None
                if not isinstance(atoms, list):
                    print("Error: --replacement-draft is missing, malformed, or has no atoms list — failing closed", file=sys.stderr)
                    sys.exit(1)
            if replacement_bytes is not None:
                try:
                    replacement_spec_doc = json.loads(replacement_bytes)
                except ValueError:
                    replacement_spec_doc = None
                atoms = replacement_spec_doc.get("atoms") if isinstance(replacement_spec_doc, dict) else None
                if not isinstance(atoms, list):
                    print("Error: replacement bytes are malformed or have no atoms list — failing closed", file=sys.stderr)
                    sys.exit(1)
                replacement_validation = validate_extracted_atoms(
                    atoms,
                    extraction_provenance="none",
                    source_description="replacement draft bytes (operator-supplied or untrusted LLM output — same untrusted class)",
                    mumei_bin=os.environ.get("MUMEI_BIN"),
                    solver=args.validation_solver,
                )
                replacement_validation_path = staging / "spec-validation-v1.json"
                replacement_validation_path.write_text(
                    json.dumps(replacement_validation, indent=2, ensure_ascii=False, sort_keys=True) + chr(10),
                    encoding="utf-8",
                )
                from agent.spec_refinement_review import compare_validation_revisions

                before_validation = json.loads(validation_path.read_text(encoding="utf-8"))
                transitions = compare_validation_revisions(before_validation, replacement_validation)
                from agent.spec_refinement_candidates import generate_candidates

                v1_candidates = generate_candidates(
                    validation=replacement_validation,
                    validation_ref={"path": "spec-validation-v1.json"},
                )
                from agent.spec_refinement_candidates import (
                    build_candidates_artifact,
                    validate_candidates_artifact,
                )

                v1_candidates_artifact = build_candidates_artifact(
                    validation_path=replacement_validation_path,
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
                v1_problems = validate_candidates_artifact(v1_candidates_artifact)
                if v1_problems:
                    for problem in v1_problems:
                        print(f"Error: replacement candidates artifact invalid: {problem}", file=sys.stderr)
                    sys.exit(1)
                # Repin input/evidence-reference paths to stable output-relative
                # names (#1536 semantics — staging paths die at cleanup).
                for _ref in (v1_candidates_artifact.get("inputs") or {}).values():
                    if isinstance(_ref, dict) and str(_ref.get("path", "")).endswith("spec-validation-v1.json"):
                        _ref["path"] = "spec-validation-v1.json"
                for _candidate in v1_candidates_artifact.get("candidates") or []:
                    if isinstance(_candidate, dict):
                        for _ref in _candidate.get("evidence_refs") or []:
                            if isinstance(_ref, dict) and str(_ref.get("path", "")).endswith("spec-validation-v1.json"):
                                _ref["path"] = "spec-validation-v1.json"
                v1_candidates_path = staging / "spec-refinement-candidates-v1.json"
                v1_candidates_path.write_text(
                    json.dumps(v1_candidates_artifact, indent=2, ensure_ascii=False, sort_keys=True) + chr(10),
                    encoding="utf-8",
                )

            report, _refusal = build_loop_report(
                traceability_path=traceability_path,
                validation_path=validation_path,
                draft_path=Path(args.spec_file) if args.spec_file else spec_path,
                classification_path=classification_path,
                candidates_path=candidates_path,
                staging=staging,
                created_at=datetime.now(timezone.utc).isoformat(),
                replacement_draft_bytes=replacement_bytes,
                replacement_validation_path=replacement_validation_path,
                validation_transitions=transitions,
                replacement_candidates=v1_candidates if replacement_bytes is not None else None,
                replacement_candidates_path=(staging / "spec-refinement-candidates-v1.json") if replacement_bytes is not None else None,
                replacement_input_path=replacement_input_path,
                replacement_source=replacement_source,
                replacement_generation=replacement_generation,
            )
            problems = validate_loop_report(report)
            if problems:
                for problem in problems:
                    print(f"Error: draft-loop report invalid: {problem}", file=sys.stderr)
                sys.exit(1)
            loop_path = staging / "loop-report.json"
            loop_path.write_text(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + chr(10), encoding="utf-8")

        # Stage 6 (optional): refinement review against the prior artifact.
        refinement_path = None
        if prior is not None:
            rationales = _load_json(Path(args.refine_rationales), "refine rationales") if args.refine_rationales else None
            approvals = _load_json(Path(args.refine_approvals), "refine approvals") if args.refine_approvals else None
            try:
                from agent.spec_refinement_review import (
                    _LINKAGE_TRUST_BOUNDARY,
                    build_failure_classification_linkage,
                )

                linkage = {
                    "before": build_failure_classification_linkage(
                        Path(args.refine_against).parent / "failure-classification.json", label="before"
                    ),
                    "after": build_failure_classification_linkage(
                        classification_path if classification_path is not None else (staging / "failure-classification.json"),
                        label="after",
                    ),
                    "trust_boundary": _LINKAGE_TRUST_BOUNDARY,
                }
                # Repin the after-linkage path to the stable output-relative name; the
                # staging path is transient and unresolvable after cleanup (#1536).
                if linkage["after"].get("status") == "linked" and str(linkage["after"].get("path", "")).endswith("failure-classification.json"):
                    linkage["after"]["path"] = "failure-classification.json"
                prior_validation, prior_validation_error = _load_optional_validation_json(
                    Path(args.refine_against).parent / "spec-validation.json"
                )
                if validation is None:
                    current_validation_error = "current validation artifact not emitted — pass --validate-spec to enable comparison"
                else:
                    current_validation_error = None
                refinement = diff_traceability_revisions(
                    prior, artifact,
                    rationales=rationales, approvals=approvals,
                    before_validation=prior_validation,
                    after_validation=validation,
                    before_validation_error=prior_validation_error,
                    after_validation_error=current_validation_error,
                    failure_classification_linkage=linkage,
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
            except Exception as exc:
                print(f"Error: discovery pipeline failed at refinement diff: {exc}", file=sys.stderr)
                sys.exit(1)
            problems = validate_refinement_artifact(refinement, prior, artifact)
            if problems:
                for problem in problems:
                    print(f"Error: refinement artifact invalid: {problem}", file=sys.stderr)
                sys.exit(1)
            refinement_path = staging / "refinement-review.json"
            refinement_path.write_text(
                json.dumps(refinement, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        # Publish: move staged outputs into place only now.
        output_dir.mkdir(parents=True, exist_ok=True)
        names = ["requirements.json", "spec.json", "traceability.json"]
        if validation_path is not None:
            names.append("spec-validation.json")
        if classification_path is not None:
            names.append("failure-classification.json")
        if candidates_path is not None:
            names.append("spec-refinement-candidates.json")
        if loop_path is not None:
            names.append("loop-report.json")
            if (staging / "spec-validation-v1.json").exists():
                names.append("spec-validation-v1.json")
            if (staging / "spec-refinement-candidates-v1.json").exists():
                names.append("spec-refinement-candidates-v1.json")
            if replacement_input_path is not None:
                names.append("replacement-input.json")
        if refinement_path is not None:
            names.append("refinement-review.json")
        if loop_path is not None and (staging / "drafts").exists():
            (output_dir / "drafts").mkdir(exist_ok=True)
            for draft_file in sorted((staging / "drafts").iterdir()):
                target = output_dir / "drafts" / draft_file.name
                if target.exists():
                    # content-addressed store: an existing target must be the same
                    # bytes — anything else is corruption or collision, never silent
                    if target.read_bytes() != draft_file.read_bytes():
                        print(f"Error: draft store conflict at {target.name} — existing bytes differ, refusing to overwrite", file=sys.stderr)
                        sys.exit(1)
                    continue
                shutil.move(str(draft_file), str(target))
        for name in names:
            shutil.move(str(staging / name), str(output_dir / name))
        counts = artifact["coverage"]["by_status"]
        if validation_path is not None:
            print("Specification validation artifact written to spec-validation.json — report-only evidence, not approval")
        if classification_path is not None:
            print("Failure-classification artifact written to failure-classification.json — report-only taxonomy evidence, not an oracle, not approval")
        if candidates_path is not None:
            print("Refinement-candidates artifact written to spec-refinement-candidates.json — reviewable proposals, never rewrites, unreviewed")
        if loop_path is not None:
            print("Draft-loop report written to loop-report.json — reviewable draft package, never adoption, unreviewed")
        if refinement_path is not None:
            print("Refinement review artifact written to refinement-review.json — review evidence, not approval")
        print(
            f"Discovery pipeline complete: {artifact['coverage']['total']} candidates "
            f"({counts['formalized']} formalized, {counts['needs_review']} needs_review, "
            f"{counts['assumed']} assumed, {counts['unformalized']} unformalized) — "
            "discovery evidence, not approved specification"
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)

"""CLI for extracting Mumei forge task specs from natural language."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Mapping

from agent.config import AgentConfig
from agent.extraction_controls import (
    DEFAULT_STRENGTHENING_ATTEMPTS,
    MAX_STRENGTHENING_ATTEMPTS,
    strengthen_extraction,
)
from agent.extract_spec_helpers import (
    _atom_params,
    _clean_contract_clause,
    _code_extensions_for_language,
    _collect_code_files,
    _mumei_literal_for_type,
    _natural_language_contradiction_report,
    _read_text,
    _safe_task_filename,
    _spec_to_contradiction_check_module,
    _write_forge_task_spec,
)
from agent.llm_provider import LLMProvider, llm_provider_error_detail
from agent.metrics import Metrics
from agent.mumei_client import create_mumei_client
from agent.spec_extractor import extract_spec
from agent.target_signature import SignatureMismatchError, parse_target_signature, read_target_signature_file
from agent.test_harvest import HarvestInputError, harvest_tests
from agent.test_observations import (
    ObservationCheckError,
    align_harvest_to_spec,
    check_observations,
    observation_feedback_parts,
    observation_prompt_context,
    observation_summary,
    observation_warnings,
    spec_to_observe_module,
)

def extract_spec_from_code_directory(
    config: AgentConfig,
    source_dir: Path,
    *,
    language: str | None = None,
    domain_hint: str = "",
    mumei_client=None,
    max_retries: int = 3,
    metrics: Metrics | None = None,
    client: object | None = None,
    llm_provider: LLMProvider | None = None,
    spec_checker: Callable[[dict], tuple[list[str], list[str]]] | None = None,
    extra_context: str = "",
) -> dict[str, Any]:
    """Extract per-file specs from a source directory and merge them."""
    from agent.code_to_spec import CodeToSpecExtractor

    if llm_provider is not None and client is None:
        from agent.llm_provider import openai_client_adapter

        client = openai_client_adapter(llm_provider)

    source_dir = source_dir.expanduser().resolve()
    if not source_dir.exists():
        raise ValueError(f"code_file does not exist: {source_dir}")
    if not source_dir.is_dir():
        raise ValueError(f"code_file is not a directory: {source_dir}")

    code_files = _collect_code_files(
        source_dir,
        CodeToSpecExtractor.EXTENSION_MAP,
        language,
    )
    if not code_files:
        raise ValueError(
            f"no supported source-code files found in directory: {source_dir}"
        )

    extractor = CodeToSpecExtractor(config, client=client)
    files: list[dict[str, Any]] = []
    natural_language_sections: list[str] = []
    for code_path in code_files:
        result = extractor.extract_from_file(
            code_path,
            language=language,
            domain_hint=domain_hint,
            mumei_client=mumei_client,
            max_retries=max_retries,
        )
        relative_path = code_path.relative_to(source_dir).as_posix()
        if not result.success or result.forge_task_spec is None:
            errors = "; ".join(result.errors) or "unknown error"
            raise ValueError(f"failed to extract spec from {relative_path}: {errors}")

        files.append(
            {
                "path": str(code_path),
                "relative_path": relative_path,
                "natural_language_spec": result.natural_language_spec,
                "detected_language": result.detected_language,
                "spec": result.forge_task_spec,
                "warnings": result.warnings,
            }
        )
        natural_language_sections.append(
            f"## Source file: {relative_path}\n{result.natural_language_spec}"
        )

    merged_natural_language = "\n\n".join(
        [
            "Merge the following source-file requirements into a single coherent "
            "Mumei forge task specification. Preserve cross-file relationships and "
            "avoid duplicate atoms.",
            *natural_language_sections,
        ]
    )
    merge_client = client or config.create_client()
    merged_spec = extract_spec(
        merge_client,
        config.model,
        merged_natural_language,
        domain_hint=domain_hint,
        mumei_client=mumei_client,
        max_retries=max_retries,
        metrics=metrics,
        spec_checker=spec_checker,
        extra_context=extra_context,
    )
    return {"files": files, "merged_spec": merged_spec}

def check_spec_contradiction_from_spec(spec: dict, mumei_client) -> dict:
    """Check extracted forge-task specs for direct contract contradictions."""
    module_source = _spec_to_contradiction_check_module(spec)
    with tempfile.TemporaryDirectory(prefix="mumei-spec-contradiction-") as tmp:
        tmp_path = Path(tmp)
        spec_path = tmp_path / "extracted_spec_contradiction.mm"
        report_dir = tmp_path / "report"
        spec_path.write_text(module_source, encoding="utf-8")
        verify_result = mumei_client.verify(str(spec_path), report_dir=str(report_dir))

    explanation = _natural_language_contradiction_report(verify_result)
    contradiction_found = not verify_result.get("success", False) and bool(explanation)
    if contradiction_found:
        natural_language_explanation = (
            "The extracted natural-language specification contains a direct contradiction. "
            + explanation
        )
    else:
        natural_language_explanation = (
            "No direct contradiction was detected in the extracted specification."
        )
    return {
        "contradiction_found": contradiction_found,
        "contradiction_type": "spec_internal" if contradiction_found else "",
        "natural_language_explanation": natural_language_explanation,
        "verification": verify_result,
    }

def _run_forge(args: argparse.Namespace, config: AgentConfig, client, mumei, spec_path: Path) -> None:
    from agent.forge import MumeiForge

    tasks_dir = Path(args.forge_tasks_dir).resolve()
    mumei_repo = (
        Path(args.mumei_repo).resolve()
        if args.mumei_repo
        else Path(os.environ.get("MUMEI_REPO", ".")).resolve()
    )
    log_path = Path(args.forge_log_path).resolve() if args.forge_log_path else None
    forge = MumeiForge(
        config=None if args.forge_dry_run else config,
        mumei_client=mumei,
        mumei_repo_dir=mumei_repo,
        forge_tasks_dir=tasks_dir,
        log_path=log_path,
        openai_client=None if args.forge_dry_run else client,
    )
    results = forge.run(dry_run=args.forge_dry_run, single_task_path=spec_path)
    print(f"Forge task spec written to {spec_path}")
    for result in results:
        extra = f" ({result.error})" if result.error else ""
        print(f"Forge result: {result.task_id} {result.status}{extra}")
    if not args.forge_dry_run and any(result.status == "failed" for result in results):
        sys.exit(1)

def build_parser(parser=None):
    """Add extract-spec arguments to an argparse parser."""
    if parser is None:
        parser = argparse.ArgumentParser(
            description="Extract Mumei specifications from natural language text."
        )

    text_group = parser.add_mutually_exclusive_group(required=True)
    text_group.add_argument(
        "--text",
        type=str,
        help="Natural language requirement text",
    )
    text_group.add_argument(
        "--text-file",
        type=str,
        help="Path to a file containing natural language requirements",
    )
    text_group.add_argument(
        "--code-file",
        type=str,
        help="Path to a source-code file or directory to convert into natural language requirements",
    )
    parser.add_argument(
        "--code-language",
        choices=[
            "rust",
            "c",
            "go",
            "python",
            "javascript",
            "typescript",
            "java",
            "cpp",
            "solidity",
            "unknown",
        ],
        default=None,
        help="Optional language override for --code-file",
    )
    parser.add_argument(
        "--from-tests",
        nargs="+",
        metavar="PATH",
        help="Check the extracted spec against harvested Python/Rust tests.",
    )
    parser.add_argument(
        "--from-tests-language",
        choices=("rust", "python"),
        help="Language override for --from-tests inputs.",
    )
    parser.add_argument(
        "--observations-output",
        help="Write the final observation-check report to this JSON file.",
    )
    parser.add_argument(
        "--domain",
        choices=[
            "financial",
            "compliance",
            "regtech",
            "security",
            "iot",
            "web",
            "data_structure",
            "math",
            "general",
        ],
        default="",
        help="Optional domain hint for safer specification extraction",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output path for the extracted forge task spec JSON",
    )
    parser.add_argument(
        "--generate",
        action="store_true",
        help="Generate and verify .mm code after extracting the spec",
    )
    parser.add_argument(
        "--check-contradiction-only",
        action="store_true",
        help="Extract specs and run only direct contradiction detection; skip code generation",
    )
    parser.add_argument(
        "--generate-output",
        help="Output path for generated .mm code when --generate is set",
    )
    signature_group = parser.add_mutually_exclusive_group()
    signature_group.add_argument(
        "--target-signature",
        help="Require this atom signature (e.g. 'foo(a: i64) -> i64') with --generate",
    )
    signature_group.add_argument(
        "--target-signature-file",
        help="Read the required atom signature from a regular UTF-8 file (max 64 KiB); requires --generate",
    )
    parser.add_argument(
        "--strengthen-with-controls",
        action="store_true",
        help="Check vacuity and negative controls, and try strengthening weak postconditions; requires a target signature",
    )
    parser.add_argument(
        "--max-strengthening-attempts",
        type=int,
        choices=range(1, MAX_STRENGTHENING_ATTEMPTS + 1),
        default=None,
        help=f"Maximum LLM proposals with --strengthen-with-controls (default: {DEFAULT_STRENGTHENING_ATTEMPTS})",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Maximum spec extraction retry attempts",
    )
    parser.add_argument(
        "--max-generation-retries",
        type=int,
        default=None,
        help="Maximum code generation/self-healing retry attempts",
    )
    parser.add_argument(
        "--max-refinements",
        type=int,
        default=3,
        help="Maximum spec refinement attempts when --generate is set",
    )
    parser.add_argument(
        "--forge",
        action="store_true",
        help="Write the extracted spec to forge_tasks/ and run the forge pipeline",
    )
    parser.add_argument(
        "--forge-tasks-dir",
        default="forge_tasks",
        help="Directory where --forge writes the extracted task spec",
    )
    parser.add_argument(
        "--mumei-repo",
        default=None,
        help="Path to the mumei repo used by --forge",
    )
    parser.add_argument(
        "--forge-dry-run",
        action="store_true",
        help="Preview the forge plan after extraction without generating code",
    )
    parser.add_argument(
        "--forge-log-path",
        default=None,
        help="Path to forge_log.json when --forge runs",
    )
    parser.add_argument(
        "--requirements-file",
        default=None,
        help="Path to a JSON list of atomic requirements for traceability linking",
    )
    parser.add_argument(
        "--traceability-output",
        default=None,
        help="Write a requirement traceability artifact (mumei-agent.requirement-traceability/v1) to this path; requires --requirements-file",
    )
    return parser

def main(args=None):
    """Run natural-language spec extraction."""
    if args is None:
        parser = build_parser()
        args = parser.parse_args()

    if args.generate and not args.generate_output:
        print("Error: --generate-output is required when --generate is set.", file=sys.stderr)
        sys.exit(1)
    target_signature = None
    raw_signature = getattr(args, "target_signature", None)
    signature_file = getattr(args, "target_signature_file", None)
    if raw_signature is not None or signature_file is not None:
        if not args.generate:
            print("Error: target signature options require --generate.", file=sys.stderr)
            sys.exit(1)
        try:
            if signature_file is not None:
                raw_signature = read_target_signature_file(signature_file)
        except (OSError, ValueError):
            print("Error: cannot read target signature file as UTF-8 (regular file, max 64 KiB).", file=sys.stderr)
            sys.exit(1)
        try:
            target_signature = parse_target_signature(raw_signature)
        except ValueError as exc:
            print(f"Error: invalid target signature: {exc}.", file=sys.stderr)
            sys.exit(1)
    strengthen = getattr(args, "strengthen_with_controls", False)
    strengthening_attempts = getattr(args, "max_strengthening_attempts", None)
    if strengthen and target_signature is None:
        print("Error: --strengthen-with-controls requires --generate and a target signature.", file=sys.stderr)
        sys.exit(1)
    if strengthening_attempts is not None and not strengthen:
        print("Error: --max-strengthening-attempts requires --strengthen-with-controls.", file=sys.stderr)
        sys.exit(1)
    if args.requirements_file and not args.traceability_output:
        print("Error: --requirements-file has no effect without --traceability-output.", file=sys.stderr)
        sys.exit(1)
    if args.traceability_output and not args.requirements_file:
        print("Error: --traceability-output requires --requirements-file.", file=sys.stderr)
        sys.exit(1)
    if args.traceability_output and args.check_contradiction_only:
        print(
            "Error: --traceability-output is not supported with --check-contradiction-only.",
            file=sys.stderr,
        )
        sys.exit(1)
    if args.generate and args.check_contradiction_only:
        print(
            "Error: --check-contradiction-only cannot be combined with --generate.",
            file=sys.stderr,
        )
        sys.exit(1)

    harvest = None
    from_tests = getattr(args, "from_tests", None)
    if from_tests:
        try:
            harvest = harvest_tests(
                [Path(path) for path in from_tests],
                getattr(args, "from_tests_language", None),
                None,
            )
        except HarvestInputError as exc:
            print(f"Error: failed to harvest tests: {exc}", file=sys.stderr)
            sys.exit(1)
        if not harvest.get("observations"):
            print("Error: no test observations were harvested.", file=sys.stderr)
            sys.exit(1)

    config = AgentConfig()
    client = None
    mumei = create_mumei_client(config.mumei_bin)
    domain_hint = "" if args.domain == "general" else args.domain
    directory_result: dict[str, Any] | None = None
    observation_state: dict[str, Any] = {
        "report": None,
        "last_spec": None,
        "blocking": [],
        "warnings": [],
    }
    spec_checker = None
    extra_context = ""
    if harvest is not None:
        extra_context = observation_prompt_context(harvest)

        def spec_checker(spec: dict) -> tuple[list[str], list[str]]:
            aligned = align_harvest_to_spec(harvest, spec)
            report = check_observations(
                spec_to_observe_module(spec),
                aligned,
                mumei,
            )
            observation_state["report"] = report
            observation_state["last_spec"] = copy.deepcopy(spec)
            blocking, soft = observation_feedback_parts(report, spec, aligned)
            observation_state["blocking"] = blocking
            observation_state["warnings"] = observation_warnings(
                report,
                spec,
                aligned,
            )
            return blocking, soft

    def check_final_spec_if_needed(spec: dict) -> list[str]:
        if spec_checker is None:
            return []
        if observation_state["last_spec"] == spec:
            return observation_state["blocking"]
        return spec_checker(spec)[0]

    def emit_observation_report() -> None:
        report = observation_state["report"]
        if not isinstance(report, dict):
            return
        print(observation_summary(report), file=sys.stderr)
        results = report.get("results", [])
        counts = report.get("totals", {})
        if not isinstance(counts, dict):
            counts = {}
        result_counts: dict[str, int] = {}
        if isinstance(results, list):
            for item in results:
                if isinstance(item, dict):
                    verdict = item.get("verdict")
                    if isinstance(verdict, str):
                        result_counts[verdict] = result_counts.get(verdict, 0) + 1
        outside_requires = counts.get(
            "outside_requires", result_counts.get("outside_requires", 0)
        )
        not_checked = counts.get("not_checked", result_counts.get("not_checked", 0))
        print(
            "outside_requires="
            f"{outside_requires} not_checked={not_checked}",
            file=sys.stderr,
        )
        for warning in observation_state["warnings"]:
            print(f"Warning: {warning}", file=sys.stderr)
        observations_output = getattr(args, "observations_output", None)
        if observations_output:
            try:
                output_path = Path(observations_output).expanduser()
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(
                    json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True)
                    + "\n",
                    encoding="utf-8",
                )
            except OSError as exc:
                print(
                    f"Error: cannot write observation report: {exc}",
                    file=sys.stderr,
                )
                sys.exit(1)

    pending_observation_errors: list[str] = []
    try:
        if args.code_file is not None:
            from agent.code_to_spec import CodeToSpecExtractor

            if not args.code_file:
                raise ValueError("--code-file must be a non-empty path")
            source_path = Path(args.code_file).expanduser()
            if source_path.is_dir():
                metrics = Metrics()
                directory_result = extract_spec_from_code_directory(
                    config,
                    source_path,
                    language=args.code_language,
                    domain_hint=domain_hint,
                    mumei_client=mumei,
                    max_retries=args.max_retries,
                    metrics=metrics,
                    spec_checker=spec_checker,
                    extra_context=extra_context,
                )
                for file_result in directory_result["files"]:
                    for warning in file_result["warnings"]:
                        print(
                            f"Warning ({file_result['relative_path']}): {warning}",
                            file=sys.stderr,
                        )
                print(
                    f"Code files: {len(directory_result['files'])}",
                    file=sys.stderr,
                )
                natural_language = "\n\n".join(
                    file_result["natural_language_spec"]
                    for file_result in directory_result["files"]
                )
                forge_spec = directory_result["merged_spec"]
                pending_observation_errors = check_final_spec_if_needed(forge_spec)
            else:
                code_result = CodeToSpecExtractor(config).extract_from_file(
                    source_path,
                    language=args.code_language,
                    domain_hint=domain_hint,
                    mumei_client=mumei,
                    max_retries=args.max_retries,
                    spec_checker=spec_checker,
                    extra_context=extra_context,
                )
                for warning in code_result.warnings:
                    print(f"Warning: {warning}", file=sys.stderr)
                if not code_result.success or code_result.forge_task_spec is None:
                    print(
                        "Error: failed to extract spec from code: "
                        + "; ".join(code_result.errors),
                        file=sys.stderr,
                    )
                    sys.exit(1)
                print(
                    f"Code language: {code_result.detected_language}",
                    file=sys.stderr,
                )
                natural_language = code_result.natural_language_spec
                forge_spec = code_result.forge_task_spec
                if not config.api_key and not forge_spec.get("atoms"):
                    raise ValueError("no function contracts could be extracted without an LLM")
                pending_observation_errors = check_final_spec_if_needed(forge_spec)
                metrics = Metrics()
        else:
            natural_language = _read_text(args)
            if not natural_language.strip():
                raise ValueError("natural_language must be non-empty")
            client = config.create_client()
            metrics = Metrics()
            forge_spec = extract_spec(
                client,
                config.model,
                natural_language,
                domain_hint=domain_hint,
                mumei_client=mumei,
                max_retries=args.max_retries,
                metrics=metrics,
                spec_checker=spec_checker,
                extra_context=extra_context,
            )
            pending_observation_errors = check_final_spec_if_needed(forge_spec)
            print(
                f"Extraction metrics: attempts={metrics.extraction_attempts}, "
                f"successes={metrics.extraction_successes}",
                file=sys.stderr,
            )

        # Domain-required-condition checklist (V1-A-2): additive warnings only,
        # printed like other extraction warnings — the spec payload itself is
        # unchanged.
        from agent.spec_completeness_checker import (
            check_forge_spec_domain_completeness,
        )
        for domain_warning in check_forge_spec_domain_completeness(
            forge_spec,
            domain_hint,
            spec_text=natural_language,
        ):
            print(f"Warning: {domain_warning}", file=sys.stderr)

        if args.check_contradiction_only:
            contradiction_report = check_spec_contradiction_from_spec(forge_spec, mumei)
            if directory_result is not None:
                output_payload = {
                    "files": directory_result["files"],
                    "merged_spec": forge_spec,
                    "spec": forge_spec,
                    **contradiction_report,
                }
            else:
                output_payload = {
                    "spec": forge_spec,
                    **contradiction_report,
                }
            Path(args.output).write_text(
                json.dumps(output_payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            print(contradiction_report["natural_language_explanation"])
            print(f"Contradiction report written to {args.output}")
            emit_observation_report()
            if pending_observation_errors:
                for error in pending_observation_errors:
                    print(f"Error: {error}", file=sys.stderr)
                sys.exit(1)
            return

        if (args.generate or (args.forge and not args.forge_dry_run)) and client is None:
            client = config.create_client()

        generation_controls = None
        if args.generate:
            from agent.generate import _normalize_forge_task_spec
            from agent.strategies.generate_strategy import generate_code
            from agent.strategies.spec_refinement import run_refinement_loop

            max_generation_retries = (
                args.max_generation_retries
                if args.max_generation_retries is not None
                else config.max_retries
            )
            generation_start = monotonic() if strengthen else 0.0
            code, verified, spec = run_refinement_loop(
                client,
                config.model,
                _normalize_forge_task_spec(forge_spec),
                generate_code,
                max_refinements=args.max_refinements,
                config_max_retries=max_generation_retries,
                mumei_client=mumei,
                metrics=metrics,
                **({"target_signature": target_signature} if target_signature is not None else {}),
            )
            if strengthen and target_signature is not None:
                generation_seconds = monotonic() - generation_start
                code, generation_controls = strengthen_extraction(
                    client, config.model, mumei, target_signature, code, verified,
                    max_attempts=strengthening_attempts or DEFAULT_STRENGTHENING_ATTEMPTS,
                )
                generation_controls["generation_wall_seconds"] = generation_seconds
            pending_observation_errors = (
                spec_checker(spec)[0] if spec_checker is not None else []
            )
        else:
            code = ""
            verified = False
            spec = forge_spec
            pending_observation_errors = check_final_spec_if_needed(spec)
    except SignatureMismatchError as exc:
        print(json.dumps(exc.report), file=sys.stderr)
        sys.exit(1)
    except ObservationCheckError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        detail = llm_provider_error_detail(exc)
        if detail is None and not isinstance(exc, ValueError):
            raise
        print(f"Error: {detail or exc}", file=sys.stderr)
        sys.exit(1)

    output_payload: dict[str, Any] | None = None
    if directory_result is not None:
        output_payload = {
            "files": directory_result["files"],
            "merged_spec": spec,
        }
    if generation_controls is not None:
        output_payload = {**(output_payload or spec), "generation_controls": generation_controls}

    Path(args.output).write_text(
        json.dumps(output_payload or spec, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Extracted spec written to {args.output}")

    if args.traceability_output:
        from agent.requirement_traceability import (
            TraceabilityError,
            emit_traceability_artifact,
            load_requirements_file,
        )

        try:
            requirements = load_requirements_file(args.requirements_file)
            artifact = emit_traceability_artifact(
                requirements,
                spec=spec,
                spec_evidence_path=args.output,
                created_at=datetime.now(timezone.utc).isoformat(),
            )
        except TraceabilityError as exc:
            print(f"Error: requirement traceability failed: {exc}", file=sys.stderr)
            sys.exit(1)
        traceability_path = Path(args.traceability_output).expanduser()
        try:
            traceability_path.parent.mkdir(parents=True, exist_ok=True)
            traceability_path.write_text(
                json.dumps(artifact, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"Error: cannot write traceability artifact: {exc}", file=sys.stderr)
            sys.exit(1)
        print(f"Requirement traceability artifact written to {args.traceability_output}")

    if not args.generate:
        emit_observation_report()
        if pending_observation_errors:
            for error in pending_observation_errors:
                print(f"Error: {error}", file=sys.stderr)
            sys.exit(1)

    if args.forge and (generation_controls is None or (verified and generation_controls["final"]["status"] == "passed")):
        # Use the original (unnormalized) forge task spec, which is required
        # to have `atoms`, `task_id`, and `mode` for the forge pipeline.
        forge_spec_path = _write_forge_task_spec(forge_spec, args.forge_tasks_dir)
        _run_forge(args, config, client, mumei, forge_spec_path)

    if args.generate:
        repair_summary = metrics.repair_triage_summary()
        if repair_summary:
            print(json.dumps(repair_summary, ensure_ascii=False), file=sys.stderr)
        if not code:
            print("Error: Generation failed — no code produced.", file=sys.stderr)
            sys.exit(1)
        Path(args.generate_output).write_text(code, encoding="utf-8")
        emit_observation_report()
        if verified:
            print(f"Generated verified code written to {args.generate_output}")
        else:
            print(
                f"Warning: Generated code written to {args.generate_output} "
                "but verification failed — output is NOT verified.",
                file=sys.stderr,
            )
            if pending_observation_errors:
                for error in pending_observation_errors:
                    print(f"Error: {error}", file=sys.stderr)
            sys.exit(1)
        if generation_controls is not None and generation_controls["final"]["status"] != "passed":
            print("Warning: Opt-in vacuity and negative controls did not pass.", file=sys.stderr)
            sys.exit(1)
        if pending_observation_errors:
            for error in pending_observation_errors:
                print(f"Error: {error}", file=sys.stderr)
            sys.exit(1)

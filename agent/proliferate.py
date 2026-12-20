"""Phase 2-C — Self-Healing + Forge integration loop (proliferate).

Autonomous proliferation loop that chains:
  analyze_std_gaps → propose (spec generation) → generate_code (forge) →
  blast-radius check (existing std impact) → self-healing repair → publish PR

Usage::

    python -m agent proliferate --mumei-repo /path/to/mumei [--max-proposals 3] [--dry-run]
"""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from threading import Lock
from pathlib import Path
from typing import Any

from agent import telemetry
from agent.benchmark_feedback import BenchmarkFeedback, load_benchmark_feedback
from agent.config import AgentConfig
from agent.context_files import load_context_files
from agent.gap_rules import (
    _IMPORT_RE,
    _STD_GAP_RULES,
    _TODO_MARKER_RE,
    _TRUSTED_ATOM_RE,
    _collect_todo_comments,
    _collect_trusted_atoms,
    _evaluate_rule,
    _scan_std_imports,
    analyze_gaps_local,
)
from agent.harness_metrics import HarnessMetrics, harness_profile_names
from agent.metrics import Metrics
from agent.mumei_client import MumeiClient, create_mumei_client
from agent.proofcert import Z3CheckResult, semantic_evidence_generation_blocker
from agent.propose import build_spec_from_proposal
from agent.publish import publish
from agent.strategies.generate_strategy import generate_code
from agent.thought_log import (
    ThoughtProcess,
    describe_fix,
    summarize_code_diff,
    summarize_z3_result,
)
from agent.proliferate_gaps import (
    _prefer_mcp_gaps_enabled,
    analyze_gaps,
    generate_specs_from_gaps,
)
from agent.proliferate_report import (
    _attach_dry_run_proof_certificate,
    _build_pr_body_extra,
    _duration_distribution,
    _jsonify_result,
    _lean_fallback_metrics,
    _lean_fallback_not_attempted,
    _metrics_payload,
)
from agent.proliferate_cache import (
    _detect_diffs,
    _forge_cache_path,
    _safe_relative_file,
    _spec_cache_key,
)
from agent.proliferate_healing import (
    attempt_heal,
    check_blast_radius,
)

logger = logging.getLogger(__name__)
_FORGE_CACHE_LOCK = Lock()


# ---------------------------------------------------------------------------
# Main proliferate loop
# ---------------------------------------------------------------------------

def _cache_results(
    cache_path: str | Path,
    spec: dict[str, Any],
    result: dict[str, Any] | None = None,
    mumei_repo_dir: Path | None = None,
    in_batch_dependency_codes: list[tuple[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Read or write a verified forge result cache entry for *spec*."""
    with _FORGE_CACHE_LOCK:
        path = Path(cache_path)
        key = _spec_cache_key(
            spec,
            mumei_repo_dir,
            in_batch_dependency_codes=in_batch_dependency_codes,
        )
        cache: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cache = loaded
            except (OSError, json.JSONDecodeError):
                logger.debug(
                    "Ignoring unreadable forge cache at %s",
                    path,
                    exc_info=True,
                )

        if result is None:
            entry = cache.get(key)
            return entry if isinstance(entry, dict) else None

        if not result.get("verified") or not result.get("code"):
            return None

        entry = {
            "target_file": spec.get("target_file"),
            "code": result["code"],
            "verified": True,
            "cached_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
                timespec="seconds"
            ),
        }
        cache[key] = entry
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_suffix(path.suffix + ".tmp")
            tmp_path.write_text(
                json.dumps(cache, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp_path.replace(path)
        except OSError:
            logger.debug("Could not write forge cache at %s", path, exc_info=True)
        return entry


def _forge_worker_count(spec_count: int, override: int | None = None) -> int:
    if spec_count <= 0:
        return 0
    if override is not None:
        return max(1, min(override, spec_count))
    raw = os.environ.get("PROLIFERATE_FORGE_WORKERS", "").strip()
    if raw:
        try:
            return max(1, min(int(raw), spec_count))
        except ValueError:
            logger.warning("Ignoring invalid PROLIFERATE_FORGE_WORKERS=%r", raw)
    return max(1, min(4, spec_count))


def _run_forge_generation(
    *,
    index: int,
    spec: dict[str, Any],
    config: AgentConfig,
    mumei_client: MumeiClient,
    cache_path: Path,
    mumei_repo_dir: Path | None = None,
    verify_dir: Path | None = None,
    dependency_lemmas: list[dict[str, str]] | None = None,
    in_batch_dependency_codes: list[tuple[str, str]] | None = None,
) -> tuple[int, dict[str, Any], Metrics]:
    target_file = spec.get("target_file", "unknown.mm")
    thought = ThoughtProcess(target_file=str(target_file))
    spec_result: dict[str, Any] = {
        "spec": spec,
        "success": False,
        "thought_process": thought,
    }
    generation_metrics = Metrics()

    cached = _cache_results(
        cache_path,
        spec,
        mumei_repo_dir=mumei_repo_dir,
        in_batch_dependency_codes=in_batch_dependency_codes,
    )
    if cached and cached.get("verified") and cached.get("code"):
        spec_result["code"] = cached["code"]
        spec_result["verified"] = True
        spec_result["cache_hit"] = True
        return index, spec_result, generation_metrics

    generation_spec = spec
    if mumei_repo_dir is not None:
        cross_file_context = load_context_files(
            spec.get("context_files"), mumei_repo_dir
        )
        import_preamble = spec.get("import_preamble")
        if isinstance(import_preamble, str) and import_preamble:
            preamble_context = (
                "# Import these dependency modules with:\n"
                f"```mumei\n{import_preamble}\n```"
            )
            cross_file_context = (
                f"{cross_file_context}\n\n{preamble_context}"
                if cross_file_context
                else preamble_context
            )
        if dependency_lemmas:
            lemmas_by_source: dict[str, list[dict[str, str]]] = {}
            for lemma in dependency_lemmas:
                source = lemma.get("source")
                if isinstance(source, str):
                    lemmas_by_source.setdefault(source, []).append(lemma)
            lemma_sections: list[str] = []
            for source, lemmas in lemmas_by_source.items():
                lemma_sections.append(
                    f"# Machine-verified (G4) atoms from `{source}`, generated in "
                    "this run. Import the module and call them; do NOT re-define."
                )
                lemma_sections.extend(
                    f"atom {lemma['atom']}  requires: {lemma.get('requires', 'true')}  "
                    f"ensures: {lemma.get('ensures', 'true')}"
                    for lemma in lemmas
                    if isinstance(lemma.get("atom"), str)
                )
            if lemma_sections:
                lemma_context = "\n\n".join(lemma_sections)
                cross_file_context = (
                    f"{cross_file_context}\n\n{lemma_context}"
                    if cross_file_context
                    else lemma_context
                )
        if cross_file_context:
            generation_spec = dict(spec)
            generation_spec["cross_file_context"] = cross_file_context

    try:
        code, verified = generate_code(
            client=config.create_client(),
            model=config.model,
            spec=generation_spec,
            config_max_retries=config.max_retries,
            mumei_client=mumei_client,
            metrics=generation_metrics,
            thought_process=thought,
            verify_dir=verify_dir,
        )
    except Exception as exc:
        logger.error("Code generation failed for %s: %s", target_file, exc)
        spec_result["reason"] = f"generation_error: {exc}"
        try:
            thought.final_success = False
            thought.total_attempts = len(
                [
                    step
                    for step in thought.steps
                    if step.action in ("initial_verify", "re_verify")
                ]
            )
        except Exception:
            pass
        return index, spec_result, generation_metrics

    if code and not verified and config.enable_self_correction:
        _try_self_correction_for_forge_failure(
            spec_result=spec_result,
            code=code,
            config=config,
            mumei_client=mumei_client,
            cache_path=cache_path,
            mumei_repo_dir=mumei_repo_dir,
            verify_dir=verify_dir,
            in_batch_dependency_codes=in_batch_dependency_codes,
        )
        verified = bool(spec_result.get("verified"))

    if not code:
        logger.warning("No code generated for %s", target_file)
        spec_result["reason"] = "empty_code"
    elif not verified:
        logger.warning("Generated code for %s did not pass verification", target_file)
        spec_result["reason"] = "verification_failed"
    else:
        _log_info(f"Forged {target_file}: verified=True")
        spec_result.setdefault("code", code)
        spec_result["verified"] = verified
        _cache_results(
            cache_path,
            spec,
            spec_result,
            mumei_repo_dir=mumei_repo_dir,
            in_batch_dependency_codes=in_batch_dependency_codes,
        )

    if not spec_result.get("verified"):
        try:
            thought.final_success = False
            thought.total_attempts = len(
                [
                    step
                    for step in thought.steps
                    if step.action in ("initial_verify", "re_verify")
                ]
            )
        except Exception:
            pass

    return index, spec_result, generation_metrics


def _try_self_correction_for_forge_failure(
    *,
    spec_result: dict[str, Any],
    code: str,
    config: AgentConfig,
    mumei_client: MumeiClient,
    cache_path: str | Path,
    mumei_repo_dir: Path | None,
    verify_dir: Path | None = None,
    in_batch_dependency_codes: list[tuple[str, str]] | None = None,
) -> None:
    spec = spec_result["spec"]
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".mm",
            delete=False,
            encoding="utf-8",
            dir=verify_dir,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(code)

        verify_result = mumei_client.verify(tmp_path)
        report = verify_result.get("report")
        if verify_result.get("success") or not _has_structured_feedback(report):
            return

        from agent.self_correction import run_self_correction_loop

        sc_result = run_self_correction_loop(
            source_path=tmp_path,
            structured_feedback=report if isinstance(report, dict) else {},
            config=config,
            mumei_client=mumei_client,
        )
        spec_result["self_correction"] = sc_result.to_dict()
        if not sc_result.converged:
            return

        verify_after = mumei_client.verify(tmp_path)
        spec_result["self_correction_reverify"] = {
            "success": bool(verify_after.get("success")),
            "report": verify_after.get("report") if isinstance(verify_after.get("report"), dict) else {},
        }
        if verify_after.get("success"):
            spec_result["code"] = Path(tmp_path).read_text(encoding="utf-8")
            spec_result["verified"] = True
            spec_result.pop("reason", None)
            _cache_results(
                cache_path,
                spec,
                spec_result,
                mumei_repo_dir=mumei_repo_dir,
                in_batch_dependency_codes=in_batch_dependency_codes,
            )
    except Exception as exc:
        logger.warning("Self-correction failed during forge for %s: %s", spec.get("target_file"), exc)
        spec_result["self_correction_error"] = str(exc)
    finally:
        if tmp_path is not None:
            Path(tmp_path).unlink(missing_ok=True)


def _has_structured_feedback(report: object) -> bool:
    return isinstance(report, dict) and isinstance(report.get("structured_feedback"), dict)


def _cycle_indices(dependencies: list[list[int]]) -> set[int]:
    indices: dict[int, int] = {}
    lowlinks: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    cycle_members: set[int] = set()
    next_index = 0

    def visit(node: int) -> None:
        nonlocal next_index
        indices[node] = next_index
        lowlinks[node] = next_index
        next_index += 1
        stack.append(node)
        on_stack.add(node)
        for dependency in dependencies[node]:
            if dependency not in indices:
                visit(dependency)
                lowlinks[node] = min(lowlinks[node], lowlinks[dependency])
            elif dependency in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[dependency])
        if lowlinks[node] == indices[node]:
            component: list[int] = []
            while stack:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                cycle_members.update(component)

    for node in range(len(dependencies)):
        if node not in indices:
            visit(node)
    return cycle_members


def _collect_g4_lemmas(
    mumei_client: MumeiClient,
    staged_file: Path,
    target_file: str,
    code: str,
    verify_dir: Path,
) -> list[dict[str, str]]:
    try:
        verification_source: str | None = None
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".mm",
            delete=False,
            encoding="utf-8",
            dir=verify_dir,
        ) as source:
            verification_source = source.name
            source.write(code)
        source_path = Path(verification_source)
        certificate_path = source_path.with_suffix(".proof.json")
        cli_client = getattr(mumei_client, "_fallback", mumei_client)
        verification = cli_client.verify(
            str(source_path),
            extra_args=["--proof-cert", "--output", str(certificate_path)],
        )
        if not verification.get("success") or not certificate_path.is_file():
            raise RuntimeError("staged module did not produce a proof certificate")
        certificate_payload = json.loads(certificate_path.read_text(encoding="utf-8"))
        if not isinstance(certificate_payload, dict):
            raise RuntimeError("staged module proof certificate is not a JSON object")
        blocker = semantic_evidence_generation_blocker(
            certificate_payload,
            consumer="forge verified-claims extraction",
        )
        if blocker is not None:
            raise RuntimeError(blocker["detail"])
        with tempfile.TemporaryDirectory(prefix="mumei-claims-") as output_dir:
            claims_result = mumei_client.claims(
                str(source_path),
                str(certificate_path),
                output_dir,
            )
        if claims_result.get("returncode", 0) != 0:
            raise RuntimeError(
                str(claims_result.get("stderr") or "mumei claims failed")
            )
        report = claims_result.get("report", claims_result)
        claim_rows = report.get("claims") if isinstance(report, dict) else None
        if not isinstance(claim_rows, list):
            raise RuntimeError("mumei claims JSON did not contain a claims array")
        return [
            {
                "atom": claim["atom"],
                "requires": str(claim.get("requires", "true")),
                "ensures": str(claim.get("ensures", "true")),
                "source": target_file,
            }
            for claim in claim_rows
            if isinstance(claim, dict)
            and isinstance(claim.get("atom"), str)
            and claim.get("effective_grade") == "G4"
        ]
    except Exception as exc:
        logger.warning(
            "Could not collect verified claims from %s: %s",
            staged_file,
            exc,
        )
        return []
    finally:
        if "source_path" in locals():
            source_path.unlink(missing_ok=True)
            source_path.with_suffix(".proof.json").unlink(missing_ok=True)


def _parallel_forge(
    specs: list[dict[str, Any]],
    *,
    config: AgentConfig,
    mumei_client: MumeiClient,
    harness_metrics: HarnessMetrics,
    cache_path: str | Path,
    mumei_repo_dir: Path | None = None,
    max_workers: int | None = None,
) -> list[dict[str, Any]]:
    """Generate forge candidates when their in-batch dependencies are ready."""
    if not specs:
        return []
    workers = _forge_worker_count(len(specs), max_workers)
    path = Path(cache_path)
    target_files = {
        str(spec.get("target_file"))
        for spec in specs
        if isinstance(spec.get("target_file"), str)
    }
    target_indices = {
        str(spec.get("target_file")): index
        for index, spec in enumerate(specs)
        if isinstance(spec.get("target_file"), str)
    }
    dependency_targets: list[list[str]] = []
    dependency_indices: list[list[int]] = []
    for index, spec in enumerate(specs):
        target = str(spec.get("target_file", ""))
        declared = spec.get("depends_on")
        dependencies = (
            [
                dependency
                for dependency in declared
                if isinstance(dependency, str)
                and dependency in target_files
                and dependency != target
            ]
            if isinstance(declared, list)
            else []
        )
        dependency_targets.append(dependencies)
        dependency_indices.append(
            [target_indices[dependency] for dependency in dependencies]
        )
    cycle_nodes = _cycle_indices(dependency_indices)
    dependency_target_names = {
        dependency
        for dependencies in dependency_targets
        for dependency in dependencies
    }
    verify_dir_context = tempfile.TemporaryDirectory(
        prefix="mumei-proliferate-verify-"
    )
    verify_dir = Path(verify_dir_context.name)
    try:
        (verify_dir / "std").mkdir(parents=True, exist_ok=True)
        if mumei_repo_dir is not None:
            source_std = mumei_repo_dir / "std"
            if source_std.is_dir():
                shutil.copytree(source_std, verify_dir / "std", dirs_exist_ok=True)
    except Exception:
        verify_dir_context.cleanup()
        raise
    # Capture the current (forge) span context so worker-thread spans parent
    # onto the ``mumei.proliferate.forge`` span rather than appearing as roots.
    forge_context = telemetry.capture_context()
    board_lock = Lock()
    lemma_board: dict[str, list[dict[str, str]]] = {}
    completed: dict[int, dict[str, Any]] = {}
    running: dict[Any, int] = {}
    pending = set(range(len(specs)))

    def record_result(
        result: dict[str, Any],
        metrics: Metrics,
    ) -> dict[str, Any]:
        success = bool(result.get("verified"))
        retry_class = (
            ("cache_hit" if result.get("cache_hit") else "none")
            if success
            else str(result.get("reason", "generation_error")).split(":", 1)[0]
        )
        harness_metrics.record_result(
            "proliferate_generation",
            success,
            retry_class=retry_class,
            **_metrics_payload(metrics),
        )
        return result

    def synthetic_failure(
        index: int,
        reason: str,
        waited_on: list[str],
    ) -> dict[str, Any]:
        spec = specs[index]
        target = str(spec.get("target_file", "unknown.mm"))
        result = {
            "spec": spec,
            "success": False,
            "verified": False,
            "reason": reason,
            "thought_process": ThoughtProcess(target_file=target),
        }
        with telemetry.use_context(forge_context), telemetry.start_span(
            "mumei.proliferate.forge.candidate",
            **{
                "mumei.proliferate.target_file": target,
                "mumei.proliferate.waited_on": waited_on,
            },
        ) as span:
            telemetry.set_span_attributes(
                span,
                {
                    "mumei.proliferate.verified": False,
                    "mumei.proliferate.cache_hit": False,
                },
            )
            record_result(result, Metrics())
        return result

    def stage_verified_result(
        index: int,
        result: dict[str, Any],
    ) -> None:
        target = str(specs[index].get("target_file", ""))
        code = result.get("code")
        if not target or not isinstance(code, str):
            return
        staged_file = _safe_relative_file(verify_dir, target)
        if staged_file is None:
            logger.warning("Ignoring unsafe staged forge target %s", target)
            return
        try:
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            staged_file.write_text(code, encoding="utf-8")
        except OSError:
            logger.warning("Could not stage verified forge target %s", target, exc_info=True)
            return
        if target in dependency_target_names:
            lemmas = _collect_g4_lemmas(
                mumei_client,
                staged_file,
                target,
                code,
                verify_dir,
            )
            with board_lock:
                lemma_board[target] = lemmas

    def run(
        index: int,
        spec: dict[str, Any],
        waited_on: list[str],
        dependency_codes: list[tuple[str, str]],
        dependency_lemmas: list[dict[str, str]],
        generation_client: Any,
    ) -> dict[str, Any]:
        with telemetry.use_context(forge_context), telemetry.start_span(
            "mumei.proliferate.forge.candidate",
            **{
                "mumei.proliferate.target_file": spec.get("target_file"),
                "mumei.proliferate.waited_on": waited_on,
            },
        ) as _span:
            _, result, metrics = _run_forge_generation(
                index=index,
                spec=spec,
                config=config,
                mumei_client=generation_client,
                cache_path=path,
                mumei_repo_dir=mumei_repo_dir,
                verify_dir=verify_dir,
                dependency_lemmas=dependency_lemmas,
                in_batch_dependency_codes=dependency_codes,
            )
            if result.get("verified"):
                stage_verified_result(index, result)
            success = bool(result.get("verified"))
            telemetry.set_span_attributes(
                _span,
                {
                    "mumei.proliferate.verified": success,
                    "mumei.proliferate.cache_hit": bool(result.get("cache_hit")),
                },
            )
            record_result(result, metrics)
            return result

    def dependency_closure(index: int) -> list[int]:
        ordered: list[int] = []
        visited = {index}

        def visit(current: int) -> None:
            for dependency in dependency_indices[current]:
                if dependency in visited:
                    continue
                visited.add(dependency)
                ordered.append(dependency)
                visit(dependency)

        visit(index)
        return ordered

    try:
        for index in sorted(cycle_nodes):
            completed[index] = synthetic_failure(
                index,
                "dependency_cycle",
                dependency_targets[index],
            )
        pending.difference_update(cycle_nodes)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            while pending or running:
                made_progress = True
                while made_progress and len(running) < workers:
                    made_progress = False
                    for index in sorted(pending):
                        dependencies = dependency_indices[index]
                        if not all(dependency in completed for dependency in dependencies):
                            continue
                        failed_dependency = next(
                            (
                                dependency
                                for dependency in dependencies
                                if not completed[dependency].get("verified")
                            ),
                            None,
                        )
                        pending.remove(index)
                        if failed_dependency is not None:
                            target = dependency_targets[index][
                                dependencies.index(failed_dependency)
                            ]
                            completed[index] = synthetic_failure(
                                index,
                                f"dependency_failed:{target}",
                                dependency_targets[index],
                            )
                        else:
                            dependency_codes = [
                                (
                                    str(specs[dependency].get("target_file", "")),
                                    str(completed[dependency]["code"]),
                                )
                                for dependency in dependency_closure(index)
                            ]
                            with board_lock:
                                dependency_lemmas = [
                                    lemma
                                    for target in dependency_targets[index]
                                    for lemma in lemma_board.get(target, [])
                                ]
                            running[
                                executor.submit(
                                    run,
                                    index,
                                    specs[index],
                                    dependency_targets[index],
                                    dependency_codes,
                                    dependency_lemmas,
                                    (
                                        getattr(mumei_client, "_fallback", mumei_client)
                                        if dependencies
                                        else mumei_client
                                    ),
                                )
                            ] = index
                        made_progress = True
                        break
                if running:
                    done, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in sorted(done, key=lambda item: running[item]):
                        index = running.pop(future)
                        completed[index] = future.result()
                elif pending and not made_progress:
                    raise RuntimeError("forge dependency scheduler made no progress")
        return [completed[index] for index in range(len(specs))]
    finally:
        verify_dir_context.cleanup()


def _dependency_publish_groups(
    specs: list[dict[str, Any]],
    forged_results: list[dict[str, Any]],
    mumei_repo: Path,
) -> list[list[int]]:
    targets = {
        str(spec.get("target_file")): index
        for index, spec in enumerate(specs)
        if isinstance(spec.get("target_file"), str)
    }
    dependencies: list[list[int]] = []
    changed: list[bool] = []
    for index, (spec, result) in enumerate(zip(specs, forged_results)):
        declared = spec.get("depends_on")
        names = (
            [
                name
                for name in declared
                if isinstance(name, str)
                and name in targets
                and name != spec.get("target_file")
            ]
            if isinstance(declared, list)
            else []
        )
        dependencies.append([targets[name] for name in names])
        if result.get("verified") and isinstance(result.get("code"), str):
            diff = _detect_diffs(
                mumei_repo,
                str(spec.get("target_file", "unknown.mm")),
                result["code"],
            )
            result["diff"] = diff
            has_diff = bool(diff["changed"])
            changed.append(has_diff)
            if not has_diff:
                result["success"] = True
                result["reason"] = "no_diff"
                result["dry_run"] = False
        else:
            changed.append(False)

    parent = list(range(len(specs)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[max(left_root, right_root)] = min(left_root, right_root)

    def reachable_changed_dependencies(index: int) -> set[int]:
        found: set[int] = set()
        visited: set[int] = set()

        def visit(dependency: int) -> None:
            if dependency in visited:
                return
            visited.add(dependency)
            if changed[dependency]:
                found.add(dependency)
                return
            for ancestor in dependencies[dependency]:
                visit(ancestor)

        for dependency in dependencies[index]:
            visit(dependency)
        return found

    reachable_dependencies = {
        index: reachable_changed_dependencies(index)
        for index, has_diff in enumerate(changed)
        if has_diff
    }
    for index, ancestors in reachable_dependencies.items():
        for dependency in ancestors:
            union(index, dependency)

    components: dict[int, list[int]] = {}
    for index, has_diff in enumerate(changed):
        if has_diff:
            components.setdefault(find(index), []).append(index)

    groups: list[list[int]] = []
    for members in components.values():
        if len(members) < 2:
            continue
        member_set = set(members)
        remaining = set(members)
        ordered: list[int] = []
        while remaining:
            ready = sorted(
                index
                for index in remaining
                if not (reachable_dependencies[index] & member_set & remaining)
            )
            if not ready:
                ready = [min(remaining)]
            chosen = ready[0]
            ordered.append(chosen)
            remaining.remove(chosen)
        groups.append(ordered)
    return sorted(groups, key=lambda group: min(group))


def _publish_dependency_group(
    group: list[int],
    *,
    specs: list[dict[str, Any]],
    forged_results: list[dict[str, Any]],
    mumei_repo: Path,
    proposals_by_target: dict[str, dict[str, Any]],
    config: AgentConfig,
    effective_mumei_bin: str,
    mumei_client: MumeiClient,
    harness_metrics: HarnessMetrics,
    health_before: dict[str, Any] | None,
    dry_run: bool,
    enable_lean_fallback: bool,
) -> dict[int, dict[str, Any]]:
    group_targets = [
        str(specs[index].get("target_file", "unknown.mm")) for index in group
    ]
    all_targets = {
        str(spec.get("target_file"))
        for spec in specs
        if isinstance(spec.get("target_file"), str)
    }
    root_candidates = [
        index
        for index in group
        if not any(
            isinstance(dependency, str)
            and dependency in all_targets
            and dependency != specs[index].get("target_file")
            for dependency in (
                specs[index].get("depends_on")
                if isinstance(specs[index].get("depends_on"), list)
                else []
            )
        )
    ]
    root_index = min(root_candidates) if root_candidates else min(group)
    root_target = str(specs[root_index].get("target_file", "unknown.mm"))
    publish_group = group_targets
    members = {index: forged_results[index] for index in group}
    originals: dict[Path, str | None] = {}
    healed_files: dict[str, str] = {}

    def snapshot(path: Path) -> None:
        if path in originals:
            return
        try:
            originals[path] = path.read_text(encoding="utf-8") if path.is_file() else None
        except OSError:
            originals[path] = None

    def rollback() -> None:
        for path, original in originals.items():
            try:
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(original, encoding="utf-8")
            except OSError:
                logger.warning("Could not restore %s during group rollback", path)

    def finish_failure(reason: str, broken: list[dict[str, Any]] | None = None) -> dict[int, dict[str, Any]]:
        rollback()
        output: dict[int, dict[str, Any]] = {}
        for index, result in members.items():
            result["success"] = False
            result["reason"] = reason
            result["publish_group"] = publish_group
            if broken:
                result["blast_radius"] = broken
            output[index] = result
        return output

    target_paths: dict[int, Path] = {}
    for index, target in zip(group, group_targets):
        candidate = _safe_relative_file(mumei_repo, target)
        if candidate is None:
            return finish_failure("unsafe_target")
        target_paths[index] = candidate

    for index in group:
        target = str(specs[index].get("target_file", "unknown.mm"))
        code = str(forged_results[index]["code"])
        candidate = target_paths[index]
        snapshot(candidate)
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_text(code, encoding="utf-8")
        except Exception:
            logger.exception("Could not place grouped target %s", target)
            return finish_failure("blast_radius_heal_failed")

    def place_group_members() -> None:
        for group_index in group:
            candidate = target_paths[group_index]
            code = str(forged_results[group_index]["code"])
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_text(code, encoding="utf-8")

    for index in group:
        target = str(specs[index].get("target_file", "unknown.mm"))
        code = str(forged_results[index]["code"])
        candidate = target_paths[index]
        try:
            place_group_members()
            blast = check_blast_radius(mumei_client, mumei_repo, candidate, code)
        except Exception:
            logger.exception("Blast-radius check failed for grouped target %s", target)
            return finish_failure("blast_radius_heal_failed")
        if blast.get("dependency_invalidation") is not None:
            members[index]["dependency_invalidation"] = blast[
                "dependency_invalidation"
            ]
        if not blast.get("all_passed", False):
            broken_files = blast.get("broken_files") or []
            if dry_run:
                harness_metrics.record_stage(
                    "proliferate_blast_radius",
                    module="stateful_handoff",
                    verification_gate=False,
                    handoff_count=len(broken_files),
                    retry_class="blast_radius_broken_dry_run",
                    intent_fidelity_status="untested",
                )
                return finish_failure("blast_radius_broken_dry_run", broken_files)
            if not broken_files:
                return finish_failure("blast_radius_heal_failed")
            all_healed = True
            try:
                healing_client = config.create_client()
                place_group_members()
                for broken in broken_files:
                    broken_path = Path(str(broken["file"]))
                    snapshot(broken_path)
                    if not attempt_heal(
                        client=healing_client,
                        model=config.model,
                        broken_info=broken,
                        mumei_client=mumei_client,
                        thought_process=forged_results[index].get("thought_process"),
                        erosion_enabled=config.enable_erosion_guard,
                    ):
                        all_healed = False
                        break
                    try:
                        healed_code = broken_path.read_text(encoding="utf-8")
                        relative = broken_path.relative_to(mumei_repo).as_posix()
                        original = originals.get(broken_path)
                        if healed_code != original:
                            healed_files[relative] = healed_code
                    except (OSError, ValueError):
                        pass
            except Exception:
                logger.exception("Group healing failed for %s", target)
                all_healed = False
            if not all_healed:
                return finish_failure("blast_radius_heal_failed", broken_files)
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_text(code, encoding="utf-8")
        except OSError:
            return finish_failure("blast_radius_heal_failed")

    for index, result in members.items():
        result["publish_group"] = publish_group
    if dry_run:
        rollback()
        for result in members.values():
            result["success"] = True
            result["dry_run"] = True
            result.pop("reason", None)
        if enable_lean_fallback:
            try:
                _attach_dry_run_proof_certificate(
                    members[root_index],
                    str(forged_results[root_index]["code"]),
                    mumei_client,
                )
            except Exception:
                logger.debug(
                    "Could not attach dry-run proof certificate for %s",
                    root_target,
                    exc_info=True,
                )
        return members

    if members[root_index].get("should_close_pr"):
        rollback()
        members[root_index]["reason"] = "health_regression"
        members[root_index]["success"] = False
        for index, result in members.items():
            if index != root_index:
                result["reason"] = "dependency_not_published"
                result["success"] = False
        return members

    extra_files: list[tuple[str, str]] = []
    for index in group:
        if index == root_index:
            continue
        extra_files.append(
            (
                group_targets[group.index(index)],
                str(forged_results[index]["code"]),
            )
        )
    group_paths = set(group_targets)
    extra_files.extend(
        (relative, code)
        for relative, code in healed_files.items()
        if relative not in group_paths
    )
    spec = specs[root_index]
    tmp_spec_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            delete=False,
            encoding="utf-8",
        ) as tmp:
            json.dump(spec, tmp, indent=2, ensure_ascii=False)
            tmp_spec_path = tmp.name
        proposal_meta = proposals_by_target.get(root_target)
        pr_body_extra = _build_pr_body_extra(
            spec=spec,
            proposal=proposal_meta,
            health_before=health_before,
            health_after=None,
        )
        pub_result = publish(
            spec_path=tmp_spec_path,
            mumei_bin=effective_mumei_bin,
            repo_dir=str(mumei_repo),
            dry_run=False,
            pr_title_prefix="[SI-5 Autonomous Proliferation]",
            pr_body_extra=pr_body_extra,
            pre_generated_code=str(forged_results[root_index]["code"]),
            extra_files=extra_files,
        )
    except Exception as exc:
        logger.exception("Grouped publish failed for %s", root_target)
        pub_result = {"success": False, "error": str(exc)}
    finally:
        if tmp_spec_path is not None:
            Path(tmp_spec_path).unlink(missing_ok=True)

    if not pub_result.get("success"):
        rollback()

    members[root_index]["publish_result"] = pub_result
    members[root_index]["success"] = bool(pub_result.get("success"))
    if pub_result.get("pr_url"):
        members[root_index]["pr_url"] = pub_result["pr_url"]
    extra_verifications = pub_result.get("extra_file_verifications")
    extra_reports = (
        {
            verification.get("file"): verification.get("report")
            for verification in extra_verifications
            if isinstance(verification, dict)
        }
        if isinstance(extra_verifications, list)
        else {}
    )
    for index, result in members.items():
        if index == root_index:
            continue
        result["published_with"] = root_target
        dependent_publish_result = dict(pub_result)
        dependent_publish_result.pop("proof_certificate", None)
        dependent_publish_result.pop("certificate", None)
        dependent_publish_result.pop("proof_certificate_file", None)
        dependent_publish_result.pop("artifact_paths_status", None)
        report = extra_reports.get(str(specs[index].get("target_file", "")))
        if isinstance(report, dict):
            dependent_publish_result["proof_certificate"] = report
        result["publish_result"] = dependent_publish_result
        result["success"] = bool(pub_result.get("success"))
        if not result["success"]:
            result["reason"] = "dependency_not_published"
        elif pub_result.get("pr_url"):
            result["pr_url"] = pub_result["pr_url"]
    return members


def _log_step(step: int, total: int, message: str) -> None:
    """Emit a ``[PROLIFERATE]`` step log line readable in CI output.

    The prefix makes each step easy to locate in GitHub Actions logs,
    where many subsystems share stdout.
    """
    logger.info("[PROLIFERATE] Step %d/%d: %s", step, total, message)


def _log_info(message: str) -> None:
    """Emit a ``[PROLIFERATE]`` info line without a step counter."""
    logger.info("[PROLIFERATE] %s", message)


def _close_pr_for_regression(pr_url: str, health_delta: float) -> bool:
    """Best-effort close *pr_url* with a health-regression comment.

    Used by :func:`proliferate` when the post-flight health snapshot
    regresses relative to the pre-flight baseline.  We try ``gh pr
    close`` first because the CI runner already has a configured
    ``GITHUB_TOKEN``; a missing or non-functional ``gh`` is treated as
    soft-fail so the surrounding loop keeps going.

    Returns ``True`` when ``gh`` reports success, ``False`` otherwise.
    """
    import shutil
    import subprocess

    if not pr_url:
        return False
    if shutil.which("gh") is None:
        logger.info(
            "auto-close: gh CLI not available; leaving %s open for manual review",
            pr_url,
        )
        return False
    comment = (
        f"Auto-closing: SI-5 proliferation detected proof-health regression "
        f"(delta={health_delta:+.3f}). See workflow logs for details."
    )
    try:
        subprocess.run(
            ["gh", "pr", "close", pr_url, "--comment", comment],
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        logger.warning("auto-close failed for %s: %s", pr_url, exc)
        return False
    logger.info("auto-close: closed %s due to health regression", pr_url)
    return True


def _close_prs_for_regression(
    results: list[dict[str, Any]],
    health_delta: float,
) -> None:
    closed: dict[str, bool] = {}
    for result in results:
        result["should_close_pr"] = True
        result["health_delta"] = health_delta
        pr_url = result.get("pr_url")
        if not pr_url:
            continue
        if pr_url not in closed:
            closed[pr_url] = _close_pr_for_regression(pr_url, health_delta)
        result["pr_closed"] = closed[pr_url]


def _run_lean_fallback(
    results: list[dict[str, Any]],
    *,
    mumei_lean_repo: str | None,
    ai_proof_generator: Any | None = None,
    ai_proof_max_attempts: int = 3,
    ai_proof_evidence_dir: str | None = None,
    certificate_root: str | Path | None = None,
) -> None:
    """Hand any ``unknown`` atoms in *results* to ``mumei-lean``.

    Mutates each ``spec_result`` in place with a ``"lean_fallback"``
    sub-dict that records what was attempted, so downstream consumers
    (the summary JSON, operators reading the run log) can audit the
    fallback without re-running the bridge.

    The Lean fallback is best-effort: any failure short-circuits the
    enrichment for that spec and leaves the rest of the run untouched.
    """
    with telemetry.start_span(
        "mumei.proliferate.lean_fallback",
        **{"mumei.proliferate.results": len(results)},
    ):
        _run_lean_fallback_inner(
            results,
            mumei_lean_repo=mumei_lean_repo,
            ai_proof_generator=ai_proof_generator,
            ai_proof_max_attempts=ai_proof_max_attempts,
            ai_proof_evidence_dir=ai_proof_evidence_dir,
            certificate_root=certificate_root,
        )


def _lean_ai_proof_generator(config: AgentConfig) -> Any | None:
    """Return the Task 2-D generator, or ``None`` when the AI path is off.

    ``None`` keeps :func:`agent.lean_bridge.run_lean_bridge` on its Task
    2-C path (generated modules + known witnesses only).  This is the
    case when ``--enable-lean-ai-proof`` is not given, when no LLM key
    is configured, or under ``CI_FIXTURE_MODE``.
    """
    if not config.lean_ai_proof_active():
        if config.enable_lean_ai_proof:
            logger.info(
                "lean AI proof: disabled (no LLM key or CI_FIXTURE_MODE); "
                "falling back to known witnesses only"
            )
        return None
    from agent.lean_ai_proof import LLMAiProofGenerator

    return LLMAiProofGenerator(config)


def _fallback_certificate(
    publish_result: dict[str, Any],
    certificate_root: str | Path | None,
) -> tuple[dict[str, Any] | None, str | None]:
    path_value = publish_result.get("proof_certificate_file")
    if not isinstance(path_value, str) or not path_value:
        return None, None
    path = Path(path_value)
    if not path.is_absolute():
        if certificate_root is None:
            return None, None
        root = Path(certificate_root).resolve()
        path = (root / path).resolve()
        if not path.is_relative_to(root):
            return None, "proof certificate path escapes the repository root"
    if not path.is_file():
        return None, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"proof certificate could not be read as JSON: {type(exc).__name__}"
    if isinstance(payload, dict):
        return payload, None
    return None, "proof certificate JSON is not an object"


def _run_lean_fallback_inner(
    results: list[dict[str, Any]],
    *,
    mumei_lean_repo: str | None,
    ai_proof_generator: Any | None = None,
    ai_proof_max_attempts: int = 3,
    ai_proof_evidence_dir: str | None = None,
    certificate_root: str | Path | None = None,
) -> None:
    from agent import lean_bridge

    import tempfile

    available = lean_bridge.lean_fallback_available(mumei_lean_repo)
    if not available:
        logger.info(
            "lean fallback: unavailable — MUMEI_LEAN_REPO not set or invalid"
        )

    for spec_result in results:
        spec_result["lean_fallback"] = _lean_fallback_not_attempted()
        publish_result = spec_result.get("publish_result") or {}
        cert, certificate_error = _fallback_certificate(
            publish_result,
            certificate_root,
        )
        if certificate_error is not None:
            spec_result["lean_fallback"] = _lean_fallback_not_attempted(
                error_code="certificate_input_error",
                diagnostics=[certificate_error],
            )
            continue
        if not isinstance(cert, dict):
            spec_result["lean_fallback"] = _lean_fallback_not_attempted(
                error_code="no_certificate",
                diagnostics=[
                    "No persisted proof certificate was available; a same-run "
                    "verify report is not certificate evidence for Lean fallback."
                ],
            )
            continue
        unknown_atoms = lean_bridge.extract_unknown_atoms(cert)
        if not unknown_atoms:
            spec_result["lean_fallback"] = _lean_fallback_not_attempted(
                success=True,
                diagnostics=["No Z3 unknown atoms were present."],
            )
            continue
        generation_blocker = semantic_evidence_generation_blocker(
            cert,
            consumer="forge/proliferate Lean fallback",
        )
        if generation_blocker is not None:
            spec_result["lean_fallback"] = {
                "attempted": True,
                "unknown_count": len(unknown_atoms),
                "proved": 0,
                "failed": len(unknown_atoms),
                "success": False,
                "returncode": -1,
                "error_code": generation_blocker["error_code"],
                "diagnostics": [
                    generation_blocker["detail"],
                    generation_blocker["assessment_detail"],
                ],
                "retryable": False,
                "duration_seconds": 0.0,
                "partial_success": False,
            }
            continue
        if not available:
            spec_result["lean_fallback"] = {
                "attempted": True,
                "unknown_count": len(unknown_atoms),
                "proved": 0,
                "failed": len(unknown_atoms),
                "success": False,
                "returncode": -1,
                "error_code": "lean_unavailable",
                "diagnostics": [
                    "MUMEI_LEAN_REPO is unset or does not point to a checkout "
                    "containing scripts/bridge.py."
                ],
                "retryable": False,
                "duration_seconds": 0.0,
                "partial_success": False,
            }
            continue

        with tempfile.TemporaryDirectory(prefix="mumei-lean-") as tmpdir:
            cert_path = Path(tmpdir) / "input.proof-cert.json"
            cert_path.write_text(
                json.dumps(cert, ensure_ascii=False),
                encoding="utf-8",
            )
            lean_cert_out = Path(tmpdir) / "output.lean-cert.json"
            if ai_proof_generator is not None:
                bridge_result = lean_bridge.run_lean_bridge(
                    cert_path=cert_path,
                    lean_cert_out=lean_cert_out,
                    mumei_lean_repo=mumei_lean_repo or "",
                    ai_proof_generator=ai_proof_generator,
                    ai_proof_max_attempts=ai_proof_max_attempts,
                    ai_proof_evidence_dir=ai_proof_evidence_dir,
                )
            else:
                bridge_result = lean_bridge.run_lean_bridge(
                    cert_path=cert_path,
                    lean_cert_out=lean_cert_out,
                    mumei_lean_repo=mumei_lean_repo or "",
                )
            lean_cert = bridge_result.get("lean_cert")
            if isinstance(lean_cert, dict):
                upgraded = lean_bridge.merge_lean_cert_into_proof_cert(
                    cert, lean_cert
                )
                proved = lean_bridge.count_lean_verified_unknowns(
                    cert,
                    upgraded,
                )
            else:
                upgraded = cert
                proved = 0
            failed = max(len(unknown_atoms) - proved, 0)

            spec_result["lean_fallback"] = {
                "attempted": True,
                "unknown_count": len(unknown_atoms),
                "proved": proved,
                "failed": failed,
                "success": bridge_result.get("success", False),
                "returncode": bridge_result.get("returncode", -1),
                "error_code": bridge_result.get("error_code"),
                "primary_error_code": bridge_result.get("primary_error_code"),
                "retryable": bridge_result.get("retryable", False),
                "diagnostics": bridge_result.get("diagnostics", []),
                "duration_seconds": bridge_result.get("duration_seconds"),
                "partial_success": proved > 0 and failed > 0,
                "fallback_strategy": bridge_result.get("fallback_strategy"),
            }
            if ai_proof_generator is not None:
                spec_result["lean_fallback"].update(
                    {
                        "ai_proof_used": bool(bridge_result.get("ai_proof_used")),
                        "ai_proof_proved": bridge_result.get("ai_proof_proved", 0),
                        "ai_proof_attempted": bridge_result.get(
                            "ai_proof_attempted", 0
                        ),
                        "ai_proof_residual": bridge_result.get(
                            "ai_proof_residual", []
                        ),
                        "ai_proof_evidence_dir": bridge_result.get(
                            "ai_proof_evidence_dir"
                        ),
                    }
                )
            logger.info(
                "Lean fallback: %d/%d unknown atoms discharged",
                proved,
                len(unknown_atoms),
            )
            spec_result["upgraded_cert"] = upgraded


def _proposal_spans(
    forged_results: list[dict[str, Any]],
) -> Any:
    """Yield ``(idx, spec_result, span)`` under a per-proposal child span.

    Each proposal's publish/blast-radius/heal processing runs inside a
    ``mumei.proliferate.proposal`` span carrying the target file and the forge
    verification outcome.  The span is closed when the consumer advances the
    loop (including via ``continue``) or the loop ends, so callers need no
    explicit teardown.  Under NoOp the yielded span swallows every call.
    """
    for idx, spec_result in enumerate(forged_results, start=1):
        spec = spec_result.get("spec") or {}
        target_file = spec.get("target_file", "unknown.mm")
        with telemetry.start_span(
            "mumei.proliferate.proposal",
            **{
                "mumei.proliferate.target_file": str(target_file),
                "mumei.proliferate.verified": bool(spec_result.get("verified")),
            },
        ) as span:
            yield idx, spec_result, span


def proliferate(
    mumei_repo_dir: str | Path,
    *,
    max_proposals: int = 3,
    dry_run: bool = False,
    mumei_bin: str | None = None,
    output_json: str | Path | None = None,
    enable_lean_fallback: bool = True,
    enable_lean_ai_proof: bool | None = None,
    enable_self_correction: bool | None = None,
    harness_profile: str = "basic",
    parallel_forge_workers: int | None = None,
    benchmark_feedback: str | Path | BenchmarkFeedback | None = None,
) -> list[dict[str, Any]]:
    """Run the autonomous proliferation loop.

    1. Analyze std/ gaps
    2. Generate forge task specs from proposals
    3. For each spec: generate code → blast-radius check → heal → publish

    Parameters
    ----------
    mumei_repo_dir:
        Path to the mumei repository (must contain ``std/``).
    max_proposals:
        Maximum number of proposals to process.
    dry_run:
        If True, skip git/PR operations and do not persist generated files.
    mumei_bin:
        Path or command for the mumei binary.
    output_json:
        Optional path to write a structured run summary as JSON.
        Consumed by the SI-5 Phase 3-B scheduled workflow so operators
        can review pre/post health and per-proposal outcomes as a CI
        artifact.
    enable_lean_ai_proof:
        Task 2-D opt-in. When True (or ``ENABLE_LEAN_AI_PROOF`` is set),
        atoms that the Task 2-C bridge and known witnesses leave ``unknown``
        are handed to an LLM that writes a Lean proof, which is then
        ``lake build``-checked and repaired up to
        ``LEAN_AI_PROOF_MAX_ATTEMPTS`` times.  Skipped without an LLM key or
        under ``CI_FIXTURE_MODE``.  ``None`` defers to the environment.
    benchmark_feedback:
        Optional ``mumei.benchmark_forge_feedback/v1`` document (path or parsed
        :class:`~agent.benchmark_feedback.BenchmarkFeedback`) produced by
        ``benchmarks/run_benchmarks.py --forge-feedback``. Weak benchmark
        categories bias their stdlib domains forward in the proposal queue; the
        set of proposals is unchanged.

    Returns
    -------
    List of result dicts, one per proposal.
    """
    with telemetry.start_span(
        "mumei.proliferate",
        **{
            "mumei.proliferate.max_proposals": max_proposals,
            "mumei.proliferate.dry_run": dry_run,
            "mumei.proliferate.harness_profile": harness_profile,
        },
    ) as _root_span:
        return _proliferate_inner(
            _root_span,
            mumei_repo_dir,
            max_proposals=max_proposals,
            dry_run=dry_run,
            mumei_bin=mumei_bin,
            output_json=output_json,
            enable_lean_fallback=enable_lean_fallback,
            enable_lean_ai_proof=enable_lean_ai_proof,
            enable_self_correction=enable_self_correction,
            harness_profile=harness_profile,
            parallel_forge_workers=parallel_forge_workers,
            benchmark_feedback=benchmark_feedback,
        )


def _proliferate_inner(
    _root_span: object,
    mumei_repo_dir: str | Path,
    *,
    max_proposals: int = 3,
    dry_run: bool = False,
    mumei_bin: str | None = None,
    output_json: str | Path | None = None,
    enable_lean_fallback: bool = True,
    enable_lean_ai_proof: bool | None = None,
    enable_self_correction: bool | None = None,
    harness_profile: str = "basic",
    parallel_forge_workers: int | None = None,
    benchmark_feedback: str | Path | BenchmarkFeedback | None = None,
) -> list[dict[str, Any]]:
    started_at = datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"
    )
    harness_metrics = HarnessMetrics.from_profile(harness_profile)
    feedback = (
        benchmark_feedback
        if isinstance(benchmark_feedback, BenchmarkFeedback)
        else load_benchmark_feedback(benchmark_feedback)
    )
    enable_lean_fallback = enable_lean_fallback or harness_metrics.lean_fallback_enabled
    mumei_repo = Path(mumei_repo_dir).resolve()
    std_dir = mumei_repo / "std"

    if not std_dir.exists():
        logger.error("std/ directory not found at %s", std_dir)
        results = [{"success": False, "reason": "std_dir_not_found"}]
        _write_output_json(
            output_json,
            started_at=started_at,
            pre_health=None,
            post_health=None,
            results=results,
            dry_run=dry_run,
            harness_metrics=harness_metrics,
            lean_fallback_enabled=enable_lean_fallback,
        )
        return results

    # Optional: measure initial health.  This may fail when the mumei
    # binary is unavailable or std/ files cannot be verified; the
    # try/except ensures the proliferation loop proceeds regardless.
    health_before: dict[str, Any] | None = None
    health_client: MumeiClient | None = None
    try:
        from agent.std_health import measure_health as _measure_health

        config_for_health = AgentConfig()
        health_client = create_mumei_client(
            mumei_bin or config_for_health.mumei_bin
        )
        health_before = _measure_health(health_client, std_dir)
        _log_info(
            f"Initial health score: {health_before['health_score']:.2f} "
            f"({health_before['verified_files']}/"
            f"{health_before['total_files']} files verified)"
        )
    except Exception:
        logger.debug("Could not measure initial health", exc_info=True)

    # Step 1: Gap analysis
    with telemetry.start_span("mumei.proliferate.gap_analysis"):
        _log_step(1, 4, f"Analyzing gaps in {std_dir}")
        gaps = analyze_gaps(std_dir)
    if feedback is not None:
        # Benchmark-generated proposals are merged before the emptiness check:
        # a benchmark weakness is forge work even when the gap rules see none.
        merged = feedback.merge_generated_proposals(gaps["proposals"])
        generated_count = len(merged) - len(gaps["proposals"])
        gaps["proposals"] = merged
    telemetry.set_span_attributes(
        _root_span,
        {"mumei.proliferate.proposals_found": len(gaps["proposals"])},
    )
    if not gaps["proposals"]:
        _log_info("No proposals found — std/ is complete or no gaps detected")
        results = [{"success": True, "reason": "no_proposals"}]
        # PR 4: in no-op early returns we reuse ``health_before`` as the
        # post snapshot (no mutation occurred), so the delta is a
        # well-defined 0.0 whenever the pre-flight measurement
        # succeeded. Emitting ``None`` here would violate the
        # _write_output_json contract that ``health_delta`` is a float
        # whenever both snapshots are non-null.
        _write_output_json(
            output_json,
            started_at=started_at,
            pre_health=health_before,
            post_health=health_before,
            health_delta=0.0 if health_before is not None else None,
            results=results,
            dry_run=dry_run,
            harness_metrics=harness_metrics,
            lean_fallback_enabled=enable_lean_fallback,
        )
        return results

    if feedback is not None:
        gaps["proposals"] = feedback.rank_proposals(gaps["proposals"])
        _log_info(
            "Benchmark feedback applied (weak categories: "
            + (", ".join(feedback.weak_categories) or "none")
            + f"; generated proposals: {generated_count})"
        )

    _log_info(
        f"Found {len(gaps['proposals'])} proposal(s): "
        + ", ".join(p["name"] for p in gaps["proposals"])
    )

    # Step 2: Generate specs
    with telemetry.start_span("mumei.proliferate.spec_generation"):
        _log_step(2, 4, "Generating forge task specs")
        specs = generate_specs_from_gaps(gaps, max_count=max_proposals)
    if not specs:
        results = [{"success": True, "reason": "no_specs_generated"}]
        # PR 4: same rationale as the ``no_proposals`` branch above —
        # no mutation occurred, so the delta is 0.0 rather than None.
        _write_output_json(
            output_json,
            started_at=started_at,
            pre_health=health_before,
            post_health=health_before,
            health_delta=0.0 if health_before is not None else None,
            results=results,
            dry_run=dry_run,
            harness_metrics=harness_metrics,
            lean_fallback_enabled=enable_lean_fallback,
        )
        return results

    # Cache proposals by target for PR description enrichment.
    proposals_by_target: dict[str, dict[str, Any]] = {
        p["name"]: p for p in gaps["proposals"] if isinstance(p, dict)
    }

    # Step 3: Process each spec
    config = AgentConfig()
    if enable_self_correction is not None:
        config.enable_self_correction = enable_self_correction
    effective_mumei_bin = mumei_bin or config.mumei_bin
    # ``USE_MCP_CLIENT=true`` opts into richer MCP-backed verification
    # for the proliferate loop; otherwise this is a plain MumeiClient.
    mumei_client = create_mumei_client(effective_mumei_bin)
    openai_client: Any | None = None

    specs = [harness_metrics.apply_to_spec(spec) for spec in specs]
    if feedback is not None:
        specs = feedback.apply_to_specs(specs)
    with telemetry.start_span("mumei.proliferate.forge"):
        forged_results = _parallel_forge(
            specs,
            config=config,
            mumei_client=mumei_client,
            harness_metrics=harness_metrics,
            cache_path=_forge_cache_path(mumei_repo),
            mumei_repo_dir=mumei_repo,
            max_workers=parallel_forge_workers,
        )

    grouped_results: dict[int, dict[str, Any]] = {}
    publish_groups = _dependency_publish_groups(specs, forged_results, mumei_repo)
    for group in publish_groups:
        grouped_results.update(
            _publish_dependency_group(
                group,
                specs=specs,
                forged_results=forged_results,
                mumei_repo=mumei_repo,
                proposals_by_target=proposals_by_target,
                config=config,
                effective_mumei_bin=effective_mumei_bin,
                mumei_client=mumei_client,
                harness_metrics=harness_metrics,
                health_before=health_before,
                dry_run=dry_run,
                enable_lean_fallback=enable_lean_fallback,
            )
        )

    results: list[dict[str, Any]] = []
    for idx, spec_result, _p_span in _proposal_spans(forged_results):
        if idx - 1 in grouped_results:
            continue
        spec = spec_result["spec"]
        target_file = spec.get("target_file", "unknown.mm")
        thought = spec_result["thought_process"]
        _log_step(3, 4, f"Publishing forged proposal {idx}/{len(specs)}: {target_file}")

        if not spec_result.get("verified"):
            results.append(spec_result)
            continue

        code = spec_result["code"]
        diff = _detect_diffs(mumei_repo, target_file, code)
        spec_result["diff"] = diff
        if not diff["changed"]:
            _log_info(f"Skipping {target_file}: generated code matches existing file")
            spec_result["success"] = True
            spec_result["reason"] = "no_diff"
            spec_result["dry_run"] = dry_run
            try:
                thought.final_success = True
            except Exception:
                pass
            results.append(spec_result)
            continue

        # 3b. Blast radius check
        _log_step(4, 4, f"Blast-radius check for {target_file}")
        new_file_path = mumei_repo / target_file
        blast = check_blast_radius(mumei_client, mumei_repo, new_file_path, code)
        if blast.get("dependency_invalidation") is not None:
            spec_result["dependency_invalidation"] = blast["dependency_invalidation"]
        _log_info(
            f"Blast-radius result for {target_file}: "
            f"all_passed={blast['all_passed']}, "
            f"broken={len(blast['broken_files'])}"
        )
        telemetry.set_span_attributes(
            _p_span,
            {"mumei.proliferate.blast_radius_broken": len(blast["broken_files"])},
        )

        # Track files that were healed so they can be committed alongside
        # the new file in the non-dry-run path.
        healed_files: dict[str, str] = {}

        if blast["broken_files"]:
            logger.warning(
                "Blast radius check: %d file(s) broken by %s",
                len(blast["broken_files"]),
                target_file,
            )

            # In dry-run mode, skip healing entirely — report breakage
            # without mutating any files on disk.
            if dry_run:
                spec_result["blast_radius"] = blast["broken_files"]
                spec_result["reason"] = "blast_radius_broken_dry_run"
                spec_result["dry_run"] = True
                harness_metrics.record_stage(
                    "proliferate_blast_radius",
                    module="stateful_handoff",
                    verification_gate=False,
                    handoff_count=len(blast["broken_files"]),
                    retry_class="blast_radius_broken_dry_run",
                    intent_fidelity_status="untested",
                )
                results.append(spec_result)
                continue

            # 3c. Attempt to heal broken files
            # First, re-place the new file so healing operates in context
            new_file_path.parent.mkdir(parents=True, exist_ok=True)
            new_file_path.write_text(code, encoding="utf-8")

            # Snapshot originals so we can restore on partial-heal failure
            originals: dict[str, str] = {}
            for broken in blast["broken_files"]:
                bp = Path(broken["file"])
                try:
                    originals[broken["file"]] = bp.read_text(encoding="utf-8")
                except OSError:
                    pass

            all_healed = True
            try:
                if openai_client is None:
                    openai_client = config.create_client()
                for broken in blast["broken_files"]:
                    healed = attempt_heal(
                        client=openai_client,
                        model=config.model,
                        broken_info=broken,
                        mumei_client=mumei_client,
                        thought_process=thought,
                        erosion_enabled=config.enable_erosion_guard,
                    )
                    if not healed:
                        logger.error(
                            "Could not heal %s — skipping proposal %s",
                            broken["file"],
                            target_file,
                        )
                        all_healed = False
                        break
            except Exception:
                logger.exception(
                    "Unexpected error during healing for %s", target_file,
                )
                all_healed = False

            if not all_healed:
                # Rollback: restore modified existing files, then remove new
                for fpath, content in originals.items():
                    try:
                        Path(fpath).write_text(content, encoding="utf-8")
                    except OSError:
                        logger.warning("Could not restore %s during rollback", fpath)
                if new_file_path.exists():
                    new_file_path.unlink()
                spec_result["reason"] = "blast_radius_heal_failed"
                try:
                    thought.final_success = False
                    thought.total_attempts = len(
                        [
                            s
                            for s in thought.steps
                            if s.action in ("initial_verify", "re_verify")
                        ]
                    )
                except Exception:
                    pass
                results.append(spec_result)
                continue

            # Collect healed file contents for later commit, then restore
            # originals so the working tree stays clean until publish time.
            for fpath, original_content in originals.items():
                try:
                    current = Path(fpath).read_text(encoding="utf-8")
                except OSError:
                    continue
                if current != original_content:
                    healed_files[fpath] = current
                # Restore original — non-dry-run publish block will write
                # both the new file and healed files atomically.
                try:
                    Path(fpath).write_text(original_content, encoding="utf-8")
                except OSError:
                    logger.warning("Could not restore %s after heal snapshot", fpath)

            # Remove the new file — publish block below handles placement
            if new_file_path.exists():
                new_file_path.unlink()

        telemetry.set_span_attributes(
            _p_span,
            {"mumei.proliferate.healed": bool(healed_files)},
        )

        # 3d. Publish (or dry-run)
        if dry_run:
            logger.info("Dry run — skipping publish for %s", target_file)
            spec_result["success"] = True
            spec_result["dry_run"] = True
            harness_metrics.record_stage(
                "proliferate_publish",
                module="stateful_handoff",
                artifact_contract_passed=True,
                verification_gate=True,
                retry_class="dry_run",
                intent_fidelity_status="passed",
            )
            if enable_lean_fallback:
                try:
                    _attach_dry_run_proof_certificate(
                        spec_result, code, mumei_client
                    )
                except Exception:
                    logger.debug(
                        "Could not attach dry-run proof certificate for %s",
                        target_file,
                        exc_info=True,
                    )
            try:
                thought.final_success = True
                thought.total_attempts = len(
                    [
                        s
                        for s in thought.steps
                        if s.action in ("initial_verify", "re_verify")
                    ]
                )
            except Exception:
                pass
            results.append(spec_result)
            continue

        # Non-dry-run: pass the blast-radius-tested code to publish()
        # via ``pre_generated_code`` so it commits the exact verified
        # artifact instead of re-generating from scratch.
        #
        # NOTE: healed files (if any) are written to disk before
        # publish() runs, but publish()'s git-add only stages the
        # generated ``.mm`` file and the ``katana/`` output directory.
        # A future improvement could extend publish() to accept
        # additional files to stage.
        #
        # ``_build_pr_body_extra()`` receives ``health_after=None``
        # because post-health is only measured after all proposals
        # complete.  The PR description will show the pre-run baseline
        # instead of a delta.
        # Task 2-A: skip PR creation if a previous step has marked this
        # spec for auto-close (e.g. an incremental health regression
        # gate populated ``should_close_pr`` during a future per-spec
        # health check).  The post-loop regression handler also sets
        # this flag retroactively for already-published PRs and closes
        # them via the GitHub API.
        #
        # The check is placed *before* writing the new file and healed
        # files to disk so a triggered skip leaves the working tree
        # untouched, matching the cleanup invariant of the
        # ``not all_healed`` rollback path above.
        if spec_result.get("should_close_pr"):
            logger.warning(
                "Skipping PR for %s: health regression detected (delta=%+.3f)",
                target_file,
                spec_result.get("health_delta", float("nan")),
            )
            spec_result.setdefault("reason", "health_regression")
            try:
                thought.final_success = False
                thought.total_attempts = len(
                    [
                        s
                        for s in thought.steps
                        if s.action in ("initial_verify", "re_verify")
                    ]
                )
            except Exception:
                pass
            results.append(spec_result)
            continue

        new_file_path.parent.mkdir(parents=True, exist_ok=True)
        new_file_path.write_text(code, encoding="utf-8")
        for fpath, healed_content in healed_files.items():
            try:
                Path(fpath).write_text(healed_content, encoding="utf-8")
            except OSError:
                logger.warning("Could not write healed file %s", fpath)

        # Write spec to a temp file for publish().  Initialise the path
        # to ``None`` up-front so the ``finally`` cleanup stays safe even
        # when ``NamedTemporaryFile()`` itself raises before assignment.
        tmp_spec_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                delete=False,
                encoding="utf-8",
            ) as tmp:
                json.dump(spec, tmp, indent=2, ensure_ascii=False)
                tmp_spec_path = tmp.name

            proposal_meta = proposals_by_target.get(target_file)
            pub_result = publish(
                spec_path=tmp_spec_path,
                mumei_bin=effective_mumei_bin,
                repo_dir=str(mumei_repo),
                dry_run=False,
                pr_title_prefix="[SI-5 Autonomous Proliferation]",
                pr_body_extra=_build_pr_body_extra(
                    spec=spec,
                    proposal=proposal_meta,
                    health_before=health_before,
                    health_after=None,
                ),
                pre_generated_code=code,
            )
            spec_result["publish_result"] = pub_result
            spec_result["success"] = pub_result.get("success", False)
            try:
                thought.final_success = bool(spec_result["success"])
                thought.total_attempts = len(
                    [
                        s
                        for s in thought.steps
                        if s.action in ("initial_verify", "re_verify")
                    ]
                )
            except Exception:
                pass
            if pub_result.get("pr_url"):
                spec_result["pr_url"] = pub_result["pr_url"]
        except Exception as exc:
            logger.error("Publish failed for %s: %s", target_file, exc)
            spec_result["reason"] = f"publish_error: {exc}"
            try:
                thought.final_success = False
                thought.total_attempts = len(
                    [
                        s
                        for s in thought.steps
                        if s.action in ("initial_verify", "re_verify")
                    ]
                )
            except Exception:
                pass
        finally:
            if tmp_spec_path is not None:
                try:
                    Path(tmp_spec_path).unlink(missing_ok=True)
                except Exception:
                    pass

        results.append(spec_result)

    ordinary_results = {id(result["spec"]): result for result in results}
    grouped_by_spec = {
        id(result["spec"]): result for result in grouped_results.values()
    }
    results = [
        grouped_by_spec.get(id(spec)) or ordinary_results[id(spec)]
        for spec in specs
    ]

    # Task 2-C — default-on Lean fallback for unknown atoms.
    #
    # After the forge + verify pass, walk every spec_result and offer
    # any ``z3_check_result == "unknown"`` atoms to ``mumei-lean``.
    # This is purely additive: we never modify the original verify
    # result on disk and never block the run if Lean is unavailable.
    # The try/except enforces that contract — any unexpected error
    # inside ``_run_lean_fallback`` (OSError from tempfile,
    # TypeError from json.dumps, etc.) is logged and swallowed so
    # the post-loop health measurement, auto-close logic, and JSON
    # summary writing below still run.
    if enable_lean_fallback:
        try:
            if enable_lean_ai_proof is not None:
                config.enable_lean_ai_proof = enable_lean_ai_proof
            ai_proof_generator = _lean_ai_proof_generator(config)
            if ai_proof_generator is not None:
                _run_lean_fallback(
                    results,
                    mumei_lean_repo=config.mumei_lean_repo,
                    ai_proof_generator=ai_proof_generator,
                    ai_proof_max_attempts=config.lean_ai_proof_max_attempts,
                    ai_proof_evidence_dir=config.lean_ai_proof_evidence_dir,
                    certificate_root=mumei_repo,
                )
            else:
                _run_lean_fallback(
                    results,
                    mumei_lean_repo=config.mumei_lean_repo,
                    certificate_root=mumei_repo,
                )
        except Exception:
            logger.warning(
                "Lean fallback failed unexpectedly", exc_info=True
            )

    # Optional: measure final health
    health_after: dict[str, Any] | None = None
    health_delta: float | None = None
    if health_before is not None and health_client is not None:
        try:
            health_after = _measure_health(health_client, std_dir)
            health_delta = (
                health_after["health_score"] - health_before["health_score"]
            )
            succeeded_count = sum(1 for r in results if r.get("success"))
            _log_info(
                f"Result: {succeeded_count}/{len(results)} proposals "
                f"succeeded, health_score: "
                f"{health_before['health_score']:.2f} → "
                f"{health_after['health_score']:.2f} ({health_delta:+.2f})"
            )
            # PR 4: surface a regression on the run logger as a warning
            # so operators can grep `health regression` across CI logs
            # without parsing the structured summary.
            if health_delta < -0.001:
                logger.warning(
                    "health regression: pre=%.3f post=%.3f delta=%+.3f",
                    health_before["health_score"],
                    health_after["health_score"],
                    health_delta,
                )
                # Task 2-A: auto-close PRs that were just created when
                # the run regressed proof-health.  We mark every result
                # ``should_close_pr=True`` so downstream consumers (the
                # summary JSON, the publish skip-check above, any
                # follow-up retry) can recognise the regression, and
                # best-effort close already-published PRs via the
                # GitHub API.
                if not dry_run:
                    _close_prs_for_regression(results, health_delta)
        except Exception:
            logger.debug("Could not measure final health", exc_info=True)

    _write_output_json(
        output_json,
        started_at=started_at,
        pre_health=health_before,
        post_health=health_after,
        health_delta=health_delta,
        results=results,
        dry_run=dry_run,
        harness_metrics=harness_metrics,
        lean_fallback_enabled=enable_lean_fallback,
        benchmark_feedback=feedback,
    )

    return results


# SLO thresholds for the run-level proposal success rate exposed in
# summary.json. NOTE: this is a *proposal-level* success rate (post self-heal /
# publish) derived from the run outcomes, which is intentionally distinct from
# the OTel ``mumei.first_pass.success_rate`` instrument (an atom-level first
# *attempt* rate recorded in agent/metrics.py). It is named accordingly to
# avoid conflating the two.
_SLO_PROPOSAL_SUCCESS_WARN = 0.70
_SLO_PROPOSAL_SUCCESS_CRIT = 0.40


def _collect_otel_slo_status(
    *,
    succeeded: int,
    processed: int,
    harness_metrics: HarnessMetrics | None,
) -> dict[str, Any] | None:
    """Summarise OTel-derived SLO status for the run, or ``None`` when disabled.

    This is a *thin*, in-process summary that complements the SLO-based
    Prometheus alerts in ``deploy/otel/alert_rules.yml`` (see the "Alerts / SLO"
    section of ``docs/OBSERVABILITY.md``). It never reads from a metrics
    backend; it derives a run-level ``proposal_success_rate`` (proposals
    succeeded / processed, i.e. post self-heal and publish) so operators can
    spot a regression directly in ``summary.json``.

    ``proposal_success_rate`` is deliberately NOT the same quantity as the OTel
    ``mumei.first_pass.success_rate`` instrument (an atom-level first-*attempt*
    rate); the Prometheus ``MumeiFirstPassSuccessRateLow`` alert covers the
    latter.

    Returns ``None`` when OTel is disabled (the default, ``OTEL_ENABLED``
    unset/false or the ``opentelemetry`` packages unavailable) so the existing
    ``summary.json`` shape is preserved byte-for-byte for the common path.
    """
    if not telemetry.is_enabled():
        return None
    proposal_rate = (succeeded / processed) if processed > 0 else None
    violations: list[str] = []
    if proposal_rate is not None:
        if proposal_rate < _SLO_PROPOSAL_SUCCESS_CRIT:
            violations.append("proposal_success_rate:critical")
        elif proposal_rate < _SLO_PROPOSAL_SUCCESS_WARN:
            violations.append("proposal_success_rate:warning")
    status: dict[str, Any] = {
        "otel_enabled": True,
        "proposal_success_rate": proposal_rate,
        "thresholds": {
            "proposal_success_rate_warning": _SLO_PROPOSAL_SUCCESS_WARN,
            "proposal_success_rate_critical": _SLO_PROPOSAL_SUCCESS_CRIT,
        },
        "violations": violations,
        "slo_met": not violations,
    }
    if harness_metrics is not None:
        try:
            aggregate = harness_metrics.aggregate_metrics()
            status["intent_fidelity_status"] = aggregate.get(
                "intent_fidelity_status"
            )
        except Exception:  # pragma: no cover - defensive
            logger.debug("otel_slo_status: harness aggregate failed", exc_info=True)
    return status


def _write_output_json(
    output_json: str | Path | None,
    *,
    started_at: str,
    pre_health: dict[str, Any] | None,
    post_health: dict[str, Any] | None,
    results: list[dict[str, Any]],
    dry_run: bool,
    health_delta: float | None = None,
    harness_metrics: HarnessMetrics | None = None,
    lean_fallback_enabled: bool = False,
    benchmark_feedback: BenchmarkFeedback | None = None,
) -> None:
    """Write a structured summary of the run to *output_json* (if set).

    The summary is consumed by the SI-5 Phase 3-B scheduled workflow as
    a CI artifact so operators can diff health before/after each run
    without re-reading unstructured logs.

    *health_delta* (PR 4) is the post − pre ``health_score`` value when
    both snapshots are available, or ``None`` when one (or both) is
    missing. Operators can read this field directly from the summary
    JSON instead of recomputing it from ``pre_health`` / ``post_health``.
    """
    if output_json is None:
        return
    succeeded = sum(1 for r in results if r.get("success"))
    processed = len(results)
    payload: dict[str, Any] = {
        "timestamp": started_at,
        # Task 2-A: record the LLM model used for this run so operators
        # can correlate health/success metrics with model quality across
        # historical artifacts.  We resolve via ``AgentConfig().model``
        # (which honours ``LLM_MODEL`` and falls back to the same
        # default — currently ``"gpt-4o"`` — that the actual LLM client
        # uses) so the summary JSON never disagrees with the model that
        # produced the results.
        "model": AgentConfig().model,
        "dry_run": bool(dry_run),
        "pre_health": pre_health,
        "post_health": post_health,
        "health_delta": health_delta,
        "lean_fallback_enabled": bool(lean_fallback_enabled),
        "proposals_processed": processed,
        "proposals_succeeded": succeeded,
        "proposals_failed": processed - succeeded,
        "details": [
            _jsonify_result(
                r,
                lean_fallback_enabled=bool(lean_fallback_enabled),
            )
            for r in results
        ],
    }
    lean_metrics = _lean_fallback_metrics(results)
    payload.update(lean_metrics)
    payload["lean_fallback_metrics"] = lean_metrics
    if harness_metrics is not None:
        payload["harness_metrics"] = harness_metrics.aggregate_metrics()
    if benchmark_feedback is not None:
        payload["benchmark_feedback"] = benchmark_feedback.summary()
    # P15 operational alerts / SLO layer: append a thin OTel-derived SLO status
    # as a new optional trailing field. It is ``None`` when OTel is disabled
    # (the default), preserving the existing summary.json contract.
    payload["otel_slo_status"] = _collect_otel_slo_status(
        succeeded=succeeded,
        processed=processed,
        harness_metrics=harness_metrics,
    )
    path = Path(output_json)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        _log_info(f"Wrote run summary to {path}")
    except OSError as exc:
        logger.warning("Could not write output JSON %s: %s", path, exc)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser(parser: argparse.ArgumentParser) -> None:
    """Add proliferate-specific arguments to *parser*."""
    parser.add_argument(
        "--mumei-repo",
        required=True,
        help="Path to the mumei repository (must contain std/)",
    )
    parser.add_argument(
        "--max-proposals",
        type=int,
        default=3,
        help="Maximum number of proposals to process (default: 3)",
    )
    parser.add_argument(
        "--mumei-bin",
        default=None,
        help="Path to the mumei binary (default: MUMEI_BIN env or 'mumei')",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip git/PR operations and do not persist generated files",
    )
    parser.add_argument(
        "--output-json",
        default=None,
        help=(
            "Optional path to write a structured run summary as JSON "
            "(used by the SI-5 Phase 3-B scheduled workflow)."
        ),
    )
    parser.add_argument(
        "--enable-lean-fallback",
        action="store_true",
        default=True,
        help=(
            "Enabled by default: after forge + verify, hand any ``unknown`` "
            "atoms to mumei-lean's bridge.py for Lean 4 discharge. Requires "
            "MUMEI_LEAN_REPO to point at a mumei-lang/mumei-lean checkout."
        ),
    )
    parser.add_argument(
        "--disable-lean-fallback",
        dest="enable_lean_fallback",
        action="store_false",
        help=(
            "Disable Lean 4 fallback for local/debug runs. CI keeps the "
            "default enabled path."
        ),
    )
    parser.add_argument(
        "--enable-lean-ai-proof",
        action="store_true",
        help=(
            "Task 2-D opt-in: after the Lean fallback, let the LLM write and "
            "auto-repair Lean 4 proofs for atoms that are still unknown; only "
            "proofs that pass 'lake build' are promoted to lean_verified. "
            "Skipped when no LLM key is configured or CI_FIXTURE_MODE is set."
        ),
    )
    parser.add_argument(
        "--enable-self-correction",
        action="store_true",
        help=(
            "Run the structured-feedback self-correction loop when forge "
            "verification fails with structured feedback."
        ),
    )
    parser.add_argument(
        "--harness-profile",
        choices=harness_profile_names(),
        default="basic",
        help=(
            "NLAH module-ablation profile. Heavy multi-candidate search is "
            "enabled only by self_evolution/full."
        ),
    )
    parser.add_argument(
        "--benchmark-feedback",
        default=None,
        help=(
            "Path to a mumei.benchmark_forge_feedback/v1 document from "
            "'benchmarks/run_benchmarks.py --forge-feedback'. Weak benchmark "
            "categories bias their stdlib domains forward in the queue."
        ),
    )
    parser.add_argument(
        "--parallel-forge-workers",
        type=int,
        default=None,
        help=(
            "Maximum concurrent forge generations. Defaults to min(4, proposals) "
            "or PROLIFERATE_FORGE_WORKERS when set."
        ),
    )


def main(args: argparse.Namespace) -> None:
    """Entry point for the proliferate subcommand."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    run_kwargs: dict[str, Any] = {
        "mumei_repo_dir": args.mumei_repo,
        "max_proposals": args.max_proposals,
        "dry_run": args.dry_run,
        "mumei_bin": args.mumei_bin,
        "output_json": args.output_json,
        "enable_lean_fallback": getattr(args, "enable_lean_fallback", False),
    }
    harness_profile = getattr(args, "harness_profile", "basic")
    if isinstance(harness_profile, str) and harness_profile != "basic":
        run_kwargs["harness_profile"] = harness_profile
    if getattr(args, "enable_lean_ai_proof", False):
        run_kwargs["enable_lean_ai_proof"] = True
    if getattr(args, "enable_self_correction", False):
        run_kwargs["enable_self_correction"] = True
    parallel_forge_workers = getattr(args, "parallel_forge_workers", None)
    if parallel_forge_workers is not None:
        run_kwargs["parallel_forge_workers"] = parallel_forge_workers
    benchmark_feedback = getattr(args, "benchmark_feedback", None)
    if benchmark_feedback is not None:
        run_kwargs["benchmark_feedback"] = benchmark_feedback
    results = proliferate(**run_kwargs)

    succeeded = sum(1 for r in results if r.get("success"))
    total = len(results)
    print(f"\nproliferate: {succeeded}/{total} proposal(s) succeeded")

    for r in results:
        spec = r.get("spec", {})
        target = spec.get("target_file", r.get("reason", "?"))
        status = "OK" if r.get("success") else "FAIL"
        reason = r.get("reason", "")
        pr_url = r.get("pr_url", "")
        line = f"  [{status}] {target}"
        if reason:
            line += f" — {reason}"
        if pr_url:
            line += f" — PR: {pr_url}"
        print(line)

    if succeeded == 0 and total > 0:
        import sys

        sys.exit(1)

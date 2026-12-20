"""Measure single omissions and deterministic paste-back on checked-in source."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.paste_back_measurement import load_json, measure


@dataclass(frozen=True)
class Target:
    name: str
    file: str
    atom: str
    omission: str
    bindings: tuple[str, ...]
    closing: str = ""

    def source(self, root: Path) -> str:
        file = (root / self.file).read_text(encoding="utf-8")
        # These fixed atoms are top-level, self-contained, and have no
        # unindented comments inside them. Do not guess at new source shapes.
        pattern = rf"^atom {self.atom}\([^\n]+\n.*?(?=^atom |^//|\Z)"
        matches = re.findall(pattern, file, re.MULTILINE | re.DOTALL)
        if len(matches) != 1 or matches[0].count(self.omission) != 1:
            raise ValueError("fixed draft target no longer matches")
        source = matches[0].rstrip() + "\n"
        if not source.endswith(self.closing + ";\n"):
            raise ValueError("fixed draft target has an unexpected ending")
        return source


TARGETS = (
    Target(
        "divide_without_precondition", "std/contracts.mm", "safe_divide",
        "    requires: b != 0;\n", (),
    ),
    Target(
        "clamp_without_postcondition_clause", "examples/contract_patterns/bounds.mm",
        "clamp_percent", "    && (x < 0 => result == 0)\n", ("x",),
    ),
    Target(
        "clamp_without_lower_branch", "examples/contract_patterns/bounds.mm",
        "clamp_percent", "if x < 0 { 0 } else { ", ("x",), closing=" }",
    ),
)
DIMENSIONS = ("verdict", "diagnostics", "cost", "paste_back", "convergence")
VERDICTS = {("success", 0): {"passed"}, ("failed", 1): {"refuted", "contradictory_spec", "vacuous"}}
LIMITS = {"timeout", "resource_limit"}
OUTPUT_ERRORS = (KeyError, TypeError, ValueError, OSError)


class _CostTimeout(Exception):
    pass


def _failure(kind: str) -> dict:
    return {"verdict": kind, "diagnostics": None, "cost": None, "paste_back": None}


def _diagnostics(report: dict) -> str:
    notes = report["diagnostics"]
    if not isinstance(notes, list):
        raise ValueError("missing diagnostic list")
    signatures = []
    for note in notes:
        if not isinstance(note, dict) or not all(
            isinstance(note.get(key), str) for key in ("code", "severity")
        ):
            raise ValueError("invalid diagnostic")
        # Compare structured labels, not prose containing paths or model values.
        tags = note.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("invalid diagnostic tags")
        labels = [note.get(key) for key in ("failure_type", "violation_type", "escalation_reason")]
        if any(label is not None and not isinstance(label, str) for label in labels):
            raise ValueError("invalid diagnostic labels")
        signatures.append(json.dumps(
            [note["code"], note["severity"], *labels, sorted(tags)],
        ))
    return hashlib.sha256(json.dumps(sorted(signatures)).encode()).hexdigest()


def _cost(trace: dict, atom: str, exit_code: int) -> dict:
    if (
        type(trace["version"]) is not int or trace["version"] != 1
        or trace["atom"] != atom or trace["source_file"] != "draft.mm"
        or trace["partial"] is not False
        or trace["outcome"] != ("verified" if exit_code == 0 else "error")
    ):
        raise ValueError("invalid phase trace")
    cost = trace["cost_report"]
    if (cost["phase"], cost["metric"], cost["unit"]) != (
        "Phase 5: ensures verification", "primary_query_assertions", "smt_assertion",
    ):
        raise ValueError("unexpected cost metric")
    obligations = cost["obligations"]
    reason = cost["unmeasured_reason"]
    if not isinstance(obligations, list) or (
        reason is not None and (reason != "phase_not_reached" or exit_code != 1 or obligations)
    ):
        raise ValueError("missing deterministic cost")
    counts = []
    for item in obligations:
        if not isinstance(item, dict):
            raise ValueError("invalid cost obligation")
        timeout_state = item["wall_time_timeout"]
        if timeout_state == "timed_out":
            raise _CostTimeout
        count, why = item["count"], item["unmeasured_reason"]
        if not (
            (type(count) is int and count >= 0 and why is None and timeout_state == "not_timed_out")
            or (count is None and timeout_state == "not_checked"
                and why in ("assumed", "trivial", "unsupported_clause"))
        ):
            raise ValueError("invalid assertion count")
        counts.append(count if count is not None else why)
    return {"obligations": counts, "unmeasured_reason": reason}


def _paste_back(report: dict, target: Target, binary: Path, cost: dict | None, env: dict[str, str]) -> list[str]:
    if cost and cost["unmeasured_reason"] == "phase_not_reached" and "ensures_outcomes" not in report:
        return []
    clauses = report["ensures_outcomes"]
    if not isinstance(clauses, list):
        raise ValueError("missing displayed clauses")
    if not clauses:
        return []
    result = measure([{
        "id": "live_clause",
        "surface": "verify_clause",
        "payload": {"ensures_outcomes": clauses},
        "expected": ["type_passed"] * len(clauses),
        "context": {"bindings": dict.fromkeys(target.bindings, "i64"), "return_type": "i64"},
    }], mumei_bin=binary, mumei_env=env)
    return [row["outcome"] for row in result["results"]]


def _observe(binary: Path, target: Target, source: str, env: dict[str, str]) -> dict:
    with TemporaryDirectory(prefix="draft-sweep-") as work:
        cwd = Path(work)
        try:
            (cwd / "draft.mm").write_text(source, encoding="utf-8")
            process = subprocess.run(
                [str(binary), "verify", "draft.mm", "--json", "--disable-execution-log",
                 "--keep-phase-artifacts", "phases"],
                cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                timeout=60, check=False, env=env,
            )
        except subprocess.TimeoutExpired:
            return _failure("process_timeout")
        except OSError:
            return _failure("execution_error")
        except UnicodeError:
            return _failure("invalid_output")
        code = process.returncode
        if code not in (0, 1, 3, 4):
            return _failure("execution_error")
        try:
            report = load_json(process.stdout)
            if not isinstance(report, dict) or type(report["exit_code"]) is not int or report["exit_code"] != code:
                return _failure("invalid_output")
            verdict = report["outcome_class"]
            if verdict in LIMITS:
                return _failure(verdict)
            if code == 3:
                return _failure("inconclusive")
            if code == 4:
                return _failure("input_error")
            if report["atom"] != target.atom or verdict not in VERDICTS.get((report["status"], code), set()):
                return _failure("invalid_output")
        except OUTPUT_ERRORS:
            return _failure("invalid_output")
        observation = _failure(verdict)
        try:
            observation["diagnostics"] = _diagnostics(report)
        except OUTPUT_ERRORS:
            pass
        try:
            artifacts = list((cwd / "phases").rglob("phases.json"))
            if len(artifacts) == 1:
                trace = load_json(artifacts[0].read_text(encoding="utf-8"))
                observation["cost"] = _cost(trace, target.atom, code)
        except _CostTimeout:
            return _failure("timeout")
        except OUTPUT_ERRORS:
            pass
        try:
            observation["paste_back"] = _paste_back(report, target, binary, observation["cost"], env)
        except OUTPUT_ERRORS:
            pass
        return observation


def _complete(observation: dict) -> bool:
    return all(observation[dim] is not None for dim in DIMENSIONS[:-1]) and all(
        result == "type_passed" for result in observation["paste_back"]
    )


def _variants(target: Target, source: str) -> tuple[str, str]:
    start = source.index(target.omission)
    removed = target.omission
    if target.closing:
        # Unwrap the else body when removing this guard/branch.
        draft = source[:start] + source[start + len(removed):].removesuffix(target.closing + ";\n") + ";\n"
        restored = draft[:start] + removed + draft[start:].removesuffix(";\n") + target.closing + ";\n"
    else:
        draft = source[:start] + source[start + len(removed):]
        restored = draft[:start] + removed + draft[start:]
    return draft, restored


def sweep(root: Path, binary: Path, expected: object) -> dict:
    if not binary.is_absolute():
        raise ValueError("tool path must be absolute")
    if (
        not isinstance(expected, dict) or expected.keys() != {target.name for target in TARGETS}
        or any(
            not isinstance(row, dict) or row.keys() != {"full", "draft"}
            or any(not isinstance(observation, dict) or observation.keys() != set(DIMENSIONS[:-1])
                   for observation in row.values())
            for row in expected.values()
        )
    ):
        raise ValueError("draft baseline does not match fixed targets")
    rows = {}
    changes: Counter = Counter()
    verdicts: Counter = Counter()
    # A fresh directory does not isolate the compiler's shared query cache.
    env = {**os.environ, "MUMEI_QUERY_CACHE": "off"}
    for target in TARGETS:
        try:
            source = target.source(root)
        except (OSError, ValueError):
            full = draft = restored = _failure("missing_source")
            convergence = "not_measured"
        else:
            draft_source, restored_source = _variants(target, source)
            full = _observe(binary, target, source, env)
            draft = _observe(binary, target, draft_source, env)
            restored = _observe(binary, target, restored_source, env)
            # One exact-source replay measures convergence without choosing or approving a fix.
            if not all(_complete(item) for item in (full, draft, restored)):
                convergence = "not_measured"
            elif restored_source == source and restored == full and full["verdict"] == "passed":
                convergence = "converged"
            else:
                convergence = "diverged"
        observation = {"full": full, "draft": draft, "restored": restored, "convergence": convergence}
        compared = {
            field: ("unmeasured" if full[field] is None or draft[field] is None
                    else "changed" if full[field] != draft[field] else "unchanged")
            for field in DIMENSIONS if field != "convergence"
        } | {"convergence": convergence}
        changes.update(compared.items())
        verdicts[draft["verdict"]] += 1
        drift = [
            dim for dim in DIMENSIONS[:-1]
            if full[dim] != expected[target.name]["full"][dim] or draft[dim] != expected[target.name]["draft"][dim]
        ]
        if convergence != "converged":
            drift.append("convergence")
        rows[target.name] = {
            "observation": observation,
            "comparison": compared,
            "regressed_dimensions": drift,
            "matched": not drift,
        }
    return {
        "targets": len(rows), "draft_verdicts": dict(verdicts),
        "changes": {dim: {kind: count for (field, kind), count in changes.items() if field == dim}
                    for dim in DIMENSIONS},
        "regressions": sum(not row["matched"] for row in rows.values()), "results": rows,
    }

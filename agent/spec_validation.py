"""Specification validation artifact (``mumei-agent.spec-validation/v1``).

Validates whether a candidate specification is internally useful — before
implementation verification is treated as adoption evidence. The artifact
is additive evidence: it changes no audit keys, proof verdicts, gate order
or exit codes, and it never rewrites the specification it inspects.

Trust boundary: every check here classifies the specification *as written*.
Nothing in this artifact establishes adequacy to business or domain reality
— that requires human/domain evidence, so ``adequacy`` is always explicit
``not_checkable`` rather than silently absent. An LLM-extracted specification
is never promoted to adequacy because a solver accepts it.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

SCHEMA = "mumei-agent.spec-validation/v1"

STATUSES = ("valid", "warning", "invalid", "unknown", "not_checkable")

_WORST = {"invalid": 4, "warning": 3, "unknown": 2, "valid": 1, "not_checkable": 0}

_VACUITY_MESSAGE_MARKERS = ("specification is vacuous", "surviving mutants")

_ATOM_HEADER_RE = re.compile(
    r"^\s*atom\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\((?P<params>[^)]*)\)",
    re.MULTILINE,
)
_CLAUSE_RE = re.compile(r"(requires|ensures)\s*:\s*(.+?);", re.DOTALL)
_PARAM_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*:")


def _split_conjuncts(clause: str) -> list[str]:
    """Split a clause on top-level ``&&``. Conservative: parentheses nesting
    is respected, anything unexpected stays whole rather than mis-split."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    i = 0
    while i < len(clause):
        ch = clause[i]
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        if depth == 0 and clause[i : i + 2] == "&&":
            parts.append("".join(current).strip())
            current = []
            i += 2
            continue
        current.append(ch)
        i += 1
    if "".join(current).strip():
        parts.append("".join(current).strip())
    return parts


def parse_mm_atoms(source_text: str) -> list[dict]:
    """Deterministic structural parse of atoms with their clause text.

    This is a validation-oriented reader, not the language parser: anything
    it cannot understand simply yields fewer checks for that atom, never a
    guessed verdict."""
    atoms: list[dict] = []
    headers = list(_ATOM_HEADER_RE.finditer(source_text))
    for index, match in enumerate(headers):
        # Span-slice to the next atom header or EOF. The body block is brace
        # nested and clauses themselves end in ';', so a regex terminator
        # cannot tell them apart — slicing cannot mis-split, and at worst
        # over-includes trailing comments, which the clause regex ignores.
        end = headers[index + 1].start() if index + 1 < len(headers) else len(source_text)
        span = source_text[match.end() : end]
        requires: list[str] = []
        ensures: list[str] = []
        for clause_match in _CLAUSE_RE.finditer(span):
            kind, text = clause_match.group(1), clause_match.group(2).strip()
            if kind == "requires":
                requires.append(text)
            else:
                ensures.append(text)
        params = [
            m.group(1)
            for m in _PARAM_RE.finditer(match.group("params"))
            if m.group(1) not in {"i64", "bool", "i32", "u64"}
        ]
        atoms.append(
            {
                "name": match.group("name"),
                "params": params,
                "requires": requires,
                "ensures": ensures,
                "span_start": match.end(),
                "span_end": end,
            }
        )
    return atoms


def _normalize_clause(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _is_literal(clause: str, literal: str) -> bool:
    return _normalize_clause(clause) == literal


def _deterministic_clause_checks(atom: dict) -> dict[str, dict]:
    """Deterministic per-atom checks that need no solver.

    Conservative direction throughout: only the clear cases are flagged,
    and nothing here ever strengthens a specification's standing — checks
    can only weaken it (valid -> warning/invalid), never the reverse."""
    checks: dict[str, dict] = {}

    requires = atom["requires"] or []
    ensures = atom["ensures"] or []

    # Clause informativeness: literal-true clauses carry no information;
    # a literal-false requires is a contradiction visible without a solver.
    findings: list[str] = []
    status = "valid"
    if any(_is_literal(clause, "false") for clause in requires):
        status = "invalid"
        findings.append("requires clause is literally false — unsatisfiable by construction")
    if any(_is_literal(clause, "true") for clause in requires):
        if status == "valid":
            status = "warning"
        findings.append("requires: true is non-informative — every input is admitted")
    if any(_is_literal(clause, "true") for clause in ensures):
        if status == "valid":
            status = "warning"
        findings.append("ensures: true is vacuous — every result is accepted")
    checks["clause_informativeness"] = {
        "status": status,
        "findings": findings,
        "basis": "deterministic",
    }

    # Duplicate clauses (exact after whitespace normalization).
    duplicates: list[str] = []
    seen: dict[str, int] = {}
    for clause in [*requires, *ensures]:
        normalized = _normalize_clause(clause)
        seen[normalized] = seen.get(normalized, 0) + 1
    duplicates = sorted(text for text, count in seen.items() if count > 1 and text not in {"true"})
    checks["duplicate_clauses"] = {
        "status": "warning" if duplicates else "valid",
        "findings": [f"duplicate clause: {text}" for text in duplicates],
        "basis": "deterministic",
    }

    # Disconnected ensures: references neither `result` nor any parameter.
    # Only the clear case is flagged — a clause mentioning anything
    # atom-related is left alone.
    disconnected: list[str] = []
    for clause in ensures:
        if _is_literal(clause, "true"):
            continue  # already reported by informativeness
        tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", clause))
        if "result" not in tokens and not any(p in tokens for p in atom["params"]):
            disconnected.append(_normalize_clause(clause))
    checks["disconnected_clauses"] = {
        "status": "warning" if disconnected else "valid",
        "findings": [
            f"ensures clause references neither result nor any parameter: {text}"
            for text in disconnected
        ],
        "basis": "deterministic",
    }
    return checks


def _solver_evidence_by_atom(verify_output: dict) -> dict[str, dict]:
    """Map mumei verify diagnostics back to per-atom solver evidence.

    Only evidence about the *specification* is extracted: requires-un sat
    contradictions and vacuity mutations. A failing body is not a spec
    defect and never feeds these checks."""
    by_atom: dict[str, dict] = {}
    for diag in verify_output.get("diagnostics") or []:
        if not isinstance(diag, dict):
            continue
        atom = str(diag.get("atom") or "")
        if not atom:
            continue
        entry = by_atom.setdefault(atom, {"requires_unsat": False, "vacuity": []})
        if diag.get("failure_type") == "requires_unsat":
            entry["requires_unsat"] = True
        message = str(diag.get("message") or "").lower()
        if any(marker in message for marker in _VACUITY_MESSAGE_MARKERS):
            entry["vacuity"].append(str(diag.get("message") or ""))
    return by_atom


def _run_mumei_verify(
    spec_path: str,
    mumei_bin: str | None,
    timeout_s: int = 120,
    vacuity_check: bool = True,
) -> tuple[dict | None, str | None]:
    """Run mumei verify. Returns (output, error).

    Any operational failure yields (None, reason) — callers must turn that
    into unknown/not_checkable, never into valid."""
    cmd = [mumei_bin or "mumei", "verify", spec_path, "--json"]
    if vacuity_check:
        cmd.append("--enable-vacuity-check")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except FileNotFoundError:
        return None, f"verifier binary not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return None, f"verifier timed out after {timeout_s}s"
    except OSError as exc:
        return None, f"verifier failed to start: {type(exc).__name__}"
    import json

    try:
        return json.loads(proc.stdout), None
    except (json.JSONDecodeError, ValueError):
        return None, "verifier output was not parseable JSON"


def _solver_checks(
    atom_name: str,
    solver_evidence: dict[str, dict] | None,
    solver_error: str | None,
    overall_success: bool = False,
) -> dict[str, dict]:
    if solver_error is not None:
        return {
            "precondition_satisfiability": {
                "status": "unknown",
                "findings": [f"solver evidence unavailable: {solver_error}"],
                "basis": "solver",
            },
            "postcondition_vacuity": {
                "status": "unknown",
                "findings": [f"solver evidence unavailable: {solver_error}"],
                "basis": "solver",
            },
        }
    evidence = (solver_evidence or {}).get(atom_name)
    if evidence is None:
        if overall_success:
            # The verifier only completes with status success when every
            # atom passed — including its requires-un sat detection and the
            # vacuity mutation analysis — so a clean run with no diagnostic
            # for this atom is positive evidence, not absence of evidence.
            return {
                "precondition_satisfiability": {
                    "status": "valid",
                    "findings": [],
                    "basis": "solver",
                },
                "postcondition_vacuity": {
                    "status": "valid",
                    "findings": [],
                    "basis": "solver",
                },
            }
        # Otherwise the atom may never have been reached: fail closed to
        # unknown rather than guessing valid.
        return {
            "precondition_satisfiability": {
                "status": "unknown",
                "findings": ["no per-atom solver evidence recorded — the atom may not have been reached"],
                "basis": "solver",
            },
            "postcondition_vacuity": {
                "status": "unknown",
                "findings": ["no per-atom solver evidence recorded — the atom may not have been reached"],
                "basis": "solver",
            },
        }
    # requires_unsat is detected before the proof attempt, so the vacuity
    # mutation analysis never ran for that atom — unknown, not valid.
    vacuity_status = "warning" if evidence["vacuity"] else "valid"
    vacuity_findings = [
        f"vacuous or near-vacuous specification: {message}" for message in evidence["vacuity"]
    ]
    if evidence["requires_unsat"] and not evidence["vacuity"]:
        vacuity_status = "unknown"
        vacuity_findings = ["vacuity analysis not reached — the requires contradiction aborts the proof attempt first"]
    return {
        "precondition_satisfiability": {
            "status": "invalid" if evidence["requires_unsat"] else "valid",
            "findings": (
                ["requires clause is unsatisfiable (solver: requires_unsat)"]
                if evidence["requires_unsat"]
                else []
            ),
            "basis": "solver",
        },
        "postcondition_vacuity": {
            "status": vacuity_status,
            "findings": vacuity_findings,
            "basis": "solver",
        },
    }


def _worst_status(checks: dict[str, dict]) -> str:
    # Conservative roll-up: an atom is "valid" only when every check that
    # exists produced positive evidence. unknown and not_checkable both mean
    # "no positive evidence" — for different reasons (evidence missing vs.
    # structurally not runnable in this lane) — and either one caps the atom
    # at unknown rather than letting missing evidence collapse into valid.
    worst = "valid"
    for check in checks.values():
        status = check.get("status", "unknown")
        if status == "not_checkable":
            status = "unknown"
        if _WORST.get(status, 2) > _WORST.get(worst, 1):
            worst = status
    return worst


REQUIREMENT_ROLLUP_STATUSES = ("valid", "warning", "invalid", "unknown", "not_established")


def _apply_traceability(atom_entries: list[dict], artifact: dict, traceability: dict | None) -> None:
    """Additively attach requirement links and a per-requirement roll-up.

    Consumes a mumei-agent.requirement-traceability/v1 artifact. Rules:

    - worst-status aggregation across linked atoms, with the same
      conservative cap as atoms: unknown/not_checkable never collapse into
      valid.
    - a requirement with no linked clauses is ``not_established`` — the
      roll-up is not meaningful, and unformalized intent must not silently
      pass.
    - links pointing at atoms absent from the validation input are a
      fail-closed ``invalid``: the evidence chain is inconsistent. Silent
      link typos must never read as satisfied requirements. Consumers
      validating an atom subset should pass a matching traceability subset.
    - when no traceability input is given at all, nothing changes: the
      per-atom/artifact semantics of the first slice are preserved verbatim.
    """
    if traceability is None:
        return
    if traceability.get("schema") != "mumei-agent.requirement-traceability/v1":
        artifact["traceability_error"] = (
            "unsupported or missing traceability artifact schema — links not applied"
        )
        return
    atom_index = {entry["atom"]: entry for entry in atom_entries}
    req_entries = []
    counts: dict[str, int] = {}
    rank = {"invalid": 4, "warning": 3, "unknown": 2, "valid": 1}
    for req in traceability.get("requirements", []):
        req_id = req.get("requirement_id", "?")
        linked_atoms = sorted({link["atom"] for link in req.get("linked_clauses", []) if isinstance(link, dict)})
        present = [name for name in linked_atoms if name in atom_index]
        missing = [name for name in linked_atoms if name not in atom_index]
        for name in present:
            atom_entry = atom_index[name]
            trace = atom_entry["traceability"]
            if trace["status"] == "not_linked":
                atom_entry["traceability"] = {"status": "linked", "requirement_ids": [req_id]}
            else:
                ids = trace.setdefault("requirement_ids", [])
                if req_id not in ids:
                    ids.append(req_id)
        note = None
        if not linked_atoms:
            rollup = "not_established"
            note = "requirement has no linked clauses — validation roll-up not meaningful"
        elif missing:
            rollup = "invalid"
            note = f"linked atoms absent from validation input — evidence chain inconsistent: {', '.join(missing)}"
        else:
            worst = "valid"
            for name in present:
                status = atom_index[name]["status"]
                if status == "not_checkable":
                    status = "unknown"
                if rank.get(status, 2) > rank.get(worst, 1):
                    worst = status
            rollup = worst
        counts[rollup] = counts.get(rollup, 0) + 1
        entry = {
            "requirement_id": req_id,
            "traceability_status": req.get("status"),
            "approval_state": req.get("approval", {}).get("state"),
            "linked_atoms": present,
            "validation_rollup": rollup,
        }
        if note:
            entry["note"] = note
        req_entries.append(entry)
    artifact["requirements"] = req_entries
    artifact["requirements_summary"] = counts | {"total": len(req_entries)}


def _adequacy_block(extraction_provenance: str) -> dict:
    return {
        "status": "not_checkable",
        "reason": (
            "host-domain adequacy requires human/domain evidence; mathematical "
            "verification cannot establish that a specification says the right "
            "thing, only that it is internally coherent"
        ),
        "extraction_provenance": extraction_provenance,
        "llm_promotion": (
            "an LLM-extracted specification is never promoted to adequacy "
            "because a solver accepts it — solver acceptance covers internal "
            "coherence of the extracted model only"
            if extraction_provenance == "llm"
            else "not applicable — no LLM extraction involved"
        ),
    }


def validate_mm_spec(
    spec_path: str,
    *,
    mumei_bin: str | None = None,
    solver: bool = True,
    timeout_s: int = 120,
    traceability: dict | None = None,
) -> dict:
    """Validate a .mm specification file into the additive artifact."""
    path = Path(spec_path)
    try:
        source_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "schema": SCHEMA,
            "spec_source": {
                "path": str(spec_path),
                "kind": "mm",
                "extraction_provenance": "none",
            },
            "atoms": [],
            "adequacy": _adequacy_block("none"),
            "extraction_limitations": [],
            "operational_error": f"spec source unreadable: {type(exc).__name__}",
            "summary": {status: 0 for status in STATUSES} | {"atoms": 0},
        }

    atoms = parse_mm_atoms(source_text)
    solver_error: str | None = None
    solver_evidence: dict[str, dict] | None = None
    overall_success = False
    if solver and atoms:
        verify_output, solver_error = _run_mumei_verify(str(path), mumei_bin, timeout_s)
        if verify_output is not None:
            solver_evidence = _solver_evidence_by_atom(verify_output)
            overall_success = verify_output.get("status") == "success"
    elif not solver:
        solver_error = "solver checks disabled"

    atom_entries = []
    counts = {status: 0 for status in STATUSES}
    for atom in atoms:
        checks = _deterministic_clause_checks(atom)
        if solver:
            checks.update(
                _solver_checks(atom["name"], solver_evidence, solver_error, overall_success)
            )
        else:
            checks["precondition_satisfiability"] = {
                "status": "not_checkable",
                "findings": ["solver checks disabled for this run"],
                "basis": "solver",
            }
            checks["postcondition_vacuity"] = {
                "status": "not_checkable",
                "findings": ["solver checks disabled for this run"],
                "basis": "solver",
            }
        status = _worst_status(checks)
        counts[status] = counts.get(status, 0) + 1
        atom_entries.append(
            {
                "atom": atom["name"],
                "status": status,
                "traceability": {
                    "status": "not_linked",
                    "reason": "no requirement-traceability links were provided with this input",
                },
                "checks": checks,
            }
        )

    artifact = {
        "schema": SCHEMA,
        "spec_source": {
            "path": str(spec_path),
            "kind": "mm",
            "extraction_provenance": "none",
        },
        "atoms": atom_entries,
        "adequacy": _adequacy_block("none"),
        "extraction_limitations": [],
        "summary": counts | {"atoms": len(atoms)},
    }
    _apply_traceability(atom_entries, artifact, traceability)
    return artifact


def validate_extracted_atoms(
    atoms: list[dict],
    *,
    extraction_provenance: str,
    source_description: str,
    traceability: dict | None = None,
) -> dict:
    """Validate an extracted foreign-code specification (deterministic only).

    Solver-backed checks are explicitly not_checkable in this slice: the
    extraction atoms are not rendered to .mm here, and missing evidence is
    stated rather than omitted. Deterministic clause checks still apply —
    fail closed, never silently valid."""
    atom_entries = []
    counts = {status: 0 for status in STATUSES}
    for atom in atoms:
        normalized = {
            "name": atom.get("name") or atom.get("function") or "unknown",
            "params": list(atom.get("params") or atom.get("parameters") or []),
            "requires": list(atom.get("requires") or []),
            "ensures": list(atom.get("ensures") or []),
        }
        checks = _deterministic_clause_checks(normalized)
        checks["precondition_satisfiability"] = {
            "status": "not_checkable",
            "findings": ["solver-backed checks require .mm rendering, which this slice does not perform"],
            "basis": "solver",
        }
        checks["postcondition_vacuity"] = {
            "status": "not_checkable",
            "findings": ["solver-backed checks require .mm rendering, which this slice does not perform"],
            "basis": "solver",
        }
        status = _worst_status(checks)
        counts[status] = counts.get(status, 0) + 1
        atom_entries.append(
            {
                "atom": normalized["name"],
                "status": status,
                "traceability": {
                    "status": "not_linked",
                    "reason": "no requirement-traceability links were provided with this input",
                },
                "checks": checks,
            }
        )

    artifact = {
        "schema": SCHEMA,
        "spec_source": {
            "path": source_description,
            "kind": "extraction",
            "extraction_provenance": extraction_provenance,
        },
        "atoms": atom_entries,
        "adequacy": _adequacy_block(extraction_provenance),
        "extraction_limitations": _extraction_limitations(extraction_provenance),
        "summary": counts | {"atoms": len(atoms)},
    }
    _apply_traceability(atom_entries, artifact, traceability)
    return artifact


def _extraction_limitations(extraction_provenance: str) -> list[dict]:
    """Typed classification of what this extraction artifact cannot evidence.

    Every entry is explicit rather than omitted: consumers must not have to
    guess whether a missing capability means "checked and fine" or "never
    evaluated". kinds:
    - extraction_gap: evidence the extraction lane structurally cannot produce here
    - unsupported_assumption: an assumption the consumer must accept for the
      deterministic findings to mean anything — flagged, never silently made
    - missing_traceability: requirement links absent from the input"""
    limitations = [
        {
            "kind": "extraction_gap",
            "detail": "solver-backed checks not_checkable: extraction atoms are not rendered to .mm in this slice",
            "affected_checks": ["precondition_satisfiability", "postcondition_vacuity"],
        },
        {
            "kind": "unsupported_assumption",
            "detail": (
                "clauses are treated as text for deterministic checks; their meaning in the host "
                "language semantics is not modeled, so a clause that is vacuous in host semantics "
                "but not textually literal-true is not detected"
            ),
        },
        {
            "kind": "unsupported_assumption",
            "detail": (
                "clause duplicates and disconnectedness are judged on normalized text; "
                "semantically equivalent but textually different clauses are not detected"
            ),
        },
        {
            "kind": "missing_traceability",
            "detail": "no requirement-traceability links were provided with this input; findings report per atom only",
        },
    ]
    if extraction_provenance == "llm":
        limitations.append(
            {
                "kind": "extraction_gap",
                "detail": (
                    "LLM extraction fidelity is itself unverified: clauses may paraphrase or omit "
                    "host-code behavior, so even internally valid findings do not evidence the "
                    "specification matches the source"
                ),
            }
        )
    return limitations

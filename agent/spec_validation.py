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

INTERPRETATION_CEILING = (
    "internal-consistency evidence only — a `valid` status means the named deterministic or "
    "solver check found no internal inconsistency in the specification text. It is never "
    "implementation correctness, intent fidelity, business or domain adequacy, approval, "
    "defect detection, or semantic equivalence, and absence of a finding is never positive "
    "proof of strength."
)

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
    if not isinstance(verify_output, dict):
        return {}
    by_atom: dict[str, dict] = {}
    for diag in verify_output.get("diagnostics") or []:
        if not isinstance(diag, dict):
            continue
        atom = str(diag.get("atom") or "")
        if not atom:
            continue
        message = str(diag.get("message") or "")
        is_requires_evidence = diag.get("failure_type") == "requires_unsat"
        is_vacuity_evidence = any(marker in message.lower() for marker in _VACUITY_MESSAGE_MARKERS)
        # Type/lowering diagnostics may carry an atom name even though no proof
        # obligation was evaluated. They are operational evidence absence, never
        # positive solver evidence for that atom.
        if not (is_requires_evidence or is_vacuity_evidence):
            continue
        entry = by_atom.setdefault(atom, {"requires_unsat": False, "vacuity": []})
        if is_requires_evidence:
            entry["requires_unsat"] = True
        if is_vacuity_evidence:
            entry["vacuity"].append(message)
    return by_atom


def _proof_attempt_block_reason(verify_output: dict | None) -> str | None:
    if not isinstance(verify_output, dict):
        return "verifier output missing or malformed"
    failure_type = verify_output.get("failure_type")
    if failure_type == "spec_lowering_failed":
        return "rendered specification failed lowering before proof attempts"
    status = verify_output.get("status")
    if status in {"input_error", "internal_error"}:
        return f"verifier could not evaluate the rendered specification (status {status})"
    if status == "unverifiable":
        return "verifier capability limitation before proof attempts"
    return None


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
                "status": "not_checkable",
                "findings": [f"solver evidence unavailable: {solver_error}"],
                "basis": "solver",
            },
            "postcondition_vacuity": {
                "status": "not_checkable",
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


def validate_spec_validation_artifact(artifact: dict, *, expect_requirements: bool = False) -> list[str]:
    """Structural validation for the additive spec-validation artifact.

    This validates artifact shape only. It never re-checks the semantic
    verdicts and never promotes solver acceptance into business adequacy."""
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact must be a JSON object"]
    if artifact.get("schema") != SCHEMA:
        problems.append("unexpected schema")
    source = artifact.get("spec_source")
    if not isinstance(source, dict) or source.get("kind") not in {"mm", "extraction"}:
        problems.append("spec_source missing or has unsupported kind")
    if isinstance(source, dict) and source.get("extraction_provenance") not in {"none", "deterministic", "llm"}:
        problems.append("extraction provenance outside pinned vocabulary")
    atoms = artifact.get("atoms")
    if not isinstance(atoms, list):
        problems.append("atoms must be a list")
        atoms = []
    for index, atom in enumerate(atoms):
        if not isinstance(atom, dict):
            problems.append(f"atom {index} is not an object")
            continue
        if not atom.get("atom"):
            problems.append(f"atom {index} has no name")
        if atom.get("status") not in STATUSES:
            problems.append(f"atom {atom.get('atom', index)} status outside vocabulary")
        if not isinstance(atom.get("checks"), dict) or not atom["checks"]:
            problems.append(f"atom {atom.get('atom', index)} checks missing or empty")
        if not isinstance(atom.get("traceability"), dict):
            problems.append(f"atom {atom.get('atom', index)} traceability block missing")
    adequacy = artifact.get("adequacy")
    if not isinstance(adequacy, dict) or adequacy.get("status") != "not_checkable":
        problems.append("adequacy must remain explicit not_checkable")
    ceiling = artifact.get("interpretation_ceiling")
    if not isinstance(ceiling, str) or "internal-consistency evidence only" not in ceiling or "never" not in ceiling:
        problems.append("interpretation_ceiling missing or weakened — positive check statuses must never read as verdicts")
    if not isinstance(artifact.get("extraction_limitations"), list):
        problems.append("extraction_limitations must be a list")
    summary = artifact.get("summary")
    if not isinstance(summary, dict) or summary.get("atoms") != len(atoms):
        problems.append("summary atom count inconsistent")
    if expect_requirements:
        requirements = artifact.get("requirements")
        if not isinstance(requirements, list):
            problems.append("requirement roll-up missing despite traceability input")
        else:
            req_summary = artifact.get("requirements_summary")
            if not isinstance(req_summary, dict) or req_summary.get("total") != len(requirements):
                problems.append("requirement roll-up summary inconsistent")
    return problems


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
            "interpretation_ceiling": INTERPRETATION_CEILING,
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
            if isinstance(verify_output, dict):
                solver_evidence = _solver_evidence_by_atom(verify_output)
                overall_success = verify_output.get("status") in {"success", "passed"}
            solver_error = _proof_attempt_block_reason(verify_output)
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
        "interpretation_ceiling": INTERPRETATION_CEILING,
        "extraction_limitations": [],
        "summary": counts | {"atoms": len(atoms)},
    }
    _apply_traceability(atom_entries, artifact, traceability)
    return artifact


_MM_TYPES = {"i64", "i32", "u64", "bool"}
_INT_LITERAL_RE = re.compile(r"^-?\d+$")


def _normalize_extraction_param(param) -> tuple[str, str | None]:
    """Return (name, type-or-None) for one extraction param shape.

    Shapes tolerated: plain name strings, "name: type" strings, and dicts
    with name/type keys. Anything else yields an empty name, which the
    renderer fails closed on."""
    if isinstance(param, str):
        if ":" in param:
            name, ptype = param.split(":", 1)
            return name.strip(), ptype.strip()
        return param.strip(), None
    if isinstance(param, dict):
        return str(param.get("name") or param.get("param") or "").strip(), (
            str(param.get("type")).strip() if param.get("type") else None
        )
    return "", None


def _infer_param_type(name: str, clauses: list[str]) -> str | None:
    """Conservative type inference from clause text.

    Only unambiguous evidence types a parameter: comparison against a
    boolean literal types it bool; arithmetic use or comparison against an
    integer literal types it i64. Mixed or absent evidence yields None —
    the caller fails closed rather than guessing."""
    evidence: set[str] = set()
    for clause in clauses:
        for match in re.finditer(rf"\b{re.escape(name)}\b\s*(==|!=)\s*(true|false)\b", clause):
            evidence.add("bool")
        for match in re.finditer(rf"\b(true|false)\b\s*(==|!=)\s*{re.escape(name)}\b", clause):
            evidence.add("bool")
        if re.search(rf"\b{re.escape(name)}\b\s*[+\-*/%]", clause) or re.search(rf"[+\-*/%]\s*\b{re.escape(name)}\b", clause):
            evidence.add("i64")
        for match in re.finditer(rf"\b{re.escape(name)}\b\s*(?:<|>|<=|>=|==|!=)\s*(-?\d+)\b", clause):
            evidence.add("i64")
        for match in re.finditer(rf"\b(-?\d+)\b\s*(?:<|>|<=|>=|==|!=)\s*{re.escape(name)}\b", clause):
            evidence.add("i64")
    if len(evidence) == 1:
        return evidence.pop()
    return None


_STRUCT_DEF_RE = re.compile(r"^\s*struct\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{(?P<body>.*)\}\s*$", re.DOTALL)
_STRUCT_FIELD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")
_RESULT_FIELD_RE = re.compile(r"\bresult\.([A-Za-z_][A-Za-z0-9_]*)\b")
_RESULT_NESTED_RE = re.compile(r"\bresult\.[A-Za-z_][A-Za-z0-9_]*\s*\.")


def _parse_struct_defs(struct_defs) -> tuple[list[dict], str | None]:
    """Parse simple struct context into a canonical, non-executable shape.

    Only leaf fields with pinned scalar .mm types are supported. Anything
    else is a render limitation, never a guessed type or copied arbitrary
    struct text."""
    if not struct_defs:
        return [], None
    if not isinstance(struct_defs, list) or any(not isinstance(raw, str) for raw in struct_defs):
        return [], "struct_defs must be a list of struct declaration strings"
    parsed: list[dict] = []
    names: set[str] = set()
    for raw in struct_defs:
        match = _STRUCT_DEF_RE.match(raw)
        if match is None:
            return [], "struct_defs contain an unsupported or malformed struct declaration"
        name = match.group(1)
        if name in names:
            return [], f"duplicate struct name {name!r} in struct_defs"
        names.add(name)
        fields: list[tuple[str, str]] = []
        field_names: set[str] = set()
        for line in match.group("body").replace(";", "\n").splitlines():
            line = line.strip().rstrip(",")
            if not line:
                continue
            field_match = _STRUCT_FIELD_RE.match(line)
            if field_match is None:
                return [], f"struct {name} contains an unsupported field declaration"
            field_name, field_type = field_match.groups()
            if field_name in field_names:
                return [], f"struct {name} duplicates field {field_name!r}"
            if field_type not in _MM_TYPES:
                return [], f"struct {name}.{field_name} type {field_type!r} has no safe scalar .mm mapping"
            field_names.add(field_name)
            fields.append((field_name, field_type))
        if not fields:
            return [], f"struct {name} has no fields"
        parsed.append({"name": name, "fields": fields})
    return parsed, None


def _render_struct_def(struct: dict) -> str:
    fields = "\n".join(f"    {name}: {ptype}," for name, ptype in struct["fields"])
    return f"struct {struct['name']} {{\n{fields}\n}}\n\n"


def _struct_stub_body(struct: dict) -> str:
    values = []
    for field_name, field_type in struct["fields"]:
        value = "false" if field_type == "bool" else "0"
        values.append(f"{field_name}: {value}")
    return f"{struct['name']} {{ " + ", ".join(values) + " }"


def _select_result_struct(atom_name: str, clauses: list[str], struct_defs) -> tuple[dict | None, str | None]:
    field_refs: set[str] = set()
    for clause in clauses:
        field_refs.update(_RESULT_FIELD_RE.findall(clause))
    if not field_refs:
        return None, None
    if any(_RESULT_NESTED_RE.search(clause) for clause in clauses):
        return None, f"atom {atom_name} uses nested result fields, which extraction rendering does not support"
    structs, error = _parse_struct_defs(struct_defs)
    if error is not None:
        return None, f"struct result context unavailable: {error}"
    if not structs:
        return None, f"atom {atom_name} uses result fields but no struct result context was provided"
    candidates = [
        struct for struct in structs
        if field_refs.issubset({field_name for field_name, _ in struct["fields"]})
    ]
    if len(candidates) != 1:
        return None, (
            f"atom {atom_name} result fields {sorted(field_refs)} do not select exactly one struct "
            f"({len(candidates)} candidates)"
        )
    return candidates[0], None


def render_atom_to_mm(atom: dict) -> tuple[str | None, str | None]:
    """Render one extraction atom to a minimal .mm source, conservatively.

    Returns (source, None) or (None, reason). Fail-closed rules: unknown or
    conflicting param types, missing atom names, and untypeable params all
    refuse rendering with an explicit reason — the check is never dropped
    and never silently valid.

    Boundary: the body is a stub (`body: 0;`) whose only purpose is making
    the file parseable. Solver evidence extracted from the render covers
    requires-satisfiability and vacuity *of the specification as written*
    only — never anything about implementation behavior, matching the
    evidence extraction in `_solver_evidence_by_atom`, which ignores body
    failures by design.
    """
    name = str(atom.get("name") or "").strip()
    if not name or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return None, f"atom name {name!r} is not renderable as a .mm identifier"
    clauses = list(atom.get("requires") or []) + list(atom.get("ensures") or [])
    typed_params: list[str] = []
    untypeable: list[str] = []
    for raw in atom.get("params") or []:
        pname, ptype = _normalize_extraction_param(raw)
        if not pname or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", pname):
            return None, f"param of atom {name} is not renderable as a .mm identifier: {raw!r}"
        if ptype is not None:
            if ptype not in _MM_TYPES:
                untypeable.append(f"{pname} (declared type {ptype!r} has no safe .mm mapping)")
                continue
        else:
            ptype = _infer_param_type(pname, clauses)
            if ptype is None:
                untypeable.append(f"{pname} (no unambiguous type evidence in clauses)")
                continue
        typed_params.append(f"{pname}: {ptype}")
    if untypeable:
        return None, "untypeable params: " + "; ".join(untypeable)
    requires = "".join(f"    requires: {clause};\n" for clause in (atom.get("requires") or []))
    ensures = "".join(f"    ensures: {clause};\n" for clause in (atom.get("ensures") or []))
    if not requires and not ensures:
        return None, f"atom {name} carries no clauses — nothing for the solver to check"
    result_struct, result_error = _select_result_struct(name, clauses, atom.get("struct_defs"))
    if result_error is not None:
        return None, result_error
    params_text = ", ".join(typed_params)
    witness_body = atom.get("witness_body")
    if witness_body is not None and not isinstance(witness_body, str):
        return None, f"witness_body of atom {name} must be a string expression"
    if isinstance(witness_body, str) and not witness_body.strip():
        return None, f"witness_body of atom {name} must be non-empty when present"
    # A witness body replaces the stub so the vacuity mutation analysis can
    # execute at all: a trivially-unsatisfying stub aborts verification before
    # the analysis runs. Solver evidence extraction still covers only the
    # specification (requires-satisfiability, vacuity) — body correctness
    # evidence is never extracted, witness or stub alike.
    if result_struct is None:
        body = witness_body if witness_body is not None else "0"
        source = (
            f"atom {name}({params_text}) -> i64\n"
            f"{requires}{ensures}"
            f"    body: {body};\n"
        )
    else:
        body = witness_body if witness_body is not None else _struct_stub_body(result_struct)
        source = (
            _render_struct_def(result_struct)
            + f"atom {name}({params_text}) -> {result_struct['name']}\n"
            + f"{requires}{ensures}"
            + f"    body: {body};\n"
        )
    return source, None


def _extraction_string_list(value, field: str) -> tuple[list[str], str | None]:
    if value is None:
        return [], None
    if isinstance(value, str):
        return [value], None
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return list(value), None
    return [], f"{field} must be a string or a list of strings"


def _extraction_param_list(value) -> tuple[list, str | None]:
    if value is None:
        return [], None
    if isinstance(value, str):
        return [value], None
    if isinstance(value, list) and all(isinstance(entry, (str, dict)) for entry in value):
        return list(value), None
    return [], "params must be a string or a list of strings/objects"


def _combine_rendered_sources(sources: dict[str, str]) -> tuple[str | None, str | None]:
    """Combine independently rendered atoms, deduplicating identical struct context.

    Conflicting definitions of the same struct name are a render-boundary
    failure for the whole combined input rather than an ambiguous verifier
    result."""
    struct_blocks: dict[str, str] = {}
    atom_bodies: list[str] = []
    for source in sources.values():
        remainder = source
        blocks: list[str] = []
        while remainder.startswith("struct "):
            end = remainder.find("\n\n")
            if end == -1:
                return None, "rendered struct block was not terminated"
            blocks.append(remainder[: end + 2])
            remainder = remainder[end + 2 :]
        for block in blocks:
            match = re.match(r"struct\s+([A-Za-z_][A-Za-z0-9_]*)", block)
            if match is None:
                return None, "rendered struct block was malformed"
            name = match.group(1)
            existing = struct_blocks.get(name)
            if existing is not None and existing != block:
                return None, f"conflicting struct definitions for {name!r} across extraction atoms"
            struct_blocks[name] = block
        atom_bodies.append(remainder)
    return "".join(struct_blocks.values()) + "\n".join(atom_bodies), None


def validate_extracted_atoms(
    atoms: list[dict],
    *,
    extraction_provenance: str,
    source_description: str,
    mumei_bin: str | None = None,
    solver: bool = True,
    timeout_s: int = 120,
    traceability: dict | None = None,
) -> dict:
    """Validate an extracted foreign-code specification.

    Atoms are conservatively rendered to a minimal `.mm` file (stub bodies)
    so the same solver evidence path as `.mm` inputs applies. Atoms that
    cannot be rendered keep ``not_checkable`` solver checks with an explicit
    reason — the check is never dropped and never reported valid without
    solver evidence. The render boundary is documented in the artifact:
    stub bodies mean solver evidence covers the specification as written,
    never implementation behavior."""
    normalized_atoms = []
    for atom in atoms:
        requires, requires_error = _extraction_string_list(atom.get("requires"), "requires")
        ensures, ensures_error = _extraction_string_list(atom.get("ensures"), "ensures")
        params, params_error = _extraction_param_list(atom.get("params") or atom.get("parameters"))
        struct_defs, struct_defs_error = _extraction_string_list(atom.get("struct_defs"), "struct_defs")
        name = atom.get("name") or atom.get("function") or "unknown"
        shape_findings = [error for error in (requires_error, ensures_error, params_error, struct_defs_error) if error]
        if not isinstance(name, str) or not name.strip():
            shape_findings.append("atom name must be a non-empty string")
            name = "unknown"
        witness_body = atom.get("witness_body")
        normalized_atoms.append({
            "name": name,
            "params": params,
            "requires": requires,
            "ensures": ensures,
            "struct_defs": struct_defs,
            "witness_body": witness_body,
            "_shape_findings": shape_findings,
        })

    name_counts: dict[str, int] = {}
    for atom in normalized_atoms:
        name_counts[atom["name"]] = name_counts.get(atom["name"], 0) + 1
    for atom in normalized_atoms:
        if name_counts[atom["name"]] > 1:
            atom["_shape_findings"].append(f"duplicate atom name {atom['name']!r} makes per-atom solver evidence ambiguous")

    rendered_sources: dict[str, str] = {}
    render_failures: dict[str, str] = {}
    if solver:
        for atom in normalized_atoms:
            source, reason = render_atom_to_mm(atom)
            if source is not None:
                rendered_sources[atom["name"]] = source
            else:
                render_failures[atom["name"]] = reason or "unknown render failure"

    solver_error: str | None = None
    solver_evidence: dict[str, dict] | None = None
    overall_success = False
    if solver and rendered_sources:
        import tempfile

        combined, combine_error = _combine_rendered_sources(rendered_sources)
        render_path = None
        if combine_error is not None:
            solver_error = f"could not combine rendered extraction atoms: {combine_error}"
        elif combined is not None:
            try:
                with tempfile.NamedTemporaryFile("w", suffix=".mm", delete=False, encoding="utf-8") as handle:
                    handle.write(combined)
                    render_path = handle.name
            except OSError as exc:
                render_path = None
                solver_error = f"could not write rendered .mm: {type(exc).__name__}"
        if render_path is not None:
            verify_output, solver_error = _run_mumei_verify(render_path, mumei_bin, timeout_s)
            if verify_output is not None:
                if isinstance(verify_output, dict):
                    solver_evidence = _solver_evidence_by_atom(verify_output)
                    overall_success = verify_output.get("status") in {"success", "passed"}
                solver_error = _proof_attempt_block_reason(verify_output)
            try:
                Path(render_path).unlink()
            except OSError:
                pass
    elif solver and not rendered_sources:
        solver_error = "no extraction atom could be rendered to .mm"
    elif not solver:
        solver_error = "solver checks disabled"

    atom_entries = []
    counts = {status: 0 for status in STATUSES}
    for atom, normalized in zip(atoms, normalized_atoms):
        checks = {}
        if normalized["_shape_findings"]:
            checks["input_shape"] = {
                "status": "invalid",
                "findings": normalized["_shape_findings"],
                "basis": "deterministic",
            }
        checks.update(_deterministic_clause_checks(normalized))
        if not solver:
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
        elif normalized["name"] in render_failures:
            reason = render_failures[normalized["name"]]
            checks["precondition_satisfiability"] = {
                "status": "not_checkable",
                "findings": [f"atom not renderable to .mm: {reason}"],
                "basis": "solver",
            }
            checks["postcondition_vacuity"] = {
                "status": "not_checkable",
                "findings": [f"atom not renderable to .mm: {reason}"],
                "basis": "solver",
            }
        else:
            checks.update(
                _solver_checks(normalized["name"], solver_evidence, solver_error, overall_success)
            )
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
        "interpretation_ceiling": INTERPRETATION_CEILING,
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
            "kind": "unsupported_assumption",
            "detail": (
                "solver evidence comes from a rendered .mm file whose bodies are stubs: it covers "
                "requires-satisfiability and vacuity of the specification as written, never "
                "implementation behavior. Atoms that cannot be rendered (unsafe or unclear param "
                "types) keep not_checkable solver checks with an explicit reason"
            ),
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

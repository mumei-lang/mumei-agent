"""Spec-only escape analysis — body-independent vacuity evidence for cataloged
escape classes, implementing the accepted design of
docs/analysis/2026-12-04-witness-synthesis-vacuity-design.md (#1566/#1573).

Mechanism: constructive degenerate-implementation verification. For each
cataloged escape class, a degenerate implementation is derived mechanically
from the result shape (never caller-supplied, never witness-shaped) and
verified against the specification unchanged. A clean verification is a
*proof* that the escape exists — the degenerate implementation satisfying
the spec is exhibited, not inferred. Detection is one-sided by construction:
`escape_detected` is proof, but its absence is never proof of absence, which
is exactly why the positive vocabulary is `no_cataloged_escape_detected` —
never `non_vacuous`.

Ceiling: everything here is internal-consistency evidence — properties of
the specification as written. Nothing here is implementation correctness,
intent fidelity, business adequacy, approval, or semantic equivalence.

Coverage catalog (explicit, enumerable — anything outside it is
`not_established`, never silently strong):

- `never_success`: atoms whose result is a struct with a boolean field
  named `ok`. Probe: the degenerate never-success implementation
  (`ok: false`, other fields zero-valued).
- `constant_output`: atoms whose result is a scalar `i64` or a struct with
  only zero-valued-expressible fields (`i64`/`bool`). Probe: the zero-valued
  constant implementation.

Uncovered shapes — bool/f64/other scalar results, structs with non-zero-
expressible field types, missing struct definitions, multiple atom results
beyond the catalog — are `not_established` with the reason explicit.

Integration boundary: this module is NOT wired into replacement validation,
routing, or any adoption decision in this slice. Follow-up integration is
explicit future work — consuming these outcomes to change routing/terminal
semantics requires its own pre-registered slice, never a silent semantic
change here.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

SCHEMA = "mumei-agent.spec-escape-analysis/v1"

CEILING = (
    "escape analysis is internal-consistency evidence about the specification "
    "as written — never implementation correctness, intent fidelity, business "
    "adequacy, approval, or semantic equivalence. no_cataloged_escape_detected "
    "means only that none of the cataloged escape classes were proven present; "
    "uncataloged escape shapes are indistinguishable from strength"
)

COVERAGE_CATALOG = {
    "never_success": "result struct with a bool field named 'ok' — probe is the never-success implementation (ok: false, zero-valued other fields)",
    "constant_output": "scalar i64 result or struct result with only i64/bool fields — probe is the zero-valued constant implementation",
}

ZERO_VALUE = {"i64": "0", "bool": "false"}


def _parse_struct_defs(struct_defs) -> dict[str, list[tuple[str, str]]]:
    """Parse struct definitions into {name: [(field, type)]}. Defensive —
    unparseable definitions yield absence, never guesses."""
    if isinstance(struct_defs, str):
        struct_defs = [struct_defs]
    structs: dict[str, list[tuple[str, str]]] = {}
    for entry in struct_defs or []:
        if not isinstance(entry, str):
            continue
        match = re.search(r"struct\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{([^}]*)\}", entry, re.S)
        if not match:
            continue
        fields = []
        for line in match.group(2).splitlines():
            line = line.strip().rstrip(",")
            fmatch = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z0-9_]+)$", line)
            if fmatch:
                fields.append((fmatch.group(1), fmatch.group(2)))
        if fields:
            structs[match.group(1)] = fields
    return structs


def _result_struct_name(atom: dict) -> str | None:
    """Determine the result struct for an extraction-shaped atom: the struct
    whose fields are referenced as result.<field> in the clauses, mirroring
    the render path's selection. Absent when ambiguous or unknown."""
    clauses = " ".join(str(c) for c in (atom.get("requires") or []) + (atom.get("ensures") or []))
    structs = _parse_struct_defs(atom.get("struct_defs"))
    referenced = set(re.findall(r"result\.([A-Za-z_][A-Za-z0-9_]*)", clauses))
    if not referenced:
        return None
    for name, fields in structs.items():
        if referenced and referenced <= {f for f, _ in fields}:
            return name
    return None


def _struct_literal(name: str, fields: list[tuple[str, str]], overrides: dict[str, str]) -> str | None:
    parts = []
    for fname, ftype in fields:
        if fname in overrides:
            parts.append(f"{fname}: {overrides[fname]}")
        elif ftype in ZERO_VALUE:
            parts.append(f"{fname}: {ZERO_VALUE[ftype]}")
        else:
            return None
    return f"{name} {{ " + ", ".join(parts) + " }"


def _render_probe(atom: dict, body: str) -> str | None:
    """Render a single-atom probe .mm source with the given degenerate body.
    Shares the render boundary of the extraction path: the probe verifies the
    specification against a mechanically derived implementation — the body is
    the constructive evidence, never caller input."""
    from agent.spec_validation import render_atom_to_mm

    probe_atom = {
        "name": atom.get("name"),
        "params": atom.get("params") or [],
        "requires": atom.get("requires") or [],
        "ensures": atom.get("ensures") or [],
        "struct_defs": atom.get("struct_defs"),
        "witness_body": body,
    }
    source, _reason = render_atom_to_mm(probe_atom)
    return source


def _run_verify(source: str, mumei_bin: str | None, timeout_s: int) -> tuple[dict | None, str | None]:
    from agent.spec_validation import _run_mumei_verify

    try:
        with tempfile.NamedTemporaryFile("w", suffix=".mm", delete=False, encoding="utf-8") as handle:
            handle.write(source)
            path = handle.name
    except OSError as exc:
        return None, f"could not write probe: {type(exc).__name__}"
    try:
        return _run_mumei_verify(path, mumei_bin, timeout_s, vacuity_check=False)
    finally:
        try:
            Path(path).unlink()
        except OSError:
            pass


def _class_probe(atom: dict, body: str, mumei_bin: str | None, timeout_s: int) -> dict:
    """Run one constructive degenerate-implementation probe.

    escape_detected is proof — the degenerate implementation verifying clean
    against the unchanged spec IS the exhibited escape. Anything else is not
    proof of absence: failure shows only that THIS degenerate implementation
    does not satisfy the spec."""
    source = _render_probe(atom, body)
    if source is None:
        return {"status": "not_established", "reason": "probe atom not renderable — shape outside the renderable subset"}
    output, error = _run_verify(source, mumei_bin, timeout_s)
    if error is not None or output is None:
        return {"status": "not_established", "reason": f"solver/operational failure: {error or 'no verifier output'}"}
    failure_type = output.get("failure_type")
    if failure_type == "requires_unsat" or any(
        isinstance(d, dict) and d.get("failure_type") == "requires_unsat" for d in output.get("diagnostics") or []
    ):
        return {
            "status": "not_established",
            "reason": "requires clause unsatisfiable — any implementation verifies vacuously, so a clean probe would be spurious; requires-unsat is a different defect class outside this analysis",
        }
    if output.get("status") in {"success", "passed"}:
        return {
            "status": "escape_detected",
            "evidence": "constructive — the degenerate implementation verified clean against the unchanged specification; the escape is exhibited, not inferred",
        }
    return _classify_probe_failure(output)


# Failure shapes where the proof attempt itself never established anything —
# spec lowering failures, unresolved names, input/internal errors, missing
# diagnostics. None of these may read as "the spec rejects the degenerate
# implementation". Only a verification that actually executed and judged the
# degenerate body against the clauses is negative evidence.
_PROOF_ATTEMPT_FAILURE_MARKERS = (
    "unresolved name",
    "failed to lower",
    "unsupported",
    "not supported",
    "parse error",
    "type error",
)
_GENUINE_FAILURE_TYPES = {"postcondition_violated", "requires_violated", "invariant_violated", "precondition_violated"}


def _classify_probe_failure(output: dict) -> dict:
    """Fail-closed classification of a non-success verify output.

    `no_escape_detected` requires positive evidence that verification actually
    executed against the degenerate body: a genuine semantic failure type, at
    least one diagnostic, and no proof-attempt-failure marker in any message.
    Everything else is `not_established`."""
    status = output.get("status")
    if status in {"input_error", "internal_error", "unverifiable"}:
        return {"status": "not_established", "reason": f"verifier returned {status} — the proof attempt never ran; not evidence the spec rejects degenerate implementations"}
    failure_type = output.get("failure_type")
    if failure_type in {"spec_lowering_failed", "input_error", "internal_error", "unverifiable"}:
        return {"status": "not_established", "reason": f"{failure_type} — the proof attempt was blocked before execution"}
    diagnostics = [d for d in output.get("diagnostics") or [] if isinstance(d, dict)]
    if not diagnostics:
        return {"status": "not_established", "reason": "verify failed with no diagnostics — nothing shows the degenerate body was actually evaluated"}
    messages = " ".join(str(d.get("message", "")) for d in diagnostics).lower()
    for marker in _PROOF_ATTEMPT_FAILURE_MARKERS:
        if marker in messages:
            return {"status": "not_established", "reason": f"proof attempt failure ('{marker}') — the spec could not be evaluated as written, so failure is not evidence it rejects degenerate implementations"}
    types = {d.get("failure_type") for d in diagnostics}
    if failure_type in _GENUINE_FAILURE_TYPES or types & _GENUINE_FAILURE_TYPES:
        return {"status": "no_escape_detected", "reason": "verification executed and the degenerate implementation does not satisfy the specification — absence of detection, never proof of absence"}
    return {"status": "not_established", "reason": f"failure type {failure_type or sorted(t for t in types if t) or 'unknown'} is not a genuine semantic verdict — fail closed"}


def _resolve_mumei_bin(mumei_bin: str | None) -> str | None:
    if mumei_bin:
        return mumei_bin
    import os
    import shutil

    return os.environ.get("MUMEI_BIN") or shutil.which("mumei")


def analyze_atom_escape(atom: dict, *, mumei_bin: str | None = None, timeout_s: int = 120, solver: bool = True) -> dict:
    """Analyze one extraction-shaped atom for cataloged escape classes."""
    mumei_bin = _resolve_mumei_bin(mumei_bin)
    name = atom.get("name") or atom.get("function") or "unknown"
    clauses = list(atom.get("requires") or []) + list(atom.get("ensures") or [])
    entry: dict = {"atom": name, "escape_classes": {}, "coverage_note": None}

    if not clauses:
        entry["outcome"] = "not_established"
        entry["coverage_note"] = "atom carries no clauses — nothing to analyze"
        return entry
    if not solver:
        entry["outcome"] = "not_established"
        entry["coverage_note"] = "solver disabled for this run — escape analysis never guesses"
        return entry

    structs = _parse_struct_defs(atom.get("struct_defs"))
    result_struct = _result_struct_name(atom)
    struct_fields = structs.get(result_struct) if result_struct else None

    class_results: dict[str, dict] = {}

    # --- never_success: result struct with a bool field named 'ok'
    if result_struct and struct_fields:
        ok_fields = [(f, t) for f, t in struct_fields if f == "ok" and t == "bool"]
        if ok_fields:
            body = _struct_literal(result_struct, struct_fields, {"ok": "false"})
            if body is not None:
                class_results["never_success"] = _class_probe(atom, body, mumei_bin, timeout_s)
            else:
                class_results["never_success"] = {"status": "not_applicable", "reason": "struct has fields without a zero-valued expression — degenerate body not mechanically derivable"}
        else:
            class_results["never_success"] = {"status": "not_applicable", "reason": "result struct has no bool field named 'ok' — shape outside this catalog entry"}
    else:
        class_results["never_success"] = {"status": "not_applicable", "reason": "no struct result shape — never-success escape is defined over success-flagged struct results only"}

    # --- constant_output: scalar i64 or zero-expressible struct
    if result_struct and struct_fields:
        body = _struct_literal(result_struct, struct_fields, {})
        if body is not None:
            class_results["constant_output"] = _class_probe(atom, body, mumei_bin, timeout_s)
        else:
            class_results["constant_output"] = {"status": "not_applicable", "reason": "struct has fields without a zero-valued expression — outside this catalog entry"}
    elif not result_struct:
        # scalar result atoms in the render subset return i64
        class_results["constant_output"] = _class_probe(atom, "0", mumei_bin, timeout_s)
    else:
        class_results["constant_output"] = {"status": "not_applicable", "reason": "result shape not analyzable"}

    entry["escape_classes"] = class_results

    # roll-up, fail-closed composition:
    statuses = [c.get("status") for c in class_results.values()]
    if "escape_detected" in statuses:
        detected = [cls for cls, c in class_results.items() if c.get("status") == "escape_detected"]
        entry["outcome"] = "escape_detected"
        entry["detected_classes"] = detected
    elif all(s == "not_applicable" for s in statuses):
        entry["outcome"] = "not_established"
        entry["coverage_note"] = "no catalog entry covers this atom's shape — uncovered shapes are never silently strong"
    elif any(s == "not_established" for s in statuses):
        entry["outcome"] = "not_established"
        entry["coverage_note"] = "at least one cataloged class could not be evaluated — incomplete evaluation never reads as clean"
    elif any(s == "no_escape_detected" for s in statuses):
        entry["outcome"] = "no_cataloged_escape_detected"
    else:
        entry["outcome"] = "not_established"
        entry["coverage_note"] = "no cataloged class produced evaluable evidence"
    return entry


def analyze_escape(atoms: list[dict], *, mumei_bin: str | None = None, timeout_s: int = 120, solver: bool = True) -> dict:
    """Spec-only escape analysis over extraction-shaped atoms.

    No witness input of any kind — degenerate probe bodies are derived
    mechanically from result shapes. The artifact's outcome vocabulary is
    exactly: escape_detected / no_cataloged_escape_detected / not_established.
    `non_vacuous` is not part of this vocabulary and never will be."""
    entries = [analyze_atom_escape(atom, mumei_bin=mumei_bin, timeout_s=timeout_s, solver=solver) for atom in atoms]
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["outcome"]] = counts.get(entry["outcome"], 0) + 1
    return {
        "schema": SCHEMA,
        "ceiling": CEILING,
        "coverage_catalog": dict(COVERAGE_CATALOG),
        "atoms": entries,
        "summary": counts | {"atoms": len(entries)},
    }

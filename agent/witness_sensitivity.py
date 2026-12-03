"""Witness-sensitivity heuristic evidence layer — #1574, implementing the
demoted-heuristic half of the #1571-accepted design.

This layer is NOT vacuity evidence. It measures how the mutation analysis
behaves around one specific witness body — body-relative local tightness,
nothing more. The artifact vocabulary is `mutation_sensitivity_around_witness`;
bare `vacuity`/`non_vacuous` never describe this signal. It never overrides
spec-only escape evidence (agent/spec_escape_analysis.py) and never
establishes non-vacuity, correctness, intent fidelity, adequacy, approval,
or semantic equivalence.

Witness provenance is mandatory and verified, not merely declared:
- source_class: solver_synthesized / caller_supplied / llm_supplied / fixture
- bytes_sha256: exact digest of the witness body bytes — recomputed and
  compared; a mismatch is provenance stripping and fails closed
- synthesis_template: template identity, required iff source_class is
  solver_synthesized

Missing or mismatched provenance fails closed. Witness absence, synthesis
failure, and analysis abort are distinct explicit states — never conflated.

Integration boundary: this layer is not wired into replacement validation,
routing, or adoption decisions. The heuristic signal is report-only.
"""

from __future__ import annotations

import hashlib
import re

from agent.spec_validation import _proof_attempt_block_reason, render_atom_to_mm

SCHEMA = "mumei-agent.witness-sensitivity/v1"

SOURCE_CLASSES = ("solver_synthesized", "caller_supplied", "llm_supplied", "fixture")

CEILING = (
    "mutation_sensitivity_around_witness is a heuristic signal of body-relative "
    "local tightness around one specific witness — the witness choice changes "
    "the test itself, so the signal says nothing about the specification "
    "independent of that witness. It never overrides spec-only escape evidence "
    "and never establishes non-vacuity, implementation correctness, intent "
    "fidelity, business adequacy, approval, or semantic equivalence"
)

_MUTATION_RE = re.compile(
    r"surviving mutants \[([^\]]*)\];\s*tested (\d+), killed (\d+), unanalyzable (\d+)"
)


def verify_witness_provenance(witness: dict) -> tuple[bool, str | None]:
    """Mandatory provenance gate — verified, not merely declared. Fail closed
    on any absence or mismatch; a digest mismatch is provenance stripping."""
    if not isinstance(witness, dict):
        return False, "witness record missing or not an object"
    body = witness.get("body")
    if not isinstance(body, str) or not body.strip():
        return False, "witness body missing or empty"
    provenance = witness.get("provenance")
    if not isinstance(provenance, dict):
        return False, "witness provenance missing — provenance is mandatory, absence fails closed"
    source_class = provenance.get("source_class")
    if source_class not in SOURCE_CLASSES:
        return False, f"provenance source_class missing or outside the closed vocabulary {SOURCE_CLASSES}"
    declared = provenance.get("bytes_sha256")
    if not isinstance(declared, str) or not re.fullmatch(r"[0-9a-f]{64}", declared):
        return False, "provenance bytes_sha256 missing or malformed"
    actual = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if declared != actual:
        return False, "provenance bytes_sha256 does not match the witness body — provenance stripping fails closed"
    if source_class == "solver_synthesized" and not provenance.get("synthesis_template"):
        return False, "solver_synthesized witness requires synthesis_template identity"
    return True, None


def _parse_mutation_evidence(messages: list[str]) -> dict | None:
    """Parse 'surviving mutants [...]; tested N, killed M, unanalyzable U'
    diagnostic messages into counts. Absent when no mutation evidence ran."""
    for message in messages:
        match = _MUTATION_RE.search(message)
        if match:
            survivors = [s for s in match.group(1).split(",") if s.strip() and s.strip() != "none"]
            return {
                "mutants_tested": int(match.group(2)),
                "mutants_killed": int(match.group(3)),
                "mutants_unanalyzable": int(match.group(4)),
                "surviving_mutants": [s.strip() for s in survivors],
            }
    return None


def analyze_witness_sensitivity(
    atom: dict,
    witness: dict | None,
    *,
    mumei_bin: str | None = None,
    timeout_s: int = 120,
) -> dict:
    """Heuristic mutation-sensitivity analysis around one witness body.

    Distinct explicit states — never conflated:
    - witness_absent: no witness supplied
    - provenance_rejected: provenance missing/mismatched (fail closed)
    - analysis_aborted: render or verification could not execute the proof
      attempt — distinct from absence AND from a completed measurement
    - completed: mutation evidence parsed; the counts are the signal
    """
    entry: dict = {"atom": atom.get("name") or atom.get("function") or "unknown"}

    if witness is None:
        entry["state"] = "witness_absent"
        entry["detail"] = "no witness supplied — absence is not analysis failure and not evidence of any kind"
        return entry

    ok, reason = verify_witness_provenance(witness)
    if not ok:
        entry["state"] = "provenance_rejected"
        entry["detail"] = reason
        return entry

    body = witness["body"]
    provenance = witness["provenance"]
    probe_atom = {
        "name": atom.get("name"),
        "params": atom.get("params") or [],
        "requires": atom.get("requires") or [],
        "ensures": atom.get("ensures") or [],
        "struct_defs": atom.get("struct_defs"),
        "witness_body": body,
    }
    source, render_reason = render_atom_to_mm(probe_atom)
    if source is None:
        entry["state"] = "analysis_aborted"
        entry["detail"] = f"witness probe not renderable — {render_reason or 'shape outside the renderable subset'}"
        return entry

    import tempfile
    from pathlib import Path

    from agent.spec_escape_analysis import _resolve_mumei_bin
    from agent.spec_validation import _run_mumei_verify

    mumei_bin = _resolve_mumei_bin(mumei_bin)

    try:
        with tempfile.NamedTemporaryFile("w", suffix=".mm", delete=False, encoding="utf-8") as handle:
            handle.write(source)
            path = handle.name
    except OSError as exc:
        entry["state"] = "analysis_aborted"
        entry["detail"] = f"could not write probe: {type(exc).__name__}"
        return entry
    try:
        output, error = _run_mumei_verify(path, mumei_bin, timeout_s, vacuity_check=True)
    finally:
        try:
            Path(path).unlink()
        except OSError:
            pass

    if error is not None or output is None:
        entry["state"] = "analysis_aborted"
        entry["detail"] = f"solver/operational failure: {error or 'no verifier output'}"
        return entry
    block_reason = _proof_attempt_block_reason(output)
    if block_reason is not None:
        entry["state"] = "analysis_aborted"
        entry["detail"] = f"proof attempt blocked: {block_reason}"
        return entry

    messages = [
        str(d.get("message", ""))
        for d in output.get("diagnostics") or []
        if isinstance(d, dict)
    ]
    mutation = _parse_mutation_evidence(messages)
    vacuity_marked = any("vacuous" in m.lower() or "surviving mutants" in m.lower() for m in messages)
    semantic_types = {"postcondition_violated", "requires_violated", "invariant_violated", "precondition_violated"}
    diag_types = {d.get("failure_type") for d in output.get("diagnostics") or [] if isinstance(d, dict)}
    semantic_failure = (output.get("failure_type") in semantic_types or bool(diag_types & semantic_types)) and not vacuity_marked
    if semantic_failure:
        entry["state"] = "analysis_aborted"
        entry["detail"] = (
            "the witness body itself violates the specification — the mutation analysis did not produce "
            "sensitivity evidence around a satisfying witness; a failing witness is a witness defect, "
            "never sensitivity evidence"
        )
        return entry

    if mutation is None and not vacuity_marked and output.get("status") not in {"success", "passed"}:
        entry["state"] = "analysis_aborted"
        entry["detail"] = (
            f"verify failed in an unrecognized shape (status {output.get('status')!r}, "
            f"failure_type {output.get('failure_type')!r}) without mutation or semantic-failure evidence — "
            "fail closed: an unknown failed shape never reads as a completed measurement"
        )
        return entry

    entry["state"] = "completed"
    entry["witness"] = {
        "bytes_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "provenance": {
            "source_class": provenance["source_class"],
            "synthesis_template": provenance.get("synthesis_template"),
        },
    }
    if mutation is not None:
        entry["mutation_sensitivity_around_witness"] = mutation
    else:
        # Verified empirically (see analysis doc): the verifier emits NO
        # mutation information for runs without surviving-mutant diagnostics.
        # "no survivors reported" therefore cannot distinguish all-killed from
        # no analyzable mutation sites, mutation analysis not reached, or
        # operator coverage gaps — report the ambiguity, never invent counts.
        entry["mutation_sensitivity_around_witness"] = {
            "surviving_mutants": [],
            "evidence_absence_ambiguity": (
                "no surviving-mutant diagnostics — cannot distinguish all-killed from absent or unreached "
                "mutation analysis; the verifier emits no tested/killed counts for clean runs, so this is "
                "qualitative absence-of-evidence, never a measured sensitivity level"
            ),
        }
    entry["interpretation_ceiling"] = (
        "local tightness around this specific witness body only — a different witness is a different test; "
        "heuristic signal, never vacuity evidence, never overriding spec-only escape analysis"
    )
    return entry


def analyze_batch_sensitivity(
    atom_witness_pairs: list[tuple[dict, dict | None]],
    *,
    mumei_bin: str | None = None,
    timeout_s: int = 120,
) -> dict:
    """Batch analysis producing the versioned artifact. Report-only — no
    routing or adoption consumer exists in this slice."""
    entries = [analyze_witness_sensitivity(atom, witness, mumei_bin=mumei_bin, timeout_s=timeout_s) for atom, witness in atom_witness_pairs]
    states: dict[str, int] = {}
    for entry in entries:
        states[entry["state"]] = states.get(entry["state"], 0) + 1
    return {
        "schema": SCHEMA,
        "ceiling": CEILING,
        "vocabulary": "mutation_sensitivity_around_witness — never bare vacuity or non_vacuous",
        "atoms": entries,
        "summary": states | {"atoms": len(entries)},
    }

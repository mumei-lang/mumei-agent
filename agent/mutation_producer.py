"""Deterministic mutation/boundary sensitivity evidence producer (mumei-agent#1494).

Produces the mutation evidence consumed by `mumei-agent.contract-fidelity/v1`
by mutating `.mm` *bodies* and observing whether the contract still verifies:

- mutation rejected (verify fails): the contract notices this behavioral
  change — sensitivity evidence *for* the contract
- mutation accepted (verify passes): the contract is blind to this change —
  a fidelity gap
- mutation invalid (the mutated file no longer parses/typechecks before
  proof): excluded from evidence entirely — a non-compiling mutant says
  nothing about the contract, so counting it either way would be noise

This is sensitivity evidence only. It never shows semantic equivalence:
a rejected mutation means the contract notices that change, nothing more.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from agent.spec_validation import _run_mumei_verify, parse_mm_atoms

# operator substitutions applied to body text. ordered pairs so exactly one
# direction applies per occurrence.
_OPERATOR_MUTATIONS = [
    ("+", "-", "arith_plus_to_minus"),
    ("-", "+", "arith_minus_to_plus"),
    ("*", "+", "arith_mul_to_plus"),
]


def _body_spans(source_text: str, atoms: list[dict]) -> list[tuple[str, str]]:
    """(atom_name, body_text) pairs from the parsed atom spans."""
    spans = []
    for atom in atoms:
        span = source_text[atom["span_start"] : atom["span_end"]]
        brace = span.find("{")
        if brace >= 0:
            spans.append((atom["name"], span[brace + 1 : span.rfind("}")]))
    return spans


def generate_mutants(source_text: str) -> list[dict]:
    """One mutant per operator occurrence per substitution direction.

    Deterministic order, ids stable for stable input."""
    atoms = parse_mm_atoms(source_text)
    mutants = []
    for atom_name, body in _body_spans(source_text, atoms):
        for op, replacement, tag in _OPERATOR_MUTATIONS:
            for index, match in enumerate(re.finditer(re.escape(op), body)):
                mutant_body = body[: match.start()] + replacement + body[match.end() :]
                mutants.append(
                    {
                        "mutation_id": f"{tag}:{atom_name}:{index}",
                        "description": f"{op} -> {replacement} in atom {atom_name}",
                        "atom": atom_name,
                        "mutated_body": mutant_body,
                    }
                )
    return mutants


def _apply_mutant(source_text: str, atoms: list[dict], atom_name: str, mutant_body: str) -> str | None:
    for atom in atoms:
        if atom["name"] != atom_name:
            continue
        span = source_text[atom["span_start"] : atom["span_end"]]
        brace = span.find("{")
        rbrace = span.rfind("}")
        if brace < 0 or rbrace < 0:
            return None
        mutated_span = span[: brace + 1] + mutant_body + span[rbrace:]
        return source_text[: atom["span_start"]] + mutated_span + source_text[atom["span_end"] :]
    return None


def _verify_status(verify_output: dict | None) -> str | None:
    """'verified' / 'failed' / None (unparseable — mutant invalid)."""
    if verify_output is None:
        return None
    status = verify_output.get("status")
    if status == "success":
        return "verified"
    if status is not None:
        return "failed"
    return None


def produce_mutation_evidence(
    spec_path: str,
    *,
    mumei_bin: str | None = None,
    timeout_s: int = 60,
) -> dict:
    """Run the deterministic producer. Returns {"mutations": [...], "invalid_mutants": [...]}

    Every entry carries should_reject: true — each mutation changes body
    behavior, and a strong contract must notice. observed is "rejected" or
    "accepted"; mutants that do not reach proof are listed separately as
    invalid rather than counted."""
    source_text = Path(spec_path).read_text(encoding="utf-8")
    atoms = parse_mm_atoms(source_text)
    evidence = []
    invalid = []
    with tempfile.TemporaryDirectory() as tmp:
        for mutant in generate_mutants(source_text):
            mutated = _apply_mutant(source_text, atoms, mutant["atom"], mutant["mutated_body"])
            if mutated is None or mutated == source_text:
                invalid.append({"mutation_id": mutant["mutation_id"], "reason": "mutation produced no change"})
                continue
            mutant_path = Path(tmp) / (mutant["mutation_id"].replace(":", "_") + ".mm")
            mutant_path.write_text(mutated, encoding="utf-8")
            # vacuity analysis is disabled deliberately: a vacuous contract
            # fails every verification regardless of the body, so its
            # diagnostic would masquerade as mutation sensitivity. The
            # sensitivity question is purely whether the postconditions
            # still verify against the mutated body.
            output, error = _run_mumei_verify(str(mutant_path), mumei_bin, timeout_s, vacuity_check=False)
            if error is not None:
                invalid.append({"mutation_id": mutant["mutation_id"], "reason": f"verifier unavailable: {error}"})
                continue
            status = _verify_status(output)
            if status is None:
                invalid.append({"mutation_id": mutant["mutation_id"], "reason": "mutant did not produce a parseable verdict"})
                continue
            # requires_unsat type failures are about the contract, not the
            # mutant: the mutant failed for reasons independent of the body
            # change — treat as invalid rather than evidence
            if status == "failed":
                details = output.get("details") or []
                failure_types = {d.get("failure_type") for d in details if isinstance(d, dict)}
                if failure_types and failure_types <= {"requires_unsat"}:
                    invalid.append({"mutation_id": mutant["mutation_id"], "reason": "rejected by requires-unsat, not by the postcondition"})
                    continue
            evidence.append(
                {
                    "mutation_id": mutant["mutation_id"],
                    "description": mutant["description"],
                    "should_reject": True,
                    "observed": "rejected" if status == "failed" else "accepted",
                    "atoms": [mutant["atom"]],
                }
            )
    return {"mutations": evidence, "invalid_mutants": invalid}


def assemble_fidelity_inputs(
    spec_path: str,
    *,
    mumei_bin: str | None = None,
    traceability: dict | None = None,
    timeout_s: int = 60,
) -> dict:
    """Assemble the full evidence bundle for one deterministic .mm workflow.

    Runs spec-validation and the mutation producer over the same file and
    shapes contracts for `assess_contracts`. Deterministic extraction
    provenance throughout — the workflow never touches an LLM, so nothing
    here is capped at needs_review for provenance reasons. Missing solver
    evidence stays unknown inside the artifacts; nothing is promoted."""
    from agent.contract_fidelity import assess_contracts
    from agent.spec_validation import parse_mm_atoms, validate_mm_spec

    spec_validation = validate_mm_spec(spec_path, mumei_bin=mumei_bin, timeout_s=timeout_s * 2, traceability=traceability)
    produced = produce_mutation_evidence(spec_path, mumei_bin=mumei_bin, timeout_s=timeout_s)
    atom_names = [a["name"] for a in parse_mm_atoms(open(spec_path, encoding="utf-8").read())]
    contracts = [
        {"name": f"{spec_path}", "provenance": "deterministic", "atoms": atom_names},
    ]
    artifact = assess_contracts(
        contracts,
        spec_validation=spec_validation,
        traceability=traceability,
        mutations=produced["mutations"],
    )
    artifact["mutation_production"] = {
        "producer": "deterministic-operator-mutations/v1",
        "invalid_mutants": produced["invalid_mutants"],
    }
    artifact["spec_validation_artifact"] = spec_validation
    return artifact

"""Contract fidelity artifact (``mumei-agent.contract-fidelity/v1``).

Decides whether a generated or extracted contract is strong enough to
represent intent, by combining evidence layers that already exist:

- spec-validation (`mumei-agent.spec-validation/v1`): internal consistency
  and vacuity of the contract as written
- requirement-traceability (`mumei-agent.requirement-traceability/v1`):
  which requirements the contract claims to formalize, and their approval
- mutation/boundary sensitivity: semantic mutations of the underlying
  behavior that a strong contract must reject

Design rules:

- fail closed: missing inputs are explicit ``not_established`` — never a
  silent pass, never omission.
- no self-report promotion: LLM-produced contract text caps at
  ``needs_review`` unless independent evidence exists — deterministic
  extraction plus solver validation plus complete mutation evidence.
  Human approval recorded in the traceability artifact counts as
  independent evidence *of requirement intent*, never of clause strength.
- no duplication: weak/vacuous detection is read from the spec-validation
  layer, never reimplemented here.
- mutation evidence is sensitivity evidence, not semantic equivalence:
  a rejected mutation shows the contract notices that change; it does not
  prove the contract says the right thing.

First slice is additive and report-only: no audit keys, verdicts, gate
order or exit codes of existing surfaces change.
"""

from __future__ import annotations

SCHEMA = "mumei-agent.contract-fidelity/v1"

# per-contract classifications
FIDELITY_STATUSES = ("supported", "weak", "unsupported", "contradicted", "needs_review")

_WORST = {"contradicted": 5, "unsupported": 4, "weak": 3, "needs_review": 2, "supported": 1}


def _worst(statuses: list[str]) -> str:
    worst = "supported"
    for status in statuses:
        if _WORST.get(status, 2) > _WORST.get(worst, 1):
            worst = status
    return worst


def assess_contract(
    contract: dict,
    *,
    spec_validation: dict | None,
    traceability: dict | None,
    mutations: list[dict] | None,
) -> dict:
    """Assess one contract's fidelity.

    ``contract``: {"name", "provenance": "deterministic"|"llm"|"human",
    "atoms": [names]} — atoms the contract claims. ``mutations``:
    [{"mutation_id", "description", "should_reject": true, "observed":
    "rejected"|"accepted"|"not_run"}] — sensitivity evidence for the
    behavior this contract covers."""
    reasons: list[str] = []
    gaps: list[dict] = []
    inputs = {
        "spec_validation": "present" if spec_validation else "not_established",
        "traceability": "present" if traceability else "not_established",
        "mutation_evidence": "present" if mutations is not None else "not_established",
    }

    # --- layer 1: spec-validation as written -------------------------------
    atom_status: dict[str, str] = {}
    if spec_validation and spec_validation.get("schema") == "mumei-agent.spec-validation/v1":
        for atom in spec_validation.get("atoms", []):
            atom_status[atom.get("atom", "")] = atom.get("status", "unknown")
    sv_invalid = [a for a in contract.get("atoms", []) if atom_status.get(a) == "invalid"]
    sv_warning = [a for a in contract.get("atoms", []) if atom_status.get(a) == "warning"]
    sv_unknown = [a for a in contract.get("atoms", []) if atom_status.get(a) in (None, "unknown")]
    if spec_validation is None:
        gaps.append({"kind": "missing_input", "detail": "spec-validation artifact absent — internal consistency never evaluated"})
    elif sv_invalid:
        reasons.append(f"atoms contradictory/invalid per spec-validation: {', '.join(sv_invalid)}")
    elif sv_warning:
        reasons.append(f"atoms weak or vacuous per spec-validation: {', '.join(sv_warning)}")
    elif sv_unknown:
        reasons.append(f"atoms without positive solver evidence: {', '.join(sv_unknown)}")

    # --- layer 2: requirement coverage -------------------------------------
    unformalized: list[str] = []
    unapproved: list[str] = []
    if traceability and traceability.get("schema") == "mumei-agent.requirement-traceability/v1":
        for req in traceability.get("requirements", []):
            if req.get("status") == "unformalized":
                unformalized.append(req.get("requirement_id", "?"))
            if req.get("approval", {}).get("state") == "unreviewed":
                unapproved.append(req.get("requirement_id", "?"))
    else:
        gaps.append({"kind": "missing_input", "detail": "traceability artifact absent — requirement coverage never evaluated"})
    if unformalized:
        reasons.append(f"unformalized requirements exist — the contract cannot claim full intent coverage: {', '.join(unformalized)}")

    # --- layer 3: mutation / boundary sensitivity ---------------------------
    mutation_accepted: list[str] = []
    mutation_missing = False
    if mutations is not None:
        # mutations apply to this contract when unattributed, or when their
        # atoms intersect the contract's atoms; unattributed mutation suites
        # cannot evidence atoms they were never run against
        contract_atoms = set(contract.get("atoms", []))
        relevant = []
        for mut in mutations:
            mut_atoms = mut.get("atoms")
            if mut_atoms is None or contract_atoms & set(mut_atoms):
                relevant.append(mut)
        if contract_atoms and not any(set(mut.get("atoms") or contract_atoms) & contract_atoms for mut in mutations):
            mutation_missing = True
        for mut in relevant:
            if mut.get("should_reject") and mut.get("observed") == "accepted":
                mutation_accepted.append(mut.get("mutation_id", "?"))
            elif mut.get("observed") in (None, "not_run"):
                mutation_missing = True
    else:
        gaps.append({"kind": "missing_input", "detail": "mutation evidence absent — boundary sensitivity never evaluated"})
    if mutation_accepted:
        reasons.append(f"fidelity gap: semantic mutations that should be rejected were accepted: {', '.join(mutation_accepted)}")

    # --- classification ------------------------------------------------------
    if mutation_accepted:
        status = "unsupported"
    elif sv_invalid:
        status = "contradicted"
    elif sv_warning:
        status = "weak"
    elif contract.get("provenance") == "llm":
        status = "needs_review"
        reasons.append("LLM-produced contract text is not independently checked — capped at needs_review")
    elif spec_validation is None or sv_unknown or unformalized or mutation_missing or mutations is None:
        status = "needs_review"
    elif traceability is None:
        status = "needs_review"
    else:
        status = "supported"

    return {
        "contract": contract.get("name", "unknown"),
        "provenance": contract.get("provenance", "unknown"),
        "status": status,
        "reasons": reasons,
        "evidence_gaps": gaps,
        "inputs": inputs,
        "interpretation": (
            "supported means: deterministic extraction, positive solver evidence, complete mutation "
            "sensitivity and full requirement coverage — it is not a claim of adequacy to business reality"
            if status == "supported"
            else None
        ),
    }


def assess_contracts(
    contracts: list[dict],
    *,
    spec_validation: dict | None,
    traceability: dict | None,
    mutations: list[dict] | None,
) -> dict:
    entries = [assess_contract(c, spec_validation=spec_validation, traceability=traceability, mutations=mutations) for c in contracts]
    counts = {status: 0 for status in FIDELITY_STATUSES}
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    return {
        "schema": SCHEMA,
        "contracts": entries,
        "inputs": {
            "spec_validation": "present" if spec_validation else "not_established",
            "traceability": "present" if traceability else "not_established",
            "mutation_evidence": "present" if mutations is not None else "not_established",
        },
        "summary": counts | {"contracts": len(entries)},
        "trust_boundary": (
            "supported never means adequacy to business reality — it means the contract is internally "
            "coherent, sensitive to the mutations it was tested against, and covers the requirements "
            "it claims. Mutation rejection is sensitivity evidence, not semantic equivalence. "
            "Human/domain approval remains external evidence."
        ),
    }

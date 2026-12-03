"""#1584 — additive witness-sensitivity evidence integration.

Packages witness/mutation sensitivity analysis (#1574/#1579) for replacement
drafts as digest-bound, provenance-validated artifacts. Additive and
report-only: never routing input, adoption evidence, approval, correctness,
defect detection, or semantic equivalence. No witness synthesis — synthesis
remains deferred per #1575/#1578; only caller-supplied/fixture witnesses
that arrive with verified provenance are analyzed.
"""

import hashlib
import json
import re
from pathlib import Path

SCHEMA = "mumei-agent.replacement-witness-evidence/v1"

STATES = frozenset({"witness_absent", "provenance_rejected", "analysis_aborted", "completed"})

INTERPRETATION_CEILING = (
    "this artifact is additive heuristic evidence of mutation sensitivity around one specific "
    "witness — the witness choice changes the test itself. It is never routing input, adoption "
    "evidence, approval, correctness, defect detection, semantic equivalence, or vacuity evidence; "
    "it never overrides spec-only escape evidence, and absence of signal is never proof of anything"
)

HEURISTIC_QUALITY_LABEL = (
    "heuristic — body-relative local tightness around one witness; a different witness is a "
    "different test. Evidence quality is qualitative, not a measured sensitivity level"
)


def validate_witness_evidence_artifact(artifact: object) -> list[str]:
    """Fail-closed structural validation."""
    problems: list[str] = []
    if not isinstance(artifact, dict):
        return ["artifact is not an object"]
    if artifact.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")
    if artifact.get("interpretation_ceiling") != INTERPRETATION_CEILING:
        problems.append("interpretation_ceiling must be the exact pinned text — a weakened ceiling is structural failure")
    blob = json.dumps(artifact)
    forbidden_token = "non" + "_vacuous"  # split so the vocabulary audit never matches detection code itself
    if forbidden_token in blob:
        problems.append("forbidden vocabulary present — witness sensitivity is never vacuity evidence")
    binding = artifact.get("input_binding")
    if not isinstance(binding, dict):
        problems.append("input_binding missing — digest binding is required for reproduction")
    else:
        for key in ("draft_sha256", "draft_bytes_length"):
            if key not in binding:
                problems.append(f"input_binding.{key} missing")
        sha = binding.get("draft_sha256")
        if isinstance(sha, str) and not (len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)):
            problems.append("input_binding.draft_sha256 must be lowercase 64-hex when present")
    atoms = artifact.get("atoms")
    if not isinstance(atoms, list):
        problems.append("atoms missing or not a list")
    else:
        for index, entry in enumerate(atoms):
            if not isinstance(entry, dict):
                problems.append(f"atoms[{index}] is not an object")
                continue
            if entry.get("state") not in STATES:
                problems.append(f"atoms[{index}] state outside pinned vocabulary {sorted(STATES)}")
    if artifact.get("heuristic_quality") != HEURISTIC_QUALITY_LABEL:
        problems.append("heuristic_quality label must be the exact pinned text — an upgraded label is structural failure")
    prov = artifact.get("verifier_provenance")
    if not isinstance(prov, dict):
        problems.append("verifier_provenance missing or not an object — reproduction impossible")
    else:
        required = {"mumei_bin_present", "mumei_bin_sha256", "mumei_bin_resolved_path", "mumei_source_commit"}
        missing = required - prov.keys()
        if missing:
            problems.append(f"verifier_provenance missing keys: {sorted(missing)}")
        if not isinstance(prov.get("mumei_bin_present"), bool):
            problems.append("mumei_bin_present not a strict bool")
    return problems


def build_witness_evidence(
    *,
    draft_bytes: bytes,
    atom_witness_pairs: list[tuple[dict, dict | None]],
    solver_bin: str | None = None,
    created_at: str,
) -> dict:
    """Run witness-sensitivity analysis over replacement-draft atoms and package
    the result as an additive digest-bound artifact. Witnesses must arrive
    caller-supplied with verified provenance — no synthesis ever happens here.

    solver_bin must be the single resolver result shared with any provenance
    recording, exactly as in the escape-evidence integration."""
    from agent.witness_sensitivity import analyze_batch_sensitivity

    artifact: dict = {
        "schema": SCHEMA,
        "created_at": created_at,
        "interpretation_ceiling": INTERPRETATION_CEILING,
        "heuristic_quality": HEURISTIC_QUALITY_LABEL,
        "input_binding": {
            "draft_sha256": hashlib.sha256(draft_bytes).hexdigest(),
            "draft_bytes_length": len(draft_bytes),
        },
        "verifier_provenance": resolve_witness_provenance(solver_bin),
    }

    try:
        analysis = analyze_batch_sensitivity(atom_witness_pairs, mumei_bin=solver_bin)
    except Exception as exc:  # noqa: BLE001 — invocation-level failure is evidence-shaped, never swallowed
        artifact["atoms"] = [
            {
                "atom": (atom.get("name") or atom.get("function") or "unknown") if isinstance(atom, dict) else "unknown",
                "state": "analysis_aborted",
                "detail": f"analysis raised {type(exc).__name__} — invocation-level failure",
            }
            for atom, _witness in atom_witness_pairs
        ]
        artifact["source_ceiling"] = None
    else:
        artifact["source_ceiling"] = analysis.get("ceiling")
        artifact["atoms"] = []
        for entry in analysis.get("atoms", []):
            state = entry.get("state")
            record: dict = {
                "atom": entry.get("atom", "unknown"),
                "state": state if state in STATES else "analysis_aborted",
            }
            if state not in STATES:
                record["detail"] = f"unknown upstream state {state!r} — fail closed, never reads as completed"
            else:
                if entry.get("detail"):
                    record["detail"] = entry["detail"]
                if state == "completed":
                    sensitivity = entry.get("mutation_sensitivity_around_witness")
                    if isinstance(sensitivity, dict):
                        record["mutation_sensitivity_around_witness"] = sensitivity
                    witness_info = entry.get("witness")
                    if isinstance(witness_info, dict):
                        record["witness_binding"] = witness_info
            artifact["atoms"].append(record)
        artifact["summary"] = analysis.get("summary")

    problems = validate_witness_evidence_artifact(artifact)
    if problems:
        raise ValueError(f"constructed witness evidence artifact is invalid — evidence layer defect, never shipped: {problems}")
    return artifact


def bind_witnesses_to_atoms(atoms: list, witnesses: list) -> tuple[list, list[str]]:
    """Bind caller-supplied witnesses to atoms by explicit atom identity — never
    by position (#1596). Positional binding let a witness attach to the wrong atom
    when fixture ordering or count was wrong while provenance still validated.

    Returns ``(pairs, problems)`` where ``pairs`` is ``[(atom, witness|None), ...]``
    in atom order — ``None`` means the atom honestly has no witness (the
    ``witness_absent`` state, never fabricated coverage). Non-empty ``problems``
    means the input is ambiguous or contradictory and the caller must fail
    closed: no witness evidence may be produced from it.

    Binding rules, all fail-closed:

    - every witness entry must carry an explicit non-empty ``atom`` string —
      positional-only legacy input is rejected, never silently treated as
      semantic identity;
    - duplicate atom identities are ambiguous input;
    - witness atoms outside the measured atom set are extra/misattached input;
    - witnesses must appear in atom order (a subsequence of the measured
      atoms): reordering is contradictory input even though binding itself is
      by name — the disagreement between declared identity and declared order
      is evidence of fixture corruption, not of a valid partial ordering;
    - atoms without a witness entry are not a problem: they bind ``None`` and
      propagate ``witness_absent`` — absence is honest, never zero-coverage.
    """
    problems: list[str] = []

    def atom_name(atom: object) -> str | None:
        if isinstance(atom, dict):
            name = atom.get("name") or atom.get("function")
            if isinstance(name, str) and name:
                return name
        return None

    names = [atom_name(atom) for atom in atoms]
    # measured atom identities are the binding keys — they must be non-empty and
    # unique, or the witness evidence is ambiguous no matter how clean the
    # witness side is: a duplicate measured identity would bind one witness to
    # two atoms indistinguishably, a missing identity can never be bound at all
    seen_names: set = set()
    for position, name in enumerate(names):
        if name is None:
            problems.append(
                f"atoms[{position}] has no usable identity — measured atoms without identity "
                "can never be witness-bound unambiguously, fail closed"
            )
        elif name in seen_names:
            problems.append(
                f"duplicate measured atom identity {name!r} — one witness would bind to two atoms "
                "indistinguishably, ambiguous input fails closed"
            )
        else:
            seen_names.add(name)
    by_atom: dict[str, dict] = {}
    positions: list[int] = []
    for index, witness in enumerate(witnesses):
        if not isinstance(witness, dict):
            problems.append(
                f"witnesses[{index}] is not an object — positional-only legacy input rejected fail-closed"
            )
            continue
        wname = witness.get("atom")
        if not isinstance(wname, str) or not wname:
            problems.append(
                f"witnesses[{index}] missing explicit atom identity — positional-only legacy input "
                "rejected fail-closed: positional order is never semantic identity"
            )
            continue
        if wname in by_atom:
            problems.append(f"duplicate witness atom identity {wname!r} — ambiguous input fails closed")
            continue
        if wname not in names:
            problems.append(f"witness atom {wname!r} not in the measured atom set — extra witness atoms fail closed")
            continue
        position = names.index(wname)
        if positions and position <= positions[-1]:
            problems.append(
                f"witnesses[{index}] atom {wname!r} is out of atom order — positional order disagrees "
                "with explicit identity, contradictory input fails closed"
            )
            continue
        positions.append(position)
        by_atom[wname] = witness
    pairs = [(atom, by_atom.get(atom_name(atom))) for atom in atoms]
    return pairs, problems



def resolve_witness_provenance(solver_bin: str | None) -> dict:
    """Machine-readable verifier provenance — binary digest + resolved path +
    source commit or honest not_established. Self-contained copy of the
    escape-evidence resolution shape (that integration is a separate concern)."""
    import subprocess
    prov: dict = {
        "mumei_bin_present": False,
        "mumei_bin_sha256": "not_established — no verifier binary",
        "mumei_bin_resolved_path": "not_established — no verifier binary",
        "mumei_source_commit": "not_established — no verifier binary",
    }
    if not solver_bin:
        return prov
    try:
        binary = Path(solver_bin)
        data = binary.read_bytes()
    except (OSError, PermissionError):
        prov["mumei_bin_sha256"] = "not_established — binary unreadable"
        prov["mumei_bin_resolved_path"] = "not_established — binary unreadable"
        prov["mumei_source_commit"] = "not_established — binary unreadable"
        return prov
    prov["mumei_bin_present"] = True
    prov["mumei_bin_sha256"] = hashlib.sha256(data).hexdigest()
    try:
        prov["mumei_bin_resolved_path"] = str(binary.resolve())
    except OSError:
        prov["mumei_bin_resolved_path"] = str(binary)
    try:
        result = subprocess.run(
            ["git", "-C", str(binary.parent.parent.parent), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        commit = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", commit):
            prov["mumei_source_commit"] = commit
        else:
            prov["mumei_source_commit"] = "not_established — source repo not resolvable from binary path"
    except (OSError, subprocess.TimeoutExpired):
        prov["mumei_source_commit"] = "not_established — source repo not resolvable from binary path"
    return prov

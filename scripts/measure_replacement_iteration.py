"""Pre-registered replacement-iteration measurement harness (#1561).

CI-safe first slice: machine-readable measurement pre-registration with
fail-closed backend disclosure, plus deterministic `none`/`fixture` backend
execution paths. No network, no LLM credentials, no live backend — live
measurement is a separate follow-up with its own provenance requirements.

Honesty boundary (verbatim from #1558): routing to review is not detection,
rejection, defect proof, correctness, adoption, or semantic equivalence.
No prompt/threshold/mutation/iteration tuning against known false
acceptances. Negative results are evidence and are never hidden.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

CONFIG_SCHEMA = "mumei-agent.replacement-iteration-measurement-config/v1"
REPORT_SCHEMA = "mumei-agent.replacement-iteration-measurement/v1"

BACKEND_KINDS = frozenset({"none", "fixture", "llm"})
STOP_POLICIES = frozenset({"single_step", "fixed_bound"})
REDACTION_STATEMENT = (
    "no secret values, credentials, or environment dumps appear in this configuration "
    "or any measurement output; endpoint URLs, when disclosed, carry no userinfo, "
    "query, or fragment"
)


def validate_measurement_config(config: object) -> list[str]:
    """Fail-closed pre-registration validation: incomplete backend disclosure
    is a structural failure — measurement without complete provenance is
    never interpretable."""
    problems: list[str] = []
    if not isinstance(config, dict):
        return ["config is not an object"]
    if config.get("schema") != CONFIG_SCHEMA:
        problems.append(f"schema must be {CONFIG_SCHEMA}")
    backend = config.get("backend")
    if not isinstance(backend, dict):
        problems.append("backend disclosure block missing")
        return problems
    kind = backend.get("kind")
    if kind not in BACKEND_KINDS:
        problems.append(f"backend.kind {kind!r} outside pinned vocabulary {sorted(BACKEND_KINDS)}")
    if not isinstance(backend.get("network_used"), bool):
        problems.append("backend.network_used must be declared as a boolean — undisclosed network use is structural failure")
    if kind == "llm":
        if not isinstance(backend.get("provider"), str) or not backend.get("provider"):
            problems.append("llm backend requires provider identity disclosure")
        if not isinstance(backend.get("model"), str) or not backend.get("model"):
            problems.append("llm backend requires model identity disclosure")
        if backend.get("network_used") is not True:
            problems.append("llm backend dishonestly declares network_used false — live backends use the network")
    if kind in ("none", "fixture"):
        if backend.get("network_used") is True:
            problems.append(f"{kind} backend cannot honestly use the network")
    if kind == "fixture":
        fixture_sha = backend.get("fixture_sha256")
        if not (isinstance(fixture_sha, str) and len(fixture_sha) == 64 and all(c in "0123456789abcdef" for c in fixture_sha)):
            problems.append("fixture backend requires the fixture sha256 pin")
    bound = config.get("iteration_bound")
    if not isinstance(bound, int) or bound < 1 or bound > 3:
        problems.append("iteration_bound must be an integer within the loop's fixed bound (1-3)")
    if config.get("stop_policy") not in STOP_POLICIES:
        problems.append(f"stop_policy outside pinned vocabulary {sorted(STOP_POLICIES)}")
    digests = config.get("input_digests")
    if not isinstance(digests, dict) or not digests.get("benchmark_fixture"):
        problems.append("input_digests.benchmark_fixture pin missing — inputs must be digest-pinned before interpretation")
    elif not (isinstance(digests["benchmark_fixture"], str) and len(digests["benchmark_fixture"]) == 64):
        problems.append("input_digests.benchmark_fixture must be a 64-hex sha256")
    if config.get("redaction_statement") != REDACTION_STATEMENT:
        problems.append("redaction_statement must be the exact pinned text — weakened redaction disclosure is structural failure")
    return problems


def build_config(
    *,
    backend_kind: str,
    benchmark_fixture_sha256: str,
    provider: str | None = None,
    model: str | None = None,
    fixture_sha256: str | None = None,
    iteration_bound: int = 1,
    stop_policy: str = "single_step",
    created_at: str,
) -> dict:
    backend: dict = {"kind": backend_kind, "network_used": backend_kind == "llm"}
    if provider is not None:
        backend["provider"] = provider
    if model is not None:
        backend["model"] = model
    if fixture_sha256 is not None:
        backend["fixture_sha256"] = fixture_sha256
    return {
        "schema": CONFIG_SCHEMA,
        "created_at": created_at,
        "backend": backend,
        "iteration_bound": iteration_bound,
        "stop_policy": stop_policy,
        "input_digests": {"benchmark_fixture": benchmark_fixture_sha256},
        "redaction_statement": REDACTION_STATEMENT,
        "honesty_boundary": (
            "routing to review is not detection, rejection, defect proof, correctness, "
            "adoption, or semantic equivalence; LLM output is untrusted draft bytes only; "
            "no acceptance-rate target is a gate"
        ),
    }


class FixtureBackend:
    """Deterministic fixture replacement provider: digest-pinned mapping of
    case id -> replacement atom bytes. No network, no model — the fixture is
    pre-committed input, and its bytes are untrusted draft bytes of exactly
    the same class as LLM output (validated through the same harness path)."""

    def __init__(self, replacements: dict[str, list[dict]]) -> None:
        self.replacements = replacements

    def replacement_for(self, case_id: str) -> bytes | None:
        atoms = self.replacements.get(case_id)
        if atoms is None:
            return None
        return json.dumps({"atoms": atoms}, indent=2, sort_keys=True).encode()


def load_replacement_fixture(path: Path) -> tuple[dict[str, list[dict]] | None, str | None]:
    """Fail-closed fixture load. Returns (replacements, error)."""
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        return None, f"replacement fixture unreadable or malformed: {exc}"
    if not isinstance(data, dict) or not isinstance(data.get("replacements"), dict):
        return None, "replacement fixture missing replacements mapping"
    for case_id, atoms in data["replacements"].items():
        if not isinstance(atoms, list):
            return None, f"replacement fixture entry {case_id} malformed"
    return data["replacements"], None


def measure_iterations(
    *,
    config: dict,
    rows_source: list[dict],
    backend: FixtureBackend | None,
    validate_fn,
) -> dict:
    """Run replacement-iteration measurement over case rows.

    ``validate_fn(atom_dicts, case)`` must return the validation artifact for
    replacement bytes through exactly the same harness path as any untrusted
    replacement — injected so CI tests never touch the solver or network.

    Backend failure/malformed output is classified separately from semantic
    validation outcomes, per issue requirement."""
    problems = validate_measurement_config(config)
    if problems:
        return {"schema": REPORT_SCHEMA, "overall": "not_established", "reason": f"pre-registration invalid: {problems[0]}"}

    rows = []
    for row in rows_source:
        case_id = row["id"]
        entry = dict(row)
        entry["iterations"] = 0
        entry["replacement_outcome"] = "not_attempted"
        entry["validation_transitions"] = None
        if backend is not None and row.get("iteration_justified"):
            raw = backend.replacement_for(case_id)
            if raw is None:
                entry["replacement_outcome"] = "backend_no_output"
            else:
                try:
                    spec = json.loads(raw)
                    atoms = spec.get("atoms") if isinstance(spec, dict) else None
                except ValueError:
                    atoms = None
                if not isinstance(atoms, list):
                    # malformed replacement output — classified separately from
                    # any semantic validation outcome
                    entry["replacement_outcome"] = "malformed_replacement_output"
                else:
                    v1 = validate_fn(atoms, row)
                    entry["iterations"] = 1
                    entry["replacement_outcome"] = "validated"
                    entry["v1_validation_status"] = v1["atoms"][0].get("status") if v1.get("atoms") else "unknown"
                    entry["validation_transitions"] = {"before": row.get("corrected_validation_status"), "after": entry["v1_validation_status"]}
        rows.append(entry)

    return {
        "schema": REPORT_SCHEMA,
        "config": config,
        "rows": rows,
        "honesty_boundary": config["honesty_boundary"],
    }


def iteration_tables(report: dict) -> dict:
    rows = report.get("rows") or []
    outcome_dist: dict[str, int] = {}
    transitions = 0
    iterations_total = 0
    for row in rows:
        outcome = row.get("replacement_outcome") or "unmeasured"
        outcome_dist[outcome] = outcome_dist.get(outcome, 0) + 1
        iterations_total += row.get("iterations") or 0
        if row.get("validation_transitions") is not None:
            transitions += 1
    return {
        "replacement_outcome_distribution": outcome_dist,
        "iterations_total": iterations_total,
        "validation_transitions_count": transitions,
        "malformed_or_backend_failures": outcome_dist.get("malformed_replacement_output", 0) + outcome_dist.get("backend_no_output", 0),
        "note": "backend failures and malformed output are separated from semantic validation outcomes — never conflated",
    }


def main() -> None:
    print("measurement execution requires an explicit config path — see tests for the deterministic harness", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()

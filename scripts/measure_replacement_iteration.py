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
    # This slice executes exactly one single-pass replacement step per case.
    # Accepting larger bounds or fixed_bound would declare a knob the harness
    # cannot execute — config theater. Iteration beyond single-step is a
    # separate slice and must fail closed here rather than be silently ignored.
    if bound != 1:
        problems.append("iteration_bound must be exactly 1 in this slice — larger bounds declare unimplemented iteration (config theater)")
    if config.get("stop_policy") != "single_step":
        problems.append("stop_policy must be single_step in this slice — fixed_bound declares unimplemented iteration (config theater)")
    digests = config.get("input_digests")
    if not isinstance(digests, dict) or not digests.get("benchmark_fixture"):
        problems.append("input_digests.benchmark_fixture pin missing — inputs must be digest-pinned before interpretation")
    rows_pin = digests.get("rows") if isinstance(digests, dict) else None
    if not (isinstance(rows_pin, str) and len(rows_pin) == 64 and rows_pin == rows_pin.lower() and all(c in "0123456789abcdef" for c in rows_pin)):
        problems.append("input_digests.rows pin missing or malformed — measurement rows must be digest-pinned; unpinned rows are a fail-open provenance gap")
    elif not (isinstance(digests["benchmark_fixture"], str) and len(digests["benchmark_fixture"]) == 64 and digests["benchmark_fixture"] == digests["benchmark_fixture"].lower() and all(c in "0123456789abcdef" for c in digests["benchmark_fixture"])):
        problems.append("input_digests.benchmark_fixture must be a lowercase 64-hex sha256")
    if config.get("redaction_statement") != REDACTION_STATEMENT:
        problems.append("redaction_statement must be the exact pinned text — weakened redaction disclosure is structural failure")
    if config.get("honesty_boundary") != HONESTY_BOUNDARY:
        problems.append("honesty_boundary must be the exact pinned text — removed or weakened honesty boundary is structural failure")
    return problems


HONESTY_BOUNDARY = (
    "routing to review is not detection, rejection, defect proof, correctness, "
    "adoption, or semantic equivalence; LLM output is untrusted draft bytes only; "
    "no acceptance-rate target is a gate"
)


def build_config(
    *,
    backend_kind: str,
    benchmark_fixture_sha256: str,
    provider: str | None = None,
    model: str | None = None,
    fixture_sha256: str | None = None,
    iteration_bound: int = 1,
    stop_policy: str = "single_step",
    rows_sha256: str | None = None,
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
        "input_digests": {"benchmark_fixture": benchmark_fixture_sha256, "rows": rows_sha256 or ""},
        "redaction_statement": REDACTION_STATEMENT,
        "honesty_boundary": HONESTY_BOUNDARY,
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
    backend: FixtureBackend | None,
    validate_fn,
    benchmark_fixture_bytes: bytes,
    rows_bytes: bytes,
    replacement_fixture_bytes: bytes | None = None,
) -> dict:
    # rows_source is derived from rows_bytes — the pinned bytes are the
    # canonical input, so a caller cannot pin one file and measure another.
    try:
        rows_source = json.loads(rows_bytes)
    except ValueError:
        return {"schema": REPORT_SCHEMA, "overall": "not_established", "reason": "rows bytes are not valid JSON — measurement input unreadable"}
    """Run replacement-iteration measurement over case rows.

    ``validate_fn(atom_dicts, case)`` must return the validation artifact for
    replacement bytes through exactly the same harness path as any untrusted
    replacement — injected so CI tests never touch the solver or network.

    Backend failure/malformed output is classified separately from semantic
    validation outcomes, per issue requirement."""
    problems = validate_measurement_config(config)
    if problems:
        return {"schema": REPORT_SCHEMA, "overall": "not_established", "reason": f"pre-registration invalid: {problems[0]}"}

    # Digest pins are bindings, not decoration: the measured bytes must hash
    # to the pre-registered pins or the measurement is not the one that was
    # registered — fail closed, never reinterpret.
    if config["backend"]["kind"] == "llm":
        # Live backends are out of this slice's scope — executing an llm
        # pre-registration against the deterministic harness would falsify
        # backend provenance (rows would be not_attempted under an llm label).
        return {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": "unsupported_backend: llm measurement requires the separate live-backend follow-up — the deterministic harness never executes llm pre-registrations",
        }
    kind = config["backend"]["kind"]
    # Backend/config consistency is a structural requirement: the executed
    # backend must be the registered backend — never a swapped object.
    if kind == "none" and backend is not None:
        return {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": "backend/config inconsistency: registered none backend but a backend object was executed — provenance falsification",
        }
    if kind == "fixture" and backend is None:
        return {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": "backend/config inconsistency: registered fixture backend but none was supplied — provenance falsification",
        }
    actual_rows = hashlib.sha256(rows_bytes).hexdigest()
    if actual_rows != config["input_digests"]["rows"]:
        return {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": "rows bytes do not match the pre-registered digest pin — measurement rows are not the registered input",
        }
    actual_benchmark = hashlib.sha256(benchmark_fixture_bytes).hexdigest()
    if actual_benchmark != config["input_digests"]["benchmark_fixture"]:
        return {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": "benchmark fixture bytes do not match the pre-registered digest pin — this is not the registered measurement",
        }
    if config["backend"]["kind"] == "fixture":
        if replacement_fixture_bytes is None:
            return {"schema": REPORT_SCHEMA, "overall": "not_established", "reason": "fixture backend declared but no replacement fixture bytes supplied"}
        actual_fixture = hashlib.sha256(replacement_fixture_bytes).hexdigest()
        if actual_fixture != config["backend"]["fixture_sha256"]:
            return {
                "schema": REPORT_SCHEMA,
                "overall": "not_established",
                "reason": "replacement fixture bytes do not match the pre-registered digest pin — this is not the registered measurement",
            }

    if not isinstance(rows_source, list):
        return {"schema": REPORT_SCHEMA, "overall": "not_established", "reason": "measurement input rows malformed — not a list"}
    rows = []
    for row in rows_source:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            rows.append({
                "id": "unknown",
                "input_not_established": True,
                "iterations": 0,
                "replacement_outcome": "input_not_established",
                "validation_transitions": None,
            })
            continue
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
                    statuses = [a.get("status", "unknown") for a in v1.get("atoms") or []]
                    entry["v1_validation_status"] = statuses[0] if len(statuses) == 1 else ("multi_atom" if statuses else "unknown")
                    entry["v1_atom_statuses"] = statuses
                    entry["validation_transitions"] = {"before": row.get("corrected_validation_status"), "after": entry["v1_validation_status"]}
        rows.append(entry)

    return {
        "schema": REPORT_SCHEMA,
        "overall": "established",
        "overall_note": "established means the measurement executed as pre-registered — it says nothing about whether replacement iteration helps; that judgment belongs to the analysis document, never to this field",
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
    """Deterministic none/fixture measurement CLI. No network, ever."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Pre-registered replacement-iteration measurement (deterministic none/fixture backends only — llm pre-registrations are unsupported here and fail closed)"
    )
    parser.add_argument("--config", type=Path, required=True, help="pre-registration config JSON")
    parser.add_argument("--rows", type=Path, required=True, help="case rows JSON (list of row objects)")
    parser.add_argument("--benchmark-fixture", type=Path, required=True, help="benchmark fixture bytes for digest verification")
    parser.add_argument("--replacement-fixture", type=Path, default=None, help="replacement fixture JSON (required for fixture backend)")
    parser.add_argument("--output", type=Path, required=True, help="measurement report output path")
    parser.add_argument("--no-solver", action="store_true", help="validate replacement bytes without the solver (not_checkable, never valid)")
    args = parser.parse_args()

    try:
        config = json.loads(args.config.read_bytes())
        rows_bytes = args.rows.read_bytes()
        json.loads(rows_bytes)  # early malformed-input error with exit 1
    except (OSError, ValueError) as exc:
        print(f"Error: measurement inputs unreadable or malformed: {exc}", file=sys.stderr)
        sys.exit(1)

    backend = None
    replacement_fixture_bytes = None
    if config.get("backend", {}).get("kind") == "fixture":
        if args.replacement_fixture is None:
            print("Error: fixture backend declared but --replacement-fixture not supplied", file=sys.stderr)
            sys.exit(1)
        replacement_fixture_bytes = args.replacement_fixture.read_bytes()
        replacements, error = load_replacement_fixture(args.replacement_fixture)
        if error is not None:
            print(f"Error: {error}", file=sys.stderr)
            sys.exit(1)
        backend = FixtureBackend(replacements)

    def validate_fn(atoms, row):
        from agent.spec_validation import validate_extracted_atoms
        import os

        return validate_extracted_atoms(
            atoms,
            extraction_provenance="none",
            source_description=f"measurement replacement for {row.get('id')}",
            mumei_bin=os.environ.get("MUMEI_BIN"),
            solver=not args.no_solver,
        )

    report = measure_iterations(
        config=config,
        backend=backend,
        validate_fn=validate_fn,
        benchmark_fixture_bytes=args.benchmark_fixture.read_bytes(),
        rows_bytes=rows_bytes,
        replacement_fixture_bytes=replacement_fixture_bytes,
    )
    tables = iteration_tables(report)
    report["tables"] = tables
    if report.get("rows") is not None:
        from scripts.aggregate_replacement_measurement import aggregate_rows

        # aggregation consumes exactly the pin-verified rows — the input
        # binding was established before any row was produced
        report["aggregation"] = aggregate_rows(report["rows"])
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + chr(10))
    if report.get("overall") == "not_established":
        print(f"measurement not established: {report['reason']}", file=sys.stderr)
        sys.exit(1)
    print(f"measurement written to {args.output} — report-only, never tuning input")


if __name__ == "__main__":
    main()

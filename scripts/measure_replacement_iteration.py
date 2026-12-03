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
    measurement row identity ``(id, run)`` -> replacement atom bytes. No
    network, no model — the fixture is pre-committed input, and its bytes are
    untrusted draft bytes of exactly the same class as LLM output (validated
    through the same harness path).

    Keys are row identities, never bare case ids: the benchmark measures
    independent runs, and collapsing run variants into one replacement would
    silently ignore per-run measurement structure. There is no case-id
    fallback — a missing row key is a missing replacement, never widened."""

    def __init__(self, replacements: dict[tuple[str, int], object]) -> None:
        self.replacements = replacements

    def replacement_for(self, case_id: str, run: int | None = None) -> bytes | None:
        entry = self.replacements.get((case_id, run))
        if entry is None:
            return None
        # dict entries carry optional payload-level fields (rationale,
        # unresolved_domain_questions) verbatim — fixture bytes are the same
        # untrusted-draft class as live backend output, which can carry them;
        # list entries are the bare-atoms legacy shape
        payload = dict(entry) if isinstance(entry, dict) else {"atoms": entry}
        return json.dumps(payload, indent=2, sort_keys=True).encode()


def load_replacement_fixture(path: Path) -> tuple[dict[tuple[str, int], object] | None, str | None]:
    """Fail-closed fixture load. Returns (replacements keyed by (id, run), error).

    The fixture schema carries ``replacements`` as a list of entry objects
    with explicit ``id``/``run``/``atoms`` fields — duplicate, malformed, or
    missing keys are structural failures, never partially accepted."""
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        return None, f"replacement fixture unreadable or malformed: {exc}"
    if not isinstance(data, dict) or not isinstance(data.get("replacements"), list):
        return None, "replacement fixture missing replacements entry list"
    replacements: dict[tuple[str, int], object] = {}
    for index, entry in enumerate(data["replacements"]):
        if not isinstance(entry, dict):
            return None, f"replacement fixture entry {index} is not an object"
        case_id = entry.get("id")
        run = entry.get("run")
        atoms = entry.get("atoms")
        if not isinstance(case_id, str) or not case_id:
            return None, f"replacement fixture entry {index} missing case id"
        if not isinstance(run, int) or isinstance(run, bool):
            return None, f"replacement fixture entry {index} missing integer run — keys are (id, run) row identities, never bare case ids"
        if not isinstance(atoms, list):
            return None, f"replacement fixture entry {case_id} run {run} atoms malformed"
        if (case_id, run) in replacements:
            return None, f"replacement fixture duplicate key ({case_id}, {run}) — ambiguous input fails closed"
        value: object = atoms
        extras = {k: entry[k] for k in ("rationale", "unresolved_domain_questions") if k in entry}
        if extras:
            value = {"atoms": atoms, **extras}
        replacements[(case_id, run)] = value
    return replacements, None


def measure_iterations(
    *,
    config: dict,
    backend: FixtureBackend | None,
    validate_fn,
    benchmark_fixture_bytes: bytes,
    rows_bytes: bytes,
    replacement_fixture_bytes: bytes | None = None,
    artifact_sink=None,
) -> dict:
    # rows_source is derived from rows_bytes — the pinned bytes are the
    # canonical input, so a caller cannot pin one file and measure another.
    """Run replacement-iteration measurement over case rows.

    ``validate_fn(atom_dicts, case)`` must return the validation artifact for
    replacement bytes through exactly the same harness path as any untrusted
    replacement — injected so CI tests never touch the solver or network.

    Backend failure/malformed output is classified separately from semantic
    validation outcomes, per issue requirement."""
    try:
        rows_source = json.loads(rows_bytes)
    except ValueError:
        return {"schema": REPORT_SCHEMA, "overall": "not_established", "reason": "rows bytes are not valid JSON — measurement input unreadable"}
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
            raw = backend.replacement_for(case_id, row.get("run"))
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
                    # v1 semantic update: post-replacement terminal state and
                    # routing are recomputed from the v1 validation artifact
                    # through the canonical candidates machinery — never
                    # carried over from v0. v0 values are preserved as
                    # baseline fields; the final semantic fields are the v1
                    # results. The routing predicate is the shipped semantics
                    # of measure_draft_refinement_loop.tabulate, verbatim.
                    from agent.spec_refinement_candidates import generate_candidates, BOUNDARY as CANDIDATES_BOUNDARY
                    from agent.draft_refinement_loop import determine_terminal_state

                    # v1 validation is persisted BEFORE candidate generation so
                    # the candidates artifact can bind the real evidence bytes —
                    # canonical input binding (repo-relative path + sha256 of the
                    # exact validation bytes), never a fake inline path. Without
                    # a sink (unit tests only) the ref carries an explicit
                    # non-persisted sentinel plus the real digest of the
                    # validation bytes — still never a fabricated location.
                    v1_val_ref = artifact_sink(row.get("id"), row.get("run"), "validation_v1", v1) if artifact_sink is not None else None
                    if v1_val_ref is not None:
                        validation_ref = {"path": v1_val_ref["path"], "sha256": v1_val_ref["sha256"]}
                    else:
                        canonical_v1_bytes = json.dumps(v1, indent=2, sort_keys=True).encode() + b"\n"
                        validation_ref = {
                            "path": "inline-validation-not-persisted",
                            "sha256": hashlib.sha256(canonical_v1_bytes).hexdigest(),
                        }
                    v1_candidates = generate_candidates(
                        validation=v1,
                        validation_ref=validation_ref,
                    )
                    v1_kinds = [c.get("kind") for c in v1_candidates if isinstance(c, dict)]
                    v1_terminal, v1_terminal_reason = determine_terminal_state(
                        validation=v1,
                        classification=None,
                        candidates={"candidates": v1_candidates},
                    )
                    entry["baseline_terminal_state"] = row.get("terminal_state")
                    entry["baseline_routed_to_review"] = row.get("routed_to_review")
                    entry["v1_candidate_kinds"] = v1_kinds
                    entry["terminal_state"] = v1_terminal
                    entry["terminal_reason"] = v1_terminal_reason[:200]
                    entry["routed_to_review"] = bool(
                        sum(1 for k in v1_kinds if k in ("resolve_contradiction", "resolve_vacuity"))
                    ) or v1_terminal in ("no_progress", "human_decision_required")
                    # machine-readable separation: routing loss caused by
                    # measurability loss (witness inexpressible, incomplete
                    # evidence) is not the same class as routing resolved by a
                    # clean validated replacement — consumers must not read
                    # both as improvement
                    if (
                        entry.get("baseline_routed_to_review") is True
                        and entry["routed_to_review"] is False
                        and v1_terminal == "input_not_established"
                    ):
                        entry["routing_change_classification"] = "routing_removed_due_to_measurability_loss"
                    elif entry.get("baseline_routed_to_review") is True and entry["routed_to_review"] is False:
                        entry["routing_change_classification"] = "routing_removed_after_clean_validation"
                    # Canonical candidates artifact — same structure as
                    # build_candidates_artifact output: schema, digest-bound
                    # inputs, generation status/note, boundary, candidates.
                    v1_candidates_artifact = {
                        "schema": "mumei-agent.spec-refinement-candidates/v1",
                        "created_at": config.get("created_at"),
                        "inputs": {"validation": validation_ref},
                        "candidates": v1_candidates,
                        "generation_status": "complete",
                        "generation_note": "candidates derived deterministically from evidence — review before any use",
                        "boundary": CANDIDATES_BOUNDARY,
                    }
                    if artifact_sink is not None:
                        v1_cand_ref = artifact_sink(row.get("id"), row.get("run"), "candidates_v1", v1_candidates_artifact)
                        refs = dict(entry.get("evidence_refs") or {})
                        if v1_cand_ref is not None:
                            refs["v1_candidates"] = v1_cand_ref
                        if v1_val_ref is not None:
                            refs["v1_validation"] = v1_val_ref
                        entry["evidence_refs"] = refs
        # Justified-but-failed rows (backend no output / malformed replacement):
        # no honest post-replacement semantic measurement exists. The strict
        # discriminatory metric must never mix unmeasurable rows into semantic
        # counting, so these rows carry no final routing/terminal fields at
        # all — aggregation treats missing required row fields as malformed
        # input and the strict discriminatory count degrades to
        # not_established rather than measuring fiction. Pre-registered rule:
        # fixture measurement semantics are established only when every
        # justified row produces a validated replacement.
        if row.get("iteration_justified") and entry.get("replacement_outcome") in ("backend_no_output", "malformed_replacement_output"):
            entry.pop("routed_to_review", None)
            entry["terminal_state"] = "not_measurable"
            entry["semantic_measurement"] = "not_measurable — justified iteration produced no validated replacement; strict discriminatory aggregation degrades fail-closed"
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
    parser.add_argument("--evidence-root", type=Path, default=None, help="evidence root for reviewer-burden resolution of digest-bound candidates references in measurement rows")
    parser.add_argument("--evidence-dir", type=Path, default=None, help="directory where v1 validation/candidates artifacts are persisted with digest-bound references (required for reviewer-burden resolution)")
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

    artifact_sink = None
    if args.evidence_dir is not None:
        args.evidence_dir.mkdir(parents=True, exist_ok=True)

        def artifact_sink(case_id, run, kind, artifact):
            if not isinstance(case_id, str) or not case_id:
                return None
            subdir = args.evidence_dir / kind
            subdir.mkdir(parents=True, exist_ok=True)
            path = subdir / f"{case_id}_run{run}.json"
            path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + chr(10), encoding="utf-8")
            try:
                rel = path.relative_to(args.evidence_root) if args.evidence_root else path.relative_to(args.evidence_dir)
            except ValueError:
                return None
            return {"path": str(rel), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    report = measure_iterations(
        config=config,
        backend=backend,
        validate_fn=validate_fn,
        benchmark_fixture_bytes=args.benchmark_fixture.read_bytes(),
        rows_bytes=rows_bytes,
        replacement_fixture_bytes=replacement_fixture_bytes,
        artifact_sink=artifact_sink,
    )
    tables = iteration_tables(report)
    report["tables"] = tables

    # additive escape-analysis evidence (#1583): report-only, digest-bound,
    # never input to routing/adoption. Solver-dependent — absence is honest.
    escape_section = {"status": "not_produced", "reason": "no validated replacement atoms in this run"}
    escape_artifacts = []
    if report.get("rows") and not args.no_solver:
        import os as _os
        from datetime import datetime, timezone

        from agent.replacement_escape_evidence import build_escape_evidence, escape_evidence_for_malformed_draft
        for row in report["rows"]:
            if row.get("replacement_outcome") != "validated":
                continue
            if backend is None:
                continue
            raw = backend.replacement_for(row["id"], row.get("run"))
            if raw is None:
                continue
            try:
                atoms = json.loads(raw).get("atoms") or []
            except (ValueError, AttributeError):
                ev = escape_evidence_for_malformed_draft(
                    draft_bytes=raw, detail="replacement bytes unparseable at evidence stage",
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
                escape_artifacts.append((row["id"], row.get("run"), ev))
                continue
            from agent.replacement_escape_evidence import resolve_verifier_provenance
            import shutil as _shutil
            # single resolution shared by provenance and analysis — provenance
            # digests exactly the binary the analysis uses, never diverges
            resolved_bin = _os.environ.get("MUMEI_BIN") or _shutil.which("mumei")
            verifier_prov = resolve_verifier_provenance(resolved_bin)
            ev = build_escape_evidence(
                draft_bytes=raw, atoms=atoms,
                verifier_provenance=verifier_prov, solver=not args.no_solver,
                mumei_bin=resolved_bin,
                created_at=datetime.now(timezone.utc).isoformat(),
            )
            escape_artifacts.append((row["id"], row.get("run"), ev))
    if escape_artifacts:
        escape_dir = args.output.parent / "escape-evidence"
        escape_dir.mkdir(exist_ok=True)
        refs = []
        for case_id, run, artifact in escape_artifacts:
            data = json.dumps(artifact, indent=2, sort_keys=True).encode()
            run_key = run
            fname = f"escape-evidence-{case_id}-run{run_key}.json" if run_key is not None else f"escape-evidence-{case_id}.json"
            (escape_dir / fname).write_bytes(data)
            refs.append({
                "case_id": case_id,
                "path": f"escape-evidence/{fname}",
                "sha256": hashlib.sha256(data).hexdigest(),
                # no aggregate outcome — atoms are a list and first-atom-only
                # aggregation misrepresents mixed outcomes; consumers read all
                "atom_outcomes": [
                    {"atom": entry.get("atom", "unknown"), "outcome": entry.get("outcome", "not_established")}
                    for entry in artifact.get("atoms", [])
                ],
            })
        escape_section = {
            "status": "produced",
            "artifacts": refs,
            "note": "additive report-only evidence — never routing input, adoption evidence, approval, correctness, defect detection, or semantic equivalence",
        }
    report["escape_evidence"] = escape_section


    # additive witness-sensitivity evidence (#1584): heuristic report-only,
    # caller-supplied witnesses with verified provenance only — no synthesis.
    witness_section = {"status": "not_produced", "reason": "no validated replacement atoms in this run"}
    witness_artifacts = []
    binding_rejections: list = []
    if report.get("rows") and not args.no_solver:
        import os as _os2
        import shutil as _shutil2
        from datetime import datetime, timezone

        from agent.replacement_witness_evidence import (
            bind_witnesses_to_atoms,
            build_witness_evidence,
            resolve_witness_provenance,
        )
        # single resolution shared by provenance and analysis — never diverges
        resolved_bin_w = _os2.environ.get("MUMEI_BIN") or _shutil2.which("mumei")
        witnesses_index: dict = {}
        if args.replacement_fixture is not None:
            try:
                fixture_payload = json.loads(args.replacement_fixture.read_bytes())
                for entry in fixture_payload.get("replacements") or []:
                    if isinstance(entry, dict) and isinstance(entry.get("witnesses"), list):
                        witnesses_index[(entry.get("id"), entry.get("run"))] = entry["witnesses"]
            except (OSError, ValueError):
                witnesses_index = {}  # malformed fixture already fails closed upstream
        for row in report["rows"]:
            if row.get("replacement_outcome") != "validated":
                continue
            if backend is None:
                continue
            raw = backend.replacement_for(row["id"], row.get("run"))
            if raw is None:
                continue
            try:
                payload = json.loads(raw)
                atoms = payload.get("atoms") or []
            except (ValueError, AttributeError):
                continue  # malformed drafts surface in their own failure class upstream; witness analysis needs parseable atoms
            witnesses = witnesses_index.get((row["id"], row.get("run"))) or []
            # witness-to-atom binding is by explicit atom identity, never position
            # (#1596) — ambiguous input fails closed as a machine-visible binding
            # rejection, never silently produces misattached evidence
            pairs, binding_problems = bind_witnesses_to_atoms(atoms, witnesses)
            if binding_problems:
                binding_rejections.append({
                    "case_id": row["id"],
                    "run": row.get("run"),
                    "problems": binding_problems,
                    "note": "witness input ambiguous or contradictory — no evidence produced, never misattached; row outcomes unchanged",
                })
                continue
            if not pairs:
                continue
            try:
                ev = build_witness_evidence(
                    draft_bytes=raw, atom_witness_pairs=pairs,
                    solver_bin=resolved_bin_w,
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
            except ValueError:
                continue  # never ship invalid artifacts
            witness_artifacts.append((row["id"], row.get("run"), ev))
    if witness_artifacts:
        witness_dir = args.output.parent / "witness-evidence"
        witness_dir.mkdir(exist_ok=True)
        refs = []
        for case_id, run, artifact in witness_artifacts:
            data = json.dumps(artifact, indent=2, sort_keys=True).encode()
            if run is not None:
                fname = f"witness-evidence-{case_id}-run{run}.json"
            else:
                # run-less rows must never overwrite each other — digest-uniqueness suffix
                fname = f"witness-evidence-{case_id}-{hashlib.sha256(data).hexdigest()[:12]}.json"
            (witness_dir / fname).write_bytes(data)
            refs.append({
                "case_id": case_id,
                "path": f"witness-evidence/{fname}",
                "sha256": hashlib.sha256(data).hexdigest(),
                # per-atom states, never aggregated — mixed states must not
                # look uniform via the first atom
                "atom_states": [
                    {"atom": entry.get("atom", "unknown"), "state": entry.get("state", "analysis_aborted")}
                    for entry in artifact.get("atoms", [])
                ],
            })
        witness_section = {
            "status": "produced",
            "artifacts": refs,
            "note": "additive heuristic report-only evidence — never routing input, adoption evidence, approval, correctness, defect detection, semantic equivalence, or vacuity evidence; no witness synthesis",
        }
    if binding_rejections:
        witness_section["binding_rejections"] = binding_rejections
        if witness_section.get("status") == "not_produced":
            witness_section["reason"] = "witness input binding rejected fail-closed — see binding_rejections"
    report["witness_evidence"] = witness_section

    # additive replacement-draft persistence (#1585): validated replacement
    # bytes become digest-bound replacement-draft/v1 artifacts; refs thread
    # through rows for reviewer-burden resolution downstream — never summed
    # with process burden, never approval/correctness evidence.
    draft_refs_by_row: dict = {}
    if report.get("rows") and backend is not None:
        draft_dir = args.output.parent / "replacement-drafts"
        wrote_any = False
        for row in report["rows"]:
            if row.get("replacement_outcome") != "validated":
                continue
            raw = backend.replacement_for(row["id"], row.get("run"))
            if raw is None:
                continue
            try:
                payload = json.loads(raw)
                atoms = payload.get("atoms") or []
            except (ValueError, AttributeError):
                continue
            requires: list = []
            ensures: list = []
            for atom in atoms:
                if isinstance(atom, dict):
                    requires.extend(str(c) for c in (atom.get("requires") or []))
                    ensures.extend(str(c) for c in (atom.get("ensures") or []))
            transitions = row.get("validation_transitions")
            draft = {
                "schema": "mumei-agent.replacement-draft/v1",
                "case_id": row["id"],
                "run": row.get("run"),
                # base clauses are not knowable inside the measurement
                # harness — absent fields are honest not_established for
                # clause_diff_review, never fabricated zero
                "requires": requires,
                "ensures": ensures,
                "unresolved_domain_questions": payload.get("unresolved_domain_questions"),
                "validation_transitions": transitions if isinstance(transitions, dict) else None,
            }
            # rationale is presence-semantics (#1570): an absent field is
            # not_established, explicit null is recorded-zero. Writing the
            # key unconditionally would falsify absence into recorded-zero,
            # so the key only exists when the payload actually carries it.
            if "rationale" in payload:
                draft["rationale"] = payload["rationale"]
            # terminal_state is the core reviewer-burden component (#1570):
            # the measurement row recomputes it per replacement, and omitting
            # it here structurally zeroed terminal_state_review into permanent
            # not_established. Presence semantics again — a row without the
            # field leaves the key absent, never fabricated.
            if row.get("terminal_state") is not None:
                draft["terminal_state"] = row["terminal_state"]
            data = json.dumps(draft, indent=2, sort_keys=True).encode()
            run_key = row.get("run")
            # the digest suffix is the uniqueness guarantee: rows are not
            # validated for duplicate (id, run) identity, and two rows sharing
            # an identity still differ in validation_transitions — bare
            # identity naming overwrites one artifact and breaks the other's
            # digest binding (same failure class as the escape/witness naming fix)
            digest_suffix = hashlib.sha256(data).hexdigest()[:12]
            if run_key is not None:
                fname = f"replacement-draft-{row['id']}-run{run_key}-{digest_suffix}.json"
            else:
                fname = f"replacement-draft-{row['id']}-{digest_suffix}.json"
            draft_dir.mkdir(exist_ok=True)
            (draft_dir / fname).write_bytes(data)
            ref = {"path": f"replacement-drafts/{fname}", "sha256": hashlib.sha256(data).hexdigest()}
            row["replacement_draft_ref"] = ref  # additive key — existing consumers unaffected
            draft_refs_by_row[(row["id"], run_key)] = ref
            wrote_any = True
        if wrote_any:
            report["replacement_draft_artifacts"] = {
                "note": "digest-bound replacement-draft/v1 artifacts — reviewer-burden input, never approval/correctness/defect evidence",
                "count": len(draft_refs_by_row),
            }
    if report.get("rows") is not None:
        from scripts.aggregate_replacement_measurement import aggregate_rows

        # aggregation consumes exactly the pin-verified rows — the input
        # binding was established before any row was produced
        report["aggregation"] = aggregate_rows(report["rows"], evidence_root=args.evidence_root)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + chr(10))
    if report.get("overall") == "not_established":
        print(f"measurement not established: {report['reason']}", file=sys.stderr)
        sys.exit(1)
    print(f"measurement written to {args.output} — report-only, never tuning input")


if __name__ == "__main__":
    main()

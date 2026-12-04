#!/usr/bin/env python3
"""Advance the live-backend pre-registration to exact_identity_pinned (#1620).

Deterministic, offline preparation only — no network, no credentials, no
execution. The script:

1. derives exact provider/model identity from the digest-pinned benchmark
   evidence provenance (``llm-contract-<provider>__<model>.json``);
2. derives the deterministic control fixture from committed replacement
   fixture atoms plus the committed v1 validation statuses — expectations
   are pinned from committed evidence, never re-measured or hand-written;
3. recomputes real lowercase sha256 pins for benchmark fixture, measurement
   rows and control fixture byte-for-byte;
4. writes the registration with registration_status exact_identity_pinned,
   execution_permitted false and approval_artifact_ref null — external user
   approval has not been recorded, so the artifact remains non-executable;
5. validates fail-closed with validate_live_preregistration and refuses to
   write anything if validation fails.
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from agent.live_measurement_driver import CONTROL_SCHEMA  # noqa: E402
from scripts.validate_live_backend_preregistration import (  # noqa: E402
    validate_live_preregistration,
)

BENCHMARK = REPO / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json"
ROWS = REPO / "artifacts" / "replacement_measurement" / "measurement_rows.json"
REPLACEMENT_FIXTURE = REPO / "artifacts" / "replacement_measurement" / "replacement_fixture.json"
VALIDATION_V1 = REPO / "artifacts" / "replacement_measurement" / "validation_v1"
CONTROL_OUT = REPO / "artifacts" / "replacement_measurement" / "control_fixture.json"
REGISTRATION = REPO / "docs" / "analysis" / "live-backend-measurement-preregistration.json"

CONTROL_ROWS = 3


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def derive_backend_identity(benchmark_bytes: bytes) -> tuple[str, str] | tuple[None, str]:
    """Exact provider/model identity from the pinned benchmark evidence
    provenance — the backend that produced the contract benchmark is the
    backend class the measurement replays. Parse failure is fail-closed."""
    try:
        provenance = json.loads(benchmark_bytes).get("provenance") or {}
    except ValueError:
        return None, "benchmark fixture unreadable"
    source_path = provenance.get("source_path", "")
    name = Path(source_path).name
    if not (name.startswith("llm-contract-") and "__" in name and name.endswith(".json")):
        return None, f"benchmark provenance source_path {name!r} does not pin backend identity"
    stem = name[len("llm-contract-"):-len(".json")]
    provider, _, model = stem.partition("__")
    if not provider or not model:
        return None, "benchmark provenance backend identity malformed"
    return (provider, model), None  # type: ignore[return-value]


def build_control_fixture(created_at: str) -> tuple[bytes | None, str | None]:
    """Deterministic control entries: atoms copied verbatim from the committed
    replacement fixture, expected statuses copied verbatim from the committed
    v1 validation artifacts. Derived from pinned evidence, never re-measured."""
    fixture = json.loads(REPLACEMENT_FIXTURE.read_bytes())
    entries = []
    for entry in sorted(fixture["replacements"], key=lambda e: (e["id"], e["run"])):
        if len(entries) >= CONTROL_ROWS:
            break
        val_path = VALIDATION_V1 / f"{entry['id']}_run{entry['run']}.json"
        if not val_path.is_file():
            continue
        validation = json.loads(val_path.read_bytes())
        statuses = [a.get("status") for a in validation.get("atoms") or []]
        if not statuses or any(not isinstance(s, str) or not s for s in statuses):
            return None, f"committed v1 validation for {entry['id']} run {entry['run']} carries no usable statuses"
        if len(statuses) != len(entry["atoms"]):
            return None, f"atom count mismatch for {entry['id']} run {entry['run']} — committed evidence inconsistent"
        entries.append({
            "id": entry["id"],
            "run": entry["run"],
            "atoms": entry["atoms"],
            "expected_statuses": statuses,
        })
    if len(entries) < CONTROL_ROWS:
        return None, f"only {len(entries)} control entries derivable — deterministic controls cannot be thinner than pinned"
    artifact = {
        "schema": CONTROL_SCHEMA,
        "created_at": created_at,
        "provenance": {
            "derivation": "deterministic — atoms copied verbatim from artifacts/replacement_measurement/replacement_fixture.json, expected statuses copied verbatim from artifacts/replacement_measurement/validation_v1/; never re-measured, never hand-written",
            "replacement_fixture_sha256": sha256_bytes(REPLACEMENT_FIXTURE.read_bytes()),
            "purpose": "deterministic fixture control — separates backend variability from harness behavior; a control mismatch invalidates interpretation fail-closed",
        },
        "entries": entries,
    }
    return (json.dumps(artifact, indent=2, sort_keys=True) + "\n").encode(), None


def main() -> int:
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    benchmark_bytes = BENCHMARK.read_bytes()
    rows_bytes = ROWS.read_bytes()

    identity, error = derive_backend_identity(benchmark_bytes)
    if error:
        print(f"backend identity derivation failed: {error}", file=sys.stderr)
        return 1
    provider, model = identity  # type: ignore[misc]

    control_bytes, error = build_control_fixture(created_at)
    if error:
        print(f"control fixture derivation failed: {error}", file=sys.stderr)
        return 1

    registration = json.loads(REGISTRATION.read_bytes())
    registration["created_at"] = created_at
    registration["backend"]["provider"] = provider
    registration["backend"]["model"] = model
    registration["registration_status"] = "exact_identity_pinned"
    registration["execution_permitted"] = False
    registration["approval_artifact_ref"] = None
    registration["input_digests"] = {
        "benchmark_fixture": sha256_bytes(benchmark_bytes),
        "rows": sha256_bytes(rows_bytes),
        "control_fixture": sha256_bytes(control_bytes),
    }

    problems = validate_live_preregistration(registration)
    if problems:
        for problem in problems:
            print(f"validation problem: {problem}", file=sys.stderr)
        return 1

    CONTROL_OUT.write_bytes(control_bytes)
    REGISTRATION.write_text(json.dumps(registration, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"registration advanced to exact_identity_pinned: provider={provider} model={model}")
    print(f"control fixture: {len(json.loads(control_bytes)['entries'])} entries -> {CONTROL_OUT}")
    print("execution_permitted remains false — approval_artifact_ref null; live execution remains blocked on externally recorded user approval")
    return 0


if __name__ == "__main__":
    sys.exit(main())

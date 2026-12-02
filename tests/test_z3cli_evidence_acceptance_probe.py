"""Evidence-acceptance probe: z3cli-produced evidence through real Core (mumei#1648).

The z3cli pilot's execution boundary is closed (test_fixture_adapter_schedule.py):
a real z3 child process runs through the schedule lane. This probe closes the
next question — what happens when the adapter's self-reported outcome is shaped
as a `mumei.verification-evidence/v1` record and presented to real Core's
`evidence accept` trust path.

The pins are the honest boundary of self-reported solver evidence:

- proof-grade requirement accepting only validated correspondence ->
  **inconclusive** (never accepted): the consumer cannot validate that the
  smtlib2 block corresponds to any source semantics, and an assumed
  correspondence is indeterminate, not an affirmative failure.
- the same proof-grade requirement with consumer-declared acceptance of
  assumed correspondence -> **accepted**: the trust path is consumer-declared,
  not producer-claimed. This is the documented opt-in, not a hole.
- correspondence declared unsupported -> **rejected** regardless of pins.
- mismatched subject pin -> **rejected** (negative control on the pin checks).

The record is built from a REAL z3cli adapter execution (live z3 child), not a
canned outcome: the probe exercises production and consumption in one lane.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
Z3CLI_ADAPTER = REPO_ROOT / "tests" / "fixtures" / "z3cli_adapter.py"
Z3_BIN = shutil.which("z3") or "/opt/z3-4.14.1/z3-4.14.1-x64-glibc-2.35/bin/z3"

SMT_BODY = (
    "(set-logic QF_LIA)\n"
    "(declare-fun x () Int)\n"
    "(assert (> x 5))\n"
    "(assert (< x 3))\n"
    "(check-sat)\n"
)

pytestmark = pytest.mark.integration


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _run_z3cli_live(source_text: str) -> str:
    """Drive the fixture adapter with a real z3 child, returning stdout."""
    if not shutil.which("z3") and not Path(Z3_BIN).is_file():
        pytest.skip("z3 binary unavailable")
    proc = subprocess.run(
        [sys.executable, str(Z3CLI_ADAPTER), Z3_BIN],
        input=source_text.encode("utf-8"),
        capture_output=True,
        timeout=60,
    )
    assert proc.returncode == 0, (
        f"adapter execution failed (exit {proc.returncode}): "
        f"{proc.stderr.decode('utf-8', 'replace')[:300]}"
    )
    return proc.stdout.decode("utf-8")


def _build_evidence_record(source_text: str) -> dict:
    """Shape the live run's outcome as a verification-evidence v1 record —
    exactly what a hypothetical z3cli evidence emitter would declare, with
    the honest correspondence status `assumed`: the adapter piped exact
    bytes, but nothing validates the smtlib2 block corresponds to a
    source-level semantics."""
    return {
        "schema_version": "mumei.verification-evidence/v1",
        "subject": {
            "id": "z3cli-pilot-input",
            "kind": "foreign_source",
            "sha256": _sha256(source_text),
        },
        "specification": {
            "id": "z3cli-pilot-smtlib2-block",
            "sha256": _sha256(SMT_BODY),
        },
        "obligation_id": "z3cli_pilot_unsat",
        "semantics": {
            "profile": "z3cli.pilot-qf-lia/v1",
            "integer_model": "mathematical_integer",
            "target_triple": None,
        },
        "method": "deductive_proof",
        "execution": "completed",
        "result": "established",
        "scope": {"kind": "unbounded", "bounds": []},
        "correspondence": {
            "relation": "exact_model",
            "status": "assumed",
            "notes": ["self_reported_solver_output_exact_bytes_piped"],
        },
        "assumptions": ["producer_is_same_solver_family_as_mumei_core"],
        "exclusions": [],
        "provenance": {
            "adapter": {
                "id": "z3cli",
                "version": "0.1.0",
                "protocol_version": "1",
            },
            "tool": {"name": "z3", "version": "4"},
            "configuration_fingerprint": _sha256("z3cli-pilot-config"),
        },
        "artifact_paths": [],
    }


def _requirement(record: dict, statuses: list[str]) -> dict:
    return {
        "schema_version": "mumei.evidence-requirement/v1",
        "subject_sha256": record["subject"]["sha256"],
        "obligation_id": record["obligation_id"],
        "semantics": {
            "profile": record["semantics"]["profile"],
            "integer_model": record["semantics"]["integer_model"],
            "target_triple": None,
        },
        "minimum_assurance": "unbounded_proof",
        "correspondence_status": statuses,
        "excluded_assumptions": [],
    }


def _accept(mumei_bin: str, record: dict, requirement: dict, tmp_path: Path) -> dict:
    record_path = tmp_path / "record.json"
    req_path = tmp_path / "requirement.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    req_path.write_text(json.dumps(requirement), encoding="utf-8")
    proc = subprocess.run(
        [mumei_bin, "evidence", "accept", str(record_path),
         "--requirement", str(req_path), "--json"],
        capture_output=True,
        timeout=60,
    )
    out = proc.stdout.decode("utf-8", "replace")
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise AssertionError(
            f"evidence accept did not emit JSON (exit {proc.returncode})\n"
            f"stdout:\n{out}\nstderr:\n{proc.stderr.decode('utf-8', 'replace')[:400]}"
        )


@pytest.fixture()
def live_record() -> dict:
    source_text = (
        "// pilot fixture: declared source bytes carrying an embedded smtlib2 block\n"
        "// z3cli-pilot-smtlib2-begin\n"
        f"{SMT_BODY}"
        "// z3cli-pilot-smtlib2-end\n"
    )
    stdout = _run_z3cli_live(source_text)
    assert "unsat" in stdout, f"expected live z3 unsat, got: {stdout[:200]}"
    return _build_evidence_record(source_text)


def test_assumed_correspondence_is_inconclusive_for_proof_grade(
    mumei_bin, live_record, tmp_path
):
    """The central negative pin: self-reported solver evidence can never be
    ACCEPTED for a proof-grade requirement that only trusts validated
    correspondence — even though the underlying execution genuinely produced
    unsat. The verdict is inconclusive (indeterminate), not rejected: the
    record is not wrong, it is undecidable for the consumer."""
    descriptor = _accept(
        mumei_bin, live_record, _requirement(live_record, ["validated"]), tmp_path
    )
    assert descriptor["verdict"] == "inconclusive", json.dumps(descriptor, indent=1)
    corr = [c for c in descriptor["checks"] if c["name"] == "correspondence_status"]
    assert corr and corr[0]["outcome"] == "indeterminate"


def test_consumer_optin_to_assumed_correspondence_accepts(
    mumei_bin, live_record, tmp_path
):
    """The trust path is consumer-declared: when the requirement explicitly
    accepts assumed correspondence at the same proof-grade floor, the very
    same record is accepted. This is the documented opt-in semantics — the
    producer cannot force it."""
    descriptor = _accept(
        mumei_bin,
        live_record,
        _requirement(live_record, ["assumed", "validated"]),
        tmp_path,
    )
    assert descriptor["verdict"] == "accepted", json.dumps(descriptor, indent=1)


def test_unsupported_correspondence_is_affirmative_rejection(
    mumei_bin, live_record, tmp_path
):
    """A record declaring unsupported correspondence is affirmatively rejected
    even when every other pin passes — degraded grades never rise."""
    record = dict(live_record)
    record["correspondence"] = dict(record["correspondence"], relation="unsupported", status="unsupported")
    # representation rule: unsupported correspondence requires a degraded
    # result — a record cannot claim both "cannot map" and "established"
    record["result"] = "unsupported"
    descriptor = _accept(
        mumei_bin, record, _requirement(record, ["assumed", "validated"]), tmp_path
    )
    assert descriptor["verdict"] == "rejected", json.dumps(descriptor, indent=1)


def test_subject_pin_mismatch_rejects(mumei_bin, live_record, tmp_path):
    """Negative control on the pin machinery: a requirement pinning a wrong
    subject digest rejects the genuine record."""
    requirement = _requirement(live_record, ["assumed", "validated"])
    requirement["subject_sha256"] = "0" * 64
    descriptor = _accept(mumei_bin, live_record, requirement, tmp_path)
    assert descriptor["verdict"] == "rejected", json.dumps(descriptor, indent=1)

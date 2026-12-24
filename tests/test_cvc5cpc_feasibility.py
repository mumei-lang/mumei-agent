"""Opt-in live cvc5 CPC/Ethos feasibility lane.

This is feasibility evidence for the artifact-transport pilot, not backend
adoption. The positive lane composes the real pieces once: verify-schedule
runs the checked-in cvc5 adapter fixture, exports the Evidence acceptance
triple and artifact capture bundle, then external-artifact-recheck validates
the capture and runs the pinned Ethos checker. A second consumer-only recheck
is the corrupted-proof negative control. Semantic correspondence stays
`assumed`; the positive result does not promote the route to proof grade.

Run locally with `--run-integration` plus `--cvc5-bin`, `--ethos-bin` and
`--cpc-signature-root`. Without those pins the test skips; CI does not
implicitly install or trust either solver/checker.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import agent.external_artifact_recheck as recheck

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER = REPO_ROOT / "tests" / "fixtures" / "cvc5cpc_adapter.py"
BEGIN = "// external-smtlib2-begin"
END = "// external-smtlib2-end"
WITNESS_TYPE = "cvc5.cpc-proof/v1"
PROFILE = "cvc5cpc.pilot-qf-lia/v1"
ADAPTER_ID = "cvc5cpc"
SMT = (
    b"(set-logic QF_LIA)\n"
    b"(declare-fun x () Int)\n"
    b"(assert (> x 5))\n"
    b"(assert (< x 3))\n"
    b"(check-sat)\n"
)
SOURCE = BEGIN.encode() + b"\n" + SMT + END.encode() + b"\n"

CHECKER_BOUNDARY_AVAILABLE = (
    recheck.memory_bound_enforceable()
    and recheck.network_isolation_enforceable()
    and recheck.filesystem_write_isolation_enforceable()
    and recheck.filesystem_read_isolation_enforceable()
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, document) -> str:
    path.write_text(json.dumps(document), encoding="utf-8")
    return str(path)


_VERSION_OUTPUT = re.compile(r"^cvc5 ([A-Za-z0-9][A-Za-z0-9.+_-]{0,63})(?:\s|$)")


def _probe_cvc5_version(cvc5: Path) -> str:
    try:
        completed = subprocess.run(
            [str(cvc5), "--version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("cvc5 --version could not execute")
    first_line = completed.stdout.splitlines()[0] if completed.stdout else ""
    match = _VERSION_OUTPUT.match(first_line)
    if completed.returncode != 0 or completed.stderr or match is None:
        pytest.skip("cvc5 --version did not use the pinned output shape")
    return match.group(1)


def _live_tool_paths(pytestconfig) -> tuple[Path, Path, Path, str]:
    values = (
        pytestconfig.getoption("cvc5_bin"),
        pytestconfig.getoption("ethos_bin"),
        pytestconfig.getoption("cpc_signature_root"),
    )
    if any(value is None for value in values):
        pytest.skip("pass --cvc5-bin, --ethos-bin and --cpc-signature-root")
    cvc5, ethos, signature = (Path(value) for value in values)
    for path, label in ((cvc5, "cvc5"), (ethos, "Ethos")):
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            pytest.skip(f"{label} is not an absolute executable")
    if not signature.is_absolute() or not (signature / "Cpc.eo").is_file():
        pytest.skip("CPC signature root must contain Cpc.eo")
    if not CHECKER_BOUNDARY_AVAILABLE:
        pytest.skip("checker process isolation boundaries unavailable")
    return cvc5, ethos, signature, _probe_cvc5_version(cvc5)


def _schedule_documents(
    tmp_path: Path, cvc5: Path, cvc5_version: str
) -> dict[str, str]:
    contract = {
        "profile": PROFILE,
        "method": "deductive_proof",
        "scope": "unbounded",
        "correspondence_relation": "exact_model",
        "correspondence_status": "assumed",
    }
    request = {
        "profile": PROFILE,
        "method": "deductive_proof",
        "result_contract": contract,
        "input_format": "mumei.source-text/v1",
    }
    manifest = {
        "schema_version": "mumei.verifier-adapter/v1",
        "adapter_id": ADAPTER_ID,
        "adapter_version": "0.1.0",
        "profiles": [PROFILE],
        "methods": ["deductive_proof"],
        "result_contracts": [contract],
        "input_formats": ["mumei.source-text/v1"],
        "required_permissions": ["filesystem.read", "process.spawn"],
        "max_timeout_ms": 35_000,
        "verdict_markers": [
            {
                "stream": "stdout",
                "contains": '"result":"established"',
                "outcome": "valid",
            }
        ],
    }
    argv_map = {
        ADAPTER_ID: {
            "argv": [sys.executable, str(ADAPTER), str(cvc5)],
            "stdin": "source",
            "artifact_stream": "fd-append-argv/v1",
        }
    }
    policy = {
        "allowed_permissions": ["filesystem.read", "process.spawn"],
        "timeout_ms": 45_000,
    }
    observations = [
        {
            "adapter_id": ADAPTER_ID,
            "availability": "available",
            "tool_version": cvc5_version,
            "stamp": 1,
        }
    ]
    requirement_list = {
        "schema_version": "mumei.evidence-requirement-list/v1",
        "requirements": [
            {
                "schema_version": "mumei.evidence-requirement/v1",
                "subject_sha256": sha(SOURCE),
                "obligation_id": "embedded_smtlib2_unsat",
                "semantics": {
                    "profile": PROFILE,
                    "integer_model": "mathematical_integer",
                    "target_triple": None,
                },
                "minimum_assurance": "unbounded_proof",
                "correspondence_status": ["assumed", "validated"],
                "excluded_assumptions": [],
            }
        ],
    }
    source = tmp_path / "source.mm"
    source.write_bytes(SOURCE)
    return {
        "request": _write(tmp_path / "request.json", request),
        "adapters": _write(tmp_path / "adapters.json", [manifest]),
        "argv_map": _write(tmp_path / "argv-map.json", argv_map),
        "policy": _write(tmp_path / "policy.json", policy),
        "observations": _write(tmp_path / "observations.json", observations),
        "requirements": _write(tmp_path / "requirements.json", requirement_list),
        "source": str(source),
    }


def _run_schedule(paths: dict[str, str], core: str, export: Path, capture: Path):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "verify-schedule",
            "--request",
            paths["request"],
            "--adapters",
            paths["adapters"],
            "--argv-map",
            paths["argv_map"],
            "--policy",
            paths["policy"],
            "--observations",
            paths["observations"],
            "--source",
            paths["source"],
            "--core",
            core,
            "--core-requirement-list",
            paths["requirements"],
            "--export-evidence-acceptance",
            str(export),
            "--export-artifact-capture",
            str(capture),
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        timeout=60,
    )


def _consumer_policy(tmp_path: Path, ethos: Path, signature: Path) -> Path:
    policy = {
        "schema_version": "mumei.external-artifact-consumer-policy/v1",
        "witness_type": WITNESS_TYPE,
        "input_extraction": {
            "kind": "line-delimited-smtlib2-block/v1",
            "begin_marker": BEGIN,
            "end_marker": END,
        },
        "max_artifact_bytes": 16 * 1024 * 1024,
        "checker": {
            "kind": "ethos-cpc-reference/v1",
            "executable_sha256": sha(ethos.read_bytes()),
            "signature_manifest_sha256": recheck.signature_manifest_digest(str(signature)),
            "timeout_ms": 30_000,
            "memory_mb": 256,
        },
    }
    path = tmp_path / "consumer-policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    return path


def _run_recheck(
    bundle: Path, policy: Path, ethos: Path, signature: Path, output: Path
) -> tuple[subprocess.CompletedProcess, dict]:
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "external-artifact-recheck",
            "--bundle",
            str(bundle),
            "--policy",
            str(policy),
            "--checker",
            str(ethos),
            "--checker-signature-root",
            str(signature),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        timeout=60,
    )
    return process, json.loads(output.read_text(encoding="utf-8"))


def _rebind_corrupted_proof(bundle: Path) -> None:
    artifact_path = bundle / "artifact.bin"
    artifact = artifact_path.read_bytes()
    corrupted = artifact.replace(b" false :rule", b" true :rule", 1)
    assert corrupted != artifact
    artifact_path.write_bytes(corrupted)

    evidence_path = bundle / "evidence.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    evidence["external_witnesses"][0]["statement_digest"] = sha(corrupted)
    evidence_bytes = (
        json.dumps(evidence, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    evidence_path.write_bytes(evidence_bytes)

    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["stdout"].update(
        {"sha256": sha(evidence_bytes), "size_bytes": len(evidence_bytes)}
    )
    manifest["artifact"].update(
        {"sha256": sha(corrupted), "size_bytes": len(corrupted)}
    )
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")


def test_live_cvc5_cpc_capture_rechecks_and_corrupted_proof_fails(
    pytestconfig, tmp_path, mumei_executable
):
    cvc5, ethos, signature, cvc5_version = _live_tool_paths(pytestconfig)
    paths = _schedule_documents(tmp_path, cvc5, cvc5_version)
    export = tmp_path / "evidence-acceptance"
    capture = tmp_path / "artifact-capture"

    scheduled = _run_schedule(paths, mumei_executable, export, capture)

    assert scheduled.returncode == 0, scheduled.stderr
    document = json.loads(scheduled.stdout)
    assert document["outcome"] == "selected"
    assert document["selected_adapter_id"] == ADAPTER_ID
    assert document["evidence_check"]["outcome"] == "accepted"
    acceptance = json.loads((export / "acceptance.json").read_text(encoding="utf-8"))
    assert acceptance["verdict"] == "accepted"
    assert (export / "evidence.json").read_bytes() == (
        capture / "evidence.json"
    ).read_bytes()
    assert sorted(os.listdir(capture)) == [
        "artifact.bin",
        "capture-manifest.json",
        "evidence.json",
        "source.mm",
    ]

    policy = _consumer_policy(tmp_path, ethos, signature)
    positive_output = tmp_path / "positive-recheck.json"
    positive, positive_report = _run_recheck(
        capture, policy, ethos, signature, positive_output
    )
    assert positive.returncode == 0, positive.stderr
    assert positive_report["outcome"] == "rechecked"
    assert positive_report["failure_reasons"] == []
    assert all(positive_report["consistency"].values())

    corrupted_bundle = tmp_path / "corrupted-capture"
    shutil.copytree(capture, corrupted_bundle)
    _rebind_corrupted_proof(corrupted_bundle)
    negative_output = tmp_path / "negative-recheck.json"
    negative, negative_report = _run_recheck(
        corrupted_bundle, policy, ethos, signature, negative_output
    )
    assert negative.returncode == 1
    assert negative_report["outcome"] == "not_rechecked"
    assert negative_report["failure_reasons"]
    assert any(
        reason.startswith("checker_") or reason == "proof_envelope_invalid"
        for reason in negative_report["failure_reasons"]
    )

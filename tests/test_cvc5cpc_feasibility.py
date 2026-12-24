"""Opt-in live cvc5 CPC/Ethos feasibility lane.

This is feasibility evidence for the two-stage pilot, not backend adoption.
The positive lane composes the real pieces once: the independent validator
checks the checked-in Core correspondence bundle, the two-stage fixture feeds
its solver input to cvc5, assembles Evidence, asks real Core to accept it and
writes capture v2, then external-artifact-recheck runs the pinned Ethos
checker and external-evidence-composite-gate conjoins the lanes. The
corrupted-proof and mismatched-input controls fail independently.
The positive result does not promote the route to proof grade.

Run locally with `--run-integration` plus `--cvc5-bin`, `--ethos-bin` and
`--cpc-signature-root`. Without those pins the test skips; CI does not
implicitly install or trust either solver/checker.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import agent.external_artifact_recheck as recheck
from tests.fixtures.cvc5cpc_adapter import _cvc5_version

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "tests" / "fixtures" / "cvc5cpc_two_stage.py"
FIXTURE = (
    REPO_ROOT / "tests" / "fixtures" / "semantic_correspondence" / "clamp_nonnegative"
)
WITNESS_TYPE = "cvc5.cpc-proof/v1"

CHECKER_BOUNDARY_AVAILABLE = (
    recheck.memory_bound_enforceable()
    and recheck.network_isolation_enforceable()
    and recheck.filesystem_write_isolation_enforceable()
    and recheck.filesystem_read_isolation_enforceable()
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _live_tool_paths(pytestconfig) -> tuple[Path, Path, Path]:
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
    return cvc5, ethos, signature


def _requirement(tmp_path: Path) -> Path:
    contract = json.loads((FIXTURE / "semantic-contract.json").read_bytes())
    path = tmp_path / "requirement.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "mumei.evidence-requirement/v1",
                "subject_sha256": sha((FIXTURE / "source.mm").read_bytes()),
                "obligation_id": contract["obligation_id"],
                "semantics": {
                    "profile": contract["profile"],
                    "integer_model": "wrapping_i64",
                    "target_triple": None,
                },
                "minimum_assurance": "unbounded_proof",
                "correspondence_status": ["validated"],
                "excluded_assumptions": [],
            }
        )
    )
    return path


def _run_two_stage(tmp_path: Path, bundle: Path, cvc5: Path, core: str, name: str):
    output = tmp_path / name
    process = subprocess.run(
        [
            sys.executable,
            str(WRAPPER),
            "--bundle",
            str(bundle),
            "--cvc5",
            str(cvc5),
            "--core",
            core,
            "--requirement",
            str(_requirement(tmp_path)),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        timeout=90,
    )
    return process, output


def _consumer_policy(tmp_path: Path, ethos: Path, signature: Path) -> Path:
    policy = {
        "schema_version": "mumei.external-artifact-consumer-policy/v2",
        "witness_type": WITNESS_TYPE,
        "input_extraction": {"kind": "solver-input-capture-member/v1"},
        "max_artifact_bytes": 16 * 1024 * 1024,
        "checker": {
            "kind": "ethos-cpc-reference/v1",
            "executable_sha256": sha(ethos.read_bytes()),
            "signature_manifest_sha256": recheck.signature_manifest_digest(
                str(signature)
            ),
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


def _run_gate(
    package: Path,
    artifact_policy: Path,
    tmp_path: Path,
    core: str,
    ethos: Path,
    signature: Path,
    cvc5: Path,
) -> tuple[subprocess.CompletedProcess, dict]:
    report = json.loads((package / "validation-report.json").read_bytes())
    evidence = json.loads((package / "capture" / "evidence.json").read_bytes())
    policy = tmp_path / "composite-policy.json"
    policy.write_text(
        json.dumps(
            {
                "schema_version": "mumei.semantic-correspondence-composite-policy/v1",
                "source_profile": report["source_profile"],
                "validation_method": report["validation_method"],
                "validation_report_schema": report["schema_version"],
                "edge_correspondence": "validated_by_independent_structural_reencoding",
                "validator": {
                    key: report["validator"][key]
                    for key in ("id", "version", "implementation_sha256")
                },
                "witness_types": {
                    "proof_artifact": WITNESS_TYPE,
                    "correspondence_report": "mumei.semantic-correspondence-report/v1",
                },
                "adapter": evidence["provenance"]["adapter"],
                "tool": {"name": "cvc5", "version": _cvc5_version(str(cvc5))},
            }
        )
    )
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "external-evidence-composite-gate",
            "--package",
            str(package),
            "--policy",
            str(policy),
            "--artifact-policy",
            str(artifact_policy),
            "--requirement",
            str(_requirement(tmp_path)),
            "--core",
            core,
            "--checker",
            str(ethos),
            "--checker-signature-root",
            str(signature),
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        timeout=120,
    )
    assert process.stdout, process.stderr
    return process, json.loads(process.stdout)


def test_live_two_stage_pilot_and_independent_negative_controls(
    pytestconfig, tmp_path, mumei_executable
):
    cvc5, ethos, signature = _live_tool_paths(pytestconfig)

    produced, package = _run_two_stage(
        tmp_path, FIXTURE, cvc5, mumei_executable, "package"
    )

    assert produced.returncode == 0, produced.stderr
    report = json.loads((package / "validation-report.json").read_bytes())
    assert report["outcome"] == "validated"
    acceptance = json.loads((package / "acceptance" / "acceptance.json").read_bytes())
    assert acceptance["verdict"] == "accepted"

    policy = _consumer_policy(tmp_path, ethos, signature)
    capture = package / "capture"
    positive, positive_report = _run_recheck(
        capture, policy, ethos, signature, tmp_path / "positive-recheck.json"
    )
    assert positive.returncode == 0, positive_report["failure_reasons"]
    assert positive_report["outcome"] == "rechecked"
    assert all(positive_report["consistency"].values())
    assert (
        positive_report["capture"]["solver_input_sha256"]
        == report["solver_input_sha256"]
    )

    gated, gate_report = _run_gate(
        package, policy, tmp_path, mumei_executable, ethos, signature, cvc5
    )
    assert gated.returncode == 0, gate_report["failure_reasons"]
    assert gate_report["outcome"] == "established"

    corrupted_package = tmp_path / "corrupted-package"
    shutil.copytree(package, corrupted_package)
    _rebind_corrupted_proof(corrupted_package / "capture")
    gated, gate_report = _run_gate(
        corrupted_package,
        policy,
        tmp_path,
        mumei_executable,
        ethos,
        signature,
        cvc5,
    )
    assert gated.returncode == 1
    assert gate_report["outcome"] == "not_established"
    assert "artifact_not_rechecked" in gate_report["failure_reasons"]
    assert gate_report["checks"]["correspondence_revalidated"]

    corrupted_bundle = tmp_path / "corrupted-capture"
    shutil.copytree(capture, corrupted_bundle)
    _rebind_corrupted_proof(corrupted_bundle)
    negative, negative_report = _run_recheck(
        corrupted_bundle,
        policy,
        ethos,
        signature,
        tmp_path / "negative-recheck.json",
    )
    assert negative.returncode == 1
    assert negative_report["outcome"] == "not_rechecked"
    assert any(
        reason.startswith("checker_")
        for reason in negative_report["failure_reasons"]
    )

    mismatched = tmp_path / "mismatched-bundle"
    shutil.copytree(FIXTURE, mismatched)
    source = mismatched / "source.mm"
    source.write_bytes(source.read_bytes().replace(b"x < 0 { 0 }", b"x < 1 { 0 }"))
    refused, refused_package = _run_two_stage(
        tmp_path, mismatched, cvc5, mumei_executable, "refused"
    )
    assert refused.returncode == 1
    assert sorted(os.listdir(refused_package)) == ["validation-report.json"]

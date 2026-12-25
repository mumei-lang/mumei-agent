#!/usr/bin/env python3
"""Two-stage cvc5 CPC pilot: validate correspondence, then assemble Evidence.

Pilot infrastructure, not an adopted proof backend. The correspondence bundle
is read once. Only when the independent validator reports `validated` are the
same solver input bytes fed to cvc5 and placed in the capture, and only then is
`established` Evidence assembled and put to Core's `evidence accept`.

    cvc5cpc_two_stage.py --bundle DIR --cvc5 PATH --core PATH
        --requirement PATH --output DIR

The output directory must be absent or empty. It receives
`validation-report.json` alone when validation fails, and otherwise the
consumer package `correspondence/`, `validation-report.json`, `capture/` and
`acceptance/`. Exit status is 0 only when Core accepts the Evidence.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent
REPO_ROOT = FIXTURES.parents[1]
sys.path.insert(0, str(FIXTURES))

import cvc5cpc_adapter as adapter  # noqa: E402

from agent import semantic_correspondence_recheck as correspondence  # noqa: E402
from agent.attempt_runner import AttemptRunner  # noqa: E402
from agent.attempt_schedule import _export_artifact_capture  # noqa: E402
from agent.external_artifact_recheck import (  # noqa: E402
    CORRESPONDENCE_WITNESS_TYPE,
    MAX_EVIDENCE_BYTES,
    _proof_envelope,
)
from agent.verification_attempt import AttemptExecutionRequest  # noqa: E402

WITNESS_TYPE = "cvc5.cpc-proof/v1"
EDGE_TAXONOMY = "mumei-demo.evidence-edges/v0"
EDGE_CORRESPONDENCE = "validated_by_independent_structural_reencoding"
SOLVER_TIMEOUT_MS = 35_000
MAX_REQUIREMENT_BYTES = 65_536


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(document: dict) -> bytes:
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return (text + "\n").encode("utf-8")


def _evidence(
    members: dict, report_bytes: bytes, artifact: bytes, tool_version: str
) -> bytes:
    contract = json.loads(members[correspondence.CONTRACT_MEMBER])
    configuration = {
        "cvc5_argv": list(adapter.FIXED_CVC5_ARGS),
        "input_extraction": {"kind": "solver-input-capture-member/v1"},
        "validation_method": correspondence.VALIDATION_METHOD,
    }
    return _canonical(
        {
            "schema_version": "mumei.verification-evidence/v1",
            "subject": {
                "id": contract["atom"],
                "kind": "mumei_source",
                "sha256": _sha256(members[correspondence.SOURCE_MEMBER]),
            },
            "specification": {
                "id": f"{contract['atom']}:specification",
                "sha256": contract["specification_sha256"],
            },
            "obligation_id": contract["obligation_id"],
            "semantics": {
                "profile": contract["profile"],
                "integer_model": "wrapping_i64",
                "target_triple": None,
            },
            "method": "deductive_proof",
            "execution": "completed",
            "result": "established",
            "scope": {"kind": "unbounded", "bounds": []},
            "correspondence": {
                "relation": "exact_model",
                "status": "validated",
                "notes": [EDGE_CORRESPONDENCE],
            },
            "edge_classification": {
                "taxonomy": EDGE_TAXONOMY,
                "correspondence": EDGE_CORRESPONDENCE,
            },
            "assumptions": [
                "validator_implementation_and_runtime_remain_host_trusted_computing_base",
                "producer_output_is_self_reported_dispatch_observation",
                *(
                    ["requires_clause_is_a_trusted_caller_precondition"]
                    if contract["profile"] == correspondence.ARITHMETIC_PROFILE
                    else []
                ),
            ],
            "exclusions": [
                "no_parser_or_validator_correctness_proof",
                "no_full_mumei_language_semantics",
                "no_llvm_ir_object_machine_or_abi_correspondence",
                "no_producer_authenticity_or_freshness",
            ],
            "provenance": {
                "adapter": {
                    "id": adapter.ADAPTER_ID,
                    "version": adapter.ADAPTER_VERSION,
                    "protocol_version": "1",
                },
                "tool": {"name": "cvc5", "version": tool_version},
                "configuration_fingerprint": _sha256(_canonical(configuration)),
            },
            "artifact_paths": [],
            "external_witnesses": [
                {"witness_type": WITNESS_TYPE, "statement_digest": _sha256(artifact)},
                {
                    "witness_type": CORRESPONDENCE_WITNESS_TYPE,
                    "statement_digest": _sha256(report_bytes),
                },
            ],
        }
    )


def _write_new(path: Path, payload: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(payload)


def _run_solver(cvc5: str, problem: bytes, fingerprint: str):
    """Return (artifact, tool_version), or None when there is no usable proof."""
    run = AttemptRunner().run(
        AttemptExecutionRequest(fingerprint, 1, SOLVER_TIMEOUT_MS),
        (sys.executable, str(FIXTURES / "cvc5cpc_adapter.py"), cvc5),
        feed_bytes=problem,
        environment={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        artifact_stream=True,
    )
    if (
        run.record.state != "exited"
        or run.record.events[-1].exit_code != 0
        or not run.complete
        or not run.artifact_complete
        or run.artifact_oversized
        or _proof_envelope(run.artifact) is None
    ):
        return None
    try:
        tool_version = json.loads(run.stdout)["tool_version"]
    except (ValueError, KeyError, TypeError):
        return None
    if type(tool_version) is not str or not tool_version:
        return None
    return run.artifact, tool_version


def _accept(core: str, requirement: Path, evidence: bytes):
    """Return (exit_code, descriptor) from feeding Core these exact bytes."""
    try:
        completed = subprocess.run(
            [
                core,
                "evidence",
                "accept",
                "--stdin",
                "--json",
                "--requirement",
                str(requirement),
            ],
            input=evidence,
            capture_output=True,
            env={},
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    return completed.returncode, completed.stdout or None


def _accepted(code: int | None, descriptor: bytes | None, evidence: bytes) -> bool:
    try:
        document = json.loads(descriptor)
        return (
            code == 0
            and document["schema_version"] == "mumei.evidence-acceptance/v1"
            and document["acceptance"] == "evaluated"
            and document["verdict"] == "accepted"
            and document["evidence_fingerprint"] == _sha256(evidence)
        )
    except (TypeError, ValueError, KeyError, RecursionError):
        return False


def _fail(message: str) -> int:
    print(f"cvc5cpc-two-stage: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cvc5cpc-two-stage")
    for flag in ("--bundle", "--cvc5", "--core", "--requirement", "--output"):
        parser.add_argument(flag, required=True)
    args = parser.parse_args(argv)

    output = Path(os.path.abspath(args.output))
    bundle_real = os.path.realpath(args.bundle)
    if os.path.commonpath((os.path.realpath(output), bundle_real)) == bundle_real:
        return _fail("--output must be outside the bundle")
    if output.is_symlink() or (
        output.exists() and (not output.is_dir() or any(output.iterdir()))
    ):
        return _fail("--output must be an absent or empty directory")
    try:
        with open(args.requirement, "rb") as handle:
            requirement = handle.read(MAX_REQUIREMENT_BYTES + 1)
    except OSError:
        return _fail("cannot read --requirement")
    if len(requirement) > MAX_REQUIREMENT_BYTES:
        return _fail("--requirement exceeds its byte bound")

    members, members_valid = correspondence.load_bundle_members(Path(args.bundle))
    report = correspondence.evaluate_members(members, members_valid)
    report_bytes = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
    output.mkdir(parents=True, exist_ok=True)
    _write_new(output / "validation-report.json", report_bytes)
    if (
        report["outcome"] != "validated"
        or report["validator"]["implementation_sha256"] is None
    ):
        return _fail("semantic correspondence was not validated")

    source = members[correspondence.SOURCE_MEMBER]
    problem = members[correspondence.SOLVER_INPUT_MEMBER]
    fingerprint = _sha256(
        _canonical(
            {
                "adapter_id": adapter.ADAPTER_ID,
                "cvc5_argv": list(adapter.FIXED_CVC5_ARGS),
                "source_sha256": _sha256(source),
                "solver_input_sha256": _sha256(problem),
                "validation_report_sha256": _sha256(report_bytes),
            }
        )
    )
    solved = _run_solver(os.path.abspath(args.cvc5), problem, fingerprint)
    if solved is None:
        return _fail("the solver produced no complete proof artifact")
    artifact, tool_version = solved
    evidence = _evidence(members, report_bytes, artifact, tool_version)
    if len(evidence) > MAX_EVIDENCE_BYTES:
        return _fail("Evidence exceeds its byte bound")

    (output / "correspondence").mkdir()
    for name, data in members.items():
        _write_new(output / "correspondence" / name, data)
    _export_artifact_capture(
        str(output / "capture"),
        adapter.ADAPTER_ID,
        fingerprint,
        0,
        source,
        evidence,
        artifact,
        True,
        True,
        False,
        solver_input=problem,
    )
    acceptance = output / "acceptance"
    acceptance.mkdir()
    _write_new(acceptance / "requirement.json", requirement)
    _write_new(acceptance / "evidence.json", evidence)
    code, descriptor = _accept(args.core, acceptance / "requirement.json", evidence)
    if descriptor is not None:
        _write_new(acceptance / "acceptance.json", descriptor)
    if not _accepted(code, descriptor, evidence):
        return _fail("Core did not accept the Evidence")
    return 0


if __name__ == "__main__":
    sys.exit(main())

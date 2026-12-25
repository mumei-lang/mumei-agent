"""Consumer-side composite gate for external proof evidence.

`python -m agent external-evidence-composite-gate` conjoins three lanes over one
consumer package: the semantic-correspondence validator rerun by the consumer,
the v2 external artifact recheck and Core `evidence accept` against the
consumer's own requirement. Every package byte is read once, and all three
lanes are cross-checked against those bytes. Anything short of all of them is
`not_established`.

`established` rests on the success of the pinned validation method, not on
solver success or proof artifact validity. It is not a Core check of a foreign
proof, a proof grade or acceptance authority.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat as stat_module
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agent import external_artifact_recheck as artifact_recheck
from agent import semantic_correspondence_recheck as correspondence
from agent.core_evidence import (
    CoreCheckFailed,
    _run_check,
)

POLICY_SCHEMA = "mumei.semantic-correspondence-composite-policy/v1"
REPORT_SCHEMA = "mumei.semantic-correspondence-composite-report/v1"
ACCEPTANCE_SCHEMA = "mumei.evidence-acceptance/v1"
REQUIREMENT_SCHEMA = "mumei.evidence-requirement/v1"
EDGE_CORRESPONDENCE = "validated_by_independent_structural_reencoding"
CORE_ROLE = "evidence_representation_acceptance_only"
CORE_TIMEOUT_MS = 30_000
DEFAULT_TIMEOUT_MS = 60_000
MAX_TIMEOUT_MS = 600_000
GATE_TIMEOUT_FAILURE = "gate_timeout"
MAX_DOCUMENT_BYTES = 65_536

REQUIRED_ASSUMPTIONS = frozenset(
    {"validator_implementation_and_runtime_remain_host_trusted_computing_base"}
)
REQUIRED_EXCLUSIONS = frozenset(
    {
        "no_parser_or_validator_correctness_proof",
        "no_full_mumei_language_semantics",
        "no_llvm_ir_object_machine_or_abi_correspondence",
        "no_producer_authenticity_or_freshness",
    }
)

CHECK_FAILURES = {
    "package_members_valid": "invalid_package_member",
    "correspondence_revalidated": "correspondence_not_validated",
    "validator_identity_pinned": "validator_identity_mismatch",
    "validation_report_reproduced": "validation_report_mismatch",
    "artifact_rechecked": "artifact_not_rechecked",
    "byte_chain_valid": "byte_chain_mismatch",
    "evidence_binding_valid": "evidence_binding_mismatch",
    "evidence_correspondence_valid": "evidence_correspondence_mismatch",
    "witnesses_valid": "witness_mismatch",
    "provenance_pinned": "provenance_mismatch",
    "acceptance_record_consistent": "acceptance_record_mismatch",
    "requirement_opts_into_validated": "requirement_not_opted_in",
    "core_accepted": "core_not_accepted",
}

CHECKS_NOT_PERFORMED = (
    "claim_truth",
    "producer_authenticity",
    "freshness",
    "proof_grade",
    "core_foreign_proof_check",
    "core_acceptance_authority",
    "cpc_calculus_soundness",
    "compiler_encoder_correctness_proof",
    "validator_implementation_correctness",
    "validator_runtime_library_pinning",
    "organizational_validator_independence",
    "organizational_checker_independence",
    "checker_runtime_library_pinning",
    "full_mumei_language_semantics",
    "llvm_ir_object_machine_semantics",
)

_PACKAGE_DIRECTORIES = {
    "correspondence": correspondence.MEMBER_BOUNDS,
    "capture": artifact_recheck.MEMBER_BOUNDS_V2,
    "acceptance": {
        "requirement.json": MAX_DOCUMENT_BYTES,
        "evidence.json": MAX_DOCUMENT_BYTES,
        "acceptance.json": MAX_DOCUMENT_BYTES,
    },
}
_REPORT_MEMBER = "validation-report.json"
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _document(data: bytes) -> dict:
    """A bounded duplicate-free JSON object, or an empty one."""
    try:
        value = artifact_recheck._json_loads_bounded(data, MAX_DOCUMENT_BYTES)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    return value if type(value) is dict else {}


def _object(value) -> dict:
    return value if type(value) is dict else {}


# Policy


def _load_policy(data: bytes) -> dict:
    policy = _document(data)
    constants = {
        "schema_version": POLICY_SCHEMA,
        "source_profile": correspondence.PROFILE,
        "validation_method": correspondence.VALIDATION_METHOD,
        "validation_report_schema": correspondence.REPORT_SCHEMA,
        "edge_correspondence": EDGE_CORRESPONDENCE,
    }
    objects = {
        "validator": ("id", "version", "implementation_sha256"),
        "witness_types": ("proof_artifact", "correspondence_report"),
        "adapter": ("id", "version", "protocol_version"),
        "tool": ("name", "version"),
    }
    if set(policy) != {*constants, *objects} or any(
        policy[key] != value for key, value in constants.items()
    ):
        raise ValueError("invalid composite consumer policy")
    for key, fields in objects.items():
        value = policy[key]
        if (
            type(value) is not dict
            or set(value) != set(fields)
            or any(type(item) is not str or not item for item in value.values())
        ):
            raise ValueError(f"invalid composite policy {key}")
    if _DIGEST_RE.fullmatch(policy["validator"]["implementation_sha256"]) is None:
        raise ValueError("invalid composite policy validator")
    if (
        policy["witness_types"]["correspondence_report"]
        != artifact_recheck.CORRESPONDENCE_WITNESS_TYPE
    ):
        raise ValueError("invalid composite policy witness_types")
    return policy


# Package


def _read_at(directory_fd: int, name: str, bound: int) -> bytes | None:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(name, flags, dir_fd=directory_fd)
    except OSError:
        return None
    try:
        if not stat_module.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(bound + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return data if len(data) <= bound else None


def _has_exactly(directory_fd: int, expected: set[str]) -> bool:
    names = set()
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            names.add(entry.name)
            if len(names) > len(expected):
                break
    return names == expected


def _load_package(package: Path) -> dict | None:
    """Every package member's bytes, or None unless the layout is exact."""
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        root = os.open(package, flags)
    except OSError:
        return None
    try:
        if not _has_exactly(root, {*_PACKAGE_DIRECTORIES, _REPORT_MEMBER}):
            return None
        members = {_REPORT_MEMBER: _read_at(root, _REPORT_MEMBER, MAX_DOCUMENT_BYTES)}
        for directory, bounds in _PACKAGE_DIRECTORIES.items():
            descriptor = os.open(directory, flags, dir_fd=root)
            try:
                if not _has_exactly(descriptor, set(bounds)):
                    return None
                for name, bound in bounds.items():
                    members[f"{directory}/{name}"] = _read_at(descriptor, name, bound)
            finally:
                os.close(descriptor)
    except OSError:
        return None
    finally:
        os.close(root)
    return None if None in members.values() else members


# Lanes


def _validate_timeout_ms(timeout_ms: int) -> int:
    if (
        isinstance(timeout_ms, bool)
        or not isinstance(timeout_ms, int)
        or not 1 <= timeout_ms <= MAX_TIMEOUT_MS
    ):
        raise ValueError(
            f"--timeout-ms must be an integer between 1 and {MAX_TIMEOUT_MS}"
        )
    return timeout_ms


def _remaining_ms(deadline: float) -> int:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0
    return max(1, int(remaining * 1000))


def _recheck_artifact(
    workspace: Path,
    members: dict,
    policy: Path,
    args: argparse.Namespace,
    *,
    timeout_cap_ms: int | None = None,
) -> tuple[dict, bool]:
    """Run the v2 artifact recheck over a private copy of the bytes held."""
    capture = workspace / "capture"
    capture.mkdir()
    for name in artifact_recheck.MEMBER_BOUNDS_V2:
        (capture / name).write_bytes(members[f"capture/{name}"])
    return artifact_recheck.run_external_artifact_recheck(
        argparse.Namespace(
            bundle=str(capture),
            policy=str(policy),
            checker=args.checker,
            checker_signature_root=args.checker_signature_root,
            output=None,
        ),
        timeout_cap_ms=timeout_cap_ms,
    )


def _core_accepts(
    core: str,
    requirement: Path,
    evidence: bytes,
    *,
    timeout_ms: int = CORE_TIMEOUT_MS,
) -> bool:
    try:
        stdout, code = _run_check(
            evidence,
            core,
            timeout_ms,
            None,
            argv_tail=(
                "accept",
                "--stdin",
                "--json",
                "--requirement",
                str(requirement),
            ),
            tolerate_stderr=True,
            max_stdout_bytes=MAX_DOCUMENT_BYTES,
        )
    except (CoreCheckFailed, OSError, subprocess.SubprocessError, ValueError):
        return False
    return code == 0 and _descriptor_accepts(_document(stdout), evidence)


def _descriptor_accepts(descriptor: dict, evidence: bytes) -> bool:
    return (
        descriptor.get("schema_version") == ACCEPTANCE_SCHEMA
        and descriptor.get("acceptance") == "evaluated"
        and descriptor.get("verdict") == "accepted"
        and _DIGEST_RE.fullmatch(str(descriptor.get("requirement_fingerprint")))
        is not None
        and descriptor.get("evidence_fingerprint") == _sha256(evidence)
    )


# Cross-checks


def _cross_check(
    members: dict, policy: dict, proof_witness_type: str, report: dict
) -> dict[str, bool]:
    """Bind the rerun validation report, the capture and the Evidence together."""
    source = members[f"correspondence/{correspondence.SOURCE_MEMBER}"]
    contract_bytes = members[f"correspondence/{correspondence.CONTRACT_MEMBER}"]
    problem = members[f"correspondence/{correspondence.SOLVER_INPUT_MEMBER}"]
    report_bytes = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
    contract = _document(contract_bytes)
    manifest = _document(members["capture/capture-manifest.json"])
    evidence_bytes = members["capture/evidence.json"]
    evidence = _document(evidence_bytes)
    provenance = _object(evidence.get("provenance"))
    notes = _object(evidence.get("correspondence"))
    edge = _object(evidence.get("edge_classification"))
    assumptions = evidence.get("assumptions")
    exclusions = evidence.get("exclusions")
    witnesses = evidence.get("external_witnesses")
    expected_witnesses = {
        proof_witness_type: _sha256(members["capture/artifact.bin"]),
        policy["witness_types"]["correspondence_report"]: _sha256(report_bytes),
    }
    observed_witnesses = [
        (item.get("witness_type"), item.get("statement_digest"))
        for item in (witnesses if type(witnesses) is list else [])
        if type(item) is dict
        and type(item.get("witness_type")) is str
        and type(item.get("statement_digest")) is str
    ]
    recorded = _document(members["acceptance/acceptance.json"])
    return {
        "validator_identity_pinned": policy["validator"]
        == {
            key: report["validator"][key]
            for key in ("id", "version", "implementation_sha256")
        },
        "validation_report_reproduced": members[_REPORT_MEMBER] == report_bytes,
        "byte_chain_valid": (
            members["capture/source.mm"] == source
            and members[f"capture/{artifact_recheck.SOLVER_INPUT_MEMBER}"] == problem
            and report["source_sha256"] == _sha256(source)
            and report["semantic_contract_sha256"] == _sha256(contract_bytes)
            and report["solver_input_sha256"] == _sha256(problem)
        ),
        "evidence_binding_valid": (
            type(contract.get("atom")) is str
            and type(contract.get("specification_sha256")) is str
            and type(contract.get("obligation_id")) is str
            and evidence.get("subject")
            == {
                "id": contract["atom"],
                "kind": "mumei_source",
                "sha256": _sha256(source),
            }
            and _object(evidence.get("specification")).get("sha256")
            == contract["specification_sha256"]
            and evidence.get("obligation_id") == contract["obligation_id"]
            and evidence.get("semantics")
            == {
                "profile": policy["source_profile"],
                "integer_model": "wrapping_i64",
                "target_triple": None,
            }
            and evidence.get("method") == "deductive_proof"
            and evidence.get("execution") == "completed"
            and evidence.get("result") == "established"
            and evidence.get("scope") == {"kind": "unbounded", "bounds": []}
        ),
        "evidence_correspondence_valid": (
            notes.get("relation") == "exact_model"
            and notes.get("status") == "validated"
            and edge.get("correspondence") == policy["edge_correspondence"]
            and type(assumptions) is list
            and all(item in assumptions for item in REQUIRED_ASSUMPTIONS)
            and type(exclusions) is list
            and all(item in exclusions for item in REQUIRED_EXCLUSIONS)
        ),
        "witnesses_valid": (
            type(witnesses) is list
            and len(witnesses) == len(observed_witnesses) == 2
            and dict(observed_witnesses) == expected_witnesses
        ),
        "provenance_pinned": (
            provenance.get("adapter") == policy["adapter"]
            and provenance.get("tool") == policy["tool"]
            and manifest.get("adapter_id") == policy["adapter"]["id"]
        ),
        "acceptance_record_consistent": (
            members["acceptance/evidence.json"] == evidence_bytes
            and _descriptor_accepts(recorded, evidence_bytes)
        ),
    }


# CLI


def _read_input(flag: str, path: str) -> bytes:
    if os.path.isabs(path) and "\x00" not in path:
        data, _oversized = artifact_recheck._read_member(Path(path), MAX_DOCUMENT_BYTES)
        if data is not None:
            return data
    raise ValueError(f"{flag} requires an absolute bounded regular file")


def _validate_paths(args: argparse.Namespace) -> None:
    for flag, path, predicate in (
        ("--package", args.package, os.path.isdir),
        ("--core", args.core, os.path.isfile),
        ("--checker", args.checker, os.path.isfile),
        ("--checker-signature-root", args.checker_signature_root, os.path.isdir),
    ):
        if (
            not os.path.isabs(path)
            or "\x00" in path
            or os.path.islink(path)
            or not predicate(path)
        ):
            raise ValueError(f"{flag} requires an absolute existing input path")
    package = os.path.realpath(args.package)
    for flag, path in (
        ("--policy", args.policy),
        ("--artifact-policy", args.artifact_policy),
        ("--requirement", args.requirement),
        ("--core", args.core),
        ("--checker", args.checker),
        ("--checker-signature-root", args.checker_signature_root),
    ):
        if "\x00" not in path and os.path.commonpath(
            (os.path.realpath(path), package)
        ) == package:
            raise ValueError(f"{flag} must not come from the producer package")
    if args.output is None:
        return
    if not os.path.isabs(args.output) or "\x00" in args.output:
        raise ValueError("--output requires an absolute path")
    if os.path.lexists(args.output):
        raise ValueError("--output must not already exist")
    output = os.path.realpath(args.output)
    for directory in (args.package, args.checker_signature_root):
        root = os.path.realpath(directory)
        if os.path.commonpath((output, root)) == root:
            raise ValueError("--output must be outside the input directories")


def run_composite_gate(args: argparse.Namespace) -> tuple[dict, bool]:
    """Return (report, established). Raises ValueError for invalid inputs."""
    _validate_paths(args)
    with tempfile.TemporaryDirectory(prefix="mumei-composite-") as temporary:
        return _evaluate(args, Path(os.path.realpath(temporary)))


def _evaluate(args: argparse.Namespace, workspace: Path) -> tuple[dict, bool]:
    timeout_ms = _validate_timeout_ms(getattr(args, "timeout_ms", DEFAULT_TIMEOUT_MS))
    deadline = time.monotonic() + timeout_ms / 1000.0
    policy_bytes = _read_input("--policy", args.policy)
    artifact_policy_bytes = _read_input("--artifact-policy", args.artifact_policy)
    requirement_bytes = _read_input("--requirement", args.requirement)
    policy = _load_policy(policy_bytes)
    held_artifact_policy = workspace / "artifact-policy.json"
    held_artifact_policy.write_bytes(artifact_policy_bytes)
    artifact_policy = artifact_recheck._load_policy(str(held_artifact_policy))
    if (
        artifact_policy["schema_version"] != artifact_recheck.POLICY_SCHEMA_V2
        or artifact_policy["witness_type"] != policy["witness_types"]["proof_artifact"]
    ):
        raise ValueError(
            "--artifact-policy must be v2 and name the composite proof witness type"
        )

    checks = dict.fromkeys(CHECK_FAILURES, False)
    digests = dict.fromkeys(
        ("source", "semantic_contract", "solver_input", "validation_report")
        + ("evidence", "artifact")
    )
    digests["composite_policy"] = _sha256(policy_bytes)
    digests["artifact_policy"] = _sha256(artifact_policy_bytes)
    digests["requirement"] = _sha256(requirement_bytes)
    artifact_failures: list[str] = []
    timed_out = False

    members = _load_package(Path(args.package))
    checks["package_members_valid"] = members is not None
    if members is not None:
        for key, name in (
            ("source", f"correspondence/{correspondence.SOURCE_MEMBER}"),
            ("semantic_contract", f"correspondence/{correspondence.CONTRACT_MEMBER}"),
            ("solver_input", f"correspondence/{correspondence.SOLVER_INPUT_MEMBER}"),
            ("validation_report", _REPORT_MEMBER),
            ("evidence", "capture/evidence.json"),
            ("artifact", "capture/artifact.bin"),
        ):
            digests[key] = _sha256(members[name])
        rem = _remaining_ms(deadline)
        if rem <= 0:
            timed_out = True
        else:
            report = correspondence.evaluate_members(
                {
                    name: members[f"correspondence/{name}"]
                    for name in correspondence.MEMBER_BOUNDS
                },
                True,
                timeout_ms=min(correspondence.DEFAULT_TIMEOUT_MS, rem),
            )
            checks["correspondence_revalidated"] = report["outcome"] == "validated"
            checks.update(
                _cross_check(members, policy, artifact_policy["witness_type"], report)
            )
        requirement = _document(requirement_bytes)
        checks["requirement_opts_into_validated"] = requirement.get(
            "schema_version"
        ) == REQUIREMENT_SCHEMA and requirement.get("correspondence_status") == [
            "validated"
        ]
        rem = _remaining_ms(deadline)
        if rem <= 0:
            timed_out = True
        else:
            recheck, rechecked = _recheck_artifact(
                workspace, members, held_artifact_policy, args, timeout_cap_ms=rem
            )
            checks["artifact_rechecked"] = rechecked
            artifact_failures = recheck["failure_reasons"]
        rem = _remaining_ms(deadline)
        if rem <= 0:
            timed_out = True
        else:
            consumer_requirement = workspace / "requirement.json"
            consumer_requirement.write_bytes(requirement_bytes)
            checks["core_accepted"] = _core_accepts(
                args.core,
                consumer_requirement,
                members["capture/evidence.json"],
                timeout_ms=min(CORE_TIMEOUT_MS, rem),
            )
        if _remaining_ms(deadline) <= 0:
            timed_out = True
        failures = [CHECK_FAILURES[name] for name, ok in checks.items() if not ok]
        if timed_out:
            failures.append(GATE_TIMEOUT_FAILURE)
    else:
        failures = [CHECK_FAILURES["package_members_valid"]]
        if _remaining_ms(deadline) <= 0:
            timed_out = True
            failures.append(GATE_TIMEOUT_FAILURE)

    established = not timed_out and all(checks.values())
    not_performed = list(CHECKS_NOT_PERFORMED)
    if not established:
        not_performed.insert(0, "semantic_correspondence")
    return {
        "schema_version": REPORT_SCHEMA,
        "outcome": "established" if established else "not_established",
        "semantic_correspondence": {
            "status": "validated_by_validation_method"
            if established
            else "not_established",
            "validation_method": policy["validation_method"],
        },
        "checks": checks,
        "failure_reasons": failures,
        "artifact_recheck_failure_reasons": artifact_failures,
        "digests": digests,
        "core_role": CORE_ROLE,
        "checks_not_performed": not_performed,
    }, established


def build_external_evidence_composite_gate_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser(prog="external-evidence-composite-gate")
    for flag, metavar, text in (
        ("--package", "DIR", "Consumer package directory (absolute path)."),
        ("--policy", "PATH", "Consumer composite policy JSON (absolute path)."),
        ("--artifact-policy", "PATH", "Consumer artifact policy v2 (absolute path)."),
        ("--requirement", "PATH", "Consumer Evidence requirement (absolute path)."),
        ("--core", "PATH", "Trusted mumei executable (absolute path)."),
        ("--checker", "PATH", "Pinned checker executable (absolute path)."),
        ("--checker-signature-root", "DIR", "Pinned checker signature root."),
    ):
        parser.add_argument(flag, required=True, metavar=metavar, help=text)
    parser.add_argument(
        "--output",
        metavar="PATH",
        help="Write the report to this new file instead of stdout.",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=DEFAULT_TIMEOUT_MS,
        help=(
            "Overall wall-clock time budget in milliseconds across all lanes "
            f"(1..{MAX_TIMEOUT_MS}, default {DEFAULT_TIMEOUT_MS})."
        ),
    )
    return parser


def main_external_evidence_composite_gate(
    args: argparse.Namespace | None = None,
) -> int:
    if args is None:
        args = build_external_evidence_composite_gate_parser().parse_args()
    try:
        report, established = run_composite_gate(args)
        document = json.dumps(report, indent=2, sort_keys=True) + "\n"
        if args.output is not None:
            with open(args.output, "x", encoding="utf-8") as handle:
                handle.write(document)
        else:
            sys.stdout.write(document)
    except (OSError, ValueError) as exc:
        message = exc.strerror if isinstance(exc, OSError) else exc
        print(f"external-evidence-composite-gate: {message}", file=sys.stderr)
        return 1
    return 0 if established else 1

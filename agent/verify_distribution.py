"""Thin native-first distribution verification orchestrator.

`python -m agent verify-distribution` composes the existing declared
consumer routes instead of reimplementing Core semantics:

* `native-recheck` for bundle identity plus fresh source/LLVM evidence
* `native-accept` for object/executable reproduction
* `native-observations-accept` only when runtime observation is explicitly
  enabled
* `verify-cert --strict` as an independent proof-certificate check when the
  bundle layout is one this orchestrator can honestly check

The output is a role map for consumer UX, not a deep acceptance fold. It
does not produce a unified verdict, proof grade, reusable Evidence, or a
new trust claim. Exit 0 requires every non-skipped role to be accepted;
exit 1 is an orchestration failure/non-completion signal;
per-role `inconclusive` values preserve the underlying routes' ambiguity
instead of treating every non-zero Core exit as proved semantic failure.

Runtime observation executes the distributed executable. It is therefore
off by default and must be enabled only for a source and bundle the caller
trusts. The runtime lane reuses `native-observations-accept` unchanged,
including its timeout and optional memory bound.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from itertools import islice
import sys
from pathlib import Path

from agent import native_accept, native_observations_accept, native_recheck
from agent.proofcert import semantic_evidence_generation_blocker
from agent.native_bundle import (
    FILE_MEMBERS,
    MAX_MEMBER_SEGMENTS,
    MAX_RECORD_BYTES,
    MAX_SOURCE_BYTES,
    RECORD_FILE,
    declared_members,
    member_bound_bytes,
)

REPORT_SCHEMA = "mumei.verify-distribution-report/v1"
PROOF_CERT = "proof-cert.json"
EXECUTABLE_MEMBER = FILE_MEMBERS["executable"]
MULTIFILE_BUNDLE_SCHEMAS = (
    "mumei.native-multifile-bundle/v1",
    "mumei.native-multifile-bundle/v2",
)
# Mirror of the Core source-member bound used only to bound exact-layout
# enumeration; Core remains authoritative for record admission.
MAX_BUNDLE_SOURCE_FILES = 64
MAX_EVIDENCE_PIN_BYTES = 64 * 1024
# A raw bundle can contain at most 1 record + 4 components + bounded source
# members. In the worst case each source member contributes its own file
# plus MAX_MEMBER_SEGMENTS - 1 parent directories below the shared
# sources/ root. The exact-layout scan therefore stays bounded without
# rejecting a layout the Core profile can produce.
MAX_LAYOUT_ENTRIES = 5 + 1 + MAX_BUNDLE_SOURCE_FILES * MAX_MEMBER_SEGMENTS
MAX_LAYOUT_DEPTH = MAX_MEMBER_SEGMENTS + 1  # plus the sources/ prefix

ROLE_STATUSES = frozenset(
    {"accepted", "skipped", "failed", "inconclusive", "unsupported"}
)

GLOBAL_CHECKS_NOT_PERFORMED = [
    "adapter_evidence",
    "abi_runtime_crt_loader_semantics",
    "clock_authenticity",
    "deep_acceptance_fold",
    "input_matrix_runtime_verification",
    "key_rotation",
    "producer_authenticity",
    "proof_grade_promotion",
    "revocation",
    "signature_verification",
    "unified_verdict",
]


def build_distribution_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser(prog="verify-distribution")
    parser.description = (
        "Verify a native-first distribution through the existing declared "
        "consumer routes and emit a role-separated JSON report. This is "
        "thin orchestration, not a deep acceptance fold. Exit 0 requires "
        "every non-skipped role to be accepted; unsupported or unclaimed "
        "non-completion exits 1, and explicit Core inconclusive exits 3. "
        "That exit code is an orchestration signal, not a unified verdict."
    )
    parser.add_argument(
        "--core", required=True, metavar="PATH",
        help="Declared Core executable (absolute path).",
    )
    parser.add_argument(
        "--bundle", required=True, metavar="DIR",
        help="Declared native-bundle directory (absolute path).",
    )
    parser.add_argument(
        "--source", required=True, metavar="PATH",
        help="Declared caller-supplied .mm source (absolute path).",
    )
    parser.add_argument(
        "--expected-build-id", required=True, metavar="SHA256",
        help="SHA-256 of native-bundle.json obtained through a separately trusted channel.",
    )
    parser.add_argument(
        "--evidence-pin", default=None, metavar="PATH",
        help=(
            "Optional mumei.evidence-pin/v1 file forwarded to Core verify-cert. "
            "The pin is a strict semantic-schema gate: a match never overrides "
            "integrity, freshness, verdict, toolchain, or runtime blocking checks."
        ),
    )
    parser.add_argument(
        "--enable-runtime-observations",
        action="store_true",
        help=(
            "Execute the distributed program once through the existing "
            "native-observations-accept route. Off by default; enable only "
            "when the declared source and bundle are trusted."
        ),
    )
    parser.add_argument(
        "--attempt-timeout", type=int, default=60_000, metavar="<MS>",
        help="Declared timeout in milliseconds for each reused attempt route.",
    )
    parser.add_argument(
        "--memory-bound-mb", type=int, default=None, metavar="<MB>",
        help=(
            "Optional declared POSIX RLIMIT_AS ceiling passed unchanged to "
            "each reused attempt route."
        ),
    )
    parser.add_argument(
        "--require-exact-bundle-layout",
        action="store_true",
        help=(
            "Require the raw native-bundle build layout: only declared "
            "members, regular non-symlink files, and an executable program. "
            "Off by default; packaging may add README/LICENSE/install files."
        ),
    )
    parser.add_argument(
        "--output", metavar="PATH",
        help="Write the role-separated report JSON here instead of stdout.",
    )
    return parser


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_build_id(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _display_member(member: str) -> str:
    return member.encode("unicode_escape").decode("ascii")


def _layout_directories(members: list[str]) -> set[str]:
    directories = set()
    for member in members:
        parts = member.split("/")
        for index in range(1, len(parts)):
            directories.add("/".join(parts[:index]))
    return directories


def _validate_exact_layout(bundle: Path, members: list[str]) -> None:
    """Validate raw bundle layout as input shape, not as evidence.

    This opt-in check is intentionally stricter than the consumer routes:
    packaged distributions may carry README/LICENSE/install files, while a
    raw `native-bundle build` directory should contain only the members its
    record declares. It does not authenticate those members; the reused Core
    routes remain authoritative for identity and semantic outcomes.
    """
    expected_files = set(members)
    expected_dirs = _layout_directories(members)
    entry_kinds = {}
    entries = 0
    stack = [(bundle, "")]
    while stack:
        directory, relative = stack.pop()
        try:
            with os.scandir(directory) as scan:
                children = sorted(
                    islice(scan, MAX_LAYOUT_ENTRIES + 1), key=lambda entry: entry.name
                )
        except OSError as exc:
            raise ValueError("cannot inspect bundle layout") from exc
        for child in children:
            entries += 1
            if entries > MAX_LAYOUT_ENTRIES:
                raise ValueError("bundle layout exceeds the exact-layout entry bound")
            member = child.name if not relative else f"{relative}/{child.name}"
            depth = member.count("/") + 1
            if depth > MAX_LAYOUT_DEPTH:
                raise ValueError("bundle layout exceeds the exact-layout depth bound")
            try:
                is_symlink = child.is_symlink()
                is_dir = child.is_dir(follow_symlinks=False)
                is_file = child.is_file(follow_symlinks=False)
            except OSError as exc:
                raise ValueError("cannot inspect bundle layout entry") from exc
            if is_symlink:
                entry_kinds[member] = "symlink"
                if member in expected_files or member in expected_dirs:
                    raise ValueError(
                        f"declared bundle path is a symlink: {_display_member(member)}"
                    )
                raise ValueError("bundle layout contains an undeclared symlink")
            if is_dir:
                entry_kinds[member] = "directory"
                if member not in expected_dirs:
                    raise ValueError("bundle layout contains an undeclared directory")
                stack.append((Path(child.path), member))
                continue
            if is_file:
                entry_kinds[member] = "file"
                if member not in expected_files:
                    raise ValueError("bundle layout contains an undeclared file")
                continue
            entry_kinds[member] = "other"
            if member in expected_files or member in expected_dirs:
                raise ValueError(
                    "declared bundle path is not a regular file: "
                    f"{_display_member(member)}"
                )
            raise ValueError("bundle layout contains an undeclared non-regular file")

    for member in sorted(expected_files):
        kind = entry_kinds.get(member)
        if kind is None:
            raise ValueError(
                f"declared bundle member is missing: {_display_member(member)}"
            )
        if kind != "file":
            raise ValueError(
                "declared bundle member is not a regular file: "
                f"{_display_member(member)}"
            )
    executable = bundle / EXECUTABLE_MEMBER
    if EXECUTABLE_MEMBER in expected_files and not os.access(executable, os.X_OK):
        raise ValueError(f"bundle executable member is not executable: {EXECUTABLE_MEMBER}")


def _check_common(args: argparse.Namespace) -> dict:
    if os.name != "posix":
        raise ValueError("verify-distribution requires a POSIX host")
    for flag, value in (
        ("--core", args.core),
        ("--bundle", args.bundle),
        ("--source", args.source),
    ):
        if not os.path.isabs(value) or "\x00" in value:
            raise ValueError(f"{flag} must be an absolute path")
    if not Path(args.core).is_file():
        raise ValueError("--core must be an executable file")
    if not os.access(args.core, os.X_OK):
        raise ValueError("--core must be an executable file")
    bundle = Path(args.bundle)
    if not bundle.is_dir():
        raise ValueError("--bundle must be a native-bundle directory")
    record_path = bundle / RECORD_FILE
    if not record_path.is_file():
        raise ValueError(f"--bundle does not contain {RECORD_FILE}")
    if record_path.stat().st_size > MAX_RECORD_BYTES:
        raise ValueError(f"{RECORD_FILE} exceeds the Core input bound")
    if not Path(args.source).is_file():
        raise ValueError("--source must be a readable file")
    if not _is_build_id(args.expected_build_id):
        raise ValueError("--expected-build-id must be a 64-character lowercase sha256")
    evidence_pin = getattr(args, "evidence_pin", None)
    if evidence_pin is not None:
        pin_path = Path(evidence_pin)
        if not os.path.isabs(evidence_pin) or "\x00" in evidence_pin:
            raise ValueError("--evidence-pin must be an absolute path")
        lexical_path = Path(os.path.abspath(evidence_pin))
        try:
            resolved_path = pin_path.resolve(strict=True)
        except OSError as exc:
            raise ValueError("--evidence-pin must be a regular, non-symlink file") from exc
        if (
            pin_path.is_symlink()
            or resolved_path != lexical_path
            or not pin_path.is_file()
        ):
            raise ValueError("--evidence-pin must be a regular, non-symlink file")
        if pin_path.stat().st_size > MAX_EVIDENCE_PIN_BYTES:
            raise ValueError("--evidence-pin exceeds the Core input bound")
        if args.output is not None:
            try:
                if Path(args.output).samefile(pin_path):
                    raise ValueError("--output may not overwrite a declared input")
            except FileNotFoundError:
                pass
    if not 1 <= args.attempt_timeout <= 300_000:
        raise ValueError("--attempt-timeout must be 1..300000 ms")
    if args.memory_bound_mb is not None and not 1 <= args.memory_bound_mb <= 1_048_576:
        raise ValueError("--memory-bound-mb must be 1..1048576")
    exact_layout = getattr(args, "require_exact_bundle_layout", False)
    if args.output is not None:
        output = Path(args.output)
        if exact_layout:
            resolved_output = output.resolve()
            resolved_bundle = bundle.resolve()
            if resolved_output == resolved_bundle or resolved_bundle in resolved_output.parents:
                raise ValueError(
                    "--output may not be inside --bundle when exact bundle layout is required"
                )
        for declared in (args.core, args.source, record_path):
            try:
                if output.samefile(declared):
                    raise ValueError("--output may not overwrite a declared input")
            except FileNotFoundError:
                pass
    try:
        record = json.loads(record_path.read_bytes())
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"cannot parse {RECORD_FILE}: {exc}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"{RECORD_FILE} is not a JSON object")
    # Validate the member grammar and require declared component members to
    # exist before dispatch. The reused routes perform the authoritative
    # per-route validation again; this check only prevents partial reports
    # for inputs no route can consume.
    members = declared_members(bundle)
    if exact_layout:
        _validate_exact_layout(bundle, members)
    for member in members:
        member_path = bundle / member
        display_member = _display_member(member) if exact_layout else member
        if not member_path.is_file():
            raise ValueError(f"declared bundle member is missing: {display_member}")
        bound = member_bound_bytes(member)
        if member_path.stat().st_size > bound:
            raise ValueError(
                "declared bundle member exceeds the Core input bound: "
                f"{display_member}"
            )
        if args.output is not None:
            try:
                if Path(args.output).samefile(member_path):
                    raise ValueError("--output may not overwrite a declared input")
            except FileNotFoundError:
                pass
    if Path(args.source).stat().st_size > MAX_SOURCE_BYTES:
        raise ValueError("--source exceeds the Core input bound")
    return record


def _orchestration_inputs(args: argparse.Namespace) -> dict:
    """Hash the complete input set shared across all orchestrated lanes."""
    bundle = Path(args.bundle)
    members = declared_members(bundle)
    return {
        "members": members,
        "member_sha256": {
            member: _sha256(bundle / member) for member in members
        },
        "core_sha256": _sha256(Path(args.core)),
        "source_sha256": _sha256(Path(args.source)),
        "expected_build_id": args.expected_build_id,
    }


def _suppress_accepted_for_input_drift(role: dict) -> None:
    if role.get("status") == "accepted":
        role["status"] = "inconclusive"
        role["reason"] = "inputs_changed"


def _route_args(args: argparse.Namespace) -> argparse.Namespace:
    return argparse.Namespace(
        core=args.core,
        bundle=args.bundle,
        source=args.source,
        expected_build_id=args.expected_build_id,
        attempt_timeout=args.attempt_timeout,
        memory_bound_mb=args.memory_bound_mb,
        output=None,
    )


def _project_route(report: dict, outcome_key: str, positive: str) -> dict:
    """Project a reused route report without upgrading ambiguous exits.

    Existing routes intentionally omit their outcome field for exit 1 and
    unknown exits because those exits conflate semantic mismatch with static
    or operational failure. That absence is projected to `inconclusive`
    with `unclaimed_exit_outcome`, never to deterministic `failed` evidence.
    """
    projected = {
        "checks_not_performed": report.get("checks_not_performed", []),
        "report_schema": report.get("schema_version"),
        "report": report,
    }
    if report.get("inputs_changed"):
        projected.update(status="inconclusive", reason="inputs_changed")
        return projected
    outcome = report.get(outcome_key)
    if outcome == positive:
        projected["status"] = "accepted"
    elif outcome == "inconclusive":
        projected.update(status="inconclusive", reason="core_inconclusive")
    else:
        exit_code = (report.get("normalized") or {}).get("exit_code")
        projected.update(status="inconclusive", reason="unclaimed_exit_outcome")
        if exit_code is not None:
            projected["exit_code"] = exit_code
    return projected


def _route_call(fn, args: argparse.Namespace, outcome_key: str, positive: str) -> dict:
    try:
        return _project_route(fn(args), outcome_key, positive)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return {
            "status": "failed",
            "reason": "route_input_or_operational_error",
            "error_type": type(exc).__name__,
            "checks_not_performed": [],
        }


def _file_request_sha256(
    core: Path,
    cert: Path,
    source: Path,
    evidence_pin: Path | None = None,
) -> str:
    request = {
        "schema_version": "mumei.verify-distribution-proof-certificate-request/v1",
        "core": _sha256(core),
        "certificate": {"path": str(cert), "sha256": _sha256(cert)},
        "source": {"path": str(source), "sha256": _sha256(source)},
    }
    if evidence_pin is not None:
        request["evidence_pin"] = {"path": str(evidence_pin), "sha256": _sha256(evidence_pin)}
    return hashlib.sha256(
        json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _run_proof_certificate(args: argparse.Namespace) -> dict:
    """Run `verify-cert --strict` as a small declared attempt.

    No existing public route wraps proof-certificate verification, so this
    lane uses the same AttemptSequence/input-drift pattern directly rather
    than pretending `verify-accept`'s source-Evidence route applies.
    """
    from agent.attempt_runner import dispatch_attempt
    from agent.verification_attempt import AttemptSequence, AttemptSequenceStore

    core = Path(args.core)
    cert = Path(args.bundle) / PROOF_CERT
    source = Path(args.source)
    evidence_pin = Path(args.evidence_pin) if getattr(args, "evidence_pin", None) else None
    fingerprint = _file_request_sha256(core, cert, source, evidence_pin)
    argv = [args.core, "verify-cert", "--strict", str(cert), args.source]
    if evidence_pin is not None:
        argv.extend(["--evidence-pin", str(evidence_pin)])
    argv = tuple(argv)
    sequence = AttemptSequence(fingerprint, args.attempt_timeout)
    store = AttemptSequenceStore()
    store.publish(sequence)
    current = store.current
    dispatch = dispatch_attempt(
        current.begin_attempt(), argv, memory_bound_mb=args.memory_bound_mb
    )
    try:
        inputs_changed = _file_request_sha256(core, cert, source, evidence_pin) != fingerprint
    except OSError:
        inputs_changed = True
    record = dispatch.run.record
    exit_code = None
    if record.state == "exited" and record.events:
        exit_code = record.events[-1].exit_code
    if exit_code == 0 and not inputs_changed:
        updated = dispatch.sequence.select_result(dispatch.captured_output())
    else:
        updated = dispatch.sequence
    published = store.compare_and_set(current, updated)
    report = {
        "sequence": published.to_dict(),
        "normalized": dispatch.run.normalized().to_dict(),
    }
    result = {
        "checks_not_performed": [
            "historical_execution",
            "producer_authenticity",
            "proof_certificate_native_artifact_correspondence",
        ],
        "report": report,
    }
    if inputs_changed:
        result.update(status="inconclusive", reason="inputs_changed")
    elif exit_code == 0:
        result["status"] = "accepted"
    else:
        result.update(status="inconclusive", reason="unclaimed_exit_outcome")
        if exit_code is not None:
            result["exit_code"] = exit_code
    return result


def _proof_certificate_role(args: argparse.Namespace, record: dict) -> dict:
    cert = Path(args.bundle) / PROOF_CERT
    if (
        record.get("schema") in MULTIFILE_BUNDLE_SCHEMAS
        or record.get("sources")
    ):
        return {
            "status": "unsupported",
            "reason": "multifile_certificate_source_binding_not_declared",
            "checks_not_performed": ["proof_certificate_independent_recheck"],
        }
    if not cert.is_file():
        return {
            "status": "failed",
            "reason": "missing_proof_certificate",
            "checks_not_performed": ["proof_certificate_independent_recheck"],
        }
    try:
        payload = json.loads(cert.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "status": "failed",
            "reason": "proof_certificate_input_or_operational_error",
            "error_type": type(exc).__name__,
            "checks_not_performed": ["proof_certificate_independent_recheck"],
        }
    blocker = semantic_evidence_generation_blocker(
        payload,
        consumer="verify-distribution proof-certificate independent recheck",
    )
    if blocker is not None:
        return {
            "status": "unsupported",
            "reason": blocker["error_code"],
            "detail": blocker["detail"],
            "evidence_generation_state": blocker["evidence_generation_state"],
            "checks_not_performed": ["proof_certificate_independent_recheck"],
        }
    try:
        return _run_proof_certificate(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return {
            "status": "failed",
            "reason": "proof_certificate_input_or_operational_error",
            "error_type": type(exc).__name__,
            "checks_not_performed": ["proof_certificate_independent_recheck"],
        }


def run_distribution(args: argparse.Namespace) -> dict:
    record = _check_common(args)
    initial_inputs = _orchestration_inputs(args)
    route_args = _route_args(args)
    roles = {
        "proof_certificate": _proof_certificate_role(args, record),
        "native_source_llvm": _route_call(
            native_recheck.run_recheck, route_args, "recheck", "equivalent"
        ),
        "artifact_reproduction": _route_call(
            native_accept.run_accept, route_args, "acceptance", "accepted"
        ),
    }
    if not args.enable_runtime_observations:
        roles["runtime_observation"] = {
            "status": "skipped",
            "reason": "runtime_observations_not_enabled",
            "checks_not_performed": [
                "os_exit_status_observation",
                "os_stdout_observation",
                "os_stderr_observation",
            ],
        }
    else:
        roles["runtime_observation"] = _route_call(
            native_observations_accept.run_observations_accept,
            route_args,
            "acceptance",
            "accepted",
        )

    try:
        final_inputs = _orchestration_inputs(args)
        inputs_changed = final_inputs != initial_inputs
    except (OSError, ValueError):
        inputs_changed = True
    if inputs_changed:
        for role in roles.values():
            _suppress_accepted_for_input_drift(role)

    report = {
        "schema_version": REPORT_SCHEMA,
        "scope": "native_first_distribution_role_orchestration",
        "inputs": {
            "core_sha256": initial_inputs["core_sha256"],
            "bundle_record_sha256": initial_inputs["member_sha256"][RECORD_FILE],
            "source_sha256": initial_inputs["source_sha256"],
            "expected_build_id": args.expected_build_id,
        },
        "runtime_execution": "opt_in_only_for_trusted_source_and_bundle",
        "roles": roles,
        "checks_not_performed": GLOBAL_CHECKS_NOT_PERFORMED,
    }
    if inputs_changed:
        report["inputs_changed"] = True
    return report


def distribution_exit_code(report: dict) -> int:
    roles = report["roles"].values()
    if any(role["status"] in {"failed", "unsupported"} for role in roles):
        return 1
    if any(
        role["status"] == "inconclusive"
        and role.get("reason") != "core_inconclusive"
        for role in roles
    ):
        return 1
    if any(role["status"] == "inconclusive" for role in roles):
        return 3
    return 0


def main_distribution(args: argparse.Namespace | None = None) -> int:
    if args is None:
        args = build_distribution_parser().parse_args()
    try:
        report = run_distribution(args)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        print(f"verify-distribution: {exc}", file=sys.stderr)
        return 1
    document = json.dumps(report, indent=2, sort_keys=True) + "\n"
    try:
        if args.output is not None:
            Path(args.output).write_text(document, encoding="utf-8")
        else:
            sys.stdout.write(document)
    except OSError as exc:
        print(f"verify-distribution: cannot write report: {exc}", file=sys.stderr)
        return 1
    return distribution_exit_code(report)

"""C11 declared attempt scheduling: bounded retry/fallback over planned routes.

`run_attempt_schedule` composes the declared boundaries without adding any
new authority: it plans through `AdapterRegistry.plan`, prepares a
`PreparedSourceRequest`, reserves and dispatches one attempt through
`dispatch_attempt`, and on a non-success terminal outcome re-plans through
`registry.replan` — the same runtime-fallback path a host would drive by
hand — bounded by a declared `max_attempts`.

The scheduler only records what it dispatched and observed: it does not
authorize adapters, prove tool health, normalize outputs or accept
Evidence, and `success` is a host-declared exit-code mapping, not a
verification verdict. A host-initiated `cancel_event` ends the schedule
instead of falling back — cancellation is a stop decision, not a failure
the policy may route around.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass, field

from agent.attempt_runner import (
    ARTIFACT_TRANSPORT_FD_APPEND_ARGV,
    MAX_ARTIFACT_CAPTURE_BYTES,
    AttemptRunner,
    dispatch_attempt,
    filesystem_read_isolation_enforceable,
    filesystem_write_isolation_enforceable,
    memory_bound_enforceable,
    minimal_environment,
    network_isolation_enforceable,
    process_spawn_isolation_enforceable,
)
from agent.core_evidence import (
    MAX_ACCEPTANCE_DESCRIPTOR_BYTES,
    evaluate_evidence_check,
    record_evidence_acceptance,
    record_evidence_acceptance_list,
    record_evidence_check,
)
from agent.verification_attempt import (
    AttemptEvidenceCheck,
    AttemptSequence,
)
from agent.verification_planner import (
    MAX_SOURCE_BYTES,
    VERDICT_OUTCOMES,
    AdapterRegistry,
    PlannerPolicy,
    PreparedSourceRequest,
    RouteRequirements,
    RuntimeObservation,
    VerificationPlan,
)

MAX_SCHEDULE_ATTEMPTS = 8
SCHEDULE_SCHEMA_VERSION = "mumei.attempt-schedule/v1"
SCHEDULE_OUTCOMES = frozenset(
    {"selected", "exhausted", "not_schedulable", "fallback_denied", "cancelled"}
)
NOT_DISPATCHED = "not_dispatched"

# A declared negative self-report can withhold, never grant, selection.
_NON_SUCCESS_REPORTS = frozenset({"failed", "inconclusive"})

_MAX_LABEL = 128


def _adapter_environment(plan: VerificationPlan) -> dict[str, str] | None:
    required = plan.selected.required_permissions
    allowed = plan.policy.allowed_permissions
    if (
        required is not None
        and "environment.read" in required
        and allowed is not None
        and "environment.read" in allowed
    ):
        return None
    return minimal_environment()


def _executable_matches_pin(path: str, digest: str) -> bool:
    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    descriptor = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
        hasher = hashlib.sha256()
        with os.fdopen(descriptor, "rb") as executable:
            descriptor = None
            while chunk := executable.read(1024 * 1024):
                hasher.update(chunk)
    except (OSError, ValueError):
        return False
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
    return hasher.hexdigest() == digest


def _network_isolated(plan: VerificationPlan) -> bool:
    required = plan.selected.required_permissions
    allowed = plan.policy.allowed_permissions
    return not (
        required is not None
        and "network.connect" in required
        and allowed is not None
        and "network.connect" in allowed
    )


def _filesystem_write_isolated(plan: VerificationPlan) -> bool:
    required = plan.selected.required_permissions
    allowed = plan.policy.allowed_permissions
    return not (
        required is not None
        and "filesystem.write" in required
        and allowed is not None
        and "filesystem.write" in allowed
    )


def _process_spawn_isolated(plan: VerificationPlan) -> bool:
    required = plan.selected.required_permissions
    allowed = plan.policy.allowed_permissions
    return not (
        required is not None
        and "process.spawn" in required
        and allowed is not None
        and "process.spawn" in allowed
    )


def _filesystem_read_isolated(plan: VerificationPlan) -> bool:
    required = plan.selected.required_permissions
    allowed = plan.policy.allowed_permissions
    return not (
        required is not None
        and "filesystem.read" in required
        and allowed is not None
        and "filesystem.read" in allowed
    )


def _label(value: str) -> None:
    if (
        type(value) is not str
        or not value
        or len(value) > _MAX_LABEL
        or not value.strip()
        or value != value.strip()
    ):
        raise ValueError("invalid schedule label")


def _plan_fingerprint(plan: VerificationPlan) -> str:
    return hashlib.sha256(
        json.dumps(plan.to_dict(), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class DispatchEnforcement:
    environment: str
    network: str
    filesystem_write: str
    filesystem_read: str
    process_spawn: str
    memory_bound_mb: int | None

    def __post_init__(self) -> None:
        if (
            type(self.environment) is not str
            or self.environment not in {"inherited", "minimal"}
            or type(self.network) is not str
            or self.network not in {"permitted", "isolated", "unenforced"}
            or type(self.filesystem_write) is not str
            or self.filesystem_write not in {
                "permitted",
                "isolated",
                "unenforced",
            }
            or type(self.filesystem_read) is not str
            or self.filesystem_read not in {
                "permitted",
                "isolated",
                "unenforced",
            }
            or type(self.process_spawn) is not str
            or self.process_spawn not in {"permitted", "isolated", "unenforced"}
            or (
                self.memory_bound_mb is not None
                and (
                    type(self.memory_bound_mb) is not int
                    or self.memory_bound_mb < 1
                )
            )
        ):
            raise ValueError("invalid dispatch enforcement")

    def to_dict(self) -> dict:
        return {
            "environment": self.environment,
            "network": self.network,
            "filesystem_write": self.filesystem_write,
            "filesystem_read": self.filesystem_read,
            "process_spawn": self.process_spawn,
            "memory_bound_mb": self.memory_bound_mb,
        }


@dataclass(frozen=True)
class _DispatchConfiguration:
    isolate_network: bool
    isolate_filesystem_write: bool
    isolate_filesystem_read: bool
    isolate_process_spawn: bool
    enforcement: DispatchEnforcement

    @property
    def fully_enforced(self) -> bool:
        return (
            self.enforcement.memory_bound_mb is not None
            and memory_bound_enforceable()
            and all(
                value != "unenforced"
                for value in (
                    self.enforcement.network,
                    self.enforcement.filesystem_write,
                    self.enforcement.filesystem_read,
                    self.enforcement.process_spawn,
                )
            )
        )


def _dispatch_configuration(
    plan: VerificationPlan,
    memory_bound_mb: int | None,
    environment_arg: dict[str, str] | None,
) -> _DispatchConfiguration:
    memory_arg = (
        memory_bound_mb
        if memory_bound_mb is not None
        else (
            plan.selected.memory_mb
            if memory_bound_enforceable()
            else None
        )
    )
    network_isolation_required = _network_isolated(plan)
    isolate_network = (
        network_isolation_required and network_isolation_enforceable()
    )
    filesystem_write_isolation_required = _filesystem_write_isolated(plan)
    isolate_filesystem_write = (
        filesystem_write_isolation_required
        and filesystem_write_isolation_enforceable()
    )
    filesystem_read_isolation_required = _filesystem_read_isolated(plan)
    isolate_filesystem_read = (
        filesystem_read_isolation_required
        and filesystem_read_isolation_enforceable()
    )
    process_spawn_isolation_required = _process_spawn_isolated(plan)
    isolate_process_spawn = (
        process_spawn_isolation_required
        and process_spawn_isolation_enforceable()
    )
    enforcement = DispatchEnforcement(
        environment="inherited" if environment_arg is None else "minimal",
        network=(
            "permitted"
            if not network_isolation_required
            else "isolated"
            if isolate_network
            else "unenforced"
        ),
        filesystem_write=(
            "permitted"
            if not filesystem_write_isolation_required
            else "isolated"
            if isolate_filesystem_write
            else "unenforced"
        ),
        filesystem_read=(
            "permitted"
            if not filesystem_read_isolation_required
            else "isolated"
            if isolate_filesystem_read
            else "unenforced"
        ),
        process_spawn=(
            "permitted"
            if not process_spawn_isolation_required
            else "isolated"
            if isolate_process_spawn
            else "unenforced"
        ),
        memory_bound_mb=memory_arg,
    )
    return _DispatchConfiguration(
        isolate_network,
        isolate_filesystem_write,
        isolate_filesystem_read,
        isolate_process_spawn,
        enforcement,
    )


@dataclass(frozen=True)
class ScheduledAttemptEntry:
    """One scheduled round: which adapter was tried and what terminal state
    the attempt reached — `not_dispatched` when the host declared no argv
    for the selected adapter, never a fabricated run."""

    ordinal: int
    adapter_id: str
    plan_fingerprint: str
    request_fingerprint: str | None
    terminal_state: str
    exit_code: int | None
    reported_outcome: str | None = None
    enforcement: DispatchEnforcement | None = None

    def __post_init__(self) -> None:
        if type(self.ordinal) is not int or not 1 <= self.ordinal <= MAX_SCHEDULE_ATTEMPTS:
            raise ValueError("invalid schedule entry ordinal")
        _label(self.adapter_id)
        if (
            type(self.plan_fingerprint) is not str
            or len(self.plan_fingerprint) != 64
            or self.plan_fingerprint != self.plan_fingerprint.lower()
        ):
            raise ValueError("invalid schedule entry plan fingerprint")
        if self.request_fingerprint is not None and (
            type(self.request_fingerprint) is not str
            or len(self.request_fingerprint) != 64
            or self.request_fingerprint != self.request_fingerprint.lower()
        ):
            raise ValueError("invalid schedule entry request fingerprint")
        if self.terminal_state not in {
            "exited",
            "failed",
            "timed_out",
            "cancelled",
            NOT_DISPATCHED,
        }:
            raise ValueError("invalid schedule entry terminal state")
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise ValueError("invalid schedule entry exit code")
        if self.reported_outcome is not None and (
            type(self.reported_outcome) is not str
            or self.reported_outcome not in VERDICT_OUTCOMES
        ):
            raise ValueError("invalid schedule entry reported outcome")
        if self.enforcement is not None and not isinstance(
            self.enforcement, DispatchEnforcement
        ):
            raise ValueError("invalid schedule entry enforcement")
        if self.terminal_state == NOT_DISPATCHED and self.enforcement is not None:
            raise ValueError("not-dispatched schedule entry has enforcement")

    def to_dict(self) -> dict:
        return {
            "ordinal": self.ordinal,
            "adapter_id": self.adapter_id,
            "plan_fingerprint": self.plan_fingerprint,
            "request_fingerprint": self.request_fingerprint,
            "terminal_state": self.terminal_state,
            "exit_code": self.exit_code,
            "reported_outcome": self.reported_outcome,
            "enforcement": (
                self.enforcement.to_dict()
                if self.enforcement is not None
                else None
            ),
        }


@dataclass(frozen=True)
class AttemptScheduleResult:
    """A bounded schedule record: the tried entries, the resulting plans and
    reconciled sequences, and the host-meaning outcome — `selected` only
    names which adapter produced a declared-success exit without a
    `failed`/`inconclusive` self-report, never an Evidence acceptance."""

    entries: tuple[ScheduledAttemptEntry, ...]
    plans: tuple[VerificationPlan, ...]
    sequences: tuple[AttemptSequence, ...]
    selected_adapter_id: str | None
    outcome: str
    fallback_permitted: bool
    max_attempts: int
    evidence_check: AttemptEvidenceCheck | None = None
    evidence_acceptance: dict | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.entries, tuple) or not all(
            isinstance(entry, ScheduledAttemptEntry) for entry in self.entries
        ):
            raise ValueError("invalid schedule entries")
        if not isinstance(self.plans, tuple) or not all(
            isinstance(plan, VerificationPlan) for plan in self.plans
        ):
            raise ValueError("invalid schedule plans")
        if not isinstance(self.sequences, tuple) or not all(
            isinstance(sequence, AttemptSequence) for sequence in self.sequences
        ):
            raise ValueError("invalid schedule sequences")
        if self.selected_adapter_id is not None:
            _label(self.selected_adapter_id)
        if self.outcome not in SCHEDULE_OUTCOMES:
            raise ValueError("invalid schedule outcome")
        if self.outcome == "selected" and self.selected_adapter_id is None:
            raise ValueError("a selected schedule must name its adapter")
        if type(self.fallback_permitted) is not bool:
            raise ValueError("invalid schedule fallback declaration")
        if (
            type(self.max_attempts) is not int
            or not 1 <= self.max_attempts <= MAX_SCHEDULE_ATTEMPTS
        ):
            raise ValueError("invalid schedule attempt bound")
        if len(self.entries) > self.max_attempts:
            raise ValueError("schedule entries exceed the declared bound")
        if self.evidence_check is not None and (
            type(self.evidence_check) is not AttemptEvidenceCheck
            or self.outcome != "selected"
        ):
            raise ValueError("invalid schedule evidence check record")
        if self.evidence_acceptance is not None and (
            type(self.evidence_acceptance) is not dict
            or self.evidence_acceptance.get("schema_version")
            != "mumei.evidence-check-acceptance/v1"
        ):
            raise ValueError("invalid schedule evidence acceptance")
        if self.evidence_check is None and self.evidence_acceptance is not None:
            raise ValueError("schedule acceptance requires a check record")

    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEDULE_SCHEMA_VERSION,
            "outcome": self.outcome,
            "selected_adapter_id": self.selected_adapter_id,
            "fallback_permitted": self.fallback_permitted,
            "max_attempts": self.max_attempts,
            "attempts": [entry.to_dict() for entry in self.entries],
            "evidence_check": (
                self.evidence_check.to_dict()
                if self.evidence_check is not None
                else None
            ),
            "evidence_acceptance": self.evidence_acceptance,
        }


_MAX_REQUIREMENT_LIST_BYTES = 65_536
_EXPORT_FILENAMES = ("requirement-list.json", "evidence.json", "acceptance.json")
_CAPTURE_EXPORT_FILENAMES = frozenset(
    {"capture-manifest.json", "source.mm", "evidence.json", "artifact.bin"}
)
_CAPTURE_MANIFEST_SCHEMA = "mumei.artifact-capture/v1"
_CAPTURE_MANIFEST_SCHEMA_V2 = "mumei.artifact-capture/v2"
_MAX_CAPTURE_SOLVER_INPUT_BYTES = 65_536
_MAX_CAPTURE_MANIFEST_BYTES = 65_536
_MAX_CAPTURE_EVIDENCE_BYTES = 65_536


_ACCEPTANCE_DESCRIPTOR_SCHEMAS = frozenset(
    {
        "mumei.evidence-acceptance/v1",
        "mumei.evidence-requirement-list-acceptance/v1",
    }
)


def _is_prior_export(export_dir: str) -> bool:
    """The reserved names hold a complete triple this feature wrote."""
    try:
        acceptance_path = os.path.join(export_dir, "acceptance.json")
        if not os.path.isfile(acceptance_path):
            # A FIFO or device under a reserved name would block the
            # read below forever; it is not a prior export.
            return False
        if (
            os.path.getsize(acceptance_path)
            > MAX_ACCEPTANCE_DESCRIPTOR_BYTES
        ):
            return False
        with open(acceptance_path, "rb") as handle:
            acceptance = json.loads(handle.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return (
        type(acceptance) is dict
        and acceptance.get("schema_version") in _ACCEPTANCE_DESCRIPTOR_SCHEMAS
    )


def _clear_export_dir(export_dir: str) -> None:
    """Drop a triple left by an earlier run before dispatching.

    A run that declares export but produces no descriptor — a failed
    or cancelled check — must not leave last run's accepted set in
    place for automation to pick up as this run's result. Files this
    feature did not write are never removed: a directory holding
    anything but a complete, recognizable earlier export under the
    reserved names is a declaration error, not something to clean up."""
    present = [
        name
        for name in _EXPORT_FILENAMES
        if os.path.lexists(os.path.join(export_dir, name))
    ]
    if not present:
        return
    for name in present:
        if os.path.islink(os.path.join(export_dir, name)):
            raise ValueError("promotable export refuses to touch a link")
    if len(present) != len(_EXPORT_FILENAMES) or not _is_prior_export(
        export_dir
    ):
        raise ValueError(
            "--export-evidence-acceptance directory holds files this "
            "command did not write"
        )
    for name in _EXPORT_FILENAMES:
        os.unlink(os.path.join(export_dir, name))


def _sha256_hex(value) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and value == value.lower()
        and all(c in "0123456789abcdef" for c in value)
    )


def _duplicate_free_object(pairs):
    keys = [key for key, _value in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate object key")
    return dict(pairs)


def _is_prior_capture_export(capture_dir: str) -> bool:
    """The fixed capture names hold a complete bundle this feature wrote."""
    try:
        manifest_path = os.path.join(capture_dir, "capture-manifest.json")
        if not os.path.isfile(manifest_path):
            return False
        if os.path.getsize(manifest_path) > _MAX_CAPTURE_MANIFEST_BYTES:
            return False
        with open(manifest_path, "rb") as handle:
            manifest = json.loads(
                handle.read().decode("utf-8"),
                object_pairs_hook=_duplicate_free_object,
            )
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return False
    if type(manifest) is not dict or set(manifest) != {
        "schema_version",
        "adapter_id",
        "request_fingerprint",
        "terminal_state",
        "exit_code",
        "transport",
        "source",
        "stdout",
        "artifact",
    }:
        return False
    if (
        manifest["schema_version"] != _CAPTURE_MANIFEST_SCHEMA
        or manifest["transport"] != ARTIFACT_TRANSPORT_FD_APPEND_ARGV
        or manifest["terminal_state"] != "exited"
        or type(manifest["exit_code"]) is not int
    ):
        return False
    try:
        _label(manifest["adapter_id"])
    except ValueError:
        return False
    if not _sha256_hex(manifest["request_fingerprint"]):
        return False
    member_shapes = {
        "source": (
            {"sha256", "size_bytes"},
            MAX_SOURCE_BYTES,
            frozenset(),
        ),
        "stdout": (
            {"sha256", "size_bytes", "complete"},
            _MAX_CAPTURE_EVIDENCE_BYTES,
            frozenset({"complete"}),
        ),
        "artifact": (
            {"sha256", "size_bytes", "complete", "oversized"},
            MAX_ARTIFACT_CAPTURE_BYTES,
            frozenset({"complete", "oversized"}),
        ),
    }
    for key, (fields, maximum, boolean_fields) in member_shapes.items():
        member = manifest[key]
        if type(member) is not dict or set(member) != fields:
            return False
        if not _sha256_hex(member["sha256"]):
            return False
        minimum = 1 if key == "source" else 0
        if (
            type(member["size_bytes"]) is not int
            or not minimum <= member["size_bytes"] <= maximum
        ):
            return False
        if any(type(member[name]) is not bool for name in boolean_fields):
            return False
    artifact = manifest["artifact"]
    return not (artifact["oversized"] and artifact["complete"])


def _clear_capture_export_dir(capture_dir: str) -> None:
    """Drop one recognizable prior capture bundle before dispatching.

    The directory shape is exact: fixed regular-file names only, no links,
    no foreign entries. Anything else is a declaration error rather than
    something capture export may delete. This keeps a failed run from
    silently inheriting a stale successful bundle.
    """
    try:
        entries = list(os.scandir(capture_dir))
    except FileNotFoundError:
        return
    if not entries:
        return
    names = {entry.name for entry in entries}
    if names != _CAPTURE_EXPORT_FILENAMES:
        raise ValueError(
            "--export-artifact-capture directory holds files this command did not write"
        )
    member_size_bounds = {
        "capture-manifest.json": (0, _MAX_CAPTURE_MANIFEST_BYTES),
        "source.mm": (1, MAX_SOURCE_BYTES),
        "evidence.json": (0, _MAX_CAPTURE_EVIDENCE_BYTES),
        "artifact.bin": (0, MAX_ARTIFACT_CAPTURE_BYTES),
    }
    for entry in entries:
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            raise ValueError(
                "--export-artifact-capture directory holds a non-regular member"
            )
        minimum, maximum = member_size_bounds[entry.name]
        size = entry.stat(follow_symlinks=False).st_size
        if not minimum <= size <= maximum:
            raise ValueError(
                "--export-artifact-capture directory holds files this command did not write"
            )
    if not _is_prior_capture_export(capture_dir):
        raise ValueError(
            "--export-artifact-capture directory holds files this command did not write"
        )
    for name in _CAPTURE_EXPORT_FILENAMES:
        os.unlink(os.path.join(capture_dir, name))


def _write_capture_member(capture_dir: str, name: str, payload: bytes) -> None:
    path = os.path.join(capture_dir, name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(payload)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _export_artifact_capture(
    capture_dir: str,
    adapter_id: str,
    request_fingerprint: str,
    exit_code: int,
    source: bytes,
    stdout: bytes,
    artifact: bytes,
    stdout_complete: bool,
    artifact_complete: bool,
    artifact_oversized: bool,
    solver_input: bytes | None = None,
) -> None:
    """Write the selected attempt's byte-bound capture bundle.

    Export records exact bytes and digests only. It is not validation,
    Evidence acceptance, artifact correctness or proof authority.
    """
    if (
        type(capture_dir) is not str
        or not os.path.isabs(capture_dir)
        or "\x00" in capture_dir
    ):
        raise ValueError("artifact capture export requires an absolute directory")
    _label(adapter_id)
    if not _sha256_hex(request_fingerprint):
        raise ValueError("invalid capture request fingerprint")
    if type(exit_code) is not int:
        raise ValueError("invalid capture exit code")
    if type(source) is not bytes or not 0 < len(source) <= MAX_SOURCE_BYTES:
        raise ValueError("captured source exceeds the member bound")
    if type(stdout) is not bytes or len(stdout) > _MAX_CAPTURE_EVIDENCE_BYTES:
        raise ValueError("captured stdout exceeds the evidence member bound")
    if type(artifact) is not bytes or len(artifact) > MAX_ARTIFACT_CAPTURE_BYTES:
        raise ValueError("captured artifact exceeds the transport bound")
    if type(stdout_complete) is not bool or type(artifact_complete) is not bool:
        raise ValueError("invalid capture completeness declaration")
    if type(artifact_oversized) is not bool:
        raise ValueError("invalid capture oversize declaration")
    if artifact_oversized and artifact_complete:
        raise ValueError("an oversized artifact cannot be complete")
    if solver_input is not None and (
        type(solver_input) is not bytes
        or not 0 < len(solver_input) <= _MAX_CAPTURE_SOLVER_INPUT_BYTES
    ):
        raise ValueError("captured solver input exceeds the member bound")
    manifest = {
        "schema_version": _CAPTURE_MANIFEST_SCHEMA,
        "adapter_id": adapter_id,
        "request_fingerprint": request_fingerprint,
        "terminal_state": "exited",
        "exit_code": exit_code,
        "transport": ARTIFACT_TRANSPORT_FD_APPEND_ARGV,
        "source": {
            "sha256": hashlib.sha256(source).hexdigest(),
            "size_bytes": len(source),
        },
        "stdout": {
            "sha256": hashlib.sha256(stdout).hexdigest(),
            "size_bytes": len(stdout),
            "complete": stdout_complete,
        },
        "artifact": {
            "sha256": hashlib.sha256(artifact).hexdigest(),
            "size_bytes": len(artifact),
            "complete": artifact_complete,
            "oversized": artifact_oversized,
        },
    }
    solver_members = ()
    if solver_input is not None:
        manifest["schema_version"] = _CAPTURE_MANIFEST_SCHEMA_V2
        manifest["solver_input"] = {
            "sha256": hashlib.sha256(solver_input).hexdigest(),
            "size_bytes": len(solver_input),
        }
        solver_members = (("solver-input.smt2", solver_input),)
    manifest_bytes = (
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    if len(manifest_bytes) > _MAX_CAPTURE_MANIFEST_BYTES:
        raise ValueError("capture manifest exceeds the member bound")
    os.makedirs(capture_dir, exist_ok=True)
    for name, payload in (
        ("capture-manifest.json", manifest_bytes),
        ("source.mm", source),
        ("evidence.json", stdout),
        ("artifact.bin", artifact),
        *solver_members,
    ):
        _write_capture_member(capture_dir, name, payload)


def _export_promotable(
    export_dir: str,
    requirement_list_path: str,
    evidence_bytes: bytes,
    descriptor: dict,
    descriptor_bytes: bytes,
) -> None:
    """Write the promotable gate triple the schedule verdict answers.

    With ``--export-evidence-acceptance``, the host asks for the raw
    inputs and the raw conjunctive descriptor — the exact triple a
    downstream `mumei claims --require-evidence-acceptance` gate
    consumes — instead of only the normalized schedule record. The
    requirement list is the declared file's own bytes (bounded like a
    declared input) and must still hash to the fingerprint Core
    evaluated — a file edited between the check and the export is not
    the requirement this verdict answered. `evidence.json` is the
    captured output Core evaluated; `acceptance.json` is the raw
    descriptor bytes, not a re-serialization. A descriptor is exported
    only when Core produced one — a failed or cancelled check has no
    promotable verdict to hand over. Export is observability, not
    promotion: pinning and gating stay with the gate."""
    if (
        type(export_dir) is not str
        or not os.path.isabs(export_dir)
        or "\x00" in export_dir
    ):
        raise ValueError("promotable export requires an absolute directory")
    requirement_list = open(requirement_list_path, "rb").read(
        _MAX_REQUIREMENT_LIST_BYTES + 1
    )
    if len(requirement_list) > _MAX_REQUIREMENT_LIST_BYTES:
        raise ValueError("declared requirement list exceeds the input bound")
    if (
        hashlib.sha256(requirement_list).hexdigest()
        != descriptor["requirement_list_fingerprint"]
    ):
        raise ValueError(
            "declared requirement list changed since the check ran"
        )
    os.makedirs(export_dir, exist_ok=True)
    for name, payload in (
        ("requirement-list.json", requirement_list),
        ("evidence.json", evidence_bytes),
        ("acceptance.json", descriptor_bytes),
    ):
        path = os.path.join(export_dir, name)
        if os.path.islink(path):
            raise ValueError("promotable export refuses to write over a link")
        with open(path, "wb") as handle:
            handle.write(payload)


def _fallback_permitted(policy: PlannerPolicy) -> bool:
    return policy.selected_adapter is None or policy.allow_fallback


def run_attempt_schedule(
    registry: AdapterRegistry,
    request: RouteRequirements,
    policy: PlannerPolicy,
    source: bytes,
    expected_source_sha256: str,
    argv_for,
    *,
    runner: "AttemptRunner | None" = None,
    observations: tuple[RuntimeObservation, ...] = (),
    max_attempts: int = MAX_SCHEDULE_ATTEMPTS,
    success_exit_codes: frozenset[int] = frozenset({0}),
    cancel_event: "threading.Event | None" = None,
    core_executable: str | None = None,
    core_requirement: str | None = None,
    core_requirement_list: str | None = None,
    export_dir: str | None = None,
    memory_bound_mb: int | None = None,
    stdin_for=None,
    artifact_stream_for=None,
    artifact_capture_dir: str | None = None,
) -> AttemptScheduleResult:
    """Plan → dispatch → observe → fall back, bounded by `max_attempts`.

    `argv_for(adapter_id)` is the host's declared argv lookup for the
    selected adapter; `None` means nothing declared — the round is recorded
    `not_dispatched` and the schedule falls back like a failed run.
    `artifact_stream_for` may declare `fd-append-argv/v1` for an adapter.
    That transport is byte-bound to exact source stdin in v1; otherwise the
    round fails closed as `not_dispatched`. `artifact_capture_dir` exports
    the selected attempt's fixed capture bundle and records bytes/digests
    only — never validation, Evidence acceptance or proof authority.
    `success_exit_codes` is the host's declared exit mapping (default
    `{0}`): `exited` with any other code is a scheduling failure, not a
    verdict; a declared `failed` or `inconclusive` self-report also blocks
    selection. A `valid` report does not rescue a non-success exit.
    Fallback requires permissive routing (no explicit non-fallback
    selection); without it a failed attempt ends the schedule as
    `fallback_denied`.
    """
    if type(registry) is not AdapterRegistry:
        raise ValueError("attempt scheduling requires an adapter registry")
    if type(request) is not RouteRequirements:
        raise ValueError("attempt scheduling requires route requirements")
    if type(policy) is not PlannerPolicy:
        raise ValueError("attempt scheduling requires a planner policy")
    if any(
        registry.descriptor(adapter_id) is None
        for adapter_id, _digest in policy.executable_sha256_pins
    ):
        raise ValueError("executable digest pin names an unregistered adapter")
    if type(source) is not bytes or not source:
        raise ValueError("attempt scheduling requires source bytes")
    if (
        type(expected_source_sha256) is not str
        or len(expected_source_sha256) != 64
        or expected_source_sha256 != expected_source_sha256.lower()
    ):
        raise ValueError("invalid expected source identity")
    if not callable(argv_for):
        raise ValueError("attempt scheduling requires an argv provider")
    if stdin_for is not None and not callable(stdin_for):
        raise ValueError("attempt scheduling stdin requires a provider")
    if artifact_stream_for is not None and not callable(artifact_stream_for):
        raise ValueError("attempt scheduling artifact stream requires a provider")
    if artifact_capture_dir is not None and (
        type(artifact_capture_dir) is not str
        or not os.path.isabs(artifact_capture_dir)
        or "\x00" in artifact_capture_dir
    ):
        raise ValueError("artifact capture export requires an absolute directory")
    if artifact_capture_dir is not None and artifact_stream_for is None:
        raise ValueError(
            "artifact capture export requires an artifact stream provider"
        )
    if runner is not None and type(runner) is not AttemptRunner:
        raise ValueError("attempt scheduling requires an attempt runner")
    if not isinstance(observations, tuple):
        raise ValueError("attempt scheduling requires immutable observations")
    if (
        type(max_attempts) is not int
        or not 1 <= max_attempts <= MAX_SCHEDULE_ATTEMPTS
    ):
        raise ValueError("invalid schedule attempt bound")
    if not isinstance(success_exit_codes, frozenset) or any(
        type(code) is not int for code in success_exit_codes
    ):
        raise ValueError("invalid schedule success declaration")
    if cancel_event is not None and type(cancel_event) is not threading.Event:
        raise ValueError("attempt schedule cancellation requires an event")
    if core_executable is not None and (
        type(core_executable) is not str or not core_executable
    ):
        raise ValueError("attempt schedule evidence check requires a core path")
    if core_requirement is not None and (
        type(core_requirement) is not str
        or not core_requirement
        or core_executable is None
    ):
        raise ValueError(
            "attempt schedule evidence acceptance requires a requirement path and a core"
        )
    if core_requirement_list is not None and (
        type(core_requirement_list) is not str
        or not core_requirement_list
        or core_executable is None
        or core_requirement is not None
    ):
        raise ValueError(
            "attempt schedule evidence acceptance requires exactly one "
            "requirement declaration and a core"
        )
    if export_dir is not None and (
        type(export_dir) is not str or core_requirement_list is None
    ):
        raise ValueError(
            "attempt schedule promotable export requires a requirement list"
        )
    if (
        export_dir is not None
        and artifact_capture_dir is not None
        and os.path.realpath(export_dir) == os.path.realpath(artifact_capture_dir)
    ):
        raise ValueError("artifact capture export requires a distinct directory")
    if export_dir is not None:
        _clear_export_dir(export_dir)
    if artifact_capture_dir is not None:
        _clear_capture_export_dir(artifact_capture_dir)
    active_runner = runner or AttemptRunner()

    entries: list[ScheduledAttemptEntry] = []
    plans: list[VerificationPlan] = []
    sequences: list[AttemptSequence] = []
    evidence_check: AttemptEvidenceCheck | None = None
    evidence_acceptance: dict | None = None
    excluded: list[str] = []
    current_observations = observations
    ordinal = 0
    outcome = "exhausted"
    selected_adapter_id: str | None = None

    plan = registry.plan(request, policy, current_observations)
    executable_pins = dict(policy.executable_sha256_pins)
    plans.append(plan)
    while True:
        selected = plan.selected
        if selected is None:
            outcome = "exhausted" if entries else "not_schedulable"
            break
        adapter_id = selected.adapter_id
        ordinal += 1
        if cancel_event is not None and cancel_event.is_set():
            # A host stop declared before the round: it must hold for a
            # `not_dispatched` round too, not just a spawned attempt.
            outcome = "cancelled"
            break
        prepared = PreparedSourceRequest(
            plan, source, expected_source_sha256
        )
        argv = argv_for(adapter_id)
        if (
            argv is not None
            and adapter_id in executable_pins
            and (
                not argv
                or not _executable_matches_pin(
                    argv[0], executable_pins[adapter_id]
                )
            )
        ):
            argv = None
        artifact_transport = None
        if argv is not None and artifact_stream_for is not None:
            artifact_transport = artifact_stream_for(adapter_id)
            if artifact_transport not in (None, ARTIFACT_TRANSPORT_FD_APPEND_ARGV):
                raise ValueError("invalid artifact stream declaration")
        artifact_stream = artifact_transport == ARTIFACT_TRANSPORT_FD_APPEND_ARGV
        dispatch_configuration = None
        feed = None
        descriptor = None
        environment_arg = None
        if argv is not None and policy.require_enforced_isolation:
            descriptor = registry.descriptor(adapter_id)
            environment_arg = _adapter_environment(plan)
            dispatch_configuration = _dispatch_configuration(
                plan, memory_bound_mb, environment_arg
            )
            if not dispatch_configuration.fully_enforced:
                argv = None
        if argv is not None:
            feed = stdin_for(adapter_id) if stdin_for is not None else None
            if feed is not None and type(feed) is not bytes:
                raise ValueError("attempt stdin must be bytes or absent")
            if artifact_stream and feed != source:
                # fd-append-argv/v1 is byte-bound to host source stdin in v1;
                # any other input preparation cannot carry the artifact stream.
                argv = None
        if argv is None:
            entries.append(
                ScheduledAttemptEntry(
                    ordinal,
                    adapter_id,
                    _plan_fingerprint(plan),
                    None,
                    NOT_DISPATCHED,
                    None,
                )
            )
            terminal = NOT_DISPATCHED
        else:
            sequence = AttemptSequence.from_prepared(prepared).begin_attempt()
            if dispatch_configuration is None:
                descriptor = registry.descriptor(adapter_id)
                environment_arg = _adapter_environment(plan)
                dispatch_configuration = _dispatch_configuration(
                    plan, memory_bound_mb, environment_arg
                )
            enforcement = dispatch_configuration.enforcement
            dispatch = dispatch_attempt(
                sequence,
                argv,
                runner=active_runner,
                cancel_event=cancel_event,
                # The host's declared bound wins; otherwise the plan's
                # effective budget (min of policy memory_mb and manifest
                # max_memory_mb) is the child's ceiling. On a platform with
                # no POSIX bound mechanism the fallback stays unenforced;
                # an explicit host bound still fails statically there.
                memory_bound_mb=enforcement.memory_bound_mb,
                # Without a host namespace boundary this remains
                # unenforced, like the memory-budget fallback.
                isolate_network=dispatch_configuration.isolate_network,
                isolate_filesystem_write=(
                    dispatch_configuration.isolate_filesystem_write
                ),
                isolate_process_spawn=(
                    dispatch_configuration.isolate_process_spawn
                ),
                isolate_filesystem_read=(
                    dispatch_configuration.isolate_filesystem_read
                ),
                # No declared feed means a closed pipe — a scheduled child
                # must never inherit the parent's stdin and block on it.
                feed_bytes=feed if feed is not None else b"",
                environment=environment_arg,
                artifact_stream=artifact_stream,
            )
            sequences.append(dispatch.sequence)
            record = dispatch.run.record
            exit_code = record.events[-1].exit_code
            reported = None
            if descriptor is not None and record.state == "exited":
                # Declared interpretation: the adapter's own markers map
                # its raw output onto its declared outcome vocabulary —
                # a self-report, never Evidence acceptance.
                for marker in descriptor.verdict_markers:
                    blob = (
                        dispatch.run.stdout
                        if marker.stream == "stdout"
                        else dispatch.run.stderr
                    )
                    if marker.contains.encode("utf-8") in blob:
                        reported = marker.outcome
                        break
            entries.append(
                ScheduledAttemptEntry(
                    ordinal,
                    adapter_id,
                    _plan_fingerprint(plan),
                    prepared.to_dict()["request_fingerprint"],
                    record.state,
                    exit_code,
                    reported,
                    enforcement,
                )
            )
            terminal = record.state
            if cancel_event is not None and cancel_event.is_set():
                # A host-initiated cancellation is a stop decision — the
                # child may still report `exited` under the kill signal,
                # so check the event, not just the terminal state.
                outcome = "cancelled"
                break
            if (
                terminal == "exited"
                and exit_code in success_exit_codes
                and reported not in _NON_SUCCESS_REPORTS
            ):
                outcome = "selected"
                selected_adapter_id = adapter_id
                if artifact_capture_dir is not None:
                    if not artifact_stream:
                        raise ValueError(
                            "artifact capture export requires a selected artifact stream"
                        )
                    _export_artifact_capture(
                        artifact_capture_dir,
                        adapter_id,
                        prepared.to_dict()["request_fingerprint"],
                        exit_code,
                        source,
                        dispatch.run.stdout,
                        dispatch.run.artifact,
                        dispatch.run.complete,
                        dispatch.run.artifact_complete,
                        dispatch.run.artifact_oversized,
                    )
                if core_executable is not None:
                    # Same produce+consume pair as verify-attempt: select
                    # the captured bytes and run the declared Core check
                    # — the requirement-declared `evidence accept` when a
                    # requirement is declared, else the representation
                    # check — normalized into an acceptance descriptor.
                    selected = dispatch.sequence.select_result(
                        dispatch.captured_output()
                    )
                    sequences[-1] = selected
                    if core_requirement is not None:
                        evidence_check, descriptor = (
                            record_evidence_acceptance(
                                selected,
                                dispatch.captured_output(),
                                core_executable=core_executable,
                                requirement_path=core_requirement,
                                timeout_ms=min(policy.timeout_ms, 60_000),
                                cancel_event=cancel_event,
                            )
                        )
                        evidence_acceptance = evaluate_evidence_check(
                            selected,
                            evidence_check,
                            # The fingerprint Core emitted — the bytes it
                            # actually evaluated, so a requirement edited
                            # between spawn and return cannot mislabel
                            # which requirement the verdict answered.
                            requirement_fingerprint=(
                                descriptor["requirement_fingerprint"]
                                if descriptor is not None
                                else None
                            ),
                        )
                    elif core_requirement_list is not None:
                        evidence_check, descriptor, descriptor_raw = (
                            record_evidence_acceptance_list(
                                selected,
                                dispatch.captured_output(),
                                core_executable=core_executable,
                                requirement_list_path=core_requirement_list,
                                timeout_ms=min(policy.timeout_ms, 60_000),
                                cancel_event=cancel_event,
                            )
                        )
                        evidence_acceptance = evaluate_evidence_check(
                            selected,
                            evidence_check,
                            requirement_fingerprint=(
                                descriptor["requirement_list_fingerprint"]
                                if descriptor is not None
                                else None
                            ),
                        )
                        if export_dir is not None and descriptor is not None:
                            _export_promotable(
                                export_dir,
                                core_requirement_list,
                                dispatch.captured_output().stdout,
                                descriptor,
                                descriptor_raw,
                            )
                    else:
                        evidence_check = record_evidence_check(
                            selected,
                            dispatch.captured_output(),
                            core_executable=core_executable,
                            # The representation check is its own bounded
                            # call — capped like verify-attempt's check.
                            timeout_ms=min(policy.timeout_ms, 60_000),
                            cancel_event=cancel_event,
                        )
                        evidence_acceptance = evaluate_evidence_check(
                            selected, evidence_check
                        )
                break
            if terminal == "cancelled":
                outcome = "cancelled"
                break
        if ordinal >= max_attempts:
            outcome = "exhausted"
            break
        if not _fallback_permitted(policy):
            outcome = "fallback_denied"
            break
        excluded.append(adapter_id)
        # Reuse the caller's declarations: `replan(observations=None)`
        # replays only stamped records, which would drop unstamped
        # availability and strand every later candidate.
        plan = registry.replan(
            plans[-1], tuple(excluded), observations=current_observations or None
        )
        plans.append(plan)

    return AttemptScheduleResult(
        tuple(entries),
        tuple(plans),
        tuple(sequences),
        selected_adapter_id,
        outcome,
        _fallback_permitted(policy),
        max_attempts,
        evidence_check,
        evidence_acceptance,
    )

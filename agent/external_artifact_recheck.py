"""Consumer-side external artifact recheck lane.

`python -m agent external-artifact-recheck` validates a capture bundle
(v1 from `verify-schedule --export-artifact-capture`, v2 from the two-stage
cvc5 pilot fixture), checks its
Evidence/witness/input digest bindings under a consumer-owned policy and,
only when those bindings hold, runs the pinned checker once. The report is
bounded consistency evidence: it is not claim truth, semantic
correspondence, producer authenticity, freshness, proof grade or Core
acceptance authority.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat as stat_module
import sys
import tempfile
import time
from pathlib import Path

from agent.attempt_runner import (
    ARTIFACT_TRANSPORT_FD_APPEND_ARGV,
    MAX_ARTIFACT_CAPTURE_BYTES,
    MAX_FEED_BYTES,
    AttemptRunner,
    filesystem_read_isolation_enforceable,
    filesystem_write_isolation_enforceable,
    memory_bound_enforceable,
    network_isolation_enforceable,
)
from agent.verification_attempt import AttemptExecutionRequest
from agent.verification_planner import MAX_SOURCE_BYTES

POLICY_SCHEMA = "mumei.external-artifact-consumer-policy/v1"
REPORT_SCHEMA = "mumei.external-artifact-recheck-report/v1"
CAPTURE_SCHEMA = "mumei.artifact-capture/v1"
POLICY_SCHEMA_V2 = "mumei.external-artifact-consumer-policy/v2"
REPORT_SCHEMA_V2 = "mumei.external-artifact-recheck-report/v2"
CAPTURE_SCHEMA_V2 = "mumei.artifact-capture/v2"
EVIDENCE_SCHEMA = "mumei.verification-evidence/v1"
INPUT_EXTRACTION_KIND = "line-delimited-smtlib2-block/v1"
INPUT_EXTRACTION_KIND_V2 = "solver-input-capture-member/v1"
CHECKER_KIND = "ethos-cpc-reference/v1"
SOLVER_INPUT_MEMBER = "solver-input.smt2"
CORRESPONDENCE_WITNESS_TYPE = "mumei.semantic-correspondence-report/v1"

MAX_POLICY_BYTES = 65_536
MAX_CAPTURE_MANIFEST_BYTES = 65_536
MAX_EVIDENCE_BYTES = 65_536
MAX_SOLVER_INPUT_BYTES = 65_536
MAX_SIGNATURE_FILES = 256
MAX_SIGNATURE_FILE_BYTES = 1_048_576
MAX_SIGNATURE_TOTAL_BYTES = 4 * 1_048_576

CAPTURE_FILENAMES = frozenset(
    {"capture-manifest.json", "source.mm", "evidence.json", "artifact.bin"}
)
MEMBER_BOUNDS = {
    "capture-manifest.json": MAX_CAPTURE_MANIFEST_BYTES,
    "source.mm": MAX_SOURCE_BYTES,
    "evidence.json": MAX_EVIDENCE_BYTES,
    "artifact.bin": MAX_ARTIFACT_CAPTURE_BYTES,
}
CAPTURE_FILENAMES_V2 = CAPTURE_FILENAMES | {SOLVER_INPUT_MEMBER}
MEMBER_BOUNDS_V2 = {**MEMBER_BOUNDS, SOLVER_INPUT_MEMBER: MAX_SOLVER_INPUT_BYTES}

FAILURE_REASONS = (
    "missing_artifact_stream",
    "empty_artifact",
    "incomplete_artifact",
    "oversized_artifact",
    "invalid_capture_member",
    "capture_digest_mismatch",
    "invalid_evidence_json",
    "adapter_binding_mismatch",
    "source_binding_mismatch",
    "input_extraction_failed",
    "input_contract_violation",
    "specification_binding_mismatch",
    "witness_shape_invalid",
    "witness_digest_mismatch",
    "artifact_paths_not_empty",
    "proof_envelope_invalid",
    "checker_pin_mismatch",
    "signature_pin_mismatch",
    "checker_timeout",
    "checker_nonzero_exit",
    "checker_output_mismatch",
    "checker_stderr_nonempty",
    "checker_cancelled",
    "checker_resource_failure",
)
FAILURE_ORDER = {name: index for index, name in enumerate(FAILURE_REASONS)}

CHECKS_NOT_PERFORMED = (
    "claim_truth",
    "semantic_correspondence",
    "producer_authenticity",
    "freshness",
    "proof_grade",
    "core_acceptance_authority",
    "cpc_calculus_soundness",
    "organizational_checker_independence",
    "checker_runtime_library_pinning",
)

_WITNESS_TYPE_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)*\Z"
)
_PORTABLE_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+\Z")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_hex(value) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _duplicate_free_object(pairs):
    keys = [key for key, _value in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate JSON key")
    return dict(pairs)


def _reject_json_constant(_value: str):
    raise ValueError("non-finite JSON constant")


def _json_loads_bounded(raw: bytes, bound: int):
    if len(raw) > bound:
        raise ValueError("JSON input exceeds its byte bound")
    document = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_duplicate_free_object,
        parse_constant=_reject_json_constant,
    )
    pending = [document]
    while pending:
        value = pending.pop()
        if type(value) is str:
            if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
                raise ValueError("JSON string contains an unpaired surrogate")
        elif type(value) is dict:
            pending.extend(value.keys())
            pending.extend(value.values())
        elif type(value) is list:
            pending.extend(value)
    return document


def _integer(value) -> bool:
    return type(value) is int


def _load_policy(path: str) -> dict:
    try:
        raw = Path(path).read_bytes()
        policy = _json_loads_bounded(raw, MAX_POLICY_BYTES)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid external artifact consumer policy") from exc
    if type(policy) is not dict or set(policy) != {
        "schema_version",
        "witness_type",
        "input_extraction",
        "max_artifact_bytes",
        "checker",
    }:
        raise ValueError("invalid external artifact consumer policy")
    if policy["schema_version"] not in (POLICY_SCHEMA, POLICY_SCHEMA_V2):
        raise ValueError("invalid external artifact consumer policy schema")
    witness_type = policy["witness_type"]
    if (
        type(witness_type) is not str
        or len(witness_type) > 128
        or _WITNESS_TYPE_RE.fullmatch(witness_type) is None
    ):
        raise ValueError("invalid policy witness type")
    version_two = policy["schema_version"] == POLICY_SCHEMA_V2
    if version_two and witness_type == CORRESPONDENCE_WITNESS_TYPE:
        raise ValueError("invalid policy witness type")
    extraction = policy["input_extraction"]
    markers = () if version_two else ("begin_marker", "end_marker")
    if type(extraction) is not dict or set(extraction) != {"kind", *markers}:
        raise ValueError("invalid policy input extraction")
    if extraction["kind"] != (
        INPUT_EXTRACTION_KIND_V2 if version_two else INPUT_EXTRACTION_KIND
    ):
        raise ValueError("invalid policy input extraction kind")
    for key in markers:
        marker = extraction[key]
        if type(marker) is not str:
            raise ValueError("invalid policy extraction marker")
        try:
            encoded = marker.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("invalid policy extraction marker") from exc
        if (
            not encoded
            or len(encoded) > 128
            or any(byte in encoded for byte in b"\x00\r\n")
        ):
            raise ValueError("invalid policy extraction marker")
    if (
        not _integer(policy["max_artifact_bytes"])
        or not 1 <= policy["max_artifact_bytes"] <= MAX_ARTIFACT_CAPTURE_BYTES
    ):
        raise ValueError("invalid policy artifact byte bound")
    checker = policy["checker"]
    if type(checker) is not dict or set(checker) != {
        "kind",
        "executable_sha256",
        "signature_manifest_sha256",
        "timeout_ms",
        "memory_mb",
    }:
        raise ValueError("invalid policy checker")
    if checker["kind"] != CHECKER_KIND:
        raise ValueError("invalid policy checker kind")
    if not _sha256_hex(checker["executable_sha256"]):
        raise ValueError("invalid policy checker executable digest")
    if not _sha256_hex(checker["signature_manifest_sha256"]):
        raise ValueError("invalid policy checker signature digest")
    if not _integer(checker["timeout_ms"]) or not 1 <= checker["timeout_ms"] <= 300_000:
        raise ValueError("invalid policy checker timeout")
    if not _integer(checker["memory_mb"]) or not 1 <= checker["memory_mb"] <= 4_096:
        raise ValueError("invalid policy checker memory bound")
    return policy


def _read_member(path: Path, bound: int) -> tuple[bytes | None, bool]:
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = None
                metadata = os.fstat(handle.fileno())
                if not stat_module.S_ISREG(metadata.st_mode):
                    return None, False
                if metadata.st_size > bound:
                    return None, True
                data = handle.read(bound + 1)
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if len(data) > bound:
            return None, True
        return data, False
    except OSError:
        return None, False


def _load_capture_members(
    bundle: Path, bounds: dict[str, int] = MEMBER_BOUNDS
) -> tuple[dict[str, bytes | None], bool, set[str]]:
    filenames = frozenset(bounds)
    invalid = False
    oversized: set[str] = set()
    try:
        entries = []
        with os.scandir(bundle) as children:
            for entry in children:
                entries.append(entry)
                if len(entries) > len(filenames):
                    invalid = True
                    break
    except OSError:
        return {name: None for name in filenames}, True, oversized
    names = {entry.name for entry in entries}
    if names != filenames:
        invalid = True
    members: dict[str, bytes | None] = {}
    for name in filenames:
        path = bundle / name
        data, member_oversized = _read_member(path, bounds[name])
        if data is None:
            invalid = True
        if member_oversized:
            oversized.add(name)
        members[name] = data
    try:
        for entry in entries:
            if entry.name in filenames and (
                entry.is_symlink() or not entry.is_file(follow_symlinks=False)
            ):
                invalid = True
    except OSError:
        invalid = True
    return members, invalid, oversized


def _manifest_member_shape(value, fields: set[str], maximum: int, booleans=()) -> bool:
    if type(value) is not dict or set(value) != fields:
        return False
    if not _sha256_hex(value["sha256"]):
        return False
    if not _integer(value["size_bytes"]) or not 0 <= value["size_bytes"] <= maximum:
        return False
    return all(type(value[name]) is bool for name in booleans)


def _parse_capture_manifest(
    raw: bytes | None, schema: str = CAPTURE_SCHEMA
) -> dict | None:
    if raw is None:
        return None
    try:
        manifest = _json_loads_bounded(raw, MAX_CAPTURE_MANIFEST_BYTES)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    extra = {"solver_input"} if schema == CAPTURE_SCHEMA_V2 else set()
    if type(manifest) is not dict or set(manifest) != extra | {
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
        return None
    if (
        manifest["schema_version"] != schema
        or type(manifest["adapter_id"]) is not str
        or not manifest["adapter_id"]
        or len(manifest["adapter_id"]) > 128
        or manifest["adapter_id"] != manifest["adapter_id"].strip()
        or not _sha256_hex(manifest["request_fingerprint"])
        or manifest["terminal_state"] != "exited"
        or not _integer(manifest["exit_code"])
        or manifest["transport"] != ARTIFACT_TRANSPORT_FD_APPEND_ARGV
        or not _manifest_member_shape(
            manifest["source"], {"sha256", "size_bytes"}, MAX_SOURCE_BYTES
        )
        or not _manifest_member_shape(
            manifest["stdout"],
            {"sha256", "size_bytes", "complete"},
            MAX_EVIDENCE_BYTES,
            ("complete",),
        )
        or not _manifest_member_shape(
            manifest["artifact"],
            {"sha256", "size_bytes", "complete", "oversized"},
            MAX_ARTIFACT_CAPTURE_BYTES,
            ("complete", "oversized"),
        )
    ):
        return None
    if extra and not _manifest_member_shape(
        manifest["solver_input"], {"sha256", "size_bytes"}, MAX_SOLVER_INPUT_BYTES
    ):
        return None
    artifact = manifest["artifact"]
    if artifact["oversized"] and artifact["complete"]:
        return None
    return manifest


def _extract_marked_input(source: bytes, begin: bytes, end: bytes) -> bytes:
    lines = source.split(b"\n")
    begin_indexes = [index for index, line in enumerate(lines) if line == begin]
    end_indexes = [index for index, line in enumerate(lines) if line == end]
    if len(begin_indexes) != 1 or len(end_indexes) != 1:
        raise ValueError("extraction markers must occur exactly once")
    begin_index = begin_indexes[0]
    end_index = end_indexes[0]
    if begin_index >= end_index:
        raise ValueError("extraction begin marker must precede end marker")
    start = sum(len(line) + 1 for line in lines[: begin_index + 1])
    stop = sum(len(line) + 1 for line in lines[:end_index])
    extracted = source[start:stop]
    if not extracted or len(extracted) > MAX_FEED_BYTES:
        raise ValueError("extracted input is empty or oversized")
    return extracted


class _StringToken(str):
    pass


def _tokenize_smtlib(text: str):
    tokens = []
    index = 0
    while index < len(text):
        char = text[index]
        if char in " \t\r\n":
            index += 1
            continue
        if char == ";":
            newline = text.find("\n", index)
            index = len(text) if newline == -1 else newline + 1
            continue
        if char in "()":
            tokens.append(char)
            index += 1
            continue
        if char == '"':
            index += 1
            value = []
            while True:
                if index >= len(text):
                    raise ValueError("unterminated SMT-LIB string")
                if text[index] == '"':
                    if index + 1 < len(text) and text[index + 1] == '"':
                        value.append('"')
                        index += 2
                        continue
                    index += 1
                    break
                value.append(text[index])
                index += 1
            tokens.append(_StringToken("".join(value)))
            continue
        if char == "|":
            close = text.find("|", index + 1)
            if close == -1:
                raise ValueError("unterminated SMT-LIB quoted symbol")
            tokens.append(text[index + 1 : close])
            index = close + 1
            continue
        start = index
        while index < len(text) and text[index] not in " \t\r\n();":
            index += 1
        if start == index:
            raise ValueError("invalid SMT-LIB token")
        tokens.append(text[start:index])
    return tokens


def _parse_smtlib(data: bytes):
    try:
        text = data.decode("utf-8")
        tokens = _tokenize_smtlib(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid SMT-LIB input") from exc

    position = 0

    def parse_expression(depth: int):
        nonlocal position
        if depth > 256 or position >= len(tokens):
            raise ValueError("invalid SMT-LIB input")
        token = tokens[position]
        position += 1
        if token == "(":
            values = []
            while True:
                if position >= len(tokens):
                    raise ValueError("unbalanced SMT-LIB input")
                if tokens[position] == ")":
                    position += 1
                    return values
                values.append(parse_expression(depth + 1))
        if token == ")":
            raise ValueError("unbalanced SMT-LIB input")
        return token

    forms = []
    while position < len(tokens):
        forms.append(parse_expression(0))
    return forms


def _head(form):
    if type(form) is list and form and type(form[0]) is str:
        return form[0]
    return None


def validate_input_contract(data: bytes) -> bool:
    try:
        forms = _parse_smtlib(data)
    except ValueError:
        return False
    if not forms or any(type(form) is not list for form in forms):
        return False
    index = 0
    if _head(forms[index]) == "set-logic":
        if len(forms[index]) != 2 or type(forms[index][1]) is not str:
            return False
        index += 1
    while index < len(forms) and _head(forms[index]) in {
        "declare-const",
        "declare-fun",
    }:
        form = forms[index]
        if _head(form) == "declare-const":
            if len(form) != 3 or type(form[1]) is not str:
                return False
        elif (
            len(form) != 4
            or type(form[1]) is not str
            or type(form[2]) is not list
        ):
            return False
        index += 1
    assertions = 0
    while index < len(forms) and _head(forms[index]) == "assert":
        if len(forms[index]) != 2:
            return False
        assertions += 1
        index += 1
    return (
        assertions >= 1
        and index == len(forms) - 1
        and _head(forms[index]) == "check-sat"
        and len(forms[index]) == 1
    )


def _proof_envelope(artifact: bytes) -> bytes | None:
    prefix = b"unsat\n(\n"
    if not artifact.startswith(prefix):
        return None
    if artifact.endswith(b")\n"):
        close_index = len(artifact) - 2
    elif artifact.endswith(b")"):
        close_index = len(artifact) - 1
    else:
        return None
    if close_index <= len(prefix) or artifact[close_index - 1] != 0x0A:
        return None
    inner = artifact[len(prefix) : close_index]
    if not inner.strip():
        return None
    return inner


def _portable_relative_path(path: Path) -> str | None:
    parts = path.parts
    if not parts or any(_PORTABLE_SEGMENT_RE.fullmatch(part) is None for part in parts):
        return None
    return "/".join(parts)


def signature_manifest_digest(root: str) -> str:
    root_path = Path(root)
    if root_path.is_symlink():
        raise ValueError("invalid checker signature tree")
    entries: list[tuple[str, Path]] = []
    pending = [(root_path, Path())]
    while pending:
        directory, relative = pending.pop()
        try:
            children = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError as exc:
            raise ValueError("invalid checker signature tree") from exc
        try:
            for child in children:
                child_relative = relative / child.name
                if child.is_symlink():
                    raise ValueError("invalid checker signature tree")
                if child.is_dir(follow_symlinks=False):
                    pending.append((Path(child.path), child_relative))
                elif child.is_file(follow_symlinks=False):
                    portable = _portable_relative_path(child_relative)
                    if portable is None:
                        raise ValueError("invalid checker signature tree")
                    entries.append((portable, Path(child.path)))
                else:
                    raise ValueError("invalid checker signature tree")
        except OSError as exc:
            raise ValueError("invalid checker signature tree") from exc

    if not entries or len(entries) > MAX_SIGNATURE_FILES:
        raise ValueError("invalid checker signature tree")
    if not any(relative == "Cpc.eo" for relative, _path in entries):
        raise ValueError("checker signature tree requires Cpc.eo")
    canonical = []
    total = 0
    for relative, path in sorted(entries, key=lambda item: item[0].encode("utf-8")):
        try:
            stat_result = path.stat()
            if stat_result.st_nlink != 1 or stat_result.st_size > MAX_SIGNATURE_FILE_BYTES:
                raise ValueError("invalid checker signature tree")
            with path.open("rb") as handle:
                data = handle.read(MAX_SIGNATURE_FILE_BYTES + 1)
        except OSError as exc:
            raise ValueError("invalid checker signature tree") from exc
        if len(data) > MAX_SIGNATURE_FILE_BYTES:
            raise ValueError("invalid checker signature tree")
        total += len(data)
        if total > MAX_SIGNATURE_TOTAL_BYTES:
            raise ValueError("invalid checker signature tree")
        canonical.append(f"{_sha256(data)}  ./{relative}\n".encode("utf-8"))
    return _sha256(b"".join(canonical))


def _write_restricted(path: Path, payload: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(payload)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _evidence_binding_fields(evidence) -> tuple | None:
    if type(evidence) is not dict or evidence.get("schema_version") != EVIDENCE_SCHEMA:
        return None
    try:
        adapter_id = evidence["provenance"]["adapter"]["id"]
        subject_sha = evidence["subject"]["sha256"]
        specification_sha = evidence["specification"]["sha256"]
        artifact_paths = evidence["artifact_paths"]
    except (KeyError, TypeError):
        return None
    witnesses = evidence.get("external_witnesses", [])
    if (
        type(adapter_id) is not str
        or not adapter_id
        or not _sha256_hex(subject_sha)
        or not _sha256_hex(specification_sha)
        or type(artifact_paths) is not list
        or type(witnesses) is not list
    ):
        return None
    return adapter_id, subject_sha, specification_sha, artifact_paths, witnesses


def _report_capture(members: dict[str, bytes | None]) -> dict:
    def digest(name: str):
        data = members.get(name)
        return None if data is None else _sha256(data)

    artifact = members.get("artifact.bin")
    return {
        "adapter_id": None,
        "source_sha256": digest("source.mm"),
        "stdout_sha256": digest("evidence.json"),
        "artifact_sha256": digest("artifact.bin"),
        "artifact_size_bytes": None if artifact is None else len(artifact),
    }


def _capture_declared_transport(raw: bytes | None) -> tuple[bool, str | None]:
    if raw is None:
        return False, None
    try:
        manifest = _json_loads_bounded(raw, MAX_CAPTURE_MANIFEST_BYTES)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False, None
    if type(manifest) is not dict:
        return True, None
    transport = manifest.get("transport")
    return True, transport if type(transport) is str else None


def evaluate_capture_and_policy(bundle: Path, policy: dict) -> tuple[dict, set[str], bytes | None, bytes | None]:
    version_two = policy["schema_version"] == POLICY_SCHEMA_V2
    members, structural_invalid, oversized_members = _load_capture_members(
        bundle, MEMBER_BOUNDS_V2 if version_two else MEMBER_BOUNDS
    )
    manifest = _parse_capture_manifest(
        members["capture-manifest.json"],
        CAPTURE_SCHEMA_V2 if version_two else CAPTURE_SCHEMA,
    )
    failures: set[str] = set()
    if structural_invalid or manifest is None:
        failures.add("invalid_capture_member")
    manifest_decoded, declared_transport = _capture_declared_transport(
        members["capture-manifest.json"]
    )
    if manifest_decoded and declared_transport != ARTIFACT_TRANSPORT_FD_APPEND_ARGV:
        failures.add("missing_artifact_stream")
    if members["artifact.bin"] is None:
        if "artifact.bin" in oversized_members:
            failures.add("oversized_artifact")
        else:
            failures.add("missing_artifact_stream")

    digest_valid = manifest is not None
    if manifest is not None:
        for member_key, filename in (
            ("source", "source.mm"),
            ("stdout", "evidence.json"),
            ("artifact", "artifact.bin"),
            *((("solver_input", SOLVER_INPUT_MEMBER),) if version_two else ()),
        ):
            data = members[filename]
            if (
                data is None
                or _sha256(data) != manifest[member_key]["sha256"]
                or len(data) != manifest[member_key]["size_bytes"]
            ):
                digest_valid = False
                failures.add("capture_digest_mismatch")
    capture_members_valid = not structural_invalid and manifest is not None and digest_valid

    artifact = members["artifact.bin"]
    if artifact == b"":
        failures.add("empty_artifact")
    if manifest is not None:
        if not manifest["stdout"]["complete"] or not manifest["artifact"]["complete"]:
            failures.add("incomplete_artifact")
        if manifest["artifact"]["oversized"]:
            failures.add("oversized_artifact")
    if artifact is not None and len(artifact) > policy["max_artifact_bytes"]:
        failures.add("oversized_artifact")

    evidence = None
    evidence_decode_valid = False
    fields = None
    stdout = members["evidence.json"]
    if stdout is not None:
        try:
            decoded = _json_loads_bounded(stdout, MAX_EVIDENCE_BYTES)
            fields = _evidence_binding_fields(decoded)
            if fields is not None:
                evidence = decoded
                evidence_decode_valid = True
        except (UnicodeDecodeError, ValueError, RecursionError):
            pass
    if not evidence_decode_valid:
        failures.add("invalid_evidence_json")

    adapter_binding_valid = False
    source_binding_valid = False
    input_binding_valid = False
    witness_binding_valid = False
    input_contract_valid = False
    extracted = None
    extraction_valid = False
    source = members["source.mm"]
    if version_two:
        extracted = members[SOLVER_INPUT_MEMBER]
        extraction_valid = bool(extracted)
        if not extraction_valid:
            failures.add("input_extraction_failed")
    elif source is not None:
        try:
            extracted = _extract_marked_input(
                source,
                policy["input_extraction"]["begin_marker"].encode("utf-8"),
                policy["input_extraction"]["end_marker"].encode("utf-8"),
            )
            extraction_valid = True
        except ValueError:
            failures.add("input_extraction_failed")
    if extraction_valid:
        input_contract_valid = validate_input_contract(extracted)
        if not input_contract_valid:
            failures.add("input_contract_violation")

    if evidence_decode_valid and manifest is not None:
        adapter_id, subject_sha, specification_sha, artifact_paths, witnesses = fields
        adapter_binding_valid = adapter_id == manifest["adapter_id"]
        if not adapter_binding_valid:
            failures.add("adapter_binding_mismatch")
        if source is not None:
            source_binding_valid = subject_sha == _sha256(source)
            if not source_binding_valid:
                failures.add("source_binding_mismatch")
        if extraction_valid and version_two:
            input_binding_valid = manifest["solver_input"] == {
                "sha256": _sha256(extracted),
                "size_bytes": len(extracted),
            }
        elif extraction_valid:
            input_binding_valid = specification_sha == _sha256(extracted)
            if not input_binding_valid:
                failures.add("specification_binding_mismatch")
        if artifact_paths:
            failures.add("artifact_paths_not_empty")
        proof_witnesses = witnesses
        if version_two:
            reports, proof_witnesses = [], []
            for item in witnesses:
                is_report = (
                    type(item) is dict
                    and item.get("witness_type") == CORRESPONDENCE_WITNESS_TYPE
                )
                (reports if is_report else proof_witnesses).append(item)
            if len(reports) != 1 or not _sha256_hex(
                reports[0].get("statement_digest")
            ):
                proof_witnesses = []
        if len(proof_witnesses) != 1 or type(proof_witnesses[0]) is not dict:
            failures.add("witness_shape_invalid")
        else:
            witness = proof_witnesses[0]
            if (
                witness.get("witness_type") != policy["witness_type"]
                or not _sha256_hex(witness.get("statement_digest"))
            ):
                failures.add("witness_shape_invalid")
            elif artifact is not None:
                witness_binding_valid = witness["statement_digest"] == _sha256(artifact)
                if not witness_binding_valid:
                    failures.add("witness_digest_mismatch")
        witness_binding_valid = witness_binding_valid and not artifact_paths

    proof = None
    proof_envelope_valid = False
    if artifact is not None:
        proof = _proof_envelope(artifact)
        proof_envelope_valid = proof is not None
        if not proof_envelope_valid:
            failures.add("proof_envelope_invalid")

    consistency = {
        "capture_members_valid": capture_members_valid,
        "evidence_json_decode_valid": evidence_decode_valid,
        "adapter_binding_valid": adapter_binding_valid,
        "source_binding_valid": source_binding_valid,
        "input_binding_valid": input_binding_valid,
        "witness_binding_valid": witness_binding_valid,
        "input_contract_valid": input_contract_valid,
        "proof_envelope_valid": proof_envelope_valid,
    }
    capture = _report_capture(members)
    if version_two:
        capture["solver_input_sha256"] = (
            None if extracted is None else _sha256(extracted)
        )
    if manifest is not None:
        capture["adapter_id"] = manifest["adapter_id"]
    return {
        "members": members,
        "manifest": manifest,
        "capture": capture,
        "consistency": consistency,
    }, failures, extracted, proof


def _checker_report_skeleton(kind: str) -> dict:
    return {
        "kind": kind,
        "executable_sha256": None,
        "signature_manifest_sha256": None,
        "terminal_state": None,
        "exit_code": None,
        "stdout_exactly_correct": False,
        "stderr_empty": False,
    }


def _run_checker(
    policy: dict,
    checker_path: str,
    signature_root: str,
    extracted: bytes,
    proof: bytes,
    *,
    timeout_cap_ms: int | None = None,
    deadline: float | None = None,
) -> tuple[dict, set[str]]:
    checker = _checker_report_skeleton(policy["checker"]["kind"])
    failures: set[str] = set()
    try:
        executable_digest = _sha256_file(checker_path)
        checker["executable_sha256"] = executable_digest
    except OSError:
        executable_digest = None
    try:
        signature_digest = signature_manifest_digest(signature_root)
        checker["signature_manifest_sha256"] = signature_digest
    except ValueError:
        signature_digest = None
    if executable_digest != policy["checker"]["executable_sha256"]:
        failures.add("checker_pin_mismatch")
    if signature_digest != policy["checker"]["signature_manifest_sha256"]:
        failures.add("signature_pin_mismatch")
    if failures:
        return checker, failures
    if deadline is not None and deadline - time.monotonic() <= 0:
        checker["terminal_state"] = "timeout"
        failures.add("checker_timeout")
        return checker, failures
    if not (
        memory_bound_enforceable()
        and network_isolation_enforceable()
        and filesystem_write_isolation_enforceable()
        and filesystem_read_isolation_enforceable()
    ):
        failures.add("checker_resource_failure")
        return checker, failures

    try:
        with tempfile.TemporaryDirectory(prefix="mumei-artifact-recheck-") as temporary:
            temporary_path = Path(temporary)
            input_path = temporary_path / "input.smt2"
            proof_path = temporary_path / "proof.cpc"
            _write_restricted(input_path, extracted)
            _write_restricted(proof_path, proof)
            # Recompute immediately before dispatch so trusted-input drift
            # since the first consistency pass cannot silently enter the run.
            try:
                executable_now = _sha256_file(checker_path)
            except OSError:
                executable_now = None
            if executable_now != policy["checker"]["executable_sha256"]:
                failures.add("checker_pin_mismatch")
                return checker, failures
            try:
                signature_now = signature_manifest_digest(signature_root)
            except ValueError:
                signature_now = None
            if signature_now != policy["checker"]["signature_manifest_sha256"]:
                failures.add("signature_pin_mismatch")
                return checker, failures
            request_material = {
                "kind": policy["checker"]["kind"],
                "input_sha256": _sha256(extracted),
                "proof_sha256": _sha256(proof),
                "checker_sha256": checker["executable_sha256"],
                "signature_sha256": checker["signature_manifest_sha256"],
            }
            effective_timeout_ms = policy["checker"]["timeout_ms"]
            if timeout_cap_ms is not None:
                if timeout_cap_ms <= 0:
                    failures.add("checker_timeout")
                    return checker, failures
                effective_timeout_ms = min(effective_timeout_ms, timeout_cap_ms)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failures.add("checker_timeout")
                    return checker, failures
                effective_timeout_ms = min(
                    effective_timeout_ms, max(1, int(remaining * 1000))
                )
            request = AttemptExecutionRequest(
                _sha256(json.dumps(request_material, sort_keys=True).encode("utf-8")),
                1,
                effective_timeout_ms,
            )
            argv = (
                checker_path,
                "--require-proof-of-false",
                f"--include={os.path.join(signature_root, 'Cpc.eo')}",
                f"--reference={input_path}",
                str(proof_path),
            )
            run = AttemptRunner().run(
                request,
                argv,
                memory_bound_mb=policy["checker"]["memory_mb"],
                feed_bytes=b"",
                environment={},
                isolate_network=True,
                isolate_filesystem_write=True,
                isolate_filesystem_read=True,
                filesystem_read_extra_roots=(
                    os.path.realpath(signature_root),
                    os.path.realpath(temporary),
                ),
                disable_core_files=True,
            )
    except (OSError, ValueError):
        failures.add("checker_resource_failure")
        return checker, failures

    checker["terminal_state"] = run.record.state
    exit_code = None
    if run.record.state == "exited" and run.record.events:
        exit_code = run.record.events[-1].exit_code
    checker["exit_code"] = exit_code
    checker["stdout_exactly_correct"] = run.complete and run.stdout == b"correct\n"
    checker["stderr_empty"] = run.stderr_complete and run.stderr == b""
    if run.record.state == "timed_out":
        failures.add("checker_timeout")
    elif run.record.state == "cancelled":
        failures.add("checker_cancelled")
    elif run.record.state != "exited":
        failures.add("checker_resource_failure")
    elif exit_code != 0:
        failures.add("checker_nonzero_exit")
    if not run.complete:
        failures.add("checker_resource_failure")
    elif run.stdout != b"correct\n":
        failures.add("checker_output_mismatch")
    if not run.stderr_complete:
        failures.add("checker_resource_failure")
    elif run.stderr:
        failures.add("checker_stderr_nonempty")
    return checker, failures


def build_external_artifact_recheck_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser(prog="external-artifact-recheck")
    parser.description = (
        "Validate an external artifact capture bundle under a consumer-owned "
        "policy, run its pinned checker once when bindings hold, and emit a bounded "
        "recheck report. This is not Evidence acceptance or proof-grade authority."
    )
    parser.add_argument("--bundle", required=True, metavar="DIR", help="Capture bundle directory (absolute path).")
    parser.add_argument("--policy", required=True, metavar="PATH", help="Consumer policy JSON (absolute regular-file path).")
    parser.add_argument("--checker", required=True, metavar="PATH", help="Pinned checker executable (absolute regular-file path).")
    parser.add_argument("--checker-signature-root", required=True, metavar="DIR", help="Pinned checker signature root directory (absolute path).")
    parser.add_argument("--output", metavar="PATH", help="Write the recheck report JSON here instead of stdout.")
    return parser


def _validate_cli_paths(args: argparse.Namespace) -> None:
    for name, path, predicate in (
        ("--bundle", args.bundle, lambda: Path(args.bundle).is_dir() and not Path(args.bundle).is_symlink()),
        ("--policy", args.policy, lambda: Path(args.policy).is_file() and not Path(args.policy).is_symlink()),
        ("--checker", args.checker, lambda: Path(args.checker).is_file() and not Path(args.checker).is_symlink()),
        ("--checker-signature-root", args.checker_signature_root, lambda: Path(args.checker_signature_root).is_dir() and not Path(args.checker_signature_root).is_symlink()),
    ):
        if not os.path.isabs(path) or "\x00" in path or not predicate():
            raise ValueError(f"{name} requires an absolute existing input path")
    if args.output is not None:
        if not os.path.isabs(args.output) or "\x00" in args.output:
            raise ValueError("--output requires an absolute path")
        declared = [
            args.policy,
            args.checker,
            *(str(Path(args.bundle) / name) for name in CAPTURE_FILENAMES_V2),
        ]
        for path in declared:
            if os.path.realpath(path) == os.path.realpath(args.output) or (
                os.path.exists(path)
                and os.path.exists(args.output)
                and os.path.samefile(path, args.output)
            ):
                raise ValueError("--output must not overwrite a declared input")
        output_real = os.path.realpath(args.output)
        for directory in (args.bundle, args.checker_signature_root):
            root = os.path.realpath(directory)
            try:
                inside = os.path.commonpath((output_real, root)) == root
            except ValueError:
                inside = False
            if inside:
                raise ValueError("--output must not overwrite a declared input")


def run_external_artifact_recheck(
    args: argparse.Namespace,
    *,
    timeout_cap_ms: int | None = None,
    deadline: float | None = None,
) -> tuple[dict, bool]:
    _validate_cli_paths(args)
    policy = _load_policy(args.policy)
    evaluation, failures, extracted, proof = evaluate_capture_and_policy(
        Path(args.bundle), policy
    )
    checker = _checker_report_skeleton(policy["checker"]["kind"])
    consistency_valid = all(evaluation["consistency"].values())
    if consistency_valid and not failures:
        checker, checker_failures = _run_checker(
            policy,
            args.checker,
            args.checker_signature_root,
            extracted,
            proof,
            timeout_cap_ms=timeout_cap_ms,
            deadline=deadline,
        )
        failures.update(checker_failures)
    report = {
        "schema_version": (
            REPORT_SCHEMA_V2
            if policy["schema_version"] == POLICY_SCHEMA_V2
            else REPORT_SCHEMA
        ),
        "outcome": "not_rechecked",
        "capture": evaluation["capture"],
        "consistency": evaluation["consistency"],
        "checker": checker,
        "failure_reasons": sorted(failures, key=FAILURE_ORDER.__getitem__),
        "checks_not_performed": list(CHECKS_NOT_PERFORMED),
    }
    rechecked = consistency_valid and not failures
    if rechecked:
        report["outcome"] = "rechecked"
    return report, rechecked


def main_external_artifact_recheck(args: argparse.Namespace | None = None) -> int:
    if args is None:
        args = build_external_artifact_recheck_parser().parse_args()
    try:
        report, rechecked = run_external_artifact_recheck(args)
        document = json.dumps(report, indent=2, sort_keys=True) + "\n"
        if args.output is not None:
            Path(args.output).write_text(document, encoding="utf-8")
        else:
            sys.stdout.write(document)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        print(f"external-artifact-recheck: {exc}", file=sys.stderr)
        sys.exit(1)
    return 0 if rechecked else 1

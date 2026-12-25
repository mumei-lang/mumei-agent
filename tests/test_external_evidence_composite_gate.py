"""Composite consumer gate over two-stage packages, with fake solver, Core and checker."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

import agent.external_artifact_recheck as recheck
import agent.external_evidence_composite_gate as gate
from agent import semantic_correspondence_recheck as correspondence
from tests.test_cvc5cpc_adapter import fake_cvc5
from tests.test_cvc5cpc_two_stage import (
    FIXTURE,
    PROOF_WITNESS,
    REPO_ROOT,
    REPORT_WITNESS,
    _rewrite_evidence,
    _rewrite_manifest,
    fake_core,
    run_wrapper,
    sha,
)
from tests.test_external_artifact_recheck import (
    policy_for,
    requires_checker_boundary,
)

SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "schema"
        / "semantic-correspondence-composite-report-v1.schema.json"
    ).read_text()
)
REQUIREMENT_FINGERPRINT = "a" * 64


def composite_policy() -> dict:
    validator = correspondence.evaluate_bundle(FIXTURE)["validator"]
    return {
        "schema_version": "mumei.semantic-correspondence-composite-policy/v1",
        "source_profile": "mumei.pure-i64-comparison-bitvector/v1",
        "validation_method": "independent-structural-reencoding/v1",
        "validation_report_schema": "mumei.semantic-correspondence-report/v1",
        "edge_correspondence": "validated_by_independent_structural_reencoding",
        "validator": {
            key: validator[key] for key in ("id", "version", "implementation_sha256")
        },
        "witness_types": {
            "proof_artifact": PROOF_WITNESS,
            "correspondence_report": REPORT_WITNESS,
        },
        "adapter": {"id": "cvc5cpc", "version": "0.2.0", "protocol_version": "1"},
        "tool": {"name": "cvc5", "version": "9.9-test"},
    }


class Consumer:
    """One produced package plus the consumer's own policies and tools."""

    def __init__(self, root: Path, bundle: Path = FIXTURE):
        self.root = root
        self.core = fake_core(root, requirement_fingerprint=REQUIREMENT_FINGERPRINT)
        cvc5, _record = fake_cvc5(root)
        process, self.package = run_wrapper(root, cvc5, core=self.core, bundle=bundle)
        assert process.returncode == 0, process.stderr
        artifact_policy, self.artifact_policy, self.checker, self.signature = (
            policy_for(root)
        )
        artifact_policy["schema_version"] = recheck.POLICY_SCHEMA_V2
        artifact_policy["input_extraction"] = {"kind": "solver-input-capture-member/v1"}
        self.artifact_policy.write_text(json.dumps(artifact_policy))
        self.policy = root / "composite-policy.json"
        self.policy.write_text(json.dumps(composite_policy()))
        self.requirement = root / "consumer-requirement.json"
        self.write_requirement(["validated"])
        self.capture = self.package / "capture"
        self.correspondence = self.package / "correspondence"

    def write_requirement(self, statuses) -> None:
        self.requirement.write_text(
            json.dumps(
                {
                    "schema_version": "mumei.evidence-requirement/v1",
                    "correspondence_status": statuses,
                }
            )
        )

    def argv(self, **overrides) -> list[str]:
        values = {
            "package": self.package,
            "policy": self.policy,
            "artifact-policy": self.artifact_policy,
            "requirement": self.requirement,
            "core": self.core,
            "checker": self.checker,
            "checker-signature-root": self.signature,
            **overrides,
        }
        return [
            item
            for flag, value in values.items()
            for item in (f"--{flag}", str(value))
        ]

    def run(self, **overrides) -> dict:
        parser = gate.build_external_evidence_composite_gate_parser()
        report, established = gate.run_composite_gate(
            parser.parse_args(self.argv(**overrides))
        )
        jsonschema.validate(report, SCHEMA)
        assert established == (report["outcome"] == "established")
        return report


@pytest.fixture
def consumer(tmp_path):
    return Consumer(tmp_path)


def assert_rejected(report: dict, *reasons: str) -> None:
    assert report["outcome"] == "not_established"
    assert set(reasons) <= set(report["failure_reasons"]), report["failure_reasons"]
    assert report["semantic_correspondence"]["status"] == "not_established"
    assert "semantic_correspondence" in report["checks_not_performed"]


@requires_checker_boundary
def test_consistent_package_is_established_without_proof_authority(consumer):
    report = consumer.run()

    assert report["outcome"] == "established", report
    assert all(report["checks"].values())
    assert report["core_role"] == "evidence_representation_acceptance_only"
    assert "semantic_correspondence" not in report["checks_not_performed"]
    assert {
        "proof_grade",
        "core_foreign_proof_check",
        "core_acceptance_authority",
    } <= set(report["checks_not_performed"])
    assert report["digests"]["solver_input"] == sha(
        (FIXTURE / "solver-input.smt2").read_bytes()
    )
    assert str(consumer.root) not in json.dumps(report)
    assert consumer.run() == report


def _edit_json(path: Path, change) -> None:
    document = json.loads(path.read_bytes())
    change(document)
    path.write_text(json.dumps(document))


def _append(path: Path, data: bytes = b"\n") -> None:
    path.write_bytes(path.read_bytes() + data)


def _replace(path: Path, old: bytes, new: bytes) -> None:
    data = path.read_bytes()
    assert old in data
    path.write_bytes(data.replace(old, new, 1))


def _evidence(change):
    """Mutate the Evidence and rebind every record a producer could rebind."""

    def mutate(consumer):
        _rewrite_evidence(consumer.capture, change)
        data = (consumer.capture / "evidence.json").read_bytes()
        acceptance = consumer.package / "acceptance"
        (acceptance / "evidence.json").write_bytes(data)
        _edit_json(
            acceptance / "acceptance.json",
            lambda record: record.update(evidence_fingerprint=sha(data)),
        )

    return mutate


def _rebind_bundle(bundle: Path) -> None:
    def rebind(manifest):
        for key, name in (
            ("source", "source.mm"),
            ("semantic_contract", "semantic-contract.json"),
            ("solver_input", "solver-input.smt2"),
        ):
            data = (bundle / name).read_bytes()
            manifest[key] = {"sha256": sha(data), "size_bytes": len(data)}

    _edit_json(bundle / "correspondence-manifest.json", rebind)


def _weakened_input(consumer):
    _replace(consumer.correspondence / "solver-input.smt2", b"bvslt", b"bvult")
    _rebind_bundle(consumer.correspondence)


def _foreign_capture_member(name: str, member: str):
    """A self-consistent capture whose bytes differ from the validated bundle."""

    def mutate(consumer):
        path = consumer.capture / name
        _append(path, b"\n")
        data = path.read_bytes()
        _rewrite_manifest(
            consumer.capture,
            lambda manifest: manifest[member].update(
                sha256=sha(data), size_bytes=len(data)
            ),
        )

    return mutate


def _witness(index: int):
    return _evidence(
        lambda e: e["external_witnesses"][index].update(statement_digest="0" * 64)
    )


NEGATIVES = {
    "mutated-source": (
        lambda c: _replace(c.correspondence / "source.mm", b"{ 0 }", b"{ 1 }"),
        ("correspondence_not_validated", "byte_chain_mismatch"),
    ),
    "mutated-contract": (
        lambda c: _edit_json(
            c.correspondence / "semantic-contract.json",
            lambda d: d.update(obligation_id="other"),
        ),
        ("correspondence_not_validated", "evidence_binding_mismatch"),
    ),
    "weakened-solver-input": (
        _weakened_input,
        (
            "correspondence_not_validated",
            "validation_report_mismatch",
            "byte_chain_mismatch",
        ),
    ),
    "forged-report": (
        lambda c: _append(c.package / "validation-report.json"),
        ("validation_report_mismatch",),
    ),
    "capture-source": (
        _foreign_capture_member("source.mm", "source"),
        ("byte_chain_mismatch", "artifact_not_rechecked"),
    ),
    "capture-solver-input": (
        _foreign_capture_member("solver-input.smt2", "solver_input"),
        ("byte_chain_mismatch",),
    ),
    "tampered-artifact": (
        lambda c: _replace(c.capture / "artifact.bin", b" false ", b" true "),
        ("artifact_not_rechecked", "witness_mismatch"),
    ),
    "proof-witness-digest": (_witness(0), ("witness_mismatch",)),
    "report-witness-digest": (_witness(1), ("witness_mismatch",)),
    "witness-missing": (
        _evidence(lambda e: e["external_witnesses"].pop()),
        ("witness_mismatch", "artifact_not_rechecked"),
    ),
    "witness-extra": (
        _evidence(
            lambda e: e["external_witnesses"].append(e["external_witnesses"][0])
        ),
        ("witness_mismatch",),
    ),
    "status-assumed": (
        _evidence(lambda e: e["correspondence"].update(status="assumed")),
        ("evidence_correspondence_mismatch",),
    ),
    "edge-value": (
        _evidence(
            lambda e: e["edge_classification"].update(correspondence="validated")
        ),
        ("evidence_correspondence_mismatch",),
    ),
    "assumption-dropped": (
        _evidence(lambda e: e.update(assumptions=[])),
        ("evidence_correspondence_mismatch",),
    ),
    "exclusion-dropped": (
        _evidence(lambda e: e["exclusions"].pop()),
        ("evidence_correspondence_mismatch",),
    ),
    "solver-input-as-specification": (
        _evidence(
            lambda e: e["specification"].update(
                sha256=sha((FIXTURE / "solver-input.smt2").read_bytes())
            )
        ),
        ("evidence_binding_mismatch",),
    ),
    "subject": (
        _evidence(lambda e: e["subject"].update(sha256="0" * 64)),
        ("evidence_binding_mismatch",),
    ),
    "obligation": (
        _evidence(lambda e: e.update(obligation_id="other")),
        ("evidence_binding_mismatch",),
    ),
    "result": (
        _evidence(lambda e: e.update(result="refuted")),
        ("evidence_binding_mismatch",),
    ),
    "tool-version": (
        _evidence(lambda e: e["provenance"]["tool"].update(version="1.0")),
        ("provenance_mismatch",),
    ),
    "adapter-version": (
        _evidence(lambda e: e["provenance"]["adapter"].update(version="9")),
        ("provenance_mismatch",),
    ),
    "acceptance-evidence": (
        lambda c: _append(c.package / "acceptance" / "evidence.json"),
        ("acceptance_record_mismatch",),
    ),
    "acceptance-requirement-pin": (
        lambda c: _edit_json(
            c.package / "acceptance" / "acceptance.json",
            lambda d: d.pop("requirement_fingerprint"),
        ),
        ("acceptance_record_mismatch",),
    ),
    "capture-evidence-digest": (
        lambda c: _append(c.capture / "evidence.json"),
        ("artifact_not_rechecked",),
    ),
    "manifest-adapter": (
        lambda c: _rewrite_manifest(c.capture, lambda m: m.update(adapter_id="other")),
        ("provenance_mismatch",),
    ),
    "acceptance-verdict": (
        lambda c: _edit_json(
            c.package / "acceptance" / "acceptance.json",
            lambda d: d.update(verdict="rejected"),
        ),
        ("acceptance_record_mismatch",),
    ),
}


@pytest.mark.parametrize("name", list(NEGATIVES))
def test_any_broken_link_is_not_established(consumer, name):
    mutate, reasons = NEGATIVES[name]
    mutate(consumer)

    assert_rejected(consumer.run(), *reasons)


@pytest.mark.parametrize(
    "member",
    [
        "validation-report.json",
        "correspondence/semantic-contract.json",
        "capture/solver-input.smt2",
        "capture/artifact.bin",
        "acceptance/acceptance.json",
    ],
)
@pytest.mark.parametrize("damage", ["missing", "symlink", "extra"])
def test_package_layout_is_closed(consumer, member, damage):
    path = consumer.package / member
    if damage == "extra":
        (path.parent / "extra").write_text("x")
    else:
        copy = consumer.root / "copy"
        shutil.copy(path, copy)
        path.unlink()
        if damage == "symlink":
            path.symlink_to(copy)

    report = consumer.run()

    assert_rejected(report, "invalid_package_member")
    assert report["failure_reasons"] == ["invalid_package_member"]
    assert not any(report["checks"].values())


def test_symlinked_package_directory_is_refused(consumer):
    moved = consumer.root / "moved"
    consumer.capture.rename(moved)
    consumer.capture.symlink_to(moved)

    assert_rejected(consumer.run(), "invalid_package_member")


@pytest.mark.parametrize(
    "statuses",
    [["validated", "assumed"], ["assumed"], [], "validated"],
    ids=["widened", "assumed", "empty", "string"],
)
def test_consumer_requirement_must_opt_into_validated_only(consumer, statuses):
    consumer.write_requirement(statuses)

    assert_rejected(consumer.run(), "requirement_not_opted_in")


@pytest.mark.parametrize(
    "core",
    [
        {"verdict": "rejected", "exit_code": 1},
        {"evidence_fingerprint": "0" * 64},
        {"requirement_fingerprint": None},
    ],
    ids=["rejected", "other-bytes", "no-requirement-pin"],
)
def test_consumer_core_verdict_overrides_recorded_acceptance(consumer, core):
    other = consumer.root / "consumer-core"
    other.mkdir()
    script = fake_core(
        other, **{"requirement_fingerprint": REQUIREMENT_FINGERPRINT, **core}
    )

    report = consumer.run(core=script)

    assert_rejected(report, "core_not_accepted")
    assert report["checks"]["acceptance_record_consistent"]


@pytest.mark.parametrize("field", ["id", "version", "implementation_sha256"])
def test_validator_must_match_the_consumer_pin(consumer, field):
    value = "0" * 64 if field == "implementation_sha256" else "other"
    _edit_json(consumer.policy, lambda p: p["validator"].update({field: value}))

    assert_rejected(consumer.run(), "validator_identity_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.pop("tool"),
        lambda p: p.update(extra=1),
        lambda p: p.update(validation_method="other"),
        lambda p: p["validator"].update(implementation_sha256=None),
        lambda p: p["validator"].update(implementation_sha256="x"),
        lambda p: p["witness_types"].update(correspondence_report="other"),
        lambda p: p["witness_types"].update(proof_artifact="other.proof/v1"),
    ],
    ids=[
        "missing",
        "extra",
        "method",
        "null-validator",
        "bad-validator",
        "report-witness-type",
        "proof-witness-type",
    ],
)
def test_composite_policy_is_closed(consumer, change):
    _edit_json(consumer.policy, change)

    with pytest.raises(ValueError):
        consumer.run()


@requires_checker_boundary
def test_valid_proof_over_a_weakened_input_is_not_established(consumer):
    _weakened_input(consumer)
    problem = (consumer.correspondence / "solver-input.smt2").read_bytes()
    (consumer.capture / "solver-input.smt2").write_bytes(problem)
    _rewrite_manifest(
        consumer.capture,
        lambda m: m["solver_input"].update(
            sha256=sha(problem), size_bytes=len(problem)
        ),
    )
    forged = correspondence.evaluate_bundle(consumer.correspondence)
    forged.update(outcome="validated", failure_reasons=[])
    report_bytes = (json.dumps(forged, indent=2, sort_keys=True) + "\n").encode()
    (consumer.package / "validation-report.json").write_bytes(report_bytes)
    _evidence(
        lambda e: e["external_witnesses"][1].update(statement_digest=sha(report_bytes))
    )(consumer)

    report = consumer.run()

    assert_rejected(report, "correspondence_not_validated")
    assert report["checks"]["artifact_rechecked"]
    assert report["checks"]["core_accepted"]


@pytest.mark.parametrize(
    "flag",
    [
        "policy",
        "artifact-policy",
        "requirement",
        "core",
        "checker",
        "checker-signature-root",
    ],
)
def test_consumer_inputs_cannot_come_from_the_package(consumer, flag):
    inside = consumer.capture if flag == "checker-signature-root" else None
    inside = inside or consumer.package / "acceptance" / "requirement.json"

    with pytest.raises(ValueError, match="producer package"):
        consumer.run(**{flag: inside})


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r["checks_not_performed"].append("semantic_correspondence"),
        lambda r: r["checks_not_performed"].remove("proof_grade"),
        lambda r: r["checks_not_performed"].append("free text"),
        lambda r: r.update(artifact_recheck_failure_reasons=["free_text"]),
        lambda r: r["checks"].update(core_accepted=False),
    ],
    ids=["contradiction", "dropped-limit", "open-limit", "open-reason", "false-check"],
)
def test_report_schema_is_closed(consumer, change):
    report = consumer.run()
    report.update(outcome="established", failure_reasons=[])
    report["checks"] = dict.fromkeys(report["checks"], True)
    report["artifact_recheck_failure_reasons"] = []
    report["semantic_correspondence"]["status"] = "validated_by_validation_method"
    report["checks_not_performed"] = list(gate.CHECKS_NOT_PERFORMED)
    jsonschema.validate(report, SCHEMA)

    change(report)

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(report, SCHEMA)


def test_agent_command_dispatches_the_gate(consumer):
    _append(consumer.package / "validation-report.json")

    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "external-evidence-composite-gate",
            *consumer.argv(),
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        timeout=60,
    )

    assert process.returncode == 1, process.stderr
    assert json.loads(process.stdout)["outcome"] == "not_established"


def test_v1_artifact_policy_is_refused(consumer, tmp_path):
    other = tmp_path / "v1"
    other.mkdir()
    _policy, path, _checker, _signature = policy_for(other)

    with pytest.raises(ValueError):
        consumer.run(**{"artifact-policy": path})


def test_cli_writes_a_new_report_outside_the_package(consumer, capsys):
    def main(**overrides):
        parser = gate.build_external_evidence_composite_gate_parser()
        return gate.main_external_evidence_composite_gate(
            parser.parse_args(consumer.argv(**overrides))
        )

    output = consumer.root / "report.json"
    _append(consumer.package / "validation-report.json")

    assert main(output=output) == 1
    written = output.read_bytes()
    assert json.loads(written)["outcome"] == "not_established"

    for refused in (output, consumer.capture / "report.json"):
        assert main(output=refused) == 1
    assert output.read_bytes() == written
    assert not (consumer.capture / "report.json").exists()
    assert "--output" in capsys.readouterr().err


@requires_checker_boundary
def test_cli_exit_status_is_zero_only_when_established(consumer, capsys):
    parser = gate.build_external_evidence_composite_gate_parser()

    code = gate.main_external_evidence_composite_gate(
        parser.parse_args(consumer.argv())
    )

    assert code == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "established"


@pytest.mark.parametrize(
    "value",
    [0, -1, True, gate.MAX_TIMEOUT_MS + 1],
    ids=["zero", "negative", "bool", "too-large"],
)
def test_invalid_gate_timeout_is_refused(consumer, value):
    parser = gate.build_external_evidence_composite_gate_parser()
    args = parser.parse_args(consumer.argv())
    args.timeout_ms = value
    with pytest.raises(ValueError):
        gate.run_composite_gate(args)


def test_overall_gate_timeout_fails_closed_and_skips_later_lanes(
    consumer, monkeypatch
):
    # Deadline set at t=100.0 + 0.5 = 100.5; second call jumps past deadline.
    ticks = iter([100.0, 101.0])
    monkeypatch.setattr(gate.time, "monotonic", lambda: next(ticks, 102.0))
    called = {"recheck": False, "core": False}

    def fail_recheck(*_args, **_kwargs):
        called["recheck"] = True
        raise AssertionError("artifact recheck must not run after gate timeout")

    def fail_core(*_args, **_kwargs):
        called["core"] = True
        raise AssertionError("core accept must not run after gate timeout")

    monkeypatch.setattr(gate, "_recheck_artifact", fail_recheck)
    monkeypatch.setattr(gate, "_core_accepts", fail_core)

    parser = gate.build_external_evidence_composite_gate_parser()
    args = parser.parse_args([*consumer.argv(), "--timeout-ms", "500"])
    report, established = gate.run_composite_gate(args)
    jsonschema.validate(report, SCHEMA)

    assert not established
    assert_rejected(report, "gate_timeout")
    assert not called["recheck"]
    assert not called["core"]


def test_overall_gate_timeout_caps_downstream_lanes(consumer, monkeypatch):
    seen = {}

    def fake_recheck(_workspace, _members, _policy, _args, *, deadline=None):
        seen["artifact_deadline"] = deadline
        return {"failure_reasons": []}, True

    def fake_core(_core, _requirement, _evidence, *, timeout_ms=gate.CORE_TIMEOUT_MS):
        seen["core_timeout_ms"] = timeout_ms
        return True

    monkeypatch.setattr(gate, "_recheck_artifact", fake_recheck)
    monkeypatch.setattr(gate, "_core_accepts", fake_core)

    parser = gate.build_external_evidence_composite_gate_parser()
    args = parser.parse_args([*consumer.argv(), "--timeout-ms", "2000"])
    report, established = gate.run_composite_gate(args)
    jsonschema.validate(report, SCHEMA)

    assert established
    assert seen["artifact_deadline"] is not None
    assert 1 <= seen["core_timeout_ms"] <= 2000


def test_artifact_checker_is_not_spawned_when_deadline_expires_during_prep(
    consumer, monkeypatch
):
    # Deadline expires during artifact prep, right before AttemptRunner.run.
    spawned = {"called": False}
    now = {"t": 100.0}
    orig_eval = gate.artifact_recheck.evaluate_capture_and_policy

    def slow_eval(*args, **kwargs):
        result = orig_eval(*args, **kwargs)
        now["t"] = 200.0
        return result

    def fail_runner_run(*_args, **_kwargs):
        spawned["called"] = True
        raise AssertionError("checker must not be spawned after deadline")

    monkeypatch.setattr(gate.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(
        gate.artifact_recheck, "evaluate_capture_and_policy", slow_eval
    )
    monkeypatch.setattr(gate.artifact_recheck.AttemptRunner, "run", fail_runner_run)

    parser = gate.build_external_evidence_composite_gate_parser()
    args = parser.parse_args([*consumer.argv(), "--timeout-ms", "5000"])
    report, established = gate.run_composite_gate(args)
    jsonschema.validate(report, SCHEMA)

    assert not established
    assert not spawned["called"]
    assert "artifact_not_rechecked" in report["failure_reasons"]
    assert "gate_timeout" in report["failure_reasons"]
    assert "checker_timeout" in report["artifact_recheck_failure_reasons"]


# Gate #4: Opt-in producer signature and key revocation verification


def _ed25519_keypair(seed_byte: int) -> tuple[str, str]:
    """Deterministic (secret_hex, public_hex) Ed25519 keypair for tests."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        PublicFormat,
    )

    seed = bytes([seed_byte]) * 32
    priv = Ed25519PrivateKey.from_private_bytes(seed)
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return seed.hex(), pub.hex()


def _sign_bytes(
    data: bytes,
    secret_hex: str,
    key_id: str,
    *,
    produced_at: str | None = None,
) -> dict:
    from agent.core_evidence import sign_producer_record

    envelope = sign_producer_record(data, secret_hex, key_id)
    if produced_at is not None:
        envelope["produced_at"] = produced_at
    return envelope


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return path


def _setup_signed_consumer(
    consumer: Consumer,
    *,
    key_id: str = "producer-key-1",
    produced_at: str | None = "2026-12-25T10:00:00Z",
    revoked_keys: list[str] | None = None,
    revocation_v2: bool = False,
    list_version: int = 3,
    rev_not_after: str = "2026-12-26T00:00:00Z",
    registry_entries: dict | None = None,
) -> dict:
    prod_sec, prod_pub = _ed25519_keypair(0x11)
    root_sec, root_pub = _ed25519_keypair(0x22)
    evidence_bytes = (consumer.capture / "evidence.json").read_bytes()
    sig_envelope = _sign_bytes(
        evidence_bytes, prod_sec, key_id, produced_at=produced_at
    )
    sig_path = _write_json(consumer.root / "producer-sig.json", sig_envelope)

    if revocation_v2:
        rev_doc = {
            "schema_version": "mumei.key-revocation-list/v2",
            "list_version": list_version,
            "issued_at": "2026-12-25T00:00:00Z",
            "not_after": rev_not_after,
            "revoked_keys": revoked_keys or [],
        }
    else:
        rev_doc = {
            "schema_version": "mumei.key-revocation-list/v1",
            "revoked_keys": revoked_keys or [],
        }
    rev_path = _write_json(consumer.root / "revocation-list.json", rev_doc)
    rev_sig_path = _write_json(
        consumer.root / "revocation-sig.json",
        _sign_bytes(rev_path.read_bytes(), root_sec, "root-key-1"),
    )

    if registry_entries is None:
        registry_entries = {
            key_id: {
                "principal": "pilot-producer",
                "not_before": "2026-12-01T00:00:00Z",
                "not_after": "2027-01-01T00:00:00Z",
            }
        }
    reg_doc = {
        "schema_version": "mumei.producer-key-registry/v1",
        "registry": registry_entries,
    }
    reg_path = _write_json(consumer.root / "key-registry.json", reg_doc)
    reg_sig_path = _write_json(
        consumer.root / "registry-sig.json",
        _sign_bytes(reg_path.read_bytes(), root_sec, "root-key-1"),
    )
    return {
        "prod_sec": prod_sec,
        "prod_pub": prod_pub,
        "root_sec": root_sec,
        "root_pub": root_pub,
        "key_id": key_id,
        "sig_path": sig_path,
        "rev_path": rev_path,
        "rev_sig_path": rev_sig_path,
        "reg_path": reg_path,
        "reg_sig_path": reg_sig_path,
        "ref_time": "2026-12-25T10:05:00Z",
    }


@requires_checker_boundary
def test_valid_producer_signature_is_established(consumer):
    ctx = _setup_signed_consumer(consumer)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
        }
    )

    assert report["outcome"] == "established", report
    assert report["checks"]["producer_signature_valid"] is True
    assert report["digests"]["producer_signature"] == sha(ctx["sig_path"].read_bytes())
    assert "producer_authenticity" not in report["checks_not_performed"]
    assert {
        "key_authenticity",
        "key_revocation",
        "freshness",
        "proof_grade",
        "core_acceptance_authority",
    } <= set(report["checks_not_performed"])


@requires_checker_boundary
def test_valid_full_signature_registry_revocation_and_freshness_chain(consumer):
    ctx = _setup_signed_consumer(consumer, revocation_v2=True, list_version=5)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "key-registry": ctx["reg_path"],
            "registry-signature": ctx["reg_sig_path"],
            "registry-key": ctx["root_pub"],
            "revocation-list": ctx["rev_path"],
            "revocation-signature": ctx["rev_sig_path"],
            "revocation-key": ctx["root_pub"],
            "min-revocation-version": 5,
            "reference-time": ctx["ref_time"],
            "max-age-seconds": 600,
        }
    )

    assert report["outcome"] == "established", report
    for check in (
        "producer_signature_valid",
        "producer_key_pinned",
        "producer_key_authentic",
        "producer_key_not_revoked",
        "revocation_list_current",
        "producer_signature_fresh",
    ):
        assert report["checks"][check] is True
    assert report["digests"]["producer_signature"] == sha(ctx["sig_path"].read_bytes())
    assert report["digests"]["revocation_list"] == sha(ctx["rev_path"].read_bytes())
    assert report["digests"]["key_registry"] == sha(ctx["reg_path"].read_bytes())
    for performed in (
        "producer_authenticity",
        "key_authenticity",
        "key_revocation",
        "freshness",
    ):
        assert performed not in report["checks_not_performed"]
    assert {
        "proof_grade",
        "core_foreign_proof_check",
        "core_acceptance_authority",
        "claim_truth",
    } <= set(report["checks_not_performed"])


@requires_checker_boundary
def test_missing_producer_signature_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer)

    # Case 1: --producer-key supplied without --producer-signature
    report_omitted = consumer.run(**{"producer-key": ctx["prod_pub"]})
    assert_rejected(report_omitted, "producer_signature_missing")
    assert report_omitted["checks"]["producer_signature_valid"] is False
    assert report_omitted["digests"]["producer_signature"] is None
    assert "producer_authenticity" in report_omitted["checks_not_performed"]

    # Case 2: --producer-signature points to an absent path
    missing_path = consumer.root / "does-not-exist-sig.json"
    report_absent = consumer.run(
        **{
            "producer-signature": missing_path,
            "producer-key": ctx["prod_pub"],
        }
    )
    assert_rejected(report_absent, "producer_signature_missing")
    assert report_absent["checks"]["producer_signature_valid"] is False
    assert report_absent["digests"]["producer_signature"] is None


@requires_checker_boundary
def test_tampered_producer_signature_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer)
    # Flip a byte in the signature hex
    doc = json.loads(ctx["sig_path"].read_text())
    sig_hex = doc["signature"]
    flipped = ("0" if sig_hex[0] != "0" else "1") + sig_hex[1:]
    doc["signature"] = flipped
    _write_json(ctx["sig_path"], doc)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
        }
    )

    assert_rejected(report, "producer_signature_invalid")
    assert report["checks"]["producer_signature_valid"] is False
    assert "producer_authenticity" in report["checks_not_performed"]


@requires_checker_boundary
def test_wrong_producer_key_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer)
    _other_sec, other_pub = _ed25519_keypair(0x33)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": other_pub,
        }
    )

    assert_rejected(report, "producer_signature_invalid")
    assert report["checks"]["producer_signature_valid"] is False


@requires_checker_boundary
def test_subject_digest_mismatch_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer)
    wrong_sig = _write_json(
        consumer.root / "wrong-subject-sig.json",
        _sign_bytes(b"different evidence bytes", ctx["prod_sec"], ctx["key_id"]),
    )

    report = consumer.run(
        **{
            "producer-signature": wrong_sig,
            "producer-key": ctx["prod_pub"],
        }
    )

    assert_rejected(report, "producer_signature_invalid")
    assert report["checks"]["producer_signature_valid"] is False


@requires_checker_boundary
@pytest.mark.parametrize(
    "payload",
    [
        b"{not json",
        b"[]",
        b'{"schema_version": "foreign/v1"}',
        b"x" * (gate.MAX_DOCUMENT_BYTES + 1),
    ],
    ids=["bad-json", "non-object", "foreign-schema", "oversized"],
)
def test_malformed_or_oversized_producer_signature_fails_closed(consumer, payload):
    ctx = _setup_signed_consumer(consumer)
    bad_sig = consumer.root / "bad-sig.json"
    bad_sig.write_bytes(payload)

    report = consumer.run(
        **{
            "producer-signature": bad_sig,
            "producer-key": ctx["prod_pub"],
        }
    )

    assert_rejected(report, "producer_signature_invalid")
    assert report["checks"]["producer_signature_valid"] is False


@requires_checker_boundary
def test_unpinned_producer_key_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": "different-key-id",
        }
    )

    assert_rejected(report, "producer_key_pin_mismatch")
    assert report["checks"]["producer_signature_valid"] is True
    assert report["checks"]["producer_key_pinned"] is False


@requires_checker_boundary
def test_unregistered_producer_key_fails_closed(consumer):
    ctx = _setup_signed_consumer(
        consumer,
        registry_entries={
            "other-registered-key": {
                "principal": "other-producer",
                "not_before": "2026-12-01T00:00:00Z",
                "not_after": "2027-01-01T00:00:00Z",
            }
        },
    )

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "key-registry": ctx["reg_path"],
            "reference-time": ctx["ref_time"],
        }
    )

    assert_rejected(report, "producer_key_not_authentic")
    assert report["checks"]["producer_key_authentic"] is False


@requires_checker_boundary
@pytest.mark.parametrize(
    "ref_time",
    ["2026-11-30T23:59:59Z", "2027-01-02T00:00:00Z"],
    ids=["before-not-before", "after-not-after"],
)
def test_expired_or_not_yet_valid_registered_key_fails_closed(consumer, ref_time):
    ctx = _setup_signed_consumer(consumer)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "key-registry": ctx["reg_path"],
            "reference-time": ref_time,
        }
    )

    assert_rejected(report, "producer_key_not_authentic")
    assert report["checks"]["producer_key_authentic"] is False


@requires_checker_boundary
def test_tampered_key_registry_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer)
    # Tamper registry bytes after signing
    _append(ctx["reg_path"], b" ")

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "key-registry": ctx["reg_path"],
            "registry-signature": ctx["reg_sig_path"],
            "registry-key": ctx["root_pub"],
            "reference-time": ctx["ref_time"],
        }
    )

    assert_rejected(report, "key_registry_invalid")
    assert report["checks"]["producer_key_authentic"] is False


@requires_checker_boundary
@pytest.mark.parametrize("revocation_v2", [False, True], ids=["v1", "v2"])
def test_revoked_producer_key_fails_closed(consumer, revocation_v2):
    ctx = _setup_signed_consumer(
        consumer,
        revoked_keys=["producer-key-1"],
        revocation_v2=revocation_v2,
    )
    overrides = {
        "producer-signature": ctx["sig_path"],
        "producer-key": ctx["prod_pub"],
        "expected-producer-key": ctx["key_id"],
        "revocation-list": ctx["rev_path"],
    }
    if revocation_v2:
        overrides.update(
            {
                "revocation-signature": ctx["rev_sig_path"],
                "revocation-key": ctx["root_pub"],
                "min-revocation-version": 3,
                "reference-time": ctx["ref_time"],
            }
        )

    report = consumer.run(**overrides)

    assert_rejected(report, "producer_key_revoked")
    assert report["checks"]["producer_signature_valid"] is True
    assert report["checks"]["producer_key_not_revoked"] is False


@requires_checker_boundary
def test_revoked_key_with_forged_envelope_key_id_fails_closed(consumer):
    ctx = _setup_signed_consumer(
        consumer,
        revoked_keys=["producer-key-1"],
    )
    # Attacker rewrites unsigned producer_key_id to an unrevoked key id.
    forged = json.loads(ctx["sig_path"].read_text())
    forged["producer_key_id"] = "unrevoked-forged-key"
    _write_json(ctx["sig_path"], forged)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "revocation-list": ctx["rev_path"],
        }
    )

    assert_rejected(report, "producer_key_pin_mismatch")
    assert "producer_key_revoked" in report["failure_reasons"]
    assert report["checks"]["producer_key_pinned"] is False
    assert report["checks"]["producer_key_not_revoked"] is False


@requires_checker_boundary
def test_tampered_revocation_list_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer, revocation_v2=True)
    # Tamper revocation list after signing
    _append(ctx["rev_path"], b" ")

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "revocation-list": ctx["rev_path"],
            "revocation-signature": ctx["rev_sig_path"],
            "revocation-key": ctx["root_pub"],
        }
    )

    assert_rejected(report, "revocation_list_invalid")
    assert report["checks"]["producer_key_not_revoked"] is False


@requires_checker_boundary
def test_wrong_revocation_root_key_fails_closed(consumer):
    ctx = _setup_signed_consumer(consumer, revocation_v2=True)
    _other_sec, other_pub = _ed25519_keypair(0x44)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "revocation-list": ctx["rev_path"],
            "revocation-signature": ctx["rev_sig_path"],
            "revocation-key": other_pub,
        }
    )

    assert_rejected(report, "revocation_list_invalid")
    assert report["checks"]["producer_key_not_revoked"] is False


@requires_checker_boundary
def test_rolled_back_and_expired_v2_revocation_list_fail_closed(consumer):
    ctx = _setup_signed_consumer(
        consumer,
        revocation_v2=True,
        list_version=2,
        rev_not_after="2026-12-25T09:00:00Z",
    )

    report_rollback = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "revocation-list": ctx["rev_path"],
            "revocation-signature": ctx["rev_sig_path"],
            "revocation-key": ctx["root_pub"],
            "min-revocation-version": 5,
            "reference-time": "2026-12-25T08:00:00Z",
        }
    )
    assert_rejected(report_rollback, "revocation_list_not_current")
    assert report_rollback["checks"]["revocation_list_current"] is False

    report_expired = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "revocation-list": ctx["rev_path"],
            "revocation-signature": ctx["rev_sig_path"],
            "revocation-key": ctx["root_pub"],
            "min-revocation-version": 2,
            "reference-time": "2026-12-25T10:00:00Z",
        }
    )
    assert_rejected(report_expired, "revocation_list_not_current")
    assert report_expired["checks"]["revocation_list_current"] is False


@requires_checker_boundary
@pytest.mark.parametrize(
    "produced_at",
    ["2026-12-25T08:00:00Z", None],
    ids=["too-old", "missing-produced-at"],
)
def test_stale_producer_signature_fails_closed(consumer, produced_at):
    ctx = _setup_signed_consumer(consumer, produced_at=produced_at)

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "reference-time": "2026-12-25T10:00:00Z",
            "max-age-seconds": 300,
        }
    )

    assert_rejected(report, "producer_signature_stale")
    assert report["checks"]["producer_signature_fresh"] is False
    assert "freshness" in report["checks_not_performed"]


def test_invalid_package_with_opt_in_signature_still_validates_schema(consumer):
    ctx = _setup_signed_consumer(consumer)
    (consumer.package / "extra-file.txt").write_text("unexpected")

    report = consumer.run(
        **{
            "producer-signature": ctx["sig_path"],
            "producer-key": ctx["prod_pub"],
            "expected-producer-key": ctx["key_id"],
            "revocation-list": ctx["rev_path"],
        }
    )

    assert_rejected(report, "invalid_package_member")
    assert report["checks"]["package_members_valid"] is False
    assert report["checks"]["producer_signature_valid"] is False
    assert report["checks"]["producer_key_not_revoked"] is False


@pytest.mark.parametrize(
    "raw",
    [
        b"{invalid json",
        b"[]",
        b'{"schema_version": "mumei.key-revocation-list/v99", "revoked_keys": []}',
        b'{"schema_version": "mumei.key-revocation-list/v1", "revoked_keys": [], "extra": 1}',
        b'{"schema_version": "mumei.key-revocation-list/v1", "revoked_keys": [123]}',
        b'{"schema_version": "mumei.key-revocation-list/v1", "revoked_keys": [], "revoked_keys": []}',
        b'{"schema_version": "mumei.key-revocation-list/v2", "list_version": 0, "issued_at": "2026-12-25T00:00:00Z", "revoked_keys": []}',
        b'{"schema_version": "mumei.key-revocation-list/v2", "list_version": 1, "issued_at": "not-a-timestamp", "revoked_keys": []}',
    ],
    ids=[
        "bad-json",
        "non-object",
        "wrong-schema",
        "extra-field",
        "non-string-key",
        "duplicate-key",
        "zero-version",
        "bad-timestamp",
    ],
)
def test_malformed_revocation_list_is_refused(consumer, raw):
    ctx = _setup_signed_consumer(consumer)
    bad_rev = consumer.root / "bad-revocation.json"
    bad_rev.write_bytes(raw)

    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "expected-producer-key": ctx["key_id"],
                "revocation-list": bad_rev,
            }
        )


@pytest.mark.parametrize(
    "raw",
    [
        b"{invalid json",
        b'{"schema_version": "mumei.producer-key-registry/v1", "registry": {}}',
        b'{"schema_version": "mumei.producer-key-registry/v1", "registry": {"k": {"principal": "p", "not_before": "2027-01-01T00:00:00Z", "not_after": "2026-01-01T00:00:00Z"}}}',
        b'{"schema_version": "mumei.producer-key-registry/v1", "registry": {"k": {"principal": "p", "not_before": "2026-01-01T00:00:00Z", "not_after": "2027-01-01T00:00:00Z"}, "k": {"principal": "p2", "not_before": "2026-01-01T00:00:00Z", "not_after": "2027-01-01T00:00:00Z"}}}',
    ],
    ids=["bad-json", "empty-registry", "inverted-window", "duplicate-key"],
)
def test_malformed_key_registry_is_refused(consumer, raw):
    ctx = _setup_signed_consumer(consumer)
    bad_reg = consumer.root / "bad-registry.json"
    bad_reg.write_bytes(raw)

    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "expected-producer-key": ctx["key_id"],
                "key-registry": bad_reg,
                "reference-time": ctx["ref_time"],
            }
        )


def test_producer_signature_option_dependencies_and_containment_are_enforced(
    consumer,
):
    ctx = _setup_signed_consumer(consumer)

    # --producer-signature without --producer-key
    with pytest.raises(ValueError):
        consumer.run(**{"producer-signature": ctx["sig_path"]})

    # --revocation-list without --producer-key
    with pytest.raises(ValueError):
        consumer.run(**{"revocation-list": ctx["rev_path"]})

    # Invalid --producer-key hex
    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": "not-hex",
            }
        )

    # --revocation-list without --expected-producer-key
    with pytest.raises(ValueError, match="expected-producer-key"):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "revocation-list": ctx["rev_path"],
            }
        )

    # --key-registry without --expected-producer-key
    with pytest.raises(ValueError, match="expected-producer-key"):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "key-registry": ctx["reg_path"],
                "reference-time": ctx["ref_time"],
            }
        )

    # --revocation-signature without --revocation-key
    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "expected-producer-key": ctx["key_id"],
                "revocation-list": ctx["rev_path"],
                "revocation-signature": ctx["rev_sig_path"],
            }
        )

    # --key-registry without --reference-time
    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "expected-producer-key": ctx["key_id"],
                "key-registry": ctx["reg_path"],
            }
        )

    # --min-revocation-version with v1 revocation list
    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "expected-producer-key": ctx["key_id"],
                "revocation-list": ctx["rev_path"],
                "revocation-signature": ctx["rev_sig_path"],
                "revocation-key": ctx["root_pub"],
                "min-revocation-version": 1,
                "reference-time": ctx["ref_time"],
            }
        )

    # Trust anchor inside --package is refused
    inside_rev = consumer.package / "revocation-inside.json"
    shutil.copy2(ctx["rev_path"], inside_rev)
    with pytest.raises(ValueError, match="producer package"):
        consumer.run(
            **{
                "producer-signature": ctx["sig_path"],
                "producer-key": ctx["prod_pub"],
                "expected-producer-key": ctx["key_id"],
                "revocation-list": inside_rev,
            }
        )
    inside_rev.unlink()

    # Valid symlink and dangling symlink for --producer-signature are refused
    valid_link = consumer.root / "sig-link.json"
    valid_link.symlink_to(ctx["sig_path"])
    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": valid_link,
                "producer-key": ctx["prod_pub"],
            }
        )
    dangling_link = consumer.root / "sig-dangling.json"
    dangling_link.symlink_to(consumer.root / "no-such-target.json")
    with pytest.raises(ValueError):
        consumer.run(
            **{
                "producer-signature": dangling_link,
                "producer-key": ctx["prod_pub"],
            }
        )


def test_producer_signature_fifo_is_refused_without_blocking(consumer):
    import os

    ctx = _setup_signed_consumer(consumer)
    fifo = consumer.root / "sig.fifo"
    os.mkfifo(fifo)
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "external-evidence-composite-gate",
            *consumer.argv(
                **{
                    "producer-signature": fifo,
                    "producer-key": ctx["prod_pub"],
                }
            ),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert process.returncode == 1
    assert "--producer-signature" in process.stderr


@requires_checker_boundary
def test_cli_exit_code_reflects_producer_signature_and_revocation(consumer, capsys):
    ctx = _setup_signed_consumer(consumer, revoked_keys=["other-key"])
    parser = gate.build_external_evidence_composite_gate_parser()

    code_ok = gate.main_external_evidence_composite_gate(
        parser.parse_args(
            consumer.argv(
                **{
                    "producer-signature": ctx["sig_path"],
                    "producer-key": ctx["prod_pub"],
                    "expected-producer-key": ctx["key_id"],
                    "revocation-list": ctx["rev_path"],
                }
            )
        )
    )
    assert code_ok == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "established"

    _write_json(
        ctx["rev_path"],
        {
            "schema_version": "mumei.key-revocation-list/v1",
            "revoked_keys": [ctx["key_id"]],
        },
    )
    code_revoked = gate.main_external_evidence_composite_gate(
        parser.parse_args(
            consumer.argv(
                **{
                    "producer-signature": ctx["sig_path"],
                    "producer-key": ctx["prod_pub"],
                    "expected-producer-key": ctx["key_id"],
                    "revocation-list": ctx["rev_path"],
                }
            )
        )
    )
    assert code_revoked == 1
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "not_established"
    assert "producer_key_revoked" in out["failure_reasons"]


@requires_checker_boundary
def test_policy_profile_must_match_the_rechecked_bundle(consumer):
    policy = composite_policy()
    policy["source_profile"] = correspondence.ARITHMETIC_PROFILE
    consumer.policy.write_text(json.dumps(policy))

    assert_rejected(consumer.run(), "evidence_binding_mismatch")


def _arithmetic_consumer(root: Path) -> Consumer:
    consumer = Consumer(root, bundle=FIXTURE.parent / "arith_div_requires")
    policy = composite_policy()
    policy["source_profile"] = correspondence.ARITHMETIC_PROFILE
    consumer.policy.write_text(json.dumps(policy))
    return consumer


@requires_checker_boundary
def test_arithmetic_package_flows_without_proof_authority(tmp_path):
    report = _arithmetic_consumer(tmp_path).run()

    assert report["outcome"] == "established", report
    assert report["core_role"] == "evidence_representation_acceptance_only"
    assert "proof_grade" in report["checks_not_performed"]


def test_arithmetic_evidence_must_record_the_trusted_precondition(tmp_path):
    consumer = _arithmetic_consumer(tmp_path)
    _evidence(
        lambda e: e["assumptions"].remove(
            "requires_clause_is_a_trusted_caller_precondition"
        )
    )(consumer)

    assert_rejected(consumer.run(), "evidence_correspondence_mismatch")

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

import agent.external_artifact_recheck as recheck
from agent.attempt_runner import AttemptRunner
from agent.verification_attempt import AttemptExecutionRequest


BEGIN = "// external-smtlib2-begin"
END = "// external-smtlib2-end"
WITNESS = "cvc5.cpc-proof/v1"
SMT = (
    b"(set-logic QF_LIA)\n"
    b"(declare-const x Int)\n"
    b"(assert (> x 0))\n"
    b"(check-sat)\n"
)
SOURCE = (
    BEGIN.encode() + b"\n" + SMT + END.encode() + b"\n"
)
ARTIFACT = b"unsat\n(\n(proof true)\n)\n"

CHECKER_BOUNDARY_AVAILABLE = (
    recheck.memory_bound_enforceable()
    and recheck.network_isolation_enforceable()
    and recheck.filesystem_write_isolation_enforceable()
    and recheck.filesystem_read_isolation_enforceable()
)
requires_checker_boundary = pytest.mark.skipif(
    not CHECKER_BOUNDARY_AVAILABLE,
    reason="checker process isolation boundaries unavailable",
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def evidence(source=SOURCE, artifact=ARTIFACT, adapter="cvc5cli-pilot", **updates):
    extracted = recheck._extract_marked_input(
        source, BEGIN.encode(), END.encode()
    )
    document = {
        "schema_version": "mumei.verification-evidence/v1",
        "subject": {"id": "source.mm", "kind": "mumei_source", "sha256": sha(source)},
        "specification": {"id": "embedded-smt", "sha256": sha(extracted)},
        "provenance": {"adapter": {"id": adapter}},
        "artifact_paths": [],
        "external_witnesses": [
            {"witness_type": WITNESS, "statement_digest": sha(artifact)}
        ],
    }
    for key, value in updates.items():
        if key == "specification_sha256":
            document["specification"]["sha256"] = value
        elif key == "subject_sha256":
            document["subject"]["sha256"] = value
        elif key == "artifact_paths":
            document["artifact_paths"] = value
        elif key == "external_witnesses":
            document["external_witnesses"] = value
        else:
            document[key] = value
    return json.dumps(document, separators=(",", ":")).encode()


def capture_manifest(source=SOURCE, stdout=None, artifact=ARTIFACT, adapter="cvc5cli-pilot", transport="fd-append-argv/v1"):
    if stdout is None:
        stdout = evidence(source=source, artifact=artifact, adapter=adapter)
    return {
        "schema_version": "mumei.artifact-capture/v1",
        "adapter_id": adapter,
        "request_fingerprint": "a" * 64,
        "terminal_state": "exited",
        "exit_code": 0,
        "transport": transport,
        "source": {"sha256": sha(source), "size_bytes": len(source)},
        "stdout": {"sha256": sha(stdout), "size_bytes": len(stdout), "complete": True},
        "artifact": {
            "sha256": sha(artifact),
            "size_bytes": len(artifact),
            "complete": True,
            "oversized": False,
        },
    }


def write_bundle(path: Path, source=SOURCE, stdout=None, artifact=ARTIFACT, manifest=None, omit=(), extra=None):
    path.mkdir(parents=True)
    if stdout is None:
        stdout = evidence(source=source, artifact=artifact)
    if manifest is None:
        manifest = capture_manifest(source=source, stdout=stdout, artifact=artifact)
    members = {
        "capture-manifest.json": (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(),
        "source.mm": source,
        "evidence.json": stdout,
        "artifact.bin": artifact,
    }
    for name, payload in members.items():
        if name not in omit:
            (path / name).write_bytes(payload)
    if extra is not None:
        (path / extra).write_bytes(b"extra")
    return stdout


def policy_for(tmp_path: Path, checker_body='print("correct")', timeout=10_000):
    checker = tmp_path / "checker"
    checker.write_text(f"#!/usr/bin/python3\nimport sys\n{checker_body}\n")
    checker.chmod(checker.stat().st_mode | stat.S_IXUSR)
    signature = tmp_path / "signature"
    signature.mkdir()
    (signature / "Cpc.eo").write_text("// cpc signature\n")
    executable_sha = hashlib.sha256(checker.read_bytes()).hexdigest()
    signature_sha = recheck.signature_manifest_digest(str(signature))
    policy = {
        "schema_version": "mumei.external-artifact-consumer-policy/v1",
        "witness_type": WITNESS,
        "input_extraction": {
            "kind": "line-delimited-smtlib2-block/v1",
            "begin_marker": BEGIN,
            "end_marker": END,
        },
        "max_artifact_bytes": 16 * 1024 * 1024,
        "checker": {
            "kind": "ethos-cpc-reference/v1",
            "executable_sha256": executable_sha,
            "signature_manifest_sha256": signature_sha,
            "timeout_ms": timeout,
            "memory_mb": 256,
        },
    }
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(policy))
    return policy, policy_path, checker, signature


def args_for(bundle, policy_path, checker, signature, output=None):
    class Args:
        pass
    args = Args()
    args.bundle = str(bundle)
    args.policy = str(policy_path)
    args.checker = str(checker)
    args.checker_signature_root = str(signature)
    args.output = None if output is None else str(output)
    return args


def request(timeout=10_000):
    return AttemptExecutionRequest("b" * 64, 1, timeout)


def test_policy_accepts_closed_valid_shape(tmp_path):
    policy, path, _checker, _signature = policy_for(tmp_path)
    assert recheck._load_policy(str(path)) == policy


@pytest.mark.parametrize(
    "update",
    [
        {"witness_type": "0invalid"},
        {"max_artifact_bytes": 0},
        {"max_artifact_bytes": 16 * 1024 * 1024 + 1},
    ],
)
def test_policy_rejects_invalid_scalars(tmp_path, update):
    policy, path, _checker, _signature = policy_for(tmp_path)
    policy.update(update)
    path.write_text(json.dumps(policy))
    with pytest.raises(ValueError, match="invalid"):
        recheck._load_policy(str(path))


def test_policy_rejects_unknown_field_duplicate_key_and_bad_marker(tmp_path):
    policy, path, _checker, _signature = policy_for(tmp_path)
    policy["unknown"] = True
    path.write_text(json.dumps(policy))
    with pytest.raises(ValueError):
        recheck._load_policy(str(path))

    path.write_text('{"schema_version":"x","schema_version":"x"}')
    with pytest.raises(ValueError):
        recheck._load_policy(str(path))

    policy["input_extraction"]["begin_marker"] = "bad\nmarker"
    path.write_text(json.dumps(policy))
    with pytest.raises(ValueError):
        recheck._load_policy(str(path))


def test_extract_marked_input_exact_lines_and_bytes():
    extracted = recheck._extract_marked_input(
        b"before\n" + BEGIN.encode() + b"\n" + SMT + END.encode() + b"\nafter\n",
        BEGIN.encode(),
        END.encode(),
    )
    assert extracted == SMT


@pytest.mark.parametrize(
    "source",
    [
        SMT,
        BEGIN.encode() + b"\n" + SMT,
        BEGIN.encode() + b"\n" + END.encode() + b"\n" + BEGIN.encode() + b"\n" + SMT + END.encode(),
        BEGIN.encode() + b"\r\n" + SMT + END.encode(),
        END.encode() + b"\n" + SMT + BEGIN.encode(),
        BEGIN.encode() + b"\n" + END.encode(),
    ],
    ids=["no-markers", "missing-end", "duplicate-begin", "crlf-marker", "end-before-begin", "empty-block"],
)
def test_extract_marked_input_rejects_missing_multiple_crlf_order_and_empty(source):
    with pytest.raises(ValueError):
        recheck._extract_marked_input(source, BEGIN.encode(), END.encode())


def test_input_contract_accepts_narrow_shape():
    assert recheck.validate_input_contract(SMT)
    assert recheck.validate_input_contract(
        b"(declare-fun f (Int) Bool)\n(assert (f 1))\n(check-sat)"
    )


@pytest.mark.parametrize(
    "data",
    [
        b"(check-sat)",
        b"(assert true)",
        b"(assert true)\n(check-sat)\n(assert true)",
        b"(set-logic QF_LIA)\n(push 1)\n(assert true)\n(check-sat)",
        b"(define-fun x () Int 1)\n(assert true)\n(check-sat)",
        b"(set-option :produce-proofs true)\n(assert true)\n(check-sat)",
        b"(assert true)\n(check-sat-assuming (x))",
        b"(assert true)\n(check-sat",
        b"(assert true)\n(check-sat)\n(exit)",
    ],
    ids=["no-assert", "no-check-sat", "trailing-assert", "push", "define-fun", "set-option", "check-sat-assuming", "unbalanced", "exit-command"],
)
def test_input_contract_rejects_unsupported_or_malformed(data):
    assert not recheck.validate_input_contract(data)


def test_signature_manifest_digest_canonical_algorithm(tmp_path):
    root = tmp_path / "sig"
    (root / "sub").mkdir(parents=True)
    one = b"one"
    two = b"two"
    (root / "Cpc.eo").write_bytes(one)
    (root / "sub" / "dep.eo").write_bytes(two)
    canonical = (
        f"{sha(one)}  ./Cpc.eo\n".encode()
        + f"{sha(two)}  ./sub/dep.eo\n".encode()
    )
    assert recheck.signature_manifest_digest(str(root)) == sha(canonical)


def test_signature_manifest_rejects_symlink_and_requires_cpc(tmp_path):
    root = tmp_path / "sig"
    root.mkdir()
    (root / "dep.eo").write_text("x")
    with pytest.raises(ValueError, match="Cpc.eo"):
        recheck.signature_manifest_digest(str(root))
    (root / "Cpc.eo").write_text("x")
    (root / "link").symlink_to(root / "dep.eo")
    with pytest.raises(ValueError):
        recheck.signature_manifest_digest(str(root))


def test_evaluate_capture_positive_bindings(tmp_path):
    bundle = tmp_path / "bundle"
    write_bundle(bundle)
    policy, _path, _checker, _signature = policy_for(tmp_path)
    evaluation, failures, extracted, proof = recheck.evaluate_capture_and_policy(bundle, policy)
    assert failures == set()
    assert all(evaluation["consistency"].values())
    assert extracted == SMT
    assert proof == b"(proof true)\n"
    assert evaluation["capture"]["adapter_id"] == "cvc5cli-pilot"


@requires_checker_boundary
def test_recheck_positive_fake_checker(tmp_path):
    bundle = tmp_path / "bundle"
    write_bundle(bundle)
    proof = b"(proof true)\n"
    checker_body = (
        f"expected_input = {SMT!r}\n"
        f"expected_proof = {proof!r}\n"
        "args = sys.argv[1:]\n"
        "valid = len(args) == 4 and args[0] == '--require-proof-of-false'\n"
        "valid = valid and args[1].startswith('--include=') and args[1].endswith('/Cpc.eo')\n"
        "valid = valid and args[2].startswith('--reference=')\n"
        "if valid:\n"
        "    valid = open(args[2].split('=', 1)[1], 'rb').read() == expected_input\n"
        "if valid:\n"
        "    valid = open(args[3], 'rb').read() == expected_proof\n"
        "print('correct' if valid else 'wrong')\n"
        "sys.exit(0 if valid else 2)\n"
    )
    _policy, policy_path, checker, signature = policy_for(
        tmp_path, checker_body=checker_body
    )
    report, ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert ok
    assert report["outcome"] == "rechecked"
    assert report["failure_reasons"] == []
    assert report["checker"]["terminal_state"] == "exited"
    assert report["checker"]["exit_code"] == 0
    assert report["checker"]["stdout_exactly_correct"] is True
    assert report["checker"]["stderr_empty"] is True
    assert report["checks_not_performed"] == list(recheck.CHECKS_NOT_PERFORMED)
    assert set(report) == {
        "schema_version",
        "outcome",
        "capture",
        "consistency",
        "checker",
        "failure_reasons",
        "checks_not_performed",
    }
    assert set(report["capture"]) == {
        "adapter_id",
        "source_sha256",
        "stdout_sha256",
        "artifact_sha256",
        "artifact_size_bytes",
    }
    assert set(report["consistency"]) == {
        "capture_members_valid",
        "evidence_json_decode_valid",
        "adapter_binding_valid",
        "source_binding_valid",
        "input_binding_valid",
        "witness_binding_valid",
        "input_contract_valid",
        "proof_envelope_valid",
    }
    assert set(report["checker"]) == {
        "kind",
        "executable_sha256",
        "signature_manifest_sha256",
        "terminal_state",
        "exit_code",
        "stdout_exactly_correct",
        "stderr_empty",
    }


def test_recheck_wrong_source_specification_and_witness_digests(tmp_path):
    bad_stdout = evidence(
        subject_sha256="0" * 64,
        specification_sha256="1" * 64,
        external_witnesses=[{"witness_type": WITNESS, "statement_digest": "2" * 64}],
    )
    bundle = tmp_path / "bundle"
    write_bundle(bundle, stdout=bad_stdout)
    _policy, policy_path, checker, signature = policy_for(tmp_path)
    report, ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert not ok
    assert report["outcome"] == "not_rechecked"
    assert set(report["failure_reasons"]) == {
        "source_binding_mismatch",
        "specification_binding_mismatch",
        "witness_digest_mismatch",
    }
    assert report["checker"]["terminal_state"] is None


def test_recheck_capture_digest_mismatch_missing_extra_and_symlink(tmp_path):
    for case in ("digest", "missing", "extra", "symlink"):
        root = tmp_path / case
        bundle = root / "bundle"
        if case == "digest":
            manifest = capture_manifest()
            manifest["artifact"]["sha256"] = "0" * 64
            write_bundle(bundle, manifest=manifest)
        elif case == "missing":
            write_bundle(bundle, omit=("artifact.bin",))
        elif case == "extra":
            write_bundle(bundle, extra="foreign")
        else:
            write_bundle(bundle)
            (bundle / "artifact.bin").unlink()
            (bundle / "artifact.bin").symlink_to(bundle / "source.mm")
        policy, policy_path, checker, signature = policy_for(root)
        report, ok = recheck.run_external_artifact_recheck(
            args_for(bundle, policy_path, checker, signature)
        )
        assert not ok
        assert "invalid_capture_member" in report["failure_reasons"] or case == "digest"
        if case == "digest":
            assert report["failure_reasons"] == ["capture_digest_mismatch"]
        elif case == "missing":
            assert "missing_artifact_stream" in report["failure_reasons"]


def test_recheck_incomplete_empty_and_oversized_artifact(tmp_path):
    cases = []
    manifest = capture_manifest(artifact=b"")
    cases.append((b"", manifest, {"empty_artifact"}))
    manifest = capture_manifest()
    manifest["artifact"]["complete"] = False
    cases.append((ARTIFACT, manifest, {"incomplete_artifact"}))
    manifest = capture_manifest()
    manifest["artifact"]["oversized"] = True
    manifest["artifact"]["complete"] = False
    cases.append((ARTIFACT, manifest, {"incomplete_artifact", "oversized_artifact"}))
    for index, (artifact, manifest, expected) in enumerate(cases):
        root = tmp_path / str(index)
        bundle = root / "bundle"
        stdout = evidence(artifact=artifact)
        write_bundle(bundle, stdout=stdout, artifact=artifact, manifest=manifest)
        # Keep the manifest bound to the stdout actually written.
        manifest["stdout"] = {"sha256": sha(stdout), "size_bytes": len(stdout), "complete": True}
        (bundle / "capture-manifest.json").write_text(json.dumps(manifest))
        policy, policy_path, checker, signature = policy_for(root)
        report, ok = recheck.run_external_artifact_recheck(
            args_for(bundle, policy_path, checker, signature)
        )
        assert not ok
        assert expected <= set(report["failure_reasons"])


def test_recheck_witness_shape_artifact_paths_extraction_contract_and_envelope(tmp_path):
    cases = [
        (evidence(external_witnesses=[]), SOURCE, ARTIFACT, {"witness_shape_invalid"}),
        (evidence(artifact_paths=["proof.cpc"]), SOURCE, ARTIFACT, {"artifact_paths_not_empty"}),
        (evidence(), SMT, ARTIFACT, {"input_extraction_failed"}),
        (evidence(source=BEGIN.encode() + b"\n(push 1)\n(assert true)\n(check-sat)\n" + END.encode() + b"\n"), BEGIN.encode() + b"\n(push 1)\n(assert true)\n(check-sat)\n" + END.encode() + b"\n", ARTIFACT, {"input_contract_violation"}),
        (evidence(artifact=b"sat\n"), SOURCE, b"sat\n", {"proof_envelope_invalid"}),
    ]
    for index, (stdout, source, artifact, expected) in enumerate(cases):
        root = tmp_path / str(index)
        bundle = root / "bundle"
        write_bundle(bundle, source=source, stdout=stdout, artifact=artifact)
        policy, policy_path, checker, signature = policy_for(root)
        report, ok = recheck.run_external_artifact_recheck(
            args_for(bundle, policy_path, checker, signature)
        )
        assert not ok
        assert expected <= set(report["failure_reasons"]), (index, report)


def test_recheck_checker_pin_and_signature_drift(tmp_path):
    bundle = tmp_path / "bundle"
    write_bundle(bundle)
    policy, policy_path, checker, signature = policy_for(tmp_path)
    policy["checker"]["executable_sha256"] = "0" * 64
    policy["checker"]["signature_manifest_sha256"] = "1" * 64
    policy_path.write_text(json.dumps(policy))
    report, ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert not ok
    assert report["failure_reasons"] == ["checker_pin_mismatch", "signature_pin_mismatch"]
    assert report["checker"]["terminal_state"] is None


@requires_checker_boundary
def test_recheck_checker_wrong_output_stderr_and_nonzero(tmp_path):
    cases = [
        ('print("wrong")', {"checker_output_mismatch"}),
        ('print("correct"); print("bad", file=sys.stderr)', {"checker_stderr_nonempty"}),
        ('sys.exit(3)', {"checker_nonzero_exit", "checker_output_mismatch"}),
    ]
    for index, (body, expected) in enumerate(cases):
        root = tmp_path / str(index)
        bundle = root / "bundle"
        write_bundle(bundle)
        _policy, policy_path, checker, signature = policy_for(root, checker_body=body)
        report, ok = recheck.run_external_artifact_recheck(
            args_for(bundle, policy_path, checker, signature)
        )
        assert not ok
        assert expected <= set(report["failure_reasons"]), report


@requires_checker_boundary
def test_recheck_checker_timeout(tmp_path):
    root = tmp_path
    bundle = root / "bundle"
    write_bundle(bundle)
    _policy, policy_path, checker, signature = policy_for(
        root, checker_body='import time; time.sleep(2)', timeout=100
    )
    report, ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert not ok
    assert "checker_timeout" in report["failure_reasons"]


def test_main_writes_report_and_returns_nonzero_for_not_rechecked(tmp_path, capsys):
    bundle = tmp_path / "bundle"
    write_bundle(bundle, omit=("artifact.bin",))
    _policy, policy_path, checker, signature = policy_for(tmp_path)
    output = tmp_path / "report.json"
    code = recheck.main_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature, output)
    )
    assert code == 1
    report = json.loads(output.read_text())
    assert report["outcome"] == "not_rechecked"
    assert capsys.readouterr().out == ""


def test_main_static_invalid_policy_exits_one(tmp_path, capsys):
    bundle = tmp_path / "bundle"
    write_bundle(bundle)
    _policy, policy_path, checker, signature = policy_for(tmp_path)
    policy_path.write_text("{}")
    with pytest.raises(SystemExit):
        recheck.main_external_artifact_recheck(
            args_for(bundle, policy_path, checker, signature)
        )
    assert "invalid external artifact consumer policy" in capsys.readouterr().err


@requires_checker_boundary
def test_runner_disable_core_files_and_extra_read_root(tmp_path):
    script = tmp_path / "probe.py"
    script.write_text(
        "import resource\n"
        "print(resource.getrlimit(resource.RLIMIT_CORE))\n"
    )
    result = AttemptRunner().run(
        request(),
        ("/usr/bin/python3", str(script)),
        isolate_filesystem_read=True,
        filesystem_read_extra_roots=(str(tmp_path),),
        disable_core_files=True,
        memory_bound_mb=64,
    )
    assert result.record.state == "exited"
    assert result.stdout.startswith(b"(0, 0")


@requires_checker_boundary
def test_runner_extra_read_root_is_required_outside_base_roots(tmp_path):
    script = tmp_path / "probe.py"
    script.write_text("print('read')\n")
    without = AttemptRunner().run(
        request(),
        ("/usr/bin/python3", str(script)),
        isolate_filesystem_read=True,
    )
    assert without.stdout != b"read\n"
    with_root = AttemptRunner().run(
        request(),
        ("/usr/bin/python3", str(script)),
        isolate_filesystem_read=True,
        filesystem_read_extra_roots=(str(tmp_path),),
    )
    assert with_root.stdout == b"read\n"


def test_output_must_not_live_inside_bundle_or_signature_root(tmp_path):
    bundle = tmp_path / "bundle"
    write_bundle(bundle)
    _policy, policy_path, checker, signature = policy_for(tmp_path)
    for output in (bundle / "report.json", signature / "report.json"):
        with pytest.raises(ValueError, match="--output"):
            recheck.run_external_artifact_recheck(
                args_for(bundle, policy_path, checker, signature, output)
            )


@pytest.mark.parametrize(
    "artifact",
    [
        b"",
        b"sat\n(\nproof\n)\n",
        b"unsat\nproof\n)\n",
        b"unsat\n(\nproof\n",
        b"unsat\n(\n)\n",
        b"unsat\n(\nproof\n)\nextra\n",
        b"unsat\r\n(\nproof\n)\n",
    ],
    ids=["empty", "sat-result", "missing-open", "missing-close", "empty-body", "trailing-output", "crlf-result"],
)
def test_proof_envelope_rejects_malformed_complete_stdout(artifact):
    assert recheck._proof_envelope(artifact) is None


def test_recheck_wrong_transport_duplicate_witnesses_and_nonregular_member(tmp_path):
    root = tmp_path / "transport"
    bundle = root / "bundle"
    manifest = capture_manifest(transport="stdout")
    write_bundle(bundle, manifest=manifest)
    policy, policy_path, checker, signature = policy_for(root)
    report, _ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert "missing_artifact_stream" in report["failure_reasons"]
    assert "invalid_capture_member" in report["failure_reasons"]

    root = tmp_path / "witnesses"
    bundle = root / "bundle"
    witness = {"witness_type": WITNESS, "statement_digest": sha(ARTIFACT)}
    stdout = evidence(external_witnesses=[witness, witness])
    write_bundle(bundle, stdout=stdout)
    policy, policy_path, checker, signature = policy_for(root)
    report, _ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert report["failure_reasons"] == ["witness_shape_invalid"]

    root = tmp_path / "fifo"
    bundle = root / "bundle"
    write_bundle(bundle)
    (bundle / "artifact.bin").unlink()
    os.mkfifo(bundle / "artifact.bin")
    policy, policy_path, checker, signature = policy_for(root)
    report, _ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert "invalid_capture_member" in report["failure_reasons"]
    assert "missing_artifact_stream" in report["failure_reasons"]


def test_recheck_policy_artifact_bound(tmp_path):
    root = tmp_path / "bound"
    bundle = root / "bundle"
    write_bundle(bundle)
    policy, policy_path, checker, signature = policy_for(root)
    policy["max_artifact_bytes"] = len(ARTIFACT) - 1
    policy_path.write_text(json.dumps(policy))
    report, _ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert report["failure_reasons"] == ["oversized_artifact"]


@requires_checker_boundary
def test_recheck_checker_crash_is_not_rechecked(tmp_path):
    root = tmp_path / "crash"
    bundle = root / "bundle"
    write_bundle(bundle)
    _policy, policy_path, checker, signature = policy_for(
        root, checker_body='import os, signal; os.kill(os.getpid(), signal.SIGABRT)'
    )
    report, _ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert "checker_nonzero_exit" in report["failure_reasons"]


def test_recheck_hard_member_cap_reports_oversized_artifact(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    write_bundle(bundle)
    _policy, policy_path, checker, signature = policy_for(tmp_path)
    monkeypatch.setitem(recheck.MEMBER_BOUNDS, "artifact.bin", len(ARTIFACT) - 1)
    report, _ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert "oversized_artifact" in report["failure_reasons"]
    assert "missing_artifact_stream" not in report["failure_reasons"]


def test_proof_envelope_rejects_whitespace_only_body():
    assert recheck._proof_envelope(b"unsat\n(\n   \n)\n") is None


def test_proof_envelope_extracts_body_without_outer_parentheses():
    assert recheck._proof_envelope(ARTIFACT) == b"(proof true)\n"


def test_json_loader_rejects_non_finite_constants():
    with pytest.raises(ValueError):
        recheck._json_loads_bounded(b'{"x": NaN}', 1024)


def test_proof_envelope_preserves_multiline_body_bytes():
    artifact = b"unsat\n(\nline1\nline2\n)"
    assert recheck._proof_envelope(artifact) == b"line1\nline2\n"


def test_json_loader_rejects_unpaired_surrogates():
    with pytest.raises(ValueError):
        recheck._json_loads_bounded(b'{"x": "\\ud800"}', 1024)


def test_recheck_fails_closed_when_checker_boundary_unavailable(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    write_bundle(bundle)
    _policy, policy_path, checker, signature = policy_for(tmp_path)
    monkeypatch.setattr(recheck, "network_isolation_enforceable", lambda: False)
    report, ok = recheck.run_external_artifact_recheck(
        args_for(bundle, policy_path, checker, signature)
    )
    assert not ok
    assert report["failure_reasons"] == ["checker_resource_failure"]
    assert report["checker"]["terminal_state"] is None

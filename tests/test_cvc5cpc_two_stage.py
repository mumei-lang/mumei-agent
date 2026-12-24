"""Two-stage cvc5 pilot and capture/recheck v2, with fake solver, Core and checker."""

import hashlib
import importlib.util
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import agent.external_artifact_recheck as recheck
from agent.attempt_schedule import _export_artifact_capture
from tests.test_cvc5cpc_adapter import ARTIFACT, fake_cvc5
from tests.test_external_artifact_recheck import (
    args_for,
    policy_for,
    requires_checker_boundary,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "tests" / "fixtures" / "cvc5cpc_two_stage.py"
FIXTURE = (
    REPO_ROOT / "tests" / "fixtures" / "semantic_correspondence" / "clamp_nonnegative"
)
PROOF_WITNESS = "cvc5.cpc-proof/v1"
REPORT_WITNESS = "mumei.semantic-correspondence-report/v1"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fake_core(tmp_path: Path, exit_code=0, raw=None, **overrides) -> Path:
    descriptor = {
        "schema_version": "mumei.evidence-acceptance/v1",
        "acceptance": "evaluated",
        "verdict": "accepted",
        **overrides,
    }
    script = tmp_path / "fake-mumei"
    script.write_text(
        "#!/usr/bin/python3\n"
        "import hashlib, json, os, sys\n"
        "data = sys.stdin.buffer.read()\n"
        "assert '--stdin' in sys.argv and 'FAKE_SENTINEL' not in os.environ\n"
        f"document = {descriptor!r}\n"
        "document.setdefault('evidence_fingerprint', hashlib.sha256(data).hexdigest())\n"
        f"raw = {raw!r}\n"
        "print(json.dumps(document) if raw is None else raw)\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def run_wrapper(tmp_path, cvc5, core=None, bundle=FIXTURE, output=None):
    requirement = tmp_path / "requirement.json"
    requirement.write_text('{"declared":"by consumer"}')
    output = output or tmp_path / "package"
    process = subprocess.run(
        [
            sys.executable,
            str(WRAPPER),
            "--bundle",
            str(bundle),
            "--cvc5",
            str(cvc5),
            "--core",
            str(core or fake_core(tmp_path)),
            "--requirement",
            str(requirement),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        env={
            "PYTHONPATH": str(REPO_ROOT),
            "PATH": "/usr/bin:/bin",
            "FAKE_SENTINEL": "fake-sentinel-value",
        },
        timeout=60,
    )
    return process, output


def files(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    )


@pytest.fixture
def package(tmp_path):
    cvc5, _record = fake_cvc5(tmp_path)
    process, output = run_wrapper(tmp_path, cvc5)
    assert process.returncode == 0, process.stderr
    return output


def test_positive_package_binds_one_solver_input_digest_chain(package):
    assert files(package) == [
        "acceptance/acceptance.json",
        "acceptance/evidence.json",
        "acceptance/requirement.json",
        "capture/artifact.bin",
        "capture/capture-manifest.json",
        "capture/evidence.json",
        "capture/solver-input.smt2",
        "capture/source.mm",
        "correspondence/correspondence-manifest.json",
        "correspondence/semantic-contract.json",
        "correspondence/solver-input.smt2",
        "correspondence/source.mm",
        "validation-report.json",
    ]
    for name in (path.name for path in FIXTURE.iterdir()):
        assert (package / "correspondence" / name).read_bytes() == (
            FIXTURE / name
        ).read_bytes()
    problem = (FIXTURE / "solver-input.smt2").read_bytes()
    source = (FIXTURE / "source.mm").read_bytes()
    contract = json.loads((FIXTURE / "semantic-contract.json").read_bytes())
    report_bytes = (package / "validation-report.json").read_bytes()
    report = json.loads(report_bytes)
    capture = package / "capture"
    manifest = json.loads((capture / "capture-manifest.json").read_bytes())
    evidence_bytes = (capture / "evidence.json").read_bytes()
    evidence = json.loads(evidence_bytes)

    assert report["outcome"] == "validated"
    assert (capture / "solver-input.smt2").read_bytes() == problem
    assert report["solver_input_sha256"] == sha(problem)
    assert manifest["schema_version"] == "mumei.artifact-capture/v2"
    assert manifest["solver_input"] == {
        "sha256": sha(problem),
        "size_bytes": len(problem),
    }
    assert (package / "acceptance" / "evidence.json").read_bytes() == evidence_bytes
    assert evidence["subject"] == {
        "id": "clamp_nonnegative",
        "kind": "mumei_source",
        "sha256": sha(source),
    }
    assert evidence["specification"]["sha256"] == contract["specification_sha256"]
    assert evidence["specification"]["sha256"] != sha(problem)
    assert evidence["obligation_id"] == contract["obligation_id"]
    assert evidence["semantics"]["integer_model"] == "wrapping_i64"
    assert evidence["correspondence"]["status"] == "validated"
    assert evidence["edge_classification"]["correspondence"] == (
        "validated_by_independent_structural_reencoding"
    )
    assert evidence["external_witnesses"] == [
        {"witness_type": PROOF_WITNESS, "statement_digest": sha(ARTIFACT)},
        {"witness_type": REPORT_WITNESS, "statement_digest": sha(report_bytes)},
    ]


def _rebind(bundle: Path) -> None:
    manifest_path = bundle / "correspondence-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for key, name in (
        ("source", "source.mm"),
        ("semantic_contract", "semantic-contract.json"),
        ("solver_input", "solver-input.smt2"),
    ):
        data = (bundle / name).read_bytes()
        manifest[key] = {"sha256": sha(data), "size_bytes": len(data)}
    manifest_path.write_text(json.dumps(manifest))


def _weaken_comparison(bundle: Path) -> None:
    path = bundle / "solver-input.smt2"
    path.write_bytes(path.read_bytes().replace(b"bvslt", b"bvult"))
    _rebind(bundle)


def _mutate_source(bundle: Path) -> None:
    path = bundle / "source.mm"
    path.write_bytes(path.read_bytes().replace(b"x < 0 { 0 }", b"x < 1 { 0 }"))


@pytest.mark.parametrize(
    "mutate",
    [
        _weaken_comparison,
        _mutate_source,
        lambda bundle: (bundle / "semantic-contract.json").unlink(),
        lambda bundle: (bundle / "extra.txt").write_text("x"),
    ],
    ids=["solver-input", "source", "missing-member", "extra-member"],
)
def test_unvalidated_correspondence_never_reaches_solver_or_evidence(tmp_path, mutate):
    bundle = tmp_path / "bundle"
    shutil.copytree(FIXTURE, bundle)
    mutate(bundle)
    cvc5, record = fake_cvc5(tmp_path)

    process, output = run_wrapper(tmp_path, cvc5, bundle=bundle)

    assert process.returncode == 1
    assert not record.exists()
    assert files(output) == ["validation-report.json"]
    report = json.loads((output / "validation-report.json").read_bytes())
    assert report["outcome"] == "not_validated"


def test_unidentified_validator_never_reaches_solver_or_evidence(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cvc5cpc_two_stage", WRAPPER)
    wrapper = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(wrapper)
    evaluate = wrapper.correspondence.evaluate_members

    def without_identity(*args):
        report = evaluate(*args)
        report["validator"]["implementation_sha256"] = None
        return report

    monkeypatch.setattr(wrapper.correspondence, "evaluate_members", without_identity)
    cvc5, record = fake_cvc5(tmp_path)
    requirement = tmp_path / "requirement.json"
    requirement.write_text("{}")
    output = tmp_path / "package"
    argv = [
        *("--bundle", str(FIXTURE), "--cvc5", str(cvc5)),
        *("--core", str(fake_core(tmp_path)), "--requirement", str(requirement)),
        *("--output", str(output)),
    ]

    assert wrapper.main(argv) == 1
    assert not record.exists()
    assert files(output) == ["validation-report.json"]


@pytest.mark.parametrize(
    ("artifact", "exit_code"),
    [(b"sat\n", 0), (b"unknown\n", 0), (ARTIFACT, 1), (b"", 0)],
    ids=["sat", "unknown", "nonzero", "empty"],
)
def test_solver_failure_yields_no_established_evidence(tmp_path, artifact, exit_code):
    cvc5, _record = fake_cvc5(tmp_path, artifact=artifact, exit_code=exit_code)

    process, output = run_wrapper(tmp_path, cvc5)

    assert process.returncode == 1
    assert files(output) == ["validation-report.json"]


@pytest.mark.parametrize(
    "core",
    [
        {"verdict": "rejected", "exit_code": 1},
        {"verdict": "inconclusive", "exit_code": 3},
        {"exit_code": 1},
        {"evidence_fingerprint": "0" * 64},
        {"schema_version": "mumei.evidence-acceptance/v0"},
        {"acceptance": "skipped"},
        {"raw": "not json"},
        {"raw": "[]"},
        {"raw": ""},
    ],
    ids=[
        "rejected",
        "inconclusive",
        "nonzero-exit",
        "other-bytes",
        "schema",
        "not-evaluated",
        "not-json",
        "not-object",
        "silent",
    ],
)
def test_exit_is_zero_only_when_core_accepts_these_bytes(tmp_path, core):
    cvc5, _record = fake_cvc5(tmp_path)

    process, _output = run_wrapper(tmp_path, cvc5, core=fake_core(tmp_path, **core))

    assert process.returncode == 1
    assert "Core did not accept" in process.stderr
    assert "fake-sentinel-value" not in process.stdout + process.stderr


def test_output_must_be_fresh_and_outside_the_bundle(tmp_path):
    cvc5, record = fake_cvc5(tmp_path)
    used = tmp_path / "used"
    used.mkdir()
    (used / "validation-report.json").write_text("stale")
    bundle = tmp_path / "bundle"
    shutil.copytree(FIXTURE, bundle)

    for output in (used, bundle / "out", bundle):
        process, _ = run_wrapper(tmp_path, cvc5, bundle=bundle, output=output)
        assert process.returncode == 1
    assert (used / "validation-report.json").read_text() == "stale"
    assert not (bundle / "out").exists()
    assert not record.exists()


def policy_v2(tmp_path):
    policy, path, checker, signature = policy_for(tmp_path)
    policy["schema_version"] = recheck.POLICY_SCHEMA_V2
    policy["input_extraction"] = {"kind": "solver-input-capture-member/v1"}
    path.write_text(json.dumps(policy))
    return policy, path, checker, signature


def evaluate(tmp_path, bundle):
    policy = policy_v2(tmp_path)[0]
    result, failures, _extracted, _proof = recheck.evaluate_capture_and_policy(
        bundle, policy
    )
    return result, failures


def test_capture_v2_bindings_hold(tmp_path, package):
    result, failures = evaluate(tmp_path, package / "capture")

    assert failures == set()
    assert all(result["consistency"].values())
    assert result["capture"]["solver_input_sha256"] == sha(
        (FIXTURE / "solver-input.smt2").read_bytes()
    )


@requires_checker_boundary
def test_recheck_v2_report(tmp_path, package):
    _policy, path, checker, signature = policy_v2(tmp_path)

    report, rechecked = recheck.run_external_artifact_recheck(
        args_for(package / "capture", path, checker, signature)
    )

    assert rechecked, report["failure_reasons"]
    assert report["schema_version"] == "mumei.external-artifact-recheck-report/v2"
    assert "semantic_correspondence" in report["checks_not_performed"]


def _rewrite_evidence(bundle: Path, change) -> None:
    evidence = json.loads((bundle / "evidence.json").read_bytes())
    change(evidence)
    data = json.dumps(evidence).encode()
    (bundle / "evidence.json").write_bytes(data)
    _rewrite_manifest(
        bundle,
        lambda manifest: manifest["stdout"].update(
            sha256=sha(data), size_bytes=len(data)
        ),
    )


def _rewrite_manifest(bundle: Path, change) -> None:
    path = bundle / "capture-manifest.json"
    manifest = json.loads(path.read_bytes())
    change(manifest)
    path.write_text(json.dumps(manifest))


def _append(bundle: Path, name: str) -> None:
    (bundle / name).write_bytes((bundle / name).read_bytes() + b"\n")


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda b: _append(b, "solver-input.smt2"), "capture_digest_mismatch"),
        (lambda b: _append(b, "source.mm"), "source_binding_mismatch"),
        (lambda b: (b / "solver-input.smt2").unlink(), "input_extraction_failed"),
        (
            lambda b: (b / "solver-input.smt2").write_bytes(b""),
            "input_extraction_failed",
        ),
        (
            lambda b: _rewrite_manifest(b, lambda m: m.pop("solver_input")),
            "invalid_capture_member",
        ),
        (
            lambda b: _rewrite_manifest(
                b, lambda m: m.update(schema_version="mumei.artifact-capture/v1")
            ),
            "invalid_capture_member",
        ),
        (
            lambda b: _rewrite_evidence(b, lambda e: e["external_witnesses"].pop()),
            "witness_shape_invalid",
        ),
        (
            lambda b: _rewrite_evidence(b, lambda e: e["external_witnesses"].pop(0)),
            "witness_shape_invalid",
        ),
        (
            lambda b: _rewrite_evidence(
                b,
                lambda e: e["external_witnesses"].append(e["external_witnesses"][1]),
            ),
            "witness_shape_invalid",
        ),
        (
            lambda b: _rewrite_evidence(
                b,
                lambda e: e["external_witnesses"][1].update(statement_digest="x"),
            ),
            "witness_shape_invalid",
        ),
        (
            lambda b: _rewrite_evidence(
                b,
                lambda e: e["external_witnesses"][0].update(statement_digest="0" * 64),
            ),
            "witness_digest_mismatch",
        ),
    ],
    ids=[
        "input-bytes",
        "source-bytes",
        "input-missing",
        "input-empty",
        "manifest-without-input",
        "manifest-v1",
        "no-report-witness",
        "no-proof-witness",
        "duplicate-report-witness",
        "bad-report-digest",
        "foreign-proof-digest",
    ],
)
def test_capture_v2_tampering_fails_closed(tmp_path, package, mutate, reason):
    bundle = package / "capture"
    mutate(bundle)

    result, failures = evaluate(tmp_path, bundle)

    assert reason in failures
    assert not all(result["consistency"].values())


def test_v2_policy_rejects_a_v1_shaped_capture(tmp_path, package):
    bundle = package / "capture"
    (bundle / "solver-input.smt2").unlink()

    def downgrade(manifest):
        manifest.pop("solver_input")
        manifest["schema_version"] = "mumei.artifact-capture/v1"

    _rewrite_manifest(bundle, downgrade)

    _result, failures = evaluate(tmp_path, bundle)

    assert "invalid_capture_member" in failures


def test_capture_v2_rejects_symlinked_solver_input(tmp_path, package):
    member = package / "capture" / "solver-input.smt2"
    member.unlink()
    member.symlink_to(FIXTURE / "solver-input.smt2")

    _result, failures = evaluate(tmp_path, package / "capture")

    assert {"invalid_capture_member", "input_extraction_failed"} <= failures


def test_policy_version_must_match_capture_version(tmp_path, package):
    policy = policy_for(tmp_path)[0]

    _result, failures, _extracted, _proof = recheck.evaluate_capture_and_policy(
        package / "capture", policy
    )

    assert "invalid_capture_member" in failures


@pytest.mark.parametrize(
    "update",
    [
        {"input_extraction": {"kind": "line-delimited-smtlib2-block/v1"}},
        {
            "input_extraction": {
                "kind": "solver-input-capture-member/v1",
                "begin_marker": "a",
                "end_marker": "b",
            }
        },
        {"witness_type": REPORT_WITNESS},
    ],
    ids=["v1-kind", "markers", "report-witness-as-proof"],
)
def test_policy_v2_is_closed(tmp_path, update):
    policy, path, _checker, _signature = policy_v2(tmp_path)
    path.write_text(json.dumps({**policy, **update}))

    with pytest.raises(ValueError):
        recheck._load_policy(str(path))


@pytest.mark.parametrize(
    "solver_input", [b"", b"x" * 65_537, "text"], ids=["empty", "oversized", "str"]
)
def test_capture_v2_writer_bounds_solver_input(tmp_path, solver_input):
    with pytest.raises(ValueError):
        _export_artifact_capture(
            str(tmp_path / "capture"),
            "cvc5cpc",
            "a" * 64,
            0,
            b"source",
            b"{}",
            ARTIFACT,
            True,
            True,
            False,
            solver_input=solver_input,
        )
    assert not (tmp_path / "capture").exists()

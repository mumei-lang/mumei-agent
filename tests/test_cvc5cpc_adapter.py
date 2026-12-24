import base64
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER = REPO_ROOT / "tests" / "fixtures" / "cvc5cpc_adapter.py"
SMT = (
    REPO_ROOT
    / "tests"
    / "fixtures"
    / "semantic_correspondence"
    / "clamp_nonnegative"
    / "solver-input.smt2"
).read_bytes()
ARTIFACT = b"unsat\n(\n(define @t1 () x)\n(step @p1 false :rule evaluate)\n)\n"
FIXED_ARGS = [
    "--produce-proofs",
    "--no-proof-allow-trust",
    "--dump-proofs",
    "--proof-format-mode=cpc",
    "--proof-print-reference",
]


def fake_cvc5(tmp_path: Path, artifact=ARTIFACT, exit_code=0, stderr=b"", version_line="cvc5 9.9-test [git fake]") -> tuple[Path, Path]:
    record = tmp_path / "cvc5-invocation.json"
    script = tmp_path / "fake-cvc5"
    script.write_text(
        "#!/usr/bin/python3\n"
        "import base64, json, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    sys.stdout.write({version_line + chr(10)!r})\n"
        "    sys.exit(0)\n"
        "data = sys.stdin.buffer.read()\n"
        f"open({str(record)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'input': base64.b64encode(data).decode()}}))\n"
        f"sys.stdout.buffer.write(base64.b64decode({base64.b64encode(artifact).decode()!r}))\n"
        f"sys.stderr.buffer.write(base64.b64decode({base64.b64encode(stderr).decode()!r}))\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, record


def run_adapter(cvc5: Path, problem: bytes) -> tuple[subprocess.CompletedProcess, bytes]:
    read_fd, write_fd = os.pipe()
    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "PATH": "/usr/bin:/bin",
    }
    process = subprocess.Popen(
        [sys.executable, str(ADAPTER), str(cvc5), str(write_fd)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=(write_fd,),
        env=env,
    )
    os.close(write_fd)
    stdout, stderr = process.communicate(input=problem, timeout=10)
    chunks = []
    while True:
        chunk = os.read(read_fd, 65_536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(read_fd)
    return subprocess.CompletedProcess(
        process.args, process.returncode, stdout, stderr
    ), b"".join(chunks)


@pytest.mark.parametrize(
    ("version_line", "version"),
    [
        ("cvc5 9.9-test [git fake]", "9.9-test"),
        ("This is cvc5 version 1.5.0 [git tag cvc5-1.5.0]", "1.5.0"),
    ],
)
def test_adapter_feeds_exact_input_and_emits_no_evidence(
    tmp_path, version_line, version
):
    cvc5, record_path = fake_cvc5(tmp_path, version_line=version_line)

    result, artifact = run_adapter(cvc5, SMT)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert artifact == ARTIFACT
    invocation = json.loads(record_path.read_text())
    assert invocation["argv"] == FIXED_ARGS
    assert base64.b64decode(invocation["input"]) == SMT
    assert json.loads(result.stdout) == {"tool_version": version}


@pytest.mark.parametrize(
    "problem",
    [
        b"",
        b"(set-logic QF_BV)\n(push 1)\n(assert false)\n(check-sat)\n",
        b"// external-smtlib2-begin\n" + SMT + b"// external-smtlib2-end\n",
    ],
    ids=["empty", "incremental", "marker-carrier"],
)
def test_input_contract_violation_exits_before_spawning_cvc5(tmp_path, problem):
    cvc5, record_path = fake_cvc5(tmp_path)

    result, artifact = run_adapter(cvc5, problem)

    assert result.returncode == 65
    assert result.stdout == b""
    assert artifact == b""
    assert not record_path.exists()


def test_invalid_proof_envelope_is_forwarded_but_never_attested(tmp_path):
    invalid = b"unknown\nno proof envelope\n"
    cvc5, _record_path = fake_cvc5(tmp_path, artifact=invalid)

    result, artifact = run_adapter(cvc5, SMT)

    assert result.returncode == 65
    assert artifact == invalid
    assert result.stdout == b""


def test_solver_nonzero_is_forwarded_but_never_attested(tmp_path):
    cvc5, _record_path = fake_cvc5(
        tmp_path, artifact=b"sat\n", exit_code=1, stderr=b"solver diagnostic\n"
    )

    result, artifact = run_adapter(cvc5, SMT)

    assert result.returncode == 65
    assert artifact == b"sat\n"
    assert result.stdout == b""
    assert result.stderr == b"solver diagnostic\n"


def test_unversioned_solver_exits_before_proof_execution(tmp_path):
    cvc5, record_path = fake_cvc5(tmp_path, version_line="not a cvc5 version")

    result, artifact = run_adapter(cvc5, SMT)

    assert result.returncode == 69
    assert result.stdout == b""
    assert artifact == b""
    assert not record_path.exists()

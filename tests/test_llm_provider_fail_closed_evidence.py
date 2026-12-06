"""Vendored raw-output evidence for LLM provider fail-closed regressions."""

import hashlib
import json
from pathlib import Path

EVIDENCE_DIR = Path(__file__).resolve().parents[1] / "evidence" / "llm-provider-fail-closed"

EXPECTED_TESTS = (
    "tests/test_code_to_spec.py::test_extract_from_file_provider_403_fails_closed",
    "tests/test_code_to_spec.py::test_extract_from_file_provider_error_statuses_fail_closed",
    "tests/test_code_to_spec.py::test_extract_from_file_without_llm_key_keeps_deterministic_mode",
    "tests/test_code_to_spec.py::test_split_extraction_provider_error_does_not_become_partial_success",
    "tests/test_audit.py::test_audit_pipeline_provider_error_is_fail_closed",
    "tests/test_audit.py::test_audit_exit_code_provider_error_is_operational_failure",
    "tests/test_audit.py::test_audit_pipeline_provider_429_keeps_rate_limit_classification",
)


def test_llm_provider_fail_closed_artifact_hashes_recompute() -> None:
    manifest = json.loads((EVIDENCE_DIR / "artifact-hashes.json").read_text())
    assert sorted(manifest) == [
        "command.txt",
        "exit-code.txt",
        "pytest-stderr.txt",
        "pytest-stdout.txt",
        "source-commit.txt",
    ]
    for name, metadata in manifest.items():
        payload = (EVIDENCE_DIR / name).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == metadata["sha256"]
        assert len(payload) == metadata["bytes"]


def test_llm_provider_fail_closed_raw_output_shape() -> None:
    stdout = (EVIDENCE_DIR / "pytest-stdout.txt").read_text()
    assert (EVIDENCE_DIR / "exit-code.txt").read_text() == "0\n"
    assert (EVIDENCE_DIR / "pytest-stderr.txt").read_bytes() == b""
    assert "7 passed" in stdout
    for test_name in EXPECTED_TESTS:
        assert f"PASSED {test_name}" in stdout


def test_llm_provider_fail_closed_evidence_has_no_secret_material() -> None:
    for path in EVIDENCE_DIR.iterdir():
        if path.is_file():
            payload = path.read_text(errors="replace")
            assert "sentinel-test-only" not in payload
            assert "sk-" not in payload


def test_llm_provider_fail_closed_source_commit_pin() -> None:
    assert (EVIDENCE_DIR / "source-commit.txt").read_text() == (
        "d2dedf7901fda84b416241375f0f53faadb8c20c\n"
    )

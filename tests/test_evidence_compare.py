"""Tests for the C02 evidence-compare route."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from agent.evidence_compare import main_compare

_FIXTURES = Path(__file__).parent / "fixtures"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _evidence(
    sha256: str,
    *,
    spec_id: str = "source.postcondition",
    spec_sha256: str = "0" * 64,
    schema: str = "mumei.verification-evidence/v1",
) -> str:
    return json.dumps({
        "schema_version": schema,
        "subject": {"id": "mumei_source", "kind": "mumei_source",
                    "sha256": sha256},
        "specification": {"id": spec_id, "sha256": spec_sha256},
        "obligation_id": "source_postcondition:" + spec_sha256,
    })


def _write(tmp_path: Path, name: str, content: str | bytes) -> str:
    path = tmp_path / name
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return str(path)


def _args(a: str, b: str, output: str | None = None) -> Namespace:
    return Namespace(evidence_a=a, evidence_b=b, output=output)


def _release_args(tmp_path: Path, report_path: Path) -> Namespace:
    body = _evidence(_sha256("atom x"))
    args = _args(_write(tmp_path, "a.json", body), _write(tmp_path, "b.json", body))
    args.dual_checker_report = str(report_path)
    return args


def _core_claimbook(verdict: str) -> Path:
    return _FIXTURES / f"dual_checker_claimbook_{verdict}.json"


def test_full_claim_match(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    body = _evidence(_sha256("atom x"))
    a = _write(tmp_path, "a.json", body)
    b = _write(tmp_path, "b.json", body)
    assert main_compare(_args(a, b)) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["schema_version"] == "mumei.evidence-comparison/v1"
    assert d["subject_match"] is True
    assert d["specification_match"] is True
    assert d["claims_match"] is True
    assert d["dual_checker_release"] == "unavailable"
    assert "claim_truth" in d["checks_not_performed"]
    assert "file_identity" in d["checks_not_performed"]


@pytest.mark.parametrize("verdict", ["accepted", "rejected"])
def test_release_projection_matches_published_core_fields(
    tmp_path: Path, verdict: str,
) -> None:
    book = _core_claimbook(verdict)
    args = _release_args(tmp_path, book)
    result = subprocess.run(
        [
            sys.executable, "-m", "agent", "evidence-compare",
            "--evidence-a", args.evidence_a, "--evidence-b", args.evidence_b,
            "--dual-checker-report", str(book),
        ],
        capture_output=True, text=True, check=True,
    )
    descriptor = json.loads(result.stdout)
    assert descriptor["claims_match"] is True
    assert descriptor["dual_checker_release"] == json.loads(book.read_text())["dual_checker_release"]


@pytest.mark.parametrize(
    ("comparison", "reason"),
    [("agreement", "both_discharged"), ("disagreement", "opposite_decisions"),
     ("incomparable", "timeout")],
)
def test_release_comparison_is_not_recomputed(
    tmp_path: Path, capsys: pytest.CaptureFixture, comparison: str, reason: str,
) -> None:
    book = json.loads(_core_claimbook("accepted").read_text())
    report = book["dual_checker_release"]
    report["atoms"][0].update(comparison=comparison, reason=reason)
    book["claims"] = [{"not_projected": "ignored"}]
    path = Path(_write(tmp_path, "claimbook.json", json.dumps(book)))
    assert main_compare(_release_args(tmp_path, path)) == 0
    descriptor = json.loads(capsys.readouterr().out)
    assert descriptor["dual_checker_release"] == report
    assert "claims" not in descriptor


@pytest.mark.parametrize(
    "body",
    [None, b"\xff", "{", "[]", "NaN", '{"schema": "mumei.claimbook/v1"}',
     '{"schema":"x","schema":"mumei.claimbook/v1"}'],
    ids=["missing", "non-utf8", "malformed", "array", "non-finite", "absent-report",
         "duplicate-key"],
)
def test_release_unavailable_does_not_break_record_comparison(
    tmp_path: Path, capsys: pytest.CaptureFixture, body: str | bytes | None,
) -> None:
    path = tmp_path / "claimbook.json"
    if body is not None:
        _write(tmp_path, path.name, body)
    assert main_compare(_release_args(tmp_path, path)) == 0
    descriptor = json.loads(capsys.readouterr().out)
    assert descriptor["claims_match"] is True
    assert descriptor["dual_checker_release"] == "unavailable"


@pytest.mark.parametrize(
    "override",
    [
        {"profile": "closed-integer-contracts/v2"},
        {"new_field": True},
        {"accepted": 1},
        {"agreement": True},
        {"incomparable": -1},
        {"blockers": ["missing_original", 2]},
        {"blockers": ["\ud800"]},
        {"atoms": [{"atom": "increment", "comparison": "agreement"}]},
        {"stages": [{"stage": "checker", "new_field": True}]},
    ],
    ids=["profile", "extra-field", "verdict-type", "count-type", "negative-count",
         "blocker-type", "lone-surrogate", "atom-shape", "stage-shape"],
)
def test_release_unrecognized_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture, override: dict,
) -> None:
    book = json.loads(_core_claimbook("accepted").read_text())
    book["dual_checker_release"].update(override)
    path = Path(_write(tmp_path, "claimbook.json", json.dumps(book)))
    assert main_compare(_release_args(tmp_path, path)) == 0
    assert json.loads(capsys.readouterr().out)["dual_checker_release"] == "unavailable"


def test_release_unknown_claimbook_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture,
) -> None:
    book = json.loads(_core_claimbook("accepted").read_text())
    book["schema"] = "mumei.claimbook/v2"
    path = Path(_write(tmp_path, "claimbook.json", json.dumps(book)))
    assert main_compare(_release_args(tmp_path, path)) == 0
    assert json.loads(capsys.readouterr().out)["dual_checker_release"] == "unavailable"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires Unix named pipes")
def test_release_fifo_is_unavailable_without_blocking(tmp_path: Path) -> None:
    pipe = tmp_path / "claimbook.json"
    os.mkfifo(pipe)
    args = _release_args(tmp_path, pipe)
    result = subprocess.run(
        [
            sys.executable, "-m", "agent", "evidence-compare",
            "--evidence-a", args.evidence_a, "--evidence-b", args.evidence_b,
            "--dual-checker-report", str(pipe),
        ],
        capture_output=True, text=True, check=True, timeout=15,
    )
    assert json.loads(result.stdout)["dual_checker_release"] == "unavailable"


def test_output_does_not_overwrite_release_report(
    tmp_path: Path, capsys: pytest.CaptureFixture,
) -> None:
    body = _core_claimbook("accepted").read_text()
    path = Path(_write(tmp_path, "claimbook.json", body))
    args = _release_args(tmp_path, path)
    args.output = str(path)
    assert main_compare(args) == 1
    assert "may not overwrite a declared input document" in capsys.readouterr().err
    assert path.read_text() == body


def test_unreadable_release_report_with_output_path(tmp_path: Path) -> None:
    parent = Path(_write(tmp_path, "not-a-directory.json", "{}"))
    args = _release_args(tmp_path, parent / "claimbook.json")
    output = tmp_path / "output.json"
    args.output = str(output)
    assert main_compare(args) == 0
    descriptor = json.loads(output.read_text(encoding="utf-8"))
    assert descriptor["dual_checker_release"] == "unavailable"
    assert descriptor["claims_match"] is True


def test_unproven_release_output_identity_cannot_overwrite_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _core_claimbook("accepted").read_text()
    path = Path(_write(tmp_path, "claimbook.json", body))
    args = _release_args(tmp_path, path)
    output = tmp_path / "alias.json"
    output.hardlink_to(path)
    args.output = str(output)
    samefile = Path.samefile

    def denied(self: Path, other: Path) -> bool:
        if self == path:
            raise PermissionError("fixture permission denied")
        return samefile(self, other)

    monkeypatch.setattr(Path, "samefile", denied)
    assert main_compare(args) == 1
    assert path.read_text() == body


def test_subject_mismatch_only(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    a = _write(tmp_path, "a.json", _evidence(_sha256("atom x")))
    b = _write(tmp_path, "b.json", _evidence(_sha256("atom y")))
    assert main_compare(_args(a, b)) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["subject_match"] is False
    assert d["specification_match"] is True
    assert d["claims_match"] is False


def test_specification_mismatch_only(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    same = _sha256("atom x")
    a = _write(tmp_path, "a.json", _evidence(same))
    b = _write(tmp_path, "b.json", _evidence(same, spec_id="source.other"))
    assert main_compare(_args(a, b)) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["subject_match"] is True
    assert d["specification_match"] is False
    assert d["claims_match"] is False


def test_malformed_a_is_static_error(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.json", "not json {{{")
    b = _write(tmp_path, "b.json", _evidence(_sha256("x")))
    assert main_compare(_args(a, b)) == 1


def test_wrong_schema_is_static_error(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.json", _evidence(_sha256("x"), schema="other/v9"))
    b = _write(tmp_path, "b.json", _evidence(_sha256("x")))
    assert main_compare(_args(a, b)) == 1


def test_missing_specification_is_static_error(tmp_path: Path) -> None:
    record = json.loads(_evidence(_sha256("x")))
    del record["specification"]
    a = _write(tmp_path, "a.json", json.dumps(record))
    b = _write(tmp_path, "b.json", _evidence(_sha256("x")))
    assert main_compare(_args(a, b)) == 1


def test_oversize_is_static_error(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.json", b" " * (65_536 + 1))
    b = _write(tmp_path, "b.json", _evidence(_sha256("x")))
    assert main_compare(_args(a, b)) == 1


def test_pathological_nesting_is_static_error(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.json", b"[" * 30_000 + b"]" * 30_000)
    b = _write(tmp_path, "b.json", _evidence(_sha256("x")))
    assert main_compare(_args(a, b)) == 1


def test_output_overwrite_guard(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.json", _evidence(_sha256("x")))
    b = _write(tmp_path, "b.json", _evidence(_sha256("x")))
    assert main_compare(_args(a, b, output=a)) == 1


def test_output_writes_descriptor(tmp_path: Path) -> None:
    body = _evidence(_sha256("x"))
    a = _write(tmp_path, "a.json", body)
    b = _write(tmp_path, "b.json", body)
    out = _write(tmp_path, "out.json", "")
    assert main_compare(_args(a, b, output=out)) == 0
    d = json.loads(Path(out).read_text())
    assert d["claims_match"] is True

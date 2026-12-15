"""Read-only contract-erosion guard for repair candidates."""
from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.contract_edit_guard import TrustEditCheck, without_approved_trust


@dataclass
class ErosionOutcome:
    passed: bool
    skipped: bool
    summary: str
    report: dict | None


@dataclass
class ErosionGuard:
    baseline_path: Path
    _temporary_directory: tempfile.TemporaryDirectory
    _original_bytes: bytes
    _warned_unavailable: bool = False
    _trust: TrustEditCheck | None = None
    _erosion_enabled: bool = True

    @classmethod
    def create(
        cls, source_file: str | Path, *, client: Any = None, erosion_enabled: bool = True,
    ) -> ErosionGuard:
        source_path = Path(source_file).expanduser().resolve()
        original_bytes = source_path.read_bytes()
        temporary_directory = tempfile.TemporaryDirectory(
            prefix="mumei-erosion-"
        )
        baseline_path = Path(temporary_directory.name).resolve() / source_path.name
        baseline_path.write_bytes(original_bytes)
        guard = cls(
            baseline_path=baseline_path,
            _temporary_directory=temporary_directory,
            _original_bytes=original_bytes,
        )
        guard._erosion_enabled = erosion_enabled
        if client is not None:
            guard._trust = TrustEditCheck(client, source_file, baseline_path.parent)
        return guard

    def close(self) -> None:
        self._temporary_directory.cleanup()

    def restore(self, source_file: str | Path) -> None:
        Path(source_file).write_bytes(self._original_bytes)

    def check(self, mumei_client: Any, source_file: str | Path) -> ErosionOutcome:
        if self._trust is not None:
            return self._check_contract_edit(mumei_client, source_file)
        try:
            result = mumei_client.erosion_check(
                str(Path(source_file).expanduser().resolve()),
                str(self.baseline_path),
            )
        except Exception:
            return ErosionOutcome(
                passed=False,
                skipped=False,
                summary="erosion check returned malformed output",
                report=None,
            )

        if not isinstance(result, dict):
            return ErosionOutcome(
                passed=False,
                skipped=False,
                summary="erosion check returned malformed output",
                report=None,
            )

        returncode = result.get("returncode")
        report = result.get("report")
        if not isinstance(report, dict):
            report = None
        stderr = str(result.get("stderr") or "").strip()

        if returncode == 2 and "unrecognized subcommand" in stderr.lower():
            if not self._warned_unavailable:
                print(
                    "mumei erosion unavailable; skipping contract erosion check",
                    file=sys.stderr,
                )
                self._warned_unavailable = True
            return ErosionOutcome(
                passed=True,
                skipped=True,
                summary="mumei erosion unavailable; skipping contract erosion check",
                report=None,
            )

        if returncode == 4:
            summary = "source cannot serve as an erosion baseline; skipping contract erosion check"
            if stderr:
                summary = f"{summary}: {stderr}"
            print(f"Warning: {summary}", file=sys.stderr)
            return ErosionOutcome(True, True, summary, None)

        if returncode == 0 and report is not None:
            return ErosionOutcome(True, False, "contract erosion check passed", report)

        if returncode == 1 and report is not None and report.get("status") == "fail":
            return ErosionOutcome(
                False,
                False,
                _erosion_summary(report),
                report,
            )

        return ErosionOutcome(
            passed=False,
            skipped=False,
            summary="erosion check returned malformed output",
            report=report,
        )

    def _check_contract_edit(self, client: Any, source_file: str | Path) -> ErosionOutcome:
        path = Path(source_file)
        try:
            source = path.read_bytes()
            if source == self._original_bytes:
                return ErosionOutcome(True, False, "source unchanged", None)
            assert self._trust is not None
            error, approved_kinds = self._trust.check(client, source_file)
            if error:
                return ErosionOutcome(False, False, error, None)
            if not self._erosion_enabled:
                return ErosionOutcome(True, False, "trust check passed", None)

            errors = self._core_erosion(client, str(path))
            masked: set[tuple[str, str]] = set()
            if "trusted_atom" in approved_kinds:
                masked.add(("trust_added", "candidate marks a verified baseline atom as trusted"))
            if "assumed_clause" in approved_kinds:
                masked.add(("inconclusive", "clause modes differ"))
            if errors and errors <= masked:
                neutral_baseline = self.baseline_path.parent / "neutral-baseline.mm"
                neutral_baseline.write_text(
                    without_approved_trust(self._original_bytes.decode("utf-8"), approved_kinds),
                    encoding="utf-8",
                )
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", suffix=".mm", prefix=".mumei-erosion-",
                    dir=path.resolve().parent,
                ) as projection:
                    projection.write(without_approved_trust(source.decode("utf-8"), approved_kinds))
                    projection.flush()
                    errors = self._core_erosion(client, projection.name, neutral_baseline)
            if errors:
                return ErosionOutcome(False, False, "Core erosion detected a weakened contract", None)
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ErosionOutcome(False, False, "Core erosion check is unavailable or inconsistent; repair not accepted", None)
        return ErosionOutcome(True, False, "contract edit checks passed", None)

    def _core_erosion(
        self, client: Any, source_file: str, baseline: Path | None = None,
    ) -> set[tuple[str, str]]:
        result = client.erosion_check(source_file, str(baseline or self.baseline_path))
        report = result["report"]
        atoms = report["atoms"]
        if not isinstance(atoms, list):
            raise ValueError("Malformed erosion atom list")
        errors = {
            (atom["status"], atom.get("detail", ""))
            for atom in atoms
            if atom["status"] not in _PRESERVED
        }
        expected = (1, "fail") if errors else (0, "pass")
        if (result["returncode"], report["status"]) != expected or report["schema"] != "mumei.erosion-report/v1":
            raise ValueError("Inconsistent erosion result")
        return errors


_PRESERVED = {"preserved", "strengthened", "refined"}


def apply_checked_edit(
    path: Path, candidate: str, client: Any, *, erosion_enabled: bool = True,
) -> str | None:
    guard = ErosionGuard.create(path, client=client, erosion_enabled=erosion_enabled)
    accepted = False
    try:
        path.write_text(candidate, encoding="utf-8")
        outcome = guard.check(client, path)
        accepted = outcome.passed
        return None if accepted else outcome.summary
    finally:
        try:
            if not accepted:
                guard.restore(path)
        finally:
            guard.close()


def create_guard(
    source_file: str | Path,
    *,
    enabled: bool,
    client: Any = None,
) -> ErosionGuard | None:
    if (not enabled and client is None) or not Path(source_file).expanduser().is_file():
        return None
    return ErosionGuard.create(source_file, client=client, erosion_enabled=enabled)


def _erosion_summary(report: dict) -> str:
    atoms = report.get("atoms")
    failures: list[str] = []
    if isinstance(atoms, list):
        for atom in atoms:
            if not isinstance(atom, dict):
                continue
            status = str(atom.get("status") or "")
            if status in {"preserved", "strengthened", "refined"}:
                continue
            name = str(atom.get("name") or "<unknown>")
            detail = atom.get("detail")
            failure = f"{name}: {status or 'failed'}"
            if detail:
                failure += f" ({detail})"
            counterexample = atom.get("counterexample")
            if counterexample is not None:
                failure += (
                    " counterexample: "
                    + json.dumps(counterexample, sort_keys=True, ensure_ascii=False)
                )
            failures.append(failure)
    return "; ".join(failures) or "contract erosion detected"


def structured_feedback(outcome: ErosionOutcome) -> dict[str, object]:
    report = outcome.report or {}
    atoms = report.get("atoms")
    loss_vector: list[dict[str, object]] = []
    if isinstance(atoms, list):
        for atom in atoms:
            if not isinstance(atom, dict):
                continue
            status = str(atom.get("status") or "")
            if status in {"preserved", "strengthened", "refined"}:
                continue
            name = str(atom.get("name") or "<unknown>")
            detail = str(atom.get("detail") or status or "contract weakened")
            loss_vector.append(
                {
                    "violated_property": f"{name}: {detail}",
                    "counter_example": atom.get("counterexample"),
                }
            )
    if not loss_vector:
        loss_vector.append(
            {
                "violated_property": outcome.summary,
                "counter_example": None,
            }
        )
    return {
        "status": "verification_failed",
        "error_type": "contract_erosion",
        "location": None,
        "reconstruction_loss": {
            "loss_set_size": len(loss_vector),
            "is_zero_loss": False,
            "loss_vector": loss_vector,
        },
        "feedback_instruction": outcome.summary,
    }

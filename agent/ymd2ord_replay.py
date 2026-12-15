"""Finite host replay of the repository-owned W7-1 Python controls."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Literal

_CONTROLS = (
    ("fixed", "4fc1d649fb66b28146c9a26ff1c54b46f96977ff5731938034b72de421b5607d"),
    ("buggy", "2a5bd4e1bfe0aa7b54416c5a0a1af0239df9f0f6915e1347002e854ed8a25801"),
)
_SOURCE_DIR = Path(__file__).resolve().parent


class ReplayBindingError(ValueError):
    """A repository-owned control could not be bound to its expected bytes."""


@dataclass(frozen=True)
class CaseResult:
    status: Literal["unsupported", "match", "difference", "unexpected_exception"]
    normalized: tuple[int, int, int] | None = None
    fixed: int | None = None
    buggy: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ReplayReport:
    fixed_sha256: str
    buggy_sha256: str
    cases: tuple[CaseResult, ...]


def _admit(case: tuple[object, ...]) -> tuple[int, int, int] | str:
    if type(case) is not tuple or len(case) != 3:
        return "expected_year_month_day"
    year, month, day = case
    if not all(type(value) is int or type(value) is bool for value in case):
        return "expected_builtin_int_or_bool"
    year, month, day = int(year), int(month), int(day)
    if not 1970 <= year <= 9999:
        return "year_out_of_range"
    try:
        date(year, month, day)
    except (ValueError, OverflowError):
        return "invalid_gregorian_date"
    return year, month, day


def _bound_sources() -> list[tuple[str, str, bytes]]:
    sources = []
    for variant, expected in _CONTROLS:
        try:
            source = (_SOURCE_DIR / f"_ymd2ord_{variant}.py").read_bytes()
        except OSError:
            raise ReplayBindingError(f"{variant} source unavailable") from None
        actual = sha256(source).hexdigest()
        if actual != expected:
            raise ReplayBindingError(f"{variant} source digest mismatch")
        sources.append((variant, actual, source))
    return sources


def _load(variant: str, source: bytes) -> Callable[[int, int, int], int]:
    namespace = {"__builtins__": {}}
    exec(compile(source, f"<ymd2ord-{variant}>", "exec"), namespace)
    return namespace["_ymd2ord"]


def _run_case(
    case: tuple[object, ...],
    fixed: Callable[[int, int, int], int],
    buggy: Callable[[int, int, int], int],
) -> CaseResult:
    normalized = _admit(case)
    if isinstance(normalized, str):
        return CaseResult("unsupported", reason=normalized)
    values = []
    for variant, control in (("fixed", fixed), ("buggy", buggy)):
        try:
            values.append(control(*normalized))
        except Exception as exc:
            return CaseResult(
                "unexpected_exception",
                normalized=normalized,
                reason=f"{variant}:{type(exc).__name__}",
            )
    fixed_value, buggy_value = values
    return CaseResult(
        "match" if fixed_value == buggy_value else "difference",
        normalized=normalized,
        fixed=fixed_value,
        buggy=buggy_value,
    )


def replay_ymd2ord(cases: Iterable[tuple[object, ...]]) -> ReplayReport:
    """Compare two pinned controls on supplied cases, not on the entire domain.

    Admit exact built-in ints and bools; normalize bools to 0/1, then require
    a valid Gregorian date in years 1970..9999. Out-of-domain cases are not
    executed. The supported domain expects integer returns, not exceptions.
    Source bytes are repository-owned; the caller supplies only case data.
    """
    (fixed_name, fixed_sha, fixed_source), (buggy_name, buggy_sha, buggy_source) = _bound_sources()
    fixed = _load(fixed_name, fixed_source)
    buggy = _load(buggy_name, buggy_source)
    return ReplayReport(
        fixed_sha,
        buggy_sha,
        tuple(_run_case(case, fixed, buggy) for case in cases),
    )

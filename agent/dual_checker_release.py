"""Read the declared dual-checker section of a Core Claim Book."""

from __future__ import annotations

import json
import os
import stat
from typing import Literal

CLAIMBOOK_SCHEMA = "mumei.claimbook/v1"
RELEASE_PROFILE = "closed-integer-contracts/v1"
MAX_CLAIMBOOK_BYTES = 32 * 1024 * 1024

_REPORT_KEYS = {
    "profile", "accepted", "agreement", "comparable", "incomparable",
    "blockers", "atoms", "stages",
}
_ATOM_KEYS = {"atom", "comparison", "reason"}
_STAGE_KEYS = {"stage", "relationship", "guarantee", "added_trust", "recheck"}


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON property")
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


def _open_nonblocking(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _utf8_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _string_rows(value: object, keys: set[str]) -> bool:
    return isinstance(value, list) and all(
        isinstance(row, dict) and row.keys() == keys
        and all(_utf8_text(field) for field in row.values())
        for row in value
    )


def read_dual_checker_release(path: str | None) -> dict | Literal["unavailable"]:
    """Return the recognized report unchanged; do not evaluate the release gate."""
    if path is None:
        return "unavailable"
    try:
        with open(path, "rb", opener=_open_nonblocking) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return "unavailable"
            data = handle.read(MAX_CLAIMBOOK_BYTES + 1)
        if len(data) > MAX_CLAIMBOOK_BYTES:
            return "unavailable"
        book = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (OSError, ValueError, RecursionError):
        return "unavailable"
    if not isinstance(book, dict) or book.get("schema") != CLAIMBOOK_SCHEMA:
        return "unavailable"
    report = book.get("dual_checker_release")
    if (
        not isinstance(report, dict)
        or report.keys() != _REPORT_KEYS
        or report["profile"] != RELEASE_PROFILE
        or type(report["accepted"]) is not bool
        or any(
            type(report[key]) is not int or report[key] < 0
            for key in ("agreement", "comparable", "incomparable")
        )
        or not isinstance(report["blockers"], list)
        or not all(_utf8_text(blocker) for blocker in report["blockers"])
        or not _string_rows(report["atoms"], _ATOM_KEYS)
        or not _string_rows(report["stages"], _STAGE_KEYS)
    ):
        return "unavailable"
    return report

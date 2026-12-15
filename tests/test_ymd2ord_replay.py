from datetime import date

import pytest

from agent import ymd2ord_replay as replay


@pytest.mark.parametrize(
    ("case", "offset"),
    [
        ((1970, 1, 1), 0),
        ((9999, 12, 31), 0),
        ((1971, 2, 28), 0),
        ((1972, 2, 29), 1),
        ((1972, 3, 1), 0),
        ((2000, 2, 29), 1),
        ((2100, 2, 28), 0),
        ((1970, True, True), 0),
    ],
)
def test_finite_replay(case, offset):
    report = replay.replay_ymd2ord([case])
    expected = (date(*case) - date(1970, 1, 1)).days
    assert report.cases == (
        replay.CaseResult("difference" if offset else "match", tuple(map(int, case)), expected, expected + offset),
    )
    assert all(type(value) is int for value in report.cases[0].normalized)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ((1970, 1), "expected_year_month_day"),
        ((1969, 12, 31), "year_out_of_range"),
        ((10000, 1, 1), "year_out_of_range"),
        ((True, 1, 1), "year_out_of_range"),
        ((False, 1, 1), "year_out_of_range"),
        ((1970, 13, 1), "invalid_gregorian_date"),
        ((1970, False, 1), "invalid_gregorian_date"),
        ((1970, 1, False), "invalid_gregorian_date"),
        ((2100, 2, 29), "invalid_gregorian_date"),
        ((1970, 1, 10**50), "invalid_gregorian_date"),
        ((1970.0, 1, 1), "expected_builtin_int_or_bool"),
        ((float("nan"), 1, 1), "expected_builtin_int_or_bool"),
        ((float("inf"), 1, 1), "expected_builtin_int_or_bool"),
        (("1970", 1, 1), "expected_builtin_int_or_bool"),
        ((1970, None, 1), "expected_builtin_int_or_bool"),
        ((1970, 1, []), "expected_builtin_int_or_bool"),
    ],
)
def test_unsupported_cases_are_not_executed(monkeypatch, case, reason):
    def should_not_run(*_):
        pytest.fail("unsupported case executed")

    monkeypatch.setattr(replay, "_load", lambda *_: should_not_run)
    assert replay.replay_ymd2ord([case]).cases == (replay.CaseResult("unsupported", reason=reason),)


def test_int_subclass_is_not_coerced():
    class ForeignInt(int):
        def __int__(self):
            pytest.fail("unexpected user conversion")

    row, = replay.replay_ymd2ord([(1970, 1, ForeignInt(1))]).cases
    assert row.status == "unsupported"


def test_unexpected_exception_is_not_an_output_match(monkeypatch):
    def raising(*_):
        raise ValueError("not evidence")

    monkeypatch.setattr(replay, "_load", lambda *_: raising)
    row, = replay.replay_ymd2ord([(1970, 1, 1)]).cases
    assert row == replay.CaseResult("unexpected_exception", (1970, 1, 1), reason="fixed:ValueError")


@pytest.mark.parametrize("variant", ["fixed", "buggy"])
def test_tampered_source_is_rejected_before_either_control_loads(monkeypatch, tmp_path, variant):
    for role in ("fixed", "buggy"):
        name = f"_ymd2ord_{role}.py"
        source = (replay._SOURCE_DIR / name).read_bytes()
        (tmp_path / name).write_bytes(source + b"\n" if variant == role else source)

    def should_not_load(*_):
        pytest.fail("variant loaded despite failed binding")

    monkeypatch.setattr(replay, "_SOURCE_DIR", tmp_path)
    monkeypatch.setattr(replay, "_load", should_not_load)
    with pytest.raises(replay.ReplayBindingError, match=f"{variant} source digest mismatch"):
        replay.replay_ymd2ord([(1970, 1, 1)])

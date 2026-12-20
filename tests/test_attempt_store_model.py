"""Finite, seeded comparisons of the file-backed publication contract."""

import json
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest

from agent.verification_attempt import AttemptSequence, FileAttemptSequenceStore
from tests.oracle_non_vacuity import OracleNonVacuityReport, OracleRequirements


@dataclass(frozen=True)
class Op:
    kind: str
    stamp: int = 1
    updated: int = 2


@dataclass(frozen=True)
class Divergence:
    op: Op
    expected: object
    actual: object


BASE = AttemptSequence("a" * 64, 10).begin_attempt()
NOT_COVERED = (
    "power loss and cross-process/cross-host scheduling",
    "Core evidence acceptance (not reported by the store)",
)


def snapshot(stamp):
    return None if stamp is None else replace(BASE, report_stamp=stamp)


def serial_step(current, op):
    """Model only a fixed lineage with independently ordered report stamps."""
    if op.kind == "invalidate":
        return None, None
    if op.kind == "foreign_schema":
        return "schema", None
    if op.kind in ("interrupt", "read"):
        return current, None
    if current == "schema":
        replies = ("schema", "schema") if op.kind == "race" else "schema"
        return current, replies
    if op.kind == "publish":
        if current in (None, op.stamp):
            return op.stamp, op.stamp
        return current, "conflict"
    assert op.kind == "cas"
    if current != op.stamp:
        return current, "stale"
    if op.updated < op.stamp:
        return current, "non-extension"
    return op.updated, op.updated


def outcomes(current, op):
    if op.kind != "race":
        return [serial_step(current, op)]
    # Evaluate both legal orders and keep replies associated with each writer.
    first = Op("cas", op.stamp, op.stamp + 1)
    second = Op("cas", op.stamp, op.stamp + 2)
    allowed = []
    for a, b, reversed_order in ((first, second, False), (second, first, True)):
        intermediate, reply_a = serial_step(current, a)
        final, reply_b = serial_step(intermediate, b)
        replies = (reply_b, reply_a) if reversed_order else (reply_a, reply_b)
        allowed.append((final, replies))
    return allowed


def observe(call):
    try:
        return call()
    except json.JSONDecodeError:
        return "torn"
    except ValueError as error:
        return {
            "attempt sequence requires its declared snapshot schema": "schema",
            "canonical sequence publication conflict": "conflict",
            "canonical sequence compare failed": "stale",
            "updated sequence does not extend the canonical lineage": "non-extension",
        }.get(str(error), f"unexpected ValueError: {error}")


class FileStore:
    def __init__(self, path, fault):
        self.path = path
        self.fault = fault

    def open(self):
        return FileAttemptSequenceStore(str(self.path))

    def apply(self, op):
        store = self.open()
        if op.kind == "invalidate":
            # The host owns the file; the store has no invalidation method.
            if self.fault != "ignored_invalidation":
                self.path.unlink(missing_ok=True)
        elif op.kind == "foreign_schema":
            document = snapshot(op.stamp).to_dict()
            if self.fault != "accepted_old_schema":
                document["schema_version"] = "mumei.verifier-attempt-sequence/v0"
            self.path.write_text(json.dumps(document), encoding="utf-8")
        elif op.kind == "interrupt":
            # Represent a stopped writer before replace, not a process kill.
            partial = self.path.with_suffix(".abandoned.tmp")
            partial.write_text('{"schema_version":', encoding="utf-8")
            if self.fault == "promoted_torn_write":
                partial.replace(self.path)
        elif op.kind == "publish":
            return observe(lambda: store.publish(snapshot(op.stamp)))
        elif op.kind == "cas":
            return observe(
                lambda: store.compare_and_set(snapshot(op.stamp), snapshot(op.updated))
            )
        elif op.kind == "race":
            barrier = Barrier(2, timeout=30)

            def writer(stamp):
                barrier.wait()
                writer_store = self.open()
                if self.fault == "lost_race_write":
                    writer_store._write = lambda _sequence: None
                return observe(
                    lambda: writer_store.compare_and_set(snapshot(op.stamp), snapshot(stamp))
                )

            with ThreadPoolExecutor(max_workers=2) as executor:
                pending = [executor.submit(writer, op.stamp + i) for i in (1, 2)]
                return tuple(future.result() for future in pending)
        else:
            assert op.kind == "read"
        return None


def as_snapshot(value):
    if isinstance(value, tuple):
        return tuple(as_snapshot(reply) for reply in value)
    return snapshot(value) if isinstance(value, int) else value


def replay(ops, fault=None):
    current = None
    comparisons = 0
    with TemporaryDirectory() as root:
        actual = FileStore(Path(root) / "canonical.json", fault)
        for op in ops:
            candidates = outcomes(current, op)
            reply = actual.apply(op)
            observed = (observe(lambda: actual.open().current), reply)
            expected = [as_snapshot(candidate) for candidate in candidates]
            comparisons += 1
            if observed not in expected:
                return comparisons, Divergence(op, expected, observed)
            current, _ = candidates[expected.index(observed)]
    return comparisons, None


def check_sequence(seed, ops, fault=None):
    comparisons, failure = replay(ops, fault)
    if failure is not None:
        # Shortest failing prefix first, then remove single ops until no
        # further removal reproduces a mismatch at the same operation.
        trace = ops[:comparisons]
        index = 0
        while index < len(trace) - 1:
            candidate = trace[:index] + trace[index + 1 :]
            reduced_comparisons, reduced = replay(candidate, fault)
            if reduced is not None and reduced_comparisons == len(candidate):
                trace, failure, index = candidate, reduced, 0
            else:
                index += 1
        pytest.fail(f"seed={seed} trace={trace!r} divergence={failure!r}")

    OracleNonVacuityReport(
        oracle_name=f"attempt store seed={seed}",
        comparisons=comparisons,
        hits=0,
        invalidations=0,
        positive_controls_fired=0,
        negative_controls_rejected=0,
        not_covered=NOT_COVERED,
    ).assert_non_vacuous(
        OracleRequirements(
            require_positive_controls=False,
            require_negative_controls=False,
        )
    )


def seeded_ops(seed):
    rng = random.Random(seed)
    kinds = ("publish", "cas", "race", "foreign_schema", "interrupt", "invalidate", "read")
    stamp = rng.randint(1, 4)
    # Exercise first-wins publication and both CAS guards before mixing ops.
    prefix = (
        Op("read"),
        Op("publish", stamp),
        Op("publish", stamp),
        Op("publish", stamp + 1),
        Op("interrupt"),
        Op("race", stamp),
        Op("cas", stamp, stamp + 1),
        Op("foreign_schema", stamp),
        Op("invalidate"),
        Op("publish", stamp),
        Op("cas", stamp, stamp + 1),
        Op("cas", stamp + 1, stamp),
    )
    return prefix + tuple(
        Op(rng.choice(kinds), rng.randint(1, 6), rng.randint(1, 6)) for _ in range(48)
    )


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 5, 8, 13, 21, 34, 55, 89, 144, 2074, 65535])
def test_file_attempt_store_matches_seeded_model(seed):
    check_sequence(seed, seeded_ops(seed))


@pytest.mark.parametrize(
    ("fault", "last_op", "trace_length"),
    [
        ("ignored_invalidation", "invalidate", 2),
        ("accepted_old_schema", "foreign_schema", 1),
        ("promoted_torn_write", "interrupt", 1),
        ("lost_race_write", "race", 2),
    ],
)
def test_attempt_model_detects_store_fault(fault, last_op, trace_length):
    with pytest.raises(
        pytest.fail.Exception,
        match=rf"seed=2074 trace=.*kind='{last_op}'.*divergence=",
    ) as caught:
        check_sequence(2074, seeded_ops(2074), fault)
    trace, _ = str(caught.value).split(" divergence=", 1)
    assert trace.count("Op(kind=") == trace_length


def test_attempt_model_rejects_an_empty_sequence():
    with pytest.raises(AssertionError, match=r"comparisons must be > 0"):
        check_sequence(2074, ())

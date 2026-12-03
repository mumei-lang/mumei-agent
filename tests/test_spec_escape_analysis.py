"""Tests for spec-only escape analysis (#1573).

Two layers: mechanism/vocabulary/roll-up tests with the solver boundary
stubbed (run everywhere), and live-solver tests mirroring the #1558 escape
classes (skip when no mumei binary is present — same environmental contract
as the rest of the harness)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from agent.spec_escape_analysis import (
    CEILING,
    COVERAGE_CATALOG,
    analyze_atom_escape,
    analyze_escape,
)

STRUCT = ["struct Parsed {\n    ok: bool,\n    value: i64,\n}"]

WEAK_SPEC = {
    "name": "parse_amount",
    "params": [{"name": "value", "type": "i64"}],
    "requires": ["value >= (0 - 2147483648) && value <= 2147483647"],
    "ensures": ["result.ok => (value > 0 && result.value == value)"],
    "struct_defs": STRUCT,
}
STRONG_SPEC = dict(
    WEAK_SPEC,
    ensures=["result.ok => (value > 0 && result.value == value) && (value > 0 => (result.ok && result.value == value))"],
)

MUMEI_BIN = "/home/ubuntu/repos/mumei/target/debug/mumei"
def _solver_present() -> bool:
    try:
        if Path(MUMEI_BIN).is_file():
            return True
    except PermissionError:
        # inaccessible intermediate directories raise instead of returning
        # False — absence must degrade to skip, never a collection error
        pass
    return shutil.which("mumei") is not None


HAS_SOLVER = _solver_present()
needs_solver = pytest.mark.skipif(not HAS_SOLVER, reason="mumei binary not present in this environment")


@pytest.fixture
def stub_probes(monkeypatch):
    """Stub the probe boundary: each class probe returns a scripted result."""
    import agent.spec_escape_analysis as sea

    def apply(results):
        def fake_probe(atom, body, mumei_bin, timeout_s):
            # dispatch on body shape: never-success struct vs zero constant
            if "ok: false" in body:
                return results.get("never_success", {"status": "no_escape_detected"})
            return results.get("constant_output", {"status": "no_escape_detected"})

        monkeypatch.setattr(sea, "_class_probe", fake_probe)

    return apply


class TestVocabularyHonesty:
    def test_non_vacuous_token_absent_everywhere(self) -> None:
        """The forbidden verdict token must never appear in produced artifacts
        nor in module code outside its explicit prohibition mentions."""
        artifact = analyze_escape([], solver=False)
        assert "non_vacuous" not in str(artifact)
        artifact2 = analyze_escape([dict(WEAK_SPEC, requires=[], ensures=[])], solver=False)
        assert "non_vacuous" not in str(artifact2)

        # Source scan with an explicit allowlist: the only permitted occurrences
        # are the prohibition statements themselves. If the module ever emits the
        # token anywhere else — a verdict, a doc phrase repurposed positively —
        # this test fails. The allowlist is exact-string, not a pattern.
        import agent.spec_escape_analysis as sea

        ALLOWED_PROHIBITION_MENTIONS = [
            "never `non_vacuous`.",  # vocabulary ceiling statement in module docstring
            "`non_vacuous` is not part of this vocabulary and never will be.",
        ]
        source = open(sea.__file__).read()
        for mention in ALLOWED_PROHIBITION_MENTIONS:
            assert mention in source, f"allowlist drifted from module — re-audit the prohibition mention: {mention!r}"
            source = source.replace(mention, "")
        assert "non_vacuous" not in source, "forbidden verdict token present in module outside allowlisted prohibition mentions"

    def test_ceiling_is_internal_consistency_only(self) -> None:
        artifact = analyze_escape([], solver=False)
        ceiling = artifact["ceiling"]
        for forbidden_claim in ("implementation correctness", "intent fidelity", "adequacy"):
            assert forbidden_claim in ceiling, "ceiling must name what this evidence never is"
        assert "no_cataloged_escape_detected" in ceiling

    def test_coverage_catalog_machine_readable(self) -> None:
        artifact = analyze_escape([], solver=False)
        assert set(artifact["coverage_catalog"]) == {"never_success", "constant_output"}
        assert artifact["coverage_catalog"] == COVERAGE_CATALOG

    def test_outcome_vocabulary_exact(self, stub_probes) -> None:
        stub_probes({"never_success": {"status": "escape_detected"}})
        entry = analyze_atom_escape(WEAK_SPEC)
        assert entry["outcome"] == "escape_detected"
        assert entry["outcome"] in {"escape_detected", "no_cataloged_escape_detected", "not_established"}


class TestRollupComposition:
    def test_no_cataloged_escape_when_all_negative(self, stub_probes) -> None:
        stub_probes({})  # default no_escape_detected everywhere
        entry = analyze_atom_escape(WEAK_SPEC)
        assert entry["outcome"] == "no_cataloged_escape_detected"

    def test_escape_detected_wins(self, stub_probes) -> None:
        """Scalar atom: constant-output escape detected rolls up even when
        never_success is not applicable to the shape."""
        scalar = {"name": "clamp", "params": [{"name": "x", "type": "i64"}], "requires": ["x >= 0"], "ensures": ["result >= 0"]}
        stub_probes({"constant_output": {"status": "escape_detected"}})
        entry = analyze_atom_escape(scalar)
        assert entry["outcome"] == "escape_detected"
        assert "constant_output" in entry["detected_classes"]

    def test_operational_failure_is_not_clean(self, stub_probes) -> None:
        """A class that could not be evaluated must never read as clean —
        incomplete evaluation degrades to not_established."""
        stub_probes({"never_success": {"status": "not_established", "reason": "solver/operational failure"}})
        entry = analyze_atom_escape(WEAK_SPEC)
        assert entry["outcome"] == "not_established"

    def test_scalar_atom_rollup(self, stub_probes) -> None:
        scalar = {"name": "clamp", "params": [{"name": "x", "type": "i64"}], "requires": ["x >= 0"], "ensures": ["result >= 0"]}
        stub_probes({})
        entry = analyze_atom_escape(scalar)
        assert entry["escape_classes"]["never_success"]["status"] == "not_applicable"
        assert entry["outcome"] == "no_cataloged_escape_detected"


class TestCoverageAndFailClosed:
    def test_empty_clauses_not_established(self) -> None:
        atom = {"name": "nothing", "params": [], "requires": [], "ensures": []}
        entry = analyze_atom_escape(atom, solver=True)
        assert entry["outcome"] == "not_established"
        assert "no clauses" in entry["coverage_note"]

    def test_solver_disabled_never_guesses(self) -> None:
        entry = analyze_atom_escape(WEAK_SPEC, solver=False)
        assert entry["outcome"] == "not_established"
        assert "solver disabled" in entry["coverage_note"]

    def test_uncovered_shape_never_silently_strong(self, stub_probes) -> None:
        """Atoms whose shape no catalog entry covers roll up to
        not_established — uncovered is not strength."""
        uncovered = {
            "name": "mystery",
            "params": [{"name": "x", "type": "i64"}],
            "requires": ["x >= 0"],
            "ensures": ["result"],
            "struct_defs": ["struct Opaque {\n    ok: bool,\n    payload: f64,\n}"],
        }
        stub_probes({})
        entry = analyze_atom_escape(uncovered)
        # f64 field blocks mechanical zero-valuing — never_success/constant_output not derivable
        ns = entry["escape_classes"]["never_success"]
        assert ns["status"] in {"not_applicable", "not_established"}

    def test_malformed_atom_defensive(self) -> None:
        """Malformed input never crashes and never produces positive outcomes."""
        for malformed in (
            {"name": 42, "requires": "not-a-list-but-string", "ensures": None},
            {"name": "", "requires": ["x"], "ensures": ["y"]},
            {"requires": ["result.ok"], "ensures": ["result.ok"]},
        ):
            entry = analyze_atom_escape(malformed, solver=False)
            assert entry["outcome"] == "not_established"

    def test_summary_counts(self, stub_probes) -> None:
        stub_probes({})
        artifact = analyze_escape([WEAK_SPEC, dict(WEAK_SPEC, requires=[], ensures=[])], solver=True)
        assert artifact["summary"]["atoms"] == 2
        assert artifact["summary"].get("no_cataloged_escape_detected", 0) + artifact["summary"].get("not_established", 0) == 2


class TestFailureClassificationFailClosed:
    """The blocking defect class: verification/lowering failure must never
    read as `no_escape_detected` — the spec rejecting the degenerate body is
    only evidenced when verification genuinely executed."""

    def _probe_with_output(self, monkeypatch, output):
        import agent.spec_escape_analysis as sea

        monkeypatch.setattr(sea, "_run_verify", lambda source, mumei_bin, timeout_s: (output, None))
        return sea._class_probe(WEAK_SPEC, "Parsed { ok: false, value: 0 }", None, 10)

    def test_unresolved_names_not_negative_evidence(self, monkeypatch) -> None:
        """GO01-D07 shape: unresolved identifiers surface as
        postcondition_violated but the proof attempt never ran."""
        result = self._probe_with_output(monkeypatch, {
            "status": "failed",
            "failure_type": "postcondition_violated",
            "diagnostics": [{
                "failure_type": "postcondition_violated",
                "message": "Verification Error: unresolved name(s) in ensures: has_limit, limit — every name must be a parameter",
            }],
        })
        assert result["status"] == "not_established"

    def test_spec_lowering_failed_not_negative(self, monkeypatch) -> None:
        result = self._probe_with_output(monkeypatch, {
            "status": "failed",
            "failure_type": "spec_lowering_failed",
            "diagnostics": [{"failure_type": "spec_lowering_failed", "message": "could not lower clause"}],
        })
        assert result["status"] == "not_established"

    def test_input_error_internal_error_unverifiable(self, monkeypatch) -> None:
        for bad in ("input_error", "internal_error", "unverifiable"):
            result = self._probe_with_output(monkeypatch, {"status": bad, "diagnostics": [{"message": "x"}]})
            assert result["status"] == "not_established", bad

    def test_no_diagnostics_not_negative(self, monkeypatch) -> None:
        result = self._probe_with_output(monkeypatch, {"status": "failed", "diagnostics": []})
        assert result["status"] == "not_established"

    def test_unknown_failure_type_fail_closed(self, monkeypatch) -> None:
        result = self._probe_with_output(monkeypatch, {
            "status": "failed",
            "failure_type": "some_future_failure_type",
            "diagnostics": [{"failure_type": "some_future_failure_type", "message": "new thing"}],
        })
        assert result["status"] == "not_established"

    def test_genuine_postcondition_violation_is_negative(self, monkeypatch) -> None:
        """The positive control: genuine semantic failure — verification
        executed, degenerate body does not satisfy — IS negative evidence."""
        result = self._probe_with_output(monkeypatch, {
            "status": "failed",
            "failure_type": "postcondition_violated",
            "diagnostics": [{
                "failure_type": "postcondition_violated",
                "message": "Verification Error: Postcondition (ensures) is not satisfied.",
            }],
        })
        assert result["status"] == "no_escape_detected"

    def test_rollup_unresolved_names_never_clean(self, monkeypatch) -> None:
        """End-to-end: GO01-D07-like input must never roll up to
        no_cataloged_escape_detected — overall not_established."""
        import agent.spec_escape_analysis as sea

        unresolved_output = {
            "status": "failed",
            "failure_type": "postcondition_violated",
            "diagnostics": [{
                "failure_type": "postcondition_violated",
                "message": "Verification Error: unresolved name(s) in ensures: has_limit, limit",
            }],
        }
        monkeypatch.setattr(sea, "_run_verify", lambda source, mumei_bin, timeout_s: (unresolved_output, None))
        go01 = dict(WEAK_SPEC, ensures=["result.ok => slice_to(value, has_limit, limit) == result.value"])
        entry = analyze_atom_escape(go01)
        assert entry["outcome"] == "not_established"


@needs_solver
class TestLiveSolverEscapeClasses:
    """#1558-mirroring escape classes against the real verifier."""

    def test_one_sided_implication_escape_detected(self) -> None:
        """The exact #1558 vacuity shape: one-sided implication admits the
        never-success implementation — must be proven present."""
        entry = analyze_atom_escape(WEAK_SPEC, mumei_bin=MUMEI_BIN)
        assert entry["outcome"] == "escape_detected"
        assert "never_success" in entry["detected_classes"]

    def test_strengthened_spec_no_escape(self) -> None:
        """The fixture-measurement strengthened correction: both directions
        pinned — never-success no longer satisfies."""
        entry = analyze_atom_escape(STRONG_SPEC, mumei_bin=MUMEI_BIN)
        assert entry["outcome"] == "no_cataloged_escape_detected"

    def test_constant_output_degeneracy_scalar(self) -> None:
        weak = {"name": "clamp", "params": [{"name": "x", "type": "i64"}], "requires": ["x >= 0 && x <= 100"], "ensures": ["result >= 0 && result <= 100"]}
        entry = analyze_atom_escape(weak, mumei_bin=MUMEI_BIN)
        assert entry["outcome"] == "escape_detected"
        assert "constant_output" in entry["detected_classes"]

    def test_strong_scalar_no_escape(self) -> None:
        strong = {"name": "clamp", "params": [{"name": "x", "type": "i64"}], "requires": ["x >= 0 && x <= 100"], "ensures": ["result == x"]}
        entry = analyze_atom_escape(strong, mumei_bin=MUMEI_BIN)
        assert entry["outcome"] == "no_cataloged_escape_detected"

    def test_go01_unresolved_names_live(self) -> None:
        """Live reproduction of the parent-reported blocking defect: the
        GO01-D07 shape (unresolved slice_to/has_limit/limit in ensures) must
        be not_established, never no_cataloged_escape_detected."""
        go01 = dict(WEAK_SPEC, ensures=["result.ok => slice_to(value, has_limit, limit) == result.value"])
        entry = analyze_atom_escape(go01, mumei_bin=MUMEI_BIN)
        assert entry["outcome"] == "not_established"
        for cls in entry["escape_classes"].values():
            assert cls["status"] != "no_escape_detected" or "unresolved" not in cls.get("reason", "")

    def test_requires_unsat_never_spurious_escape(self) -> None:
        """Unsatisfiable requires make any implementation verify vacuously —
        a clean probe there is spurious and must be not_established."""
        unsat = dict(WEAK_SPEC, requires=["value > 0 && value < 0"])
        entry = analyze_atom_escape(unsat, mumei_bin=MUMEI_BIN)
        assert entry["outcome"] == "not_established"

    def test_solver_failure_fail_closed(self) -> None:
        """A missing binary is operational failure — not_established, never clean."""
        entry = analyze_atom_escape(WEAK_SPEC, mumei_bin="/nonexistent/mumei-binary")
        assert entry["outcome"] == "not_established"

    def test_adversarial_uncataloged_shape_honest(self) -> None:
        """Adversarial case: a spec vacuous through an UNCATALOGED class
        (e.g. escape requires non-zero constant fields) — the analysis must
        report no_cataloged_escape_detected or not_established honestly and
        never claim strength. This test pins the honesty of the ceiling:
        the vocabulary itself admits the gap."""
        tricky = {
            "name": "parse",
            "params": [{"name": "value", "type": "i64"}],
            "requires": ["value >= 0 && value <= 2147483647"],
            "ensures": ["result.ok => result.value == 42"],
            "struct_defs": STRUCT,
        }
        entry = analyze_atom_escape(tricky, mumei_bin=MUMEI_BIN)
        assert entry["outcome"] in {"escape_detected", "no_cataloged_escape_detected", "not_established"}
        assert entry["outcome"] != "non_vacuous"
        if entry["outcome"] == "no_cataloged_escape_detected":
            # the ceiling text must be present in the artifact so consumers
            # see that uncataloged escapes are indistinguishable from strength
            artifact = analyze_escape([tricky], mumei_bin=MUMEI_BIN)
            assert "indistinguishable from strength" in artifact["ceiling"]


def test_solver_detection_degrades_on_permission_error() -> None:
    """Collection-time solver detection must never crash: inaccessible paths
    raise PermissionError on some environments and must degrade to skip."""
    assert isinstance(HAS_SOLVER, bool)

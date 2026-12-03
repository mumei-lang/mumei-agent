"""Tests for the witness-sensitivity heuristic layer (#1574).

Adversarial coverage: sensitivity manufacturing, sensitivity suppression,
provenance stripping, missing witness, abort-vs-absence distinction,
stub-body regression — plus live-solver measurement behavior."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from agent.witness_sensitivity import (
    CEILING,
    analyze_batch_sensitivity,
    analyze_witness_sensitivity,
    verify_witness_provenance,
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


def make_witness(body: str, source_class: str = "caller_supplied", **prov_extra) -> dict:
    provenance = {"source_class": source_class, "bytes_sha256": hashlib.sha256(body.encode()).hexdigest()}
    provenance.update(prov_extra)
    return {"body": body, "provenance": provenance}


WITNESS_BODY = "Parsed { ok: value > 0, value: value }"
STUB_BODY = "Parsed { ok: false, value: 0 }"


class TestProvenanceGate:
    def test_valid_provenance_accepted(self) -> None:
        ok, reason = verify_witness_provenance(make_witness(WITNESS_BODY))
        assert ok and reason is None

    def test_missing_provenance_fails_closed(self) -> None:
        for broken in (
            {"body": WITNESS_BODY},  # no provenance at all
            {"body": WITNESS_BODY, "provenance": {}},
            {"body": WITNESS_BODY, "provenance": {"source_class": "caller_supplied"}},  # no digest
            {"body": WITNESS_BODY, "provenance": {"bytes_sha256": hashlib.sha256(WITNESS_BODY.encode()).hexdigest()}},  # no class
        ):
            ok, reason = verify_witness_provenance(broken)
            assert not ok, broken
            assert reason

    def test_digest_mismatch_is_stripping(self) -> None:
        witness = {"body": WITNESS_BODY, "provenance": {"source_class": "caller_supplied", "bytes_sha256": "0" * 64}}
        ok, reason = verify_witness_provenance(witness)
        assert not ok
        assert "stripping" in reason

    def test_unknown_source_class_rejected(self) -> None:
        ok, reason = verify_witness_provenance(make_witness(WITNESS_BODY, source_class="mysterious_origin"))
        assert not ok

    def test_solver_synthesized_requires_template(self) -> None:
        ok, reason = verify_witness_provenance(make_witness(WITNESS_BODY, source_class="solver_synthesized"))
        assert not ok
        assert "synthesis_template" in reason
        ok2, _ = verify_witness_provenance(make_witness(WITNESS_BODY, source_class="solver_synthesized", synthesis_template="zero-init-v1"))
        assert ok2

    def test_all_source_classes_accepted_with_valid_provenance(self) -> None:
        for cls in ("caller_supplied", "llm_supplied", "fixture"):
            ok, _ = verify_witness_provenance(make_witness(WITNESS_BODY, source_class=cls))
            assert ok, cls

    def test_empty_body_rejected(self) -> None:
        ok, _ = verify_witness_provenance({"body": "  ", "provenance": {"source_class": "fixture", "bytes_sha256": "0" * 64}})
        assert not ok


class TestStateSeparation:
    def test_witness_absent_distinct_state(self) -> None:
        entry = analyze_witness_sensitivity(WEAK_SPEC, None)
        assert entry["state"] == "witness_absent"
        assert "not analysis failure" in entry["detail"]

    def test_provenance_rejected_distinct_state(self) -> None:
        entry = analyze_witness_sensitivity(WEAK_SPEC, {"body": WITNESS_BODY, "provenance": {"source_class": "caller_supplied", "bytes_sha256": "0" * 64}})
        assert entry["state"] == "provenance_rejected"

    def test_abort_vs_absence_distinction(self, monkeypatch) -> None:
        """Solver failure must be analysis_aborted — never witness_absent,
        never completed, never clean."""
        import agent.spec_validation as sv

        monkeypatch.setattr(sv, "_run_mumei_verify", lambda *a, **k: (None, "simulated solver crash"))
        entry = analyze_witness_sensitivity(WEAK_SPEC, make_witness(WITNESS_BODY), mumei_bin=MUMEI_BIN)
        assert entry["state"] == "analysis_aborted"
        assert entry["state"] != "witness_absent"

    def test_semantic_failure_in_diagnostics_only_is_abort(self, monkeypatch) -> None:
        """Top-level failure_type missing but diagnostics carry
        postcondition_violated — must still be analysis_aborted, never
        completed-clean."""
        import agent.spec_validation as sv

        output = {
            "status": "failed",
            "failure_type": None,
            "diagnostics": [{"failure_type": "postcondition_violated", "message": "Verification Error: Postcondition (ensures) is not satisfied."}],
        }
        monkeypatch.setattr(sv, "_run_mumei_verify", lambda *a, **k: (output, None))
        entry = analyze_witness_sensitivity(WEAK_SPEC, make_witness(WITNESS_BODY), mumei_bin=MUMEI_BIN)
        assert entry["state"] == "analysis_aborted"
        assert "violates the specification" in entry["detail"]

    def test_unknown_failed_shape_never_completed(self, monkeypatch) -> None:
        """A failed verify with neither mutation evidence nor recognized
        semantic failure is an unknown shape — fail closed to
        analysis_aborted rather than reading as a completed measurement."""
        import agent.spec_validation as sv

        output = {"status": "failed", "failure_type": "some_unrecognized_type", "diagnostics": [{"failure_type": "some_unrecognized_type", "message": "opaque failure"}]}
        monkeypatch.setattr(sv, "_run_mumei_verify", lambda *a, **k: (output, None))
        entry = analyze_witness_sensitivity(WEAK_SPEC, make_witness(WITNESS_BODY), mumei_bin=MUMEI_BIN)
        assert entry["state"] == "analysis_aborted"
        assert "unrecognized shape" in entry["detail"]

    def test_proof_attempt_blocked_is_abort(self, monkeypatch) -> None:
        import agent.spec_validation as sv

        monkeypatch.setattr(sv, "_run_mumei_verify", lambda *a, **k: ({"status": "input_error", "diagnostics": []}, None))
        entry = analyze_witness_sensitivity(WEAK_SPEC, make_witness(WITNESS_BODY), mumei_bin=MUMEI_BIN)
        assert entry["state"] == "analysis_aborted"

    def test_unrenderable_shape_aborts_not_crashes(self) -> None:
        atom = {"name": "broken", "params": "not-a-list", "requires": ["x"], "ensures": ["y"]}
        entry = analyze_witness_sensitivity(atom, make_witness("0"))
        assert entry["state"] in {"analysis_aborted", "provenance_rejected", "completed"}
        # never raises, never crashes


class TestVocabularyHonesty:
    def test_forbidden_tokens_absent_from_artifact(self) -> None:
        artifact = analyze_batch_sensitivity([(WEAK_SPEC, None)])
        text = str(artifact)
        # the only permitted occurrences are the prohibition phrases themselves
        for prohibition in ("never bare vacuity or non_vacuous",):
            assert prohibition in text
            text = text.replace(prohibition, "")
        assert "non_vacuous" not in text
        # bare vacuity verdict tokens absent — the phrase 'never vacuity evidence'
        # inside the ceiling is a prohibition, not a verdict
        assert artifact["vocabulary"].startswith("mutation_sensitivity_around_witness")

    def test_ceiling_names_never_established_claims(self) -> None:
        for claim in ("correctness", "intent fidelity", "adequacy", "approval", "semantic equivalence"):
            assert claim in CEILING
        assert "never overrides spec-only escape evidence" in CEILING

    def test_module_source_scan(self) -> None:
        import agent.witness_sensitivity as ws

        ALLOWED = ["`vacuity`/`non_vacuous` never describe this signal", "never bare vacuity or non_vacuous", "never vacuity evidence"]
        source = open(ws.__file__).read()
        for mention in ALLOWED:
            source = source.replace(mention, "")
        assert "non_vacuous" not in source


@needs_solver
class TestLiveMeasurement:
    def test_completed_measurement_with_counts(self) -> None:
        entry = analyze_witness_sensitivity(WEAK_SPEC, make_witness(WITNESS_BODY), mumei_bin=MUMEI_BIN)
        assert entry["state"] == "completed"
        signal = entry["mutation_sensitivity_around_witness"]
        assert signal["mutants_tested"] >= 1
        assert "surviving_mutants" in signal
        assert entry["witness"]["provenance"]["source_class"] == "caller_supplied"

    def test_sensitivity_is_witness_relative(self) -> None:
        """Sensitivity manufacturing/suppression hook: the artifact itself
        must carry the witness identity so readers see WHICH test was run —
        the same spec measured around a different witness is a different
        test, and the artifact never hides that."""
        rich = analyze_witness_sensitivity(WEAK_SPEC, make_witness(WITNESS_BODY), mumei_bin=MUMEI_BIN)
        stub = analyze_witness_sensitivity(WEAK_SPEC, make_witness(STUB_BODY), mumei_bin=MUMEI_BIN)
        # both complete or abort — but never confuse the witness identity
        if rich["state"] == "completed" and stub["state"] == "completed":
            assert rich["witness"]["bytes_sha256"] != stub["witness"]["bytes_sha256"]

    def test_stub_body_regression(self) -> None:
        """The #1565 blind-spot regression: a strong spec measured around the
        never-success STUB aborts (postcondition violated) — the analysis
        must surface this as analysis_aborted with honest detail, never as
        a sensitivity measurement."""
        entry = analyze_witness_sensitivity(STRONG_SPEC, make_witness(STUB_BODY), mumei_bin=MUMEI_BIN)
        assert entry["state"] == "analysis_aborted"
        assert "violates the specification" in entry["detail"] or "blocked" in entry["detail"]

    def test_strong_spec_satisfying_witness_completes(self) -> None:
        entry = analyze_witness_sensitivity(STRONG_SPEC, make_witness(WITNESS_BODY), mumei_bin=MUMEI_BIN)
        assert entry["state"] == "completed"
        signal = entry["mutation_sensitivity_around_witness"]
        if "evidence_absence_ambiguity" in signal:
            # the ambiguity must be visible, machine-readable, and honest —
            # never hidden behind a clean-looking empty survivor list
            assert "cannot distinguish all-killed" in signal["evidence_absence_ambiguity"]
        else:
            # counts path is unambiguous — real mutation evidence parsed
            assert signal["mutants_tested"] >= 1

    def test_solver_synthesized_template_carried(self) -> None:
        witness = make_witness(WITNESS_BODY, source_class="solver_synthesized", synthesis_template="zero-init-v1")
        entry = analyze_witness_sensitivity(WEAK_SPEC, witness, mumei_bin=MUMEI_BIN)
        assert entry["state"] == "completed"
        assert entry["witness"]["provenance"]["synthesis_template"] == "zero-init-v1"

    def test_batch_summary_states(self) -> None:
        artifact = analyze_batch_sensitivity(
            [(WEAK_SPEC, make_witness(WITNESS_BODY)), (WEAK_SPEC, None)],
            mumei_bin=MUMEI_BIN,
        )
        assert artifact["schema"] == "mumei-agent.witness-sensitivity/v1"
        assert artifact["summary"]["atoms"] == 2
        assert artifact["summary"].get("witness_absent") == 1

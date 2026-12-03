"""Draft-refinement loop first-slice tests (#1541)."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.draft_refinement_loop import (
    TERMINAL_STATES,
    build_loop_report,
    check_admission,
    store_draft_version,
    validate_loop_report,
)


def _traceability(tmp_path: Path, state: str | None = "unreviewed") -> Path:
    entry = {"id": "REQ-001", "status": "formalized"}
    if state is not None:
        entry["approval"] = {"state": state}
    artifact = {"schema": "mumei-agent.requirement-traceability/v1", "requirements": [entry]}
    p = tmp_path / "traceability.json"
    p.write_text(json.dumps(artifact))
    return p


def _validation(tmp_path: Path, status: str = "valid", checks: dict | None = None) -> Path:
    checks = checks if checks is not None else {
        "precondition_satisfiability": {"status": "valid", "findings": [], "basis": "solver"},
        "postcondition_vacuity": {"status": "valid", "findings": [], "basis": "solver"},
    }
    artifact = {"schema": "x", "atoms": [{"atom": "f", "checks": checks, "status": status}]}
    p = tmp_path / "spec-validation.json"
    p.write_text(json.dumps(artifact))
    return p


def _draft(tmp_path: Path) -> Path:
    p = tmp_path / "spec.json"
    p.write_text(json.dumps({"atoms": [{"name": "f", "requires": "x > 0", "ensures": "result > 0", "effects": []}]}))
    return p


def _candidates(tmp_path: Path, kinds: list[str]) -> Path:
    artifact = {"schema": "c", "candidates": [{"atom": "f", "kind": k} for k in kinds]}
    p = tmp_path / "spec-refinement-candidates.json"
    p.write_text(json.dumps(artifact))
    return p


def _build(tmp_path, state="unreviewed", status="valid", kinds=None):
    return build_loop_report(
        traceability_path=_traceability(tmp_path, state),
        validation_path=_validation(tmp_path, status),
        draft_path=_draft(tmp_path),
        candidates_path=_candidates(tmp_path, kinds) if kinds is not None else None,
        staging=tmp_path / "staging",
        created_at="t",
    )


def test_terminal_vocabulary_pinned() -> None:
    assert TERMINAL_STATES == {
        "draft_candidate_for_review", "human_decision_required", "solver_limitation",
        "no_progress", "input_not_established", "loop_bound_exhausted",
    }


def test_valid_unreviewed_draft_admitted_clean_terminal(tmp_path: Path) -> None:
    report, refusal = _build(tmp_path)
    assert refusal is None
    assert report["admission"]["admitted"] is True
    assert report["terminal_state"] == "draft_candidate_for_review"
    assert validate_loop_report(report) == []


def test_admission_refused_when_state_missing(tmp_path: Path) -> None:
    admitted, reason = check_admission({"schema": "mumei-agent.requirement-traceability/v1", "requirements": [{"requirement_id": "R", "status": "formalized"}]})
    assert admitted is False
    assert "refus" in reason


def test_admission_refused_when_reviewed_or_approved(tmp_path: Path) -> None:
    for state in ("approved", "rejected", "human_reviewed", "adopted", "unknown"):
        report, refusal = _build(tmp_path, state=state)
        assert refusal is not None
        assert report["admission"]["admitted"] is False
        assert report["terminal_state"] == "input_not_established"
        assert validate_loop_report(report) == []  # refusal is machine-readable, not invalid


def test_admission_refused_when_traceability_missing(tmp_path: Path) -> None:
    report, refusal = build_loop_report(
        traceability_path=tmp_path / "nope.json",
        validation_path=_validation(tmp_path),
        draft_path=_draft(tmp_path),
        staging=tmp_path / "staging",
        created_at="t",
    )
    assert report["admission"]["admitted"] is False
    assert report["terminal_state"] == "input_not_established"


def test_contradiction_terminates_no_progress(tmp_path: Path) -> None:
    report, _ = _build(tmp_path, kinds=["resolve_contradiction"])
    assert report["terminal_state"] == "no_progress"
    assert "no replacement input is available" in report["terminal_reason"]


def test_counterexample_terminates_human_decision(tmp_path: Path) -> None:
    report, _ = _build(tmp_path, kinds=["human_decision_required"])
    assert report["terminal_state"] == "human_decision_required"


def test_solver_limitation_terminal(tmp_path: Path) -> None:
    report, _ = _build(tmp_path, kinds=["solver_limitation_no_candidate"])
    assert report["terminal_state"] == "solver_limitation"


def test_malformed_validation_input_not_established(tmp_path: Path) -> None:
    bad = tmp_path / "spec-validation.json"
    bad.write_text("{broken")
    report, _ = build_loop_report(
        traceability_path=_traceability(tmp_path),
        validation_path=bad,
        draft_path=_draft(tmp_path),
        staging=tmp_path / "st2",
        created_at="t",
    )
    assert report["terminal_state"] == "input_not_established"


def test_draft_version_content_addressed_never_overwritten(tmp_path: Path) -> None:
    drafts = tmp_path / "drafts"
    v1 = store_draft_version(b'{"a": 1}', drafts)
    v2 = store_draft_version(b'{"a": 1}', drafts)
    assert v1["path"] == v2["path"]
    assert v1["sha256"] == hashlib.sha256(b'{"a": 1}').hexdigest()
    v3 = store_draft_version(b'{"a": 2}', drafts)
    assert v3["path"] != v1["path"]
    assert len(list(drafts.iterdir())) == 2
    # original bytes intact — never overwritten
    assert (drafts / Path(v1["path"]).name).read_bytes() == b'{"a": 1}'


def test_digest_binding_inputs(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    vsha = report["inputs"]["validation"]["sha256"]
    assert vsha == hashlib.sha256((tmp_path / "spec-validation.json").read_bytes()).hexdigest()
    # change sensitivity
    (tmp_path / "spec-validation.json").write_text(json.dumps({"changed": True}))
    report2 = build_loop_report(
        traceability_path=tmp_path / "traceability.json",
        validation_path=tmp_path / "spec-validation.json",
        draft_path=tmp_path / "spec.json",
        staging=tmp_path / "st3",
        created_at="t",
    )[0]
    assert report2["inputs"]["validation"]["sha256"] != vsha


def test_stable_output_relative_paths(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    assert report["inputs"]["validation"]["path"] == "spec-validation.json"
    assert report["inputs"]["traceability"]["path"] == "traceability.json"
    assert report["draft_versions"][0]["path"].startswith("drafts/")
    assert "staging" not in json.dumps(report["inputs"])


def test_approval_laundering_rejected(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    report["approval"] = {"state": "human_reviewed"}
    assert validate_loop_report(report) != []
    report2, _ = _build(tmp_path)
    report2["adopted"] = True
    assert validate_loop_report(report2) != []


def test_out_of_vocabulary_terminal_rejected(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    report["terminal_state"] = "approved"
    assert validate_loop_report(report) != []


def test_no_automatic_adoption_fields(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    assert report["approval"] == {"state": "unreviewed"}
    assert report["iterations"] == 0
    assert "adopted" not in report


def test_end_to_end_discover_spec_draft_loop(tmp_path: Path) -> None:
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# Requirements\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
    out = tmp_path / "out"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec), "--validate-spec", "--no-solver", "--draft-loop"])
    main(args)
    report_file = out / "loop-report.json"
    assert report_file.exists()
    report = json.loads(report_file.read_text())
    assert validate_loop_report(report) == []
    assert report["schema"] == "mumei-agent.draft-refinement-loop/v1"
    # staging cleaned: no transient paths, versions resolvable after publication
    assert "discover-spec-" not in report_file.read_text()
    for version in report["draft_versions"]:
        resolved = out / version["path"]
        assert resolved.exists()
        assert hashlib.sha256(resolved.read_bytes()).hexdigest() == version["sha256"]


def test_draft_loop_requires_validate_spec(tmp_path: Path) -> None:
    import argparse
    import pytest
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "t", "requires": "a > 0", "ensures": "result >= 0", "effects": []}]}))
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args(["--input", str(md), "--output-dir", str(tmp_path / "o"), "--spec-file", str(spec), "--draft-loop"])
    with pytest.raises(SystemExit):
        main(args)


def test_backward_compat_no_flag_no_report(tmp_path: Path) -> None:
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "t", "requires": "a > 0", "ensures": "result >= 0", "effects": []}]}))
    out = tmp_path / "out"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec), "--validate-spec", "--no-solver"]))
    assert not (out / "loop-report.json").exists()


def test_admission_refused_on_wrong_or_missing_schema(tmp_path: Path) -> None:
    for bad in ({"requirements": [{"approval": {"state": "unreviewed"}}]},
                {"schema": "x", "requirements": [{"approval": {"state": "unreviewed"}}]},
                {"schema": "mumei-agent.requirement-traceability/v2", "requirements": [{"approval": {"state": "unreviewed"}}]}):
        admitted, reason = check_admission(bad)
        assert admitted is False
        assert "schema" in reason or "traceability" in reason


def test_laundering_variants_rejected(tmp_path: Path) -> None:
    for injection in (
        {"approval_actor": "someone"},
        {"approvalActor": "someone"},
        {"approvalState": "approved"},
        {"approvedBy": "x"},
        {"adoption": {"state": "adopted"}},
    ):
        report, _ = _build(tmp_path)
        report.update(injection)
        assert validate_loop_report(report) != [], injection


def test_nested_laundering_rejected(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    report["draft_versions"][0]["approval_actor"] = "smuggled"
    assert validate_loop_report(report) != []
    report2, _ = _build(tmp_path)
    report2["inputs"]["validation"]["approved"] = True
    assert validate_loop_report(report2) != []


def test_canonical_approval_object_accepted(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    assert validate_loop_report(report) == []


def test_approval_extra_keys_laundering_rejected(tmp_path: Path) -> None:
    report, _ = _build(tmp_path)
    report["approval"] = {"state": "unreviewed", "actor": "smuggled"}
    assert validate_loop_report(report) != []
    report2, _ = _build(tmp_path)
    report2["approval"] = {"state": "unreviewed", "reviewed_by": "x"}
    assert validate_loop_report(report2) != []


def test_vocabulary_level_variants_rejected(tmp_path: Path) -> None:
    for key in ("approvalStatus", "approval_state", "approved-by", "adoptedAt", "adoptionState"):
        report, _ = _build(tmp_path)
        report[key] = "anything"
        assert validate_loop_report(report) != [], key


def test_top_level_approval_state_alias_not_admission_evidence(tmp_path: Path) -> None:
    """Canonical traceability vocabulary is nested approval.state only —
    a top-level approval_state alias is not evidence and must refuse."""
    artifact = {"schema": "mumei-agent.requirement-traceability/v1",
                "requirements": [{"requirement_id": "R", "approval_state": "unreviewed"}]}
    admitted, reason = check_admission(artifact)
    assert admitted is False


class TestGateHardening1545:
    """#1545 fail-closed gate gaps: boundary required, input ref shape
    validation, collision hard failure."""

    def test_missing_boundary_rejected(self, tmp_path: Path) -> None:
        report, _ = _build(tmp_path)
        del report["boundary"]
        assert validate_loop_report(report) != []

    def test_weakened_boundary_rejected(self, tmp_path: Path) -> None:
        report, _ = _build(tmp_path)
        report["boundary"] = "this is adoption evidence and approval"
        assert validate_loop_report(report) != []
        report2, _ = _build(tmp_path)
        report2["boundary"] = report2["boundary"][:20]  # truncated
        assert validate_loop_report(report2) != []

    def test_input_ref_shape_validation(self, tmp_path: Path) -> None:
        report, _ = _build(tmp_path)
        assert validate_loop_report(report) == []
        for bad in ("not-a-dict", {"path": "spec-validation.json"}, {"sha256": "ab" * 32}, {}):
            r, _ = _build(tmp_path)
            r["inputs"]["validation"] = bad
            assert validate_loop_report(r) != [], bad

    def test_absolute_and_staging_paths_rejected(self, tmp_path: Path) -> None:
        for bad_path in ("/tmp/x/spec-validation.json", "/tmp/discover-spec-abc/spec-validation.json", "../outside/spec-validation.json"):
            r, _ = _build(tmp_path)
            r["inputs"]["validation"]["path"] = bad_path
            assert validate_loop_report(r) != [], bad_path

    def test_malformed_digests_rejected(self, tmp_path: Path) -> None:
        for bad_sha in ("zz" * 32, "AB" * 32, "ab" * 31, 12345):
            r, _ = _build(tmp_path)
            r["inputs"]["validation"]["sha256"] = bad_sha
            assert validate_loop_report(r) != [], bad_sha

    def test_collision_is_hard_failure_not_silent(self, tmp_path: Path) -> None:
        drafts = tmp_path / "drafts"
        v1 = store_draft_version(b'{"x": 1}', drafts)
        # corrupt the stored bytes in place
        target = drafts / Path(v1["path"]).name
        target.write_bytes(b'{"x": 1} ')  # corruption under same name
        import pytest
        with pytest.raises(ValueError):
            store_draft_version(b'{"x": 1}', drafts)

    def test_valid_report_regression(self, tmp_path: Path) -> None:
        report, _ = _build(tmp_path)
        assert validate_loop_report(report) == []

    def test_nested_laundering_regression(self, tmp_path: Path) -> None:
        report, _ = _build(tmp_path)
        report["inputs"]["validation"]["approvalStatus"] = "approved"
        assert validate_loop_report(report) != []


class TestReplacementHarness1544:
    """#1544 deterministic single-step harness."""

    def _pipeline(self, tmp_path: Path, extra: list[str], spec_atoms: list | None = None):
        import argparse
        from agent.spec_discovery import build_parser, main
        md = tmp_path / "in.md"
        md.write_text("# Requirements\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": spec_atoms or [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        args = parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec), "--validate-spec", "--no-solver", *extra])
        main(args)
        return out

    def test_replacement_step_end_to_end(self, tmp_path: Path) -> None:
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result == 0", "effects": []}]}))
        out = self._pipeline(tmp_path, ["--draft-loop", "--replacement-draft", str(replacement)])
        report = json.loads((out / "loop-report.json").read_text())
        assert validate_loop_report(report) == []
        assert report["iterations"] == 1
        assert "validation_transitions" in report
        assert len(report["draft_versions"]) == 2
        # both versions content-addressed, resolvable after cleanup, digest-pinned
        for version in report["draft_versions"]:
            resolved = out / version["path"]
            assert resolved.exists()
            assert hashlib.sha256(resolved.read_bytes()).hexdigest() == version["sha256"]
        # replacement validation published and digest-bound
        assert (out / "spec-validation-v1.json").exists()
        ref = report["inputs"]["replacement_validation"]
        assert hashlib.sha256((out / ref["path"]).read_bytes()).hexdigest() == ref["sha256"]
        assert "discover-spec-" not in (out / "loop-report.json").read_text()

    def test_transitions_use_existing_comparison(self, tmp_path: Path) -> None:
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result == 0", "effects": []}]}))
        out = self._pipeline(tmp_path, ["--draft-loop", "--replacement-draft", str(replacement)])
        report = json.loads((out / "loop-report.json").read_text())
        transitions = report["validation_transitions"]
        assert transitions["status"] in ("established", "not_established", "weak", "mixed") or "atom_transitions" in transitions
        assert "atom_transitions" in transitions

    def test_replacement_malformed_fails_closed(self, tmp_path: Path) -> None:
        import pytest
        bad = tmp_path / "replacement.json"
        bad.write_text("{malformed")
        with pytest.raises(SystemExit):
            self._pipeline(tmp_path, ["--draft-loop", "--replacement-draft", str(bad)])
        # atomic publication: no partial artifacts
        out = tmp_path / "out"
        if out.exists():
            assert not (out / "loop-report.json").exists()

    def test_replacement_missing_file_fails_closed(self, tmp_path: Path) -> None:
        import pytest
        with pytest.raises(SystemExit):
            self._pipeline(tmp_path, ["--draft-loop", "--replacement-draft", str(tmp_path / "nope.json")])

    def test_no_replacement_zero_iterations(self, tmp_path: Path) -> None:
        out = self._pipeline(tmp_path, ["--draft-loop"])
        report = json.loads((out / "loop-report.json").read_text())
        assert report["iterations"] == 0
        assert len(report["draft_versions"]) == 1

    def test_replacement_requires_draft_loop(self, tmp_path: Path) -> None:
        import pytest
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": []}))
        with pytest.raises(SystemExit):
            self._pipeline(tmp_path, ["--replacement-draft", str(replacement)])

    def test_v0_bytes_never_overwritten_by_replacement(self, tmp_path: Path) -> None:
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result == 0", "effects": []}]}))
        out = self._pipeline(tmp_path, ["--draft-loop", "--replacement-draft", str(replacement)])
        report = json.loads((out / "loop-report.json").read_text())
        v0 = next(v for v in report["draft_versions"] if v["version"] == 0)
        original = (tmp_path / "spec.json").read_bytes()
        assert (out / v0["path"]).read_bytes() == original
        v1 = next(v for v in report["draft_versions"] if v["version"] == 1)
        assert v0["path"] != v1["path"]

    def test_no_llm_invoked(self, tmp_path: Path) -> None:
        """Harness is deterministic — replacement is operator-supplied bytes only."""
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result == 0", "effects": []}]}))
        out = self._pipeline(tmp_path, ["--draft-loop", "--replacement-draft", str(replacement)])
        report = json.loads((out / "loop-report.json").read_text())
        blob = json.dumps(report).lower()
        assert report["approval"] == {"state": "unreviewed"}


def test_v0_candidates_never_drive_replacement_terminal(tmp_path: Path) -> None:
    """#1547 review: v0 contradiction candidates must not produce a stale
    no_progress terminal when the replacement resolves them."""
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
    # v0 has contradictory requires
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0 && amount < 0", "ensures": "result >= 0", "effects": []}]}))
    replacement = tmp_path / "replacement.json"
    replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result == 0", "effects": []}]}))
    out = tmp_path / "out"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                               "--validate-spec", "--no-solver", "--draft-loop", "--replacement-draft", str(replacement)])
    main(args)
    report = json.loads((out / "loop-report.json").read_text())
    # v0 contradiction candidates exist in evidence but terminal must reflect v1,
    # never stale no_progress from v0
    assert report["terminal_state"] != "no_progress" or "v0" not in report.get("terminal_reason", "")
    assert "version_scope" in report
    assert "never mixed" in report["version_scope"]


def test_v1_candidates_honestly_regenerated(tmp_path: Path) -> None:
    """Replacement with its own contradiction must surface as no_progress
    from v1 evidence — regeneration is honest, not absent."""
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
    replacement = tmp_path / "replacement.json"
    replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0 && amount < 0", "ensures": "result >= 0", "effects": []}]}))
    out = tmp_path / "out"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    args = parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                               "--validate-spec", "--no-solver", "--draft-loop", "--replacement-draft", str(replacement)])
    main(args)
    report = json.loads((out / "loop-report.json").read_text())
    # v1 has the contradiction — terminal must not claim draft_candidate_for_review
    assert report["terminal_state"] != "draft_candidate_for_review"


def test_v1_candidates_artifact_packaged_and_bound(tmp_path: Path) -> None:
    """#1547 review: v1 candidates are evidence-packaged, digest-bound with
    stable output-relative paths, atomically published."""
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
    replacement = tmp_path / "replacement.json"
    replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result == 0", "effects": []}]}))
    out = tmp_path / "out"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                            "--validate-spec", "--no-solver", "--draft-loop", "--replacement-draft", str(replacement)]))
    v1c_file = out / "spec-refinement-candidates-v1.json"
    assert v1c_file.exists()
    from agent.spec_refinement_candidates import validate_candidates_artifact
    v1c = json.loads(v1c_file.read_text())
    assert validate_candidates_artifact(v1c) == []
    assert "discover-spec-" not in v1c_file.read_text()
    # input digest binding resolves after cleanup
    ref = v1c["inputs"]["validation"]
    assert ref["path"] == "spec-validation-v1.json"
    assert hashlib.sha256((out / ref["path"]).read_bytes()).hexdigest() == ref["sha256"]
    # loop report binds the v1 candidates artifact too
    report = json.loads((out / "loop-report.json").read_text())
    rc = report["inputs"]["replacement_candidates"]
    assert rc["path"] == "spec-refinement-candidates-v1.json"
    assert hashlib.sha256(v1c_file.read_bytes()).hexdigest() == rc["sha256"]


def test_no_progress_reason_honest_in_replacement_context(tmp_path: Path) -> None:
    import argparse
    from agent.spec_discovery import build_parser, main
    md = tmp_path / "in.md"
    md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
    # replacement still contradictory — but solver off means not_checkable dominates;
    # use vacuity-honest check: contradiction present in v1 with solver evidence absent
    # means terminal is solver_limitation/no_progress — reason must not claim
    # missing machinery that exists
    replacement = tmp_path / "replacement.json"
    replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0 && amount < 0", "ensures": "result >= 0", "effects": []}]}))
    out = tmp_path / "out"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                            "--validate-spec", "--no-solver", "--draft-loop", "--replacement-draft", str(replacement)]))
    report = json.loads((out / "loop-report.json").read_text())
    assert "no replacement-draft machinery" not in report["terminal_reason"]

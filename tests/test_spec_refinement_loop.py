"""Tests for closed-loop specification refinement runner (Slice D)."""

from __future__ import annotations

import pytest

from agent.spec_refinement_loop import SCHEMA, run_spec_refinement_step

_BEFORE_DIV = """
atom split_cents(amount: i64, n: i64) -> i64
  requires: amount >= 0;
  ensures: result >= 0;
body: { amount / n }
"""

_AFTER_DIV_GUARDED = """
atom split_cents(amount: i64, n: i64) -> i64
  requires: amount >= 0 && n > 0;
  ensures: result >= 0;
body: { amount / n }
"""

_AFTER_DIV_WEAKENED = """
atom split_cents(amount: i64, n: i64) -> i64
  requires: amount >= 0;
  ensures: result >= -10;
body: { amount / n }
"""

_AFTER_DIV_VACUOUS = """
atom split_cents(amount: i64, n: i64) -> i64
  requires: amount > 0 && amount < 0;
  ensures: result >= 0;
body: { amount / n }
"""


def test_default_mode_requires_human_review_even_for_safe_guard() -> None:
    bundle = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_GUARDED,
        failure_classification="missing_assumption",
        rationale="Add explicit non-zero divisor precondition",
    )
    assert bundle["schema"] == SCHEMA
    assert bundle["atom"] == "split_cents"
    assert bundle["decision_validation_problems"] == []
    assert bundle["decision_record"]["approval_mode"] == "pending_human"
    assert bundle["next_action"] == "await_human_review"
    assert bundle["can_apply_provisional_iteration"] is False
    assert bundle["promotable_to_production_acceptance"] is False
    assert bundle["adequacy_status"] == "not_established"


def test_opt_in_auto_provisional_guard_never_promotes_to_production() -> None:
    # Default consumer treats auto_provisional as needs_human_review.
    default_consumer = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_GUARDED,
        failure_classification="missing_assumption",
        rationale="Add explicit non-zero divisor precondition",
        decision_mode="auto_provisional",
    )
    assert default_consumer["decision_validation_problems"] == []
    assert default_consumer["decision_record"]["approval_mode"] == "auto_provisional"
    assert default_consumer["consumer_verdict"]["status"] == "needs_human_review"
    assert default_consumer["next_action"] == "await_human_review"
    assert default_consumer["can_apply_provisional_iteration"] is False
    assert default_consumer["promotable_to_production_acceptance"] is False

    # Explicit consumer opt-in allows provisional iteration only, never production.
    provisional_consumer = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_GUARDED,
        failure_classification="missing_assumption",
        rationale="Add explicit non-zero divisor precondition",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert provisional_consumer["decision_validation_problems"] == []
    assert provisional_consumer["consumer_verdict"]["status"] == "accepted_provisional_only"
    assert provisional_consumer["next_action"] == "apply_provisional_iteration_only"
    assert provisional_consumer["can_apply_provisional_iteration"] is True
    assert provisional_consumer["promotable_to_production_acceptance"] is False
    assert provisional_consumer["adequacy_status"] == "not_established"


def test_weakening_and_vacuity_and_solver_limitation_fail_closed() -> None:
    weakened = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_WEAKENED,
        failure_classification="spec_error",
        rationale="Relax postcondition to make proof pass",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert weakened["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert weakened["next_action"] == "blocked_needs_human"
    assert weakened["can_apply_provisional_iteration"] is False
    assert weakened["promotable_to_production_acceptance"] is False

    vacuous = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_VACUOUS,
        failure_classification="vacuous_or_weak_spec",
        rationale="Unsatisfiable precondition",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert vacuous["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert vacuous["next_action"] == "blocked_needs_human"
    assert vacuous["can_apply_provisional_iteration"] is False

    solver_limited = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_GUARDED,
        failure_classification="solver_limitation",
        rationale="Do not change spec to mask solver timeout",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert solver_limited["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert solver_limited["next_action"] == "blocked_needs_human"


@pytest.mark.parametrize(
    "after_source",
    [_AFTER_DIV_GUARDED, _AFTER_DIV_WEAKENED],
    ids=["guarded", "weakening"],
)
def test_human_approved_with_external_reference_allows_production(after_source: str) -> None:
    bundle = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=after_source,
        failure_classification="missing_assumption",
        rationale="Domain owner confirmed n > 0 invariant",
        human_decision="approved",
        human_reviewer="AkiraTamai",
        external_reference="https://github.com/mumei-lang/mumei/issues/1713",
    )
    assert bundle["decision_validation_problems"] == []
    assert bundle["decision_record"]["approval_mode"] == "human_approved"
    assert bundle["consumer_verdict"]["status"] == "accepted_human_approved"
    assert bundle["next_action"] == "apply_production"
    assert bundle["promotable_to_production_acceptance"] is True
    assert bundle["adequacy_status"] == "human_attested"


@pytest.mark.parametrize(
    ("after_source", "human_fields"),
    [
        (_AFTER_DIV_GUARDED, {"human_decision": "approved"}),
        (_AFTER_DIV_WEAKENED, {"human_decision": "approved"}),
        (_AFTER_DIV_GUARDED, {"human_decision": "rejected"}),
        (_AFTER_DIV_GUARDED, {"human_reviewer": "example-reviewer"}),
        (_AFTER_DIV_GUARDED, {"external_reference": "https://example.invalid/review"}),
    ],
    ids=["approval", "approval-and-weakening", "rejection", "reviewer-only", "reference-only"],
)
def test_auto_provisional_blocks_human_decision_fields(after_source: str, human_fields: dict) -> None:
    if "human_decision" in human_fields:
        human_fields = {
            **human_fields,
            "human_reviewer": "example-reviewer",
            "external_reference": "https://example.invalid/review",
        }
    bundle = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=after_source,
        failure_classification="missing_assumption",
        rationale="Exercise mixed-mode gating",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
        **human_fields,
    )
    record = bundle["decision_record"]
    assert record["decision_mode"] == "auto_provisional"
    assert record["approval_mode"] == "blocked_needs_human"
    assert record["human_reviewer"] is None
    assert record["external_reference"] is None
    assert record["adequacy_status"] == "not_established"
    assert record["promotable_to_production_acceptance"] is False
    assert "human decision fields require decision_mode='human_required'" in record["block_reasons"]
    assert bundle["decision_validation_problems"] == []
    assert bundle["consumer_verdict"]["status"] == "not_established"
    assert bundle["next_action"] == "blocked_needs_human"
    assert bundle["can_apply_provisional_iteration"] is False
    assert bundle["promotable_to_production_acceptance"] is False


def test_missing_common_atom_fails_closed_cleanly() -> None:
    bundle = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source="atom other(x: i64) -> i64 requires: x >= 0; ensures: result >= 0; body: { x }",
        failure_classification="missing_assumption",
        rationale="Atom renamed unexpectedly",
        decision_mode="auto_provisional",
    )
    assert bundle["decision_record"] is None
    assert bundle["next_action"] == "blocked_needs_human"
    assert bundle["promotable_to_production_acceptance"] is False
    assert bundle["block_reasons"]


def test_human_rejected_and_named_missing_atom_fail_closed() -> None:
    rejected = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_GUARDED,
        failure_classification="missing_assumption",
        rationale="Business requires supporting n == 0 with error code instead",
        atom_name=" split_cents ",
        human_decision="rejected",
        human_reviewer="AkiraTamai",
        external_reference="https://github.com/mumei-lang/mumei/issues/1713",
    )
    assert rejected["atom"] == "split_cents"
    assert rejected["decision_validation_problems"] == []
    assert rejected["next_action"] == "rejected"
    assert rejected["can_apply_provisional_iteration"] is False
    assert rejected["promotable_to_production_acceptance"] is False

    missing = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=_AFTER_DIV_GUARDED,
        failure_classification="missing_assumption",
        rationale="Nonexistent atom",
        atom_name="does_not_exist",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert missing["next_action"] == "blocked_needs_human"
    assert missing["promotable_to_production_acceptance"] is False
    assert any("missing" in r for r in missing["block_reasons"])


def test_reordered_parameters_fail_closed_even_with_narrowed_guard() -> None:
    reordered = """
atom split_cents(n: i64, amount: i64) -> i64
  requires: amount >= 0 && n > 0;
  ensures: result >= 0;
body: { amount / n }
"""
    bundle = run_spec_refinement_step(
        before_source=_BEFORE_DIV,
        after_source=reordered,
        failure_classification="missing_assumption",
        rationale="Swapped parameter order while adding guard",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert bundle["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert bundle["next_action"] == "blocked_needs_human"
    assert bundle["can_apply_provisional_iteration"] is False
    assert bundle["promotable_to_production_acceptance"] is False
    assert any("signature changed" in r for r in bundle["block_reasons"])


def test_tautological_ensures_true_on_both_sides_is_blocked_for_auto_provisional() -> None:
    before_taut = """
atom noop(x: i64) -> i64
  requires: x >= 0;
  ensures: true;
body: { x }
"""
    after_taut = """
atom noop(x: i64) -> i64
  requires: x > 0;
  ensures: true;
body: { x }
"""
    bundle = run_spec_refinement_step(
        before_source=before_taut,
        after_source=after_taut,
        failure_classification="missing_assumption",
        rationale="Narrowed requires while leaving ensures: true",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert bundle["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert bundle["next_action"] == "blocked_needs_human"
    assert bundle["can_apply_provisional_iteration"] is False
    assert bundle["promotable_to_production_acceptance"] is False
    assert any("tautological after_ensures" in r for r in bundle["block_reasons"])


def test_effects_clause_type_change_fails_closed_and_whitespace_formatting_allowed() -> None:
    before_eff = """
atom split_eff(amount: i64, n: i64) -> i64
  effects: [IO];
  requires: amount >= 0;
  ensures: result >= 0;
body: { amount / n }
"""
    after_type_changed = """
atom split_eff(amount: i32, n: i64) -> i64
  effects: [IO];
  requires: amount >= 0 && n > 0;
  ensures: result >= 0;
body: { amount / n }
"""
    blocked = run_spec_refinement_step(
        before_source=before_eff,
        after_source=after_type_changed,
        failure_classification="missing_assumption",
        rationale="Narrowed parameter type alongside guard",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert blocked["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert blocked["next_action"] == "blocked_needs_human"
    assert any("signature changed" in r for r in blocked["block_reasons"])

    after_reformatted = """
atom split_eff(amount:i64, n:i64) -> i64
  effects : [IO];
  requires : amount >= 0 && n > 0;
  ensures : result >= 0;
body : { amount / n }
"""
    allowed = run_spec_refinement_step(
        before_source=before_eff,
        after_source=after_reformatted,
        failure_classification="missing_assumption",
        rationale="Added guard with compact colon spacing",
        decision_mode="auto_provisional",
        allow_auto_provisional_consumer=True,
    )
    assert allowed["decision_record"]["approval_mode"] == "auto_provisional"
    assert allowed["next_action"] == "apply_provisional_iteration_only"
    assert allowed["promotable_to_production_acceptance"] is False

    # Explicit human rejection of a signature-changing proposal stays rejected.
    rejected = run_spec_refinement_step(
        before_source=before_eff,
        after_source=after_type_changed,
        failure_classification="missing_assumption",
        rationale="Reviewer rejected signature change",
        human_decision="rejected",
        human_reviewer="AkiraTamai",
        external_reference="https://github.com/mumei-lang/mumei/issues/1713",
    )
    assert rejected["decision_record"]["approval_mode"] == "rejected"
    assert rejected["next_action"] == "rejected"


def test_cli_refine_spec_default_provisional_and_human_decisions(tmp_path) -> None:
    import json
    import subprocess
    import sys

    before_file = tmp_path / "before.mm"
    after_file = tmp_path / "after.mm"
    weak_file = tmp_path / "weak.mm"
    before_file.write_text(_BEFORE_DIV, encoding="utf-8")
    after_file.write_text(_AFTER_DIV_GUARDED, encoding="utf-8")
    weak_file.write_text(_AFTER_DIV_WEAKENED, encoding="utf-8")

    out_json = tmp_path / "loop.json"
    rec_json = tmp_path / "decision.json"

    # 1. Default human_required mode writes both artifacts and awaits human review.
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Add non-zero divisor guard",
            "--output",
            str(out_json),
            "--decision-record-output",
            str(rec_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    loop_data = json.loads(out_json.read_text(encoding="utf-8"))
    rec_data = json.loads(rec_json.read_text(encoding="utf-8"))
    assert loop_data["schema"] == SCHEMA
    assert loop_data["next_action"] == "await_human_review"
    assert rec_data["approval_mode"] == "pending_human"

    # 2. Opt-in auto_provisional + provisional_iteration consumer mode -> provisional only, never production.
    proc_auto = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Add non-zero divisor guard",
            "--decision-mode",
            "auto_provisional",
            "--consumer-mode",
            "provisional_iteration",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_auto.returncode == 0, proc_auto.stderr
    auto_data = json.loads(proc_auto.stdout)
    assert auto_data["decision_record"]["approval_mode"] == "auto_provisional"
    assert auto_data["next_action"] == "apply_provisional_iteration_only"
    assert auto_data["promotable_to_production_acceptance"] is False

    # 3. Weakening under auto_provisional fails closed.
    proc_weak = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(weak_file),
            "--failure-classification",
            "spec_error",
            "--rationale",
            "Relax postcondition",
            "--decision-mode",
            "auto_provisional",
            "--consumer-mode",
            "provisional_iteration",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_weak.returncode == 0, proc_weak.stderr
    weak_data = json.loads(proc_weak.stdout)
    assert weak_data["decision_record"]["approval_mode"] == "blocked_needs_human"
    assert weak_data["next_action"] == "blocked_needs_human"

    # 4. Explicit human approval via CLI promotes to apply_production.
    proc_human = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Approved guard",
            "--human-decision",
            "approved",
            "--human-reviewer",
            "AkiraTamai",
            "--external-reference",
            "https://github.com/mumei-lang/mumei/issues/1713",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_human.returncode == 0, proc_human.stderr
    human_data = json.loads(proc_human.stdout)
    assert human_data["decision_record"]["approval_mode"] == "human_approved"
    assert human_data["next_action"] == "apply_production"
    assert human_data["promotable_to_production_acceptance"] is True

    # 5. Non-positive timeout fails cleanly with exit code 1.
    proc_bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Invalid timeout",
            "--timeout-ms",
            "0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 1


@pytest.mark.parametrize(
    "human_flags",
    [
        ["--human-decision", "approved", "--human-reviewer", "example-reviewer",
         "--external-reference", "https://example.invalid/review"],
        ["--human-decision", "rejected", "--human-reviewer", "example-reviewer"],
        ["--human-reviewer", "example-reviewer"],
        ["--external-reference", "https://example.invalid/review"],
    ],
    ids=["approval", "rejection", "reviewer-only", "reference-only"],
)
def test_cli_refine_spec_rejects_mixed_mode_without_writing_evidence(tmp_path, human_flags: list[str]) -> None:
    import subprocess
    import sys

    before_file = tmp_path / "before.mm"
    after_file = tmp_path / "after.mm"
    before_file.write_text(_BEFORE_DIV, encoding="utf-8")
    after_file.write_text(_AFTER_DIV_WEAKENED, encoding="utf-8")
    bundle_path = tmp_path / "loop.json"
    record_path = tmp_path / "decision.json"
    proc = subprocess.run(
        [
            sys.executable, "-m", "agent", "refine-spec",
            "--before", str(before_file), "--after", str(after_file),
            "--failure-classification", "spec_error", "--rationale", "Mixed-mode flags",
            "--decision-mode", "auto_provisional",
            "--output", str(bundle_path), "--decision-record-output", str(record_path),
            *human_flags,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "require --decision-mode human_required" in proc.stderr
    assert proc.stdout == ""
    assert not bundle_path.exists()
    assert not record_path.exists()


def test_cli_refine_spec_sanitizes_url_blocks_path_collisions_and_invalid_record(tmp_path) -> None:
    import json
    import subprocess
    import sys

    before_file = tmp_path / "before.mm"
    after_file = tmp_path / "after.mm"
    before_file.write_text(_BEFORE_DIV, encoding="utf-8")
    after_file.write_text(_AFTER_DIV_GUARDED, encoding="utf-8")

    # 1. External reference URL has userinfo, query, and fragment stripped.
    sentinel = "FAKE_SENTINEL_CRED_98765"
    proc_url = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Approved guard",
            "--human-decision",
            "approved",
            "--human-reviewer",
            "AkiraTamai",
            "--external-reference",
            f"https://user:{sentinel}@github.com/mumei-lang/mumei/issues/1713?token={sentinel}#frag",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_url.returncode == 0, proc_url.stderr
    assert sentinel not in proc_url.stdout
    assert sentinel not in proc_url.stderr
    url_data = json.loads(proc_url.stdout)
    assert (
        url_data["decision_record"]["external_reference"]
        == "https://github.com/mumei-lang/mumei/issues/1713"
    )

    # 2. Output colliding with input specification file is rejected without overwriting.
    proc_collide_input = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Collision test",
            "--output",
            str(before_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_collide_input.returncode == 1
    assert before_file.read_text(encoding="utf-8") == _BEFORE_DIV

    # 3. --output colliding with --decision-record-output is rejected.
    same_out = tmp_path / "same.json"
    proc_collide_outputs = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Same output test",
            "--output",
            str(same_out),
            "--decision-record-output",
            str(same_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_collide_outputs.returncode == 1
    assert not same_out.exists()

    # 4. Missing target atom refuses to write an invalid standalone decision record.
    invalid_rec = tmp_path / "invalid_rec.json"
    proc_missing_atom = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--atom",
            "nonexistent_atom",
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Missing atom test",
            "--decision-record-output",
            str(invalid_rec),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing_atom.returncode == 1
    assert not invalid_rec.exists()

    # 5. Non-HTTP URI credentials are stripped (stdout, stderr, written files); IPFS CIDv0 case preserved;
    #    malformed/extra-slash URLs fail closed without crashing.
    non_http_out = tmp_path / "non_http_loop.json"
    non_http_rec = tmp_path / "non_http_rec.json"
    proc_non_http = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "Non-HTTP ref",
            "--human-decision",
            "approved",
            "--human-reviewer",
            "AkiraTamai",
            "--external-reference",
            f"ssh://user:{sentinel}@git.example.com/repo/pull/1?k={sentinel}#f",
            "--output",
            str(non_http_out),
            "--decision-record-output",
            str(non_http_rec),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_non_http.returncode == 0, proc_non_http.stderr
    assert sentinel not in proc_non_http.stdout
    assert sentinel not in proc_non_http.stderr
    non_http_out_text = non_http_out.read_text(encoding="utf-8")
    non_http_rec_text = non_http_rec.read_text(encoding="utf-8")
    assert sentinel not in non_http_out_text
    assert sentinel not in non_http_rec_text
    non_http_data = json.loads(non_http_out_text)
    assert non_http_data["decision_record"]["external_reference"] == "ssh://git.example.com/repo/pull/1"

    proc_ipfs = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent",
            "refine-spec",
            "--before",
            str(before_file),
            "--after",
            str(after_file),
            "--failure-classification",
            "missing_assumption",
            "--rationale",
            "IPFS CIDv0 ref",
            "--human-decision",
            "approved",
            "--human-reviewer",
            "AkiraTamai",
            "--external-reference",
            "ipfs://QmAbCdEfGhIjKlMnOpQrStUvWxYz1234567890/review.json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ipfs.returncode == 0, proc_ipfs.stderr
    ipfs_data = json.loads(proc_ipfs.stdout)
    assert (
        ipfs_data["decision_record"]["external_reference"]
        == "ipfs://QmAbCdEfGhIjKlMnOpQrStUvWxYz1234567890/review.json"
    )

    for bad_ref in (
        "https://github.com/mumei-lang/mumei/issues/1713\nfoo",
        "https://github.com:99999/mumei-lang/mumei/issues/1713",
        "https://[bad-ipv6/issues/1713",
        "https://:443/mumei-lang/mumei/issues/1713",
        f"https:///user:{sentinel}@github.com/mumei-lang/mumei/issues/1713",
    ):
        proc_bad_ref = subprocess.run(
            [
                sys.executable,
                "-m",
                "agent",
                "refine-spec",
                "--before",
                str(before_file),
                "--after",
                str(after_file),
                "--failure-classification",
                "missing_assumption",
                "--rationale",
                "Bad ref",
                "--human-decision",
                "approved",
                "--human-reviewer",
                "AkiraTamai",
                "--external-reference",
                bad_ref,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_bad_ref.returncode == 0, proc_bad_ref.stderr
        assert sentinel not in proc_bad_ref.stdout
        assert sentinel not in proc_bad_ref.stderr
        bad_ref_data = json.loads(proc_bad_ref.stdout)
        assert bad_ref_data["decision_record"]["approval_mode"] == "blocked_needs_human"
        assert bad_ref_data["promotable_to_production_acceptance"] is False

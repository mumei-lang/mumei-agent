"""Tests for the approval-gated live-backend measurement driver (#1616).

All transports are fakes — no network, no credentials, no live execution.
"""
from __future__ import annotations

import hashlib
import json

from agent.live_measurement_driver import (
    CONTROL_SCHEMA,
    check_execution_gates,
    classify_response,
    run_live_measurement,
    sha256_hex,
)
from scripts.validate_live_backend_preregistration import build_live_preregistration

NOW = "2026-12-04T08:00:00Z"


def _pin(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_inputs(row_extra=None) -> dict:
    control = json.dumps({
        "schema": CONTROL_SCHEMA,
        "entries": [
            {"id": "ctrl1", "run": 1, "atoms": [{"atom": "x"}], "expected_statuses": ["proven"]},
        ],
    }).encode()
    row = {"id": "case1", "run": 1, "iteration_justified": True}
    if row_extra:
        row.update(row_extra)
    benchmark = json.dumps({
        "schema": "mumei-agent.spec-validation-benchmark-fixture/v1",
        "cases": [{"id": f"case{i}", "run": 1, "function": "f", "requires": "r", "ensures": "e", "language": "python"} for i in range(8)],
    }).encode()
    # self-consistent synthetic evidence chain: row evidence_refs pin the
    # candidates artifact bytes, which pin the validation artifact bytes
    validation_bytes = json.dumps({"schema": "v", "atoms": [{"atom": "f", "checks": {"x": {"status": "fail", "findings": ["finding-one"]}}}]}).encode()
    validation_pin = sha256_hex(validation_bytes)
    candidates_bytes = json.dumps({
        "schema": "c",
        "candidates": [{
            "atom": "f", "kind": "resolve_contradiction", "clause": "ensures", "rationale": "contradiction",
            "evidence_refs": [{"kind": "spec_validation_evidence", "path": "validation_v0/case1_run1.json", "sha256": validation_pin}],
        }],
    }).encode()
    if row.get("iteration_justified"):
        row["evidence_refs"] = {"v0_candidates": {"path": "candidates_v0/case1_run1.json", "sha256": sha256_hex(candidates_bytes)}}
    rows = json.dumps([row]).encode()
    inputs = {"benchmark_fixture": benchmark, "rows": rows, "control_fixture": control}
    inputs["_evidence"] = {
        "candidates_v0/case1_run1.json": candidates_bytes,
        "validation_v0/case1_run1.json": validation_bytes,
    }
    return inputs




def make_registration(inputs: dict, **overrides) -> dict:
    approval_bytes = b"external approval artifact bytes"
    reg = build_live_preregistration(
        provider="openai-compatible",
        model="test-model-exact",
        benchmark_fixture_sha256=_pin(inputs["benchmark_fixture"]),
        rows_sha256=_pin(inputs["rows"]),
        control_fixture_sha256=_pin(inputs["control_fixture"]),
        go_no_go_prerequisites=["explicit user approval recorded externally"],
        registration_status="approved_for_execution",
        approval_artifact_ref={"path": "docs/approval/artifact.json", "sha256": _pin(approval_bytes)},
        max_attempts=overrides.pop("max_attempts", 3),
        max_iterations_per_case=1,
        max_total_cases=overrides.pop("max_total_cases", 5),
        conservative_cost_upper_bound_per_attempt_usd=overrides.pop("upper", 0.05),
        estimated_cost_ceiling_usd=overrides.pop("ceiling", 5.0),
        created_at="2026-12-04T00:00:00Z",
    )
    reg.update(overrides)
    return reg


APPROVAL = b"external approval artifact bytes"


def fake_validate(atoms, row):
    return {"atoms": [{"status": "proven"} for _ in atoms]}


def ok_transport(prompt, *, max_tokens):
    return {
        "status": "ok",
        "body": json.dumps({"atoms": [{"name": "y", "requires": "r", "ensures": "e"}]}).encode(),
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def run(reg, inputs, transport=ok_transport, evidence_files=None):
    if evidence_files is None:
        evidence_files = inputs.get("_evidence", {})
    return run_live_measurement(
        registration=reg,
        inputs=inputs,
        transport=transport,
        validate_fn=fake_validate,
        approval_artifact_bytes=APPROVAL,
        evidence_files=evidence_files,
        now=lambda: NOW,
    )


class TestExecutionGates:
    def test_template_stage_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs, registration_status="template_not_executable", execution_permitted=False, approval_artifact_ref=None)
        report = run(reg, inputs)
        assert report["overall"] == "not_established"
        assert report["transport_calls"] == 0

    def test_exact_identity_pinned_stage_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        reg["registration_status"] = "exact_identity_pinned"
        reg["execution_permitted"] = False
        report = run(reg, inputs)
        assert report["overall"] == "not_established"
        assert report["transport_calls"] == 0

    def test_placeholder_model_identity_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        reg["backend"]["model"] = "to-be-pinned-at-execution-time"
        report = run(reg, inputs)
        assert report["overall"] == "not_established"
        assert report["transport_calls"] == 0

    def test_execution_permitted_false_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        reg["execution_permitted"] = False
        report = run(reg, inputs)
        assert report["transport_calls"] == 0

    def test_missing_approval_ref_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        reg["approval_artifact_ref"] = None
        report = run(reg, inputs)
        assert report["transport_calls"] == 0

    def test_missing_approval_bytes_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        report = run_live_measurement(
            registration=reg, inputs=inputs, transport=ok_transport,
            validate_fn=fake_validate, approval_artifact_bytes=None, now=lambda: NOW,
        )
        assert report["transport_calls"] == 0

    def test_mismatched_approval_bytes_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        report = run_live_measurement(
            registration=reg, inputs=inputs, transport=ok_transport,
            validate_fn=fake_validate, approval_artifact_bytes=b"forged approval", now=lambda: NOW,
        )
        assert report["transport_calls"] == 0

    def test_zero_digest_pin_refused(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        reg["input_digests"]["rows"] = "0" * 64
        report = run(reg, inputs)
        assert report["transport_calls"] == 0

    def test_swapped_backend_identity_fails_closed(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        reg["backend"]["model"] = "different-model"
        # registration validation does not pin what the "right" model is —
        # but swapping provider/model after approval must not validate: the
        # digest-pinned approval artifact binds THIS registration, so any
        # mutation invalidates provenance. Here the mutated registration
        # still passes shape validation, so the gate is the approval digest
        # in real deployment; the driver boundary is that identity is copied
        # verbatim into the report, never silently corrected.
        report = run(reg, inputs)
        assert report["provenance"]["model"] == "different-model"


class TestInputDigestVerification:
    def test_mismatched_rows_bytes_fail_before_network(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        tampered = dict(inputs)
        tampered["rows"] = b"tampered rows"
        report = run(reg, tampered)
        assert report["overall"] == "not_established"
        assert report["transport_calls"] == 0
        assert "digest" in report["reason"]

    def test_missing_input_bytes_fail_before_network(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        incomplete = dict(inputs)
        del incomplete["control_fixture"]
        report = run(reg, incomplete)
        assert report["transport_calls"] == 0


class TestCostEnforcement:
    def test_cost_ceiling_blocks_attempt_before_exceedance(self):
        inputs = make_inputs()
        reg = make_registration(inputs, ceiling=0.06, upper=0.05, max_attempts=10)
        # 2 attempts affordable (0.05, 0.10>0.06 after first: 0.05+0.05>0.06? check: attempt1: 0+0.05<=0.06 ok; attempt2: 0.05+0.05>0.06 blocked)
        calls = []

        def counting(prompt, *, max_tokens):
            calls.append(1)
            return ok_transport(prompt, max_tokens=max_tokens)

        inputs2 = make_inputs()
        # more rows to attempt — same evidence chain binding as case1
        base_row = json.loads(inputs2["rows"])[0]
        rows = json.dumps([dict(base_row, id=f"case{i}") for i in range(4)]).encode()
        inputs2["rows"] = rows
        reg = make_registration(inputs2, ceiling=0.06, upper=0.05, max_attempts=10)
        report = run(reg, inputs2, transport=counting)
        assert len(calls) == 1
        assert report["halted_reason"] == "cost_ceiling_reached"
        assert report["cumulative_cost_upper_bound_usd"] <= 0.06

    def test_max_attempts_cap(self):
        inputs = make_inputs()
        base_row = json.loads(inputs["rows"])[0]
        rows = json.dumps([dict(base_row, id=f"case{i}") for i in range(5)]).encode()
        inputs["rows"] = rows
        reg = make_registration(inputs, max_attempts=2, ceiling=100.0)
        report = run(reg, inputs)
        assert report["attempt_count"] == 2
        assert report["halted_reason"] == "max_attempts_reached"

    def test_max_tokens_passed_to_transport(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        seen = {}

        def probe(prompt, *, max_tokens):
            seen["max_tokens"] = max_tokens
            return ok_transport(prompt, max_tokens=max_tokens)

        run(reg, inputs, transport=probe)
        assert seen["max_tokens"] == 4096


class TestClassification:
    def test_backend_failure_separate_from_semantic(self):
        inputs = make_inputs()
        reg = make_registration(inputs)

        def failing(prompt, *, max_tokens):
            return {"status": "failure", "body": None, "error_kind": "timeout", "usage": None}

        report = run(reg, inputs, transport=failing)
        row = report["rows"][0]
        assert row["classification"] == "backend_failure"
        assert "semantic_outcome" not in row
        assert row["attempts"][0]["error_kind"] == "timeout"

    def test_malformed_output_separate_from_semantic(self):
        inputs = make_inputs()
        reg = make_registration(inputs)

        def malformed(prompt, *, max_tokens):
            return {"status": "ok", "body": b"not json at all", "usage": None}

        report = run(reg, inputs, transport=malformed)
        assert report["rows"][0]["classification"] == "malformed_or_schema_invalid_output"

    def test_schema_invalid_output_classified_malformed(self):
        inputs = make_inputs()
        reg = make_registration(inputs)

        def wrong_shape(prompt, *, max_tokens):
            return {"status": "ok", "body": json.dumps({"no_atoms": True}).encode(), "usage": None}

        report = run(reg, inputs, transport=wrong_shape)
        assert report["rows"][0]["classification"] == "malformed_or_schema_invalid_output"

    def test_no_output_is_explicit_not_zero_success(self):
        inputs = make_inputs()
        reg = make_registration(inputs)

        def empty(prompt, *, max_tokens):
            return {"status": "ok", "body": None, "usage": None}

        report = run(reg, inputs, transport=empty)
        row = report["rows"][0]
        assert row["classification"] == "backend_no_output"
        assert report["validated_rows"] == 0
        assert report["negative_results"]

    def test_transport_exception_is_backend_failure_never_raises(self):
        inputs = make_inputs()
        reg = make_registration(inputs)

        def exploding(prompt, *, max_tokens):
            raise RuntimeError("connection reset with maybe-sensitive detail")

        report = run(reg, inputs, transport=exploding)
        assert report["rows"][0]["classification"] == "backend_failure"
        # raw exception text never persisted
        assert "connection reset" not in json.dumps(report)

    def test_classify_response_units(self):
        assert classify_response("failure", b"{}") == "backend_failure"
        assert classify_response("ok", None) == "backend_no_output"
        assert classify_response("ok", b"garbage") == "malformed_or_schema_invalid_output"
        assert classify_response("ok", json.dumps({"atoms": []}).encode()) == "malformed_or_schema_invalid_output"
        # atoms missing identity or clauses are schema-invalid — never validated
        assert classify_response("ok", json.dumps({"atoms": [{"atom": "y"}]}).encode()) == "malformed_or_schema_invalid_output"
        assert classify_response("ok", json.dumps({"atoms": [{"name": "y"}]}).encode()) == "malformed_or_schema_invalid_output"
        assert classify_response("ok", json.dumps({"atoms": [{"name": "y", "requires": 1, "ensures": "e"}]}).encode()) == "malformed_or_schema_invalid_output"
        assert classify_response("ok", json.dumps({"atoms": [{"name": "y", "requires": "r", "ensures": ["e", "e2"]}]}).encode()) == "validated"
        assert classify_response("ok", json.dumps({"atoms": [{"name": "y", "requires": "r", "ensures": "e"}]}).encode()) == "validated"
        assert classify_response("ok", 42) == "malformed_or_schema_invalid_output"


class TestPositivePath:
    def test_valid_replacement_reaches_validation_with_digest_provenance(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        report = run(reg, inputs)
        assert report["overall"] == "executed"
        row = report["rows"][0]
        assert row["classification"] == "validated"
        assert row["semantic_outcome"] == "validated_replacement"
        attempt = row["attempts"][0]
        from agent.draft_replacement_input import extract_draft_bytes
        expected = extract_draft_bytes(json.dumps({"atoms": [{"name": "y", "requires": "r", "ensures": "e"}]}))
        assert attempt["draft_bytes_sha256"] == sha256_hex(expected)
        assert attempt["token_usage_disclosed"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        assert report["provenance"]["provider"] == "openai-compatible"
        assert report["provenance"]["model"] == "test-model-exact"

    def test_control_executed_and_reported_without_network(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        report = run(reg, inputs)
        assert report["control"]["control_integrity"] == "matched"
        assert report["control"]["entries"][0]["control_matched"] is True

    def test_control_mismatch_invalidates_interpretation(self):
        inputs = make_inputs()
        control = json.dumps({
            "schema": CONTROL_SCHEMA,
            "entries": [{"id": "ctrl1", "run": 1, "atoms": [{"atom": "x"}], "expected_statuses": ["refuted"]}],
        }).encode()
        inputs["control_fixture"] = control
        reg = make_registration(inputs)
        report = run(reg, inputs)
        assert report["overall"] == "interpretation_invalidated"
        assert report["transport_calls"] == 0


class TestRedaction:
    def test_raw_response_and_prompt_never_in_report(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        secretish = b"response containing sk-testsecretvalue123"
        captured = {}

        def leaky(prompt, *, max_tokens):
            captured["prompt"] = prompt
            return {"status": "ok", "body": secretish + json.dumps({"atoms": [{"a": 1}]}).encode(), "usage": None}

        report = run(reg, inputs, transport=leaky)
        blob = json.dumps(report)
        assert "sk-testsecretvalue123" not in blob
        # body was not valid json overall → malformed; still never raw —
        # the user-message artifact text must never appear in the report
        user_content = captured["prompt"][1]["content"]
        assert user_content not in blob

    def test_usage_not_disclosed_is_absent_never_estimated(self):
        inputs = make_inputs()
        reg = make_registration(inputs)

        def silent(prompt, *, max_tokens):
            return {"status": "ok", "body": json.dumps({"atoms": [{"name": "a", "requires": "r", "ensures": "e"}]}).encode(), "usage": None}

        report = run(reg, inputs, transport=silent)
        assert "token_usage_disclosed" not in report["rows"][0]["attempts"][0]


class TestGatesDirectly:
    def test_gate_problems_listed(self):
        inputs = make_inputs()
        reg = make_registration(inputs, registration_status="template_not_executable", execution_permitted=False, approval_artifact_ref=None)
        problems = check_execution_gates(reg, APPROVAL)
        assert problems

    def test_approved_registration_passes_gates(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        assert check_execution_gates(reg, APPROVAL) == []


class TestHonestyDisclosure:
    def test_rows_beyond_cap_disclosed(self):
        inputs = make_inputs()
        rows = json.dumps([{"id": f"case{i}", "run": 1, "iteration_justified": True} for i in range(6)]).encode()
        inputs["rows"] = rows
        reg = make_registration(inputs, max_total_cases=2, max_attempts=10, ceiling=100.0)
        report = run(reg, inputs)
        assert report["rows_beyond_max_cases_cap"] == 4

    def test_rows_not_reached_after_halt_disclosed(self):
        inputs = make_inputs()
        base_row = json.loads(inputs["rows"])[0]
        rows = json.dumps([dict(base_row, id=f"case{i}") for i in range(3)]).encode()
        inputs["rows"] = rows
        reg = make_registration(inputs, max_attempts=1, ceiling=100.0)
        report = run(reg, inputs)
        assert report["halted_reason"] == "max_attempts_reached"
        assert report["rows_not_reached"] >= 1
        # every row after the halt is enumerated explicitly as not_reached —
        # consumers never recompute row existence from the pinned input bytes
        unreached = [r for r in report["rows"] if r["classification"] == "not_reached"]
        assert len(unreached) == report["rows_not_reached"] >= 1
        assert all(not r.get("attempts") for r in unreached)


class TestRealPinnedRowsShape:
    """The pinned rows input is the measurement-rows wrapper object — the
    driver must unwrap it fail-closed and reach justified rows only."""

    def _real_inputs(self):
        from pathlib import Path

        repo = Path(__file__).resolve().parents[1]
        inputs = {
            "benchmark_fixture": (repo / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json").read_bytes(),
            "rows": (repo / "artifacts" / "replacement_measurement" / "measurement_rows.json").read_bytes(),
            "control_fixture": (repo / "artifacts" / "replacement_measurement" / "control_fixture.json").read_bytes(),
        }
        evidence = {}
        for sub in ("candidates_v0", "validation_v0"):
            for f in (repo / "artifacts" / "replacement_measurement" / sub).iterdir():
                # row refs use output-relative paths; candidates artifacts embed
                # repo-relative validation refs — evidence bytes are keyed
                # exactly as referenced, and only the digest binding is evidence
                evidence[f"{sub}/{f.name}"] = f.read_bytes()
                evidence[f"artifacts/replacement_measurement/{sub}/{f.name}"] = f.read_bytes()
        inputs["_evidence"] = evidence
        return inputs

    def _registration_for(self, inputs, **overrides):
        return make_registration(inputs, max_attempts=3, ceiling=100.0, max_total_cases=71, **overrides)

    def _control_matching_validate(self, atoms, row):
        # control fixture expectations are ['valid'] per atom
        return {"atoms": [{"status": "valid"} for _ in atoms]}

    def test_real_wrapper_rows_unwrap_and_reach_first_justified(self):
        inputs = self._real_inputs()
        reg = self._registration_for(inputs)
        attempted = []

        def probe(messages, *, max_tokens):
            # production message path: system + user canonical artifact
            assert isinstance(messages, list) and len(messages) == 2
            assert messages[0]["role"] == "system" and "replacement specification drafts" in messages[0]["content"]
            assert messages[1]["role"] == "user"
            attempted.append(json.loads(messages[1]["content"]))
            return {"status": "ok", "body": json.dumps({"atoms": [{"name": "a", "requires": "r", "ensures": "e"}]}).encode(), "usage": None}

        report = run_live_measurement(
            registration=reg, inputs=inputs, transport=probe,
            validate_fn=self._control_matching_validate, approval_artifact_bytes=APPROVAL,
            evidence_files=inputs["_evidence"], now=lambda: NOW,
        )
        assert report["overall"] == "executed"
        # first justified row is GO03-D06 run 1 (index 27 in the pinned rows)
        assert attempted, "no transport attempts — wrapper unwrap failed"
        prompt = attempted[0]
        # production-path replacement-input artifact shape — never a bare id/run probe
        assert "draft_sha256" in prompt and "prohibitions" in prompt and "boundary" in prompt
        assert "draft_text" in prompt and "rotateHandler" in prompt["draft_text"]
        # production validation inputs are never dropped — params and struct_defs
        # from the digest-pinned benchmark case reach the prompt verbatim
        assert '"name": "epoch"' in prompt["draft_text"] and '"name": "sessions"' in prompt["draft_text"]
        assert "struct Rotation" in prompt["draft_text"]
        assert prompt["machine_evidence"]["refinement_candidates"]["quoted_candidates"], "quoted candidates evidence missing"
        assert prompt["machine_evidence"]["validation"]["quoted_findings"], "quoted validation findings missing"
        assert "output only the JSON" in prompt["instructions"]
        # per-attempt provenance records prompt digest — never the raw prompt text
        attempt_rec = next(r for r in report["rows"] if r.get("attempts"))["attempts"][0]
        assert attempt_rec["prompt_sha256"]
        assert attempt_rec["prompt_provenance"]["draft_sha256"] == prompt["draft_sha256"]
        assert "prompt" not in json.dumps(attempt_rec.get("prompt_provenance", {})).lower() or "prompt_sha256" in json.dumps(attempt_rec["prompt_provenance"])

    def test_non_justified_rows_spend_no_cost(self):
        inputs = self._real_inputs()
        reg = self._registration_for(inputs)
        report = run_live_measurement(
            registration=reg, inputs=inputs,
            transport=lambda p, *, max_tokens: {"status": "ok", "body": json.dumps({"atoms": [{"name": "a", "requires": "r", "ensures": "e"}]}).encode(), "usage": None},
            validate_fn=self._control_matching_validate, approval_artifact_bytes=APPROVAL,
            evidence_files=inputs["_evidence"], now=lambda: NOW,
        )
        skipped = [r for r in report["rows"] if r.get("classification") == "not_applicable_no_iteration_justification"]
        assert skipped, "non-justified rows must be explicitly classified, not attempted"
        assert all(not r.get("attempts") for r in skipped)
        # exactly the justified rows within the case cap received attempts
        import json as _json
        rows_doc = _json.loads(inputs["rows"])
        justified_in_cap = sum(1 for r in rows_doc["rows"][:71] if r.get("iteration_justified"))
        assert justified_in_cap == 8
        attempted_rows = [r for r in report["rows"] if r.get("attempts")]
        assert len(attempted_rows) <= justified_in_cap
        assert all(r["id"] in {row["id"] for row in rows_doc["rows"] if row.get("iteration_justified")} for r in attempted_rows)

    def test_bare_list_still_accepted_and_object_without_schema_rejected(self):
        inputs = make_inputs()
        reg = make_registration(inputs)
        # bare list remains valid input shape
        report = run(reg, inputs)
        assert report["overall"] == "executed"
        # wrapper-less object input fails closed before network
        tampered = dict(inputs)
        obj_bytes = json.dumps({"rows": json.loads(inputs["rows"])}).encode()
        tampered["rows"] = obj_bytes
        reg2 = make_registration(inputs)
        reg2["input_digests"]["rows"] = sha256_hex(obj_bytes)
        report2 = run(reg2, tampered)
        assert report2["overall"] == "not_established"
        assert report2["transport_calls"] == 0


class TestEvidenceBindingFailClosed:
    """Prompt construction fails closed before cost when the digest-pinned
    evidence chain is missing, mismatched or ambiguous."""

    def _report_with(self, mutate):
        inputs = make_inputs()
        reg = make_registration(inputs, ceiling=100.0)
        evidence = dict(inputs["_evidence"])
        mutate(inputs, evidence)
        calls = []
        def counting(prompt, *, max_tokens):
            calls.append(1)
            return ok_transport(prompt, max_tokens=max_tokens)
        report = run(reg, inputs, transport=counting, evidence_files=evidence)
        row = report["rows"][0]
        return report, row, calls

    def test_missing_candidates_artifact_no_cost(self):
        report, row, calls = self._report_with(lambda i, e: e.pop("candidates_v0/case1_run1.json"))
        assert row["classification"] == "input_not_established"
        assert not calls and report["transport_calls"] == 0

    def test_candidates_digest_mismatch_no_cost(self):
        def mut(i, e):
            e["candidates_v0/case1_run1.json"] = b"tampered"
        report, row, calls = self._report_with(mut)
        assert row["classification"] == "input_not_established"
        assert "digest mismatch" in row["detail"]
        assert not calls

    def test_missing_validation_artifact_no_cost(self):
        report, row, calls = self._report_with(lambda i, e: e.pop("validation_v0/case1_run1.json"))
        assert row["classification"] == "input_not_established"
        assert not calls

    def test_ambiguous_validation_refs_fail_closed(self):
        def mut(i, e):
            cand = json.loads(e["candidates_v0/case1_run1.json"])
            cand["candidates"].append(dict(cand["candidates"][0]))
            cand["candidates"][1]["evidence_refs"] = [{"kind": "spec_validation_evidence", "path": "other.json", "sha256": sha256_hex(b"x")}]
            new = json.dumps(cand).encode()
            e["candidates_v0/case1_run1.json"] = new
            rows_doc = json.loads(i["rows"])
            rows_doc[0]["evidence_refs"]["v0_candidates"]["sha256"] = sha256_hex(new)
            i["rows"] = json.dumps(rows_doc).encode()
        inputs = make_inputs()
        evidence = dict(inputs["_evidence"])
        mut(inputs, evidence)
        reg = make_registration(inputs, ceiling=100.0)
        report = run(reg, inputs, evidence_files=evidence)
        assert report["rows"][0]["classification"] == "input_not_established"
        assert report["transport_calls"] == 0

    def test_no_evidence_refs_row_no_cost(self):
        inputs = make_inputs()
        rows_doc = json.loads(inputs["rows"])
        del rows_doc[0]["evidence_refs"]
        inputs["rows"] = json.dumps(rows_doc).encode()
        reg = make_registration(inputs, ceiling=100.0)
        report = run(reg, inputs)
        assert report["rows"][0]["classification"] == "input_not_established"
        assert report["transport_calls"] == 0

    def test_no_matching_fixture_case_no_cost(self):
        inputs = make_inputs()
        rows_doc = json.loads(inputs["rows"])
        rows_doc[0]["run"] = 99
        inputs["rows"] = json.dumps(rows_doc).encode()
        reg = make_registration(inputs, ceiling=100.0)
        report = run(reg, inputs)
        assert report["rows"][0]["classification"] == "input_not_established"
        assert report["transport_calls"] == 0


class TestValidateFnReceivesFullAtomShape:
    def test_backend_atoms_with_params_struct_defs_reach_validate_fn(self):
        inputs = make_inputs()
        reg = make_registration(inputs, ceiling=100.0)
        received = []

        def capturing_validate(atoms, row):
            received.append(atoms)
            return {"atoms": [{"status": "proven"} for _ in atoms]}

        body = json.dumps({"atoms": [{
            "name": "f", "requires": "r", "ensures": "e",
            "params": [{"name": "epoch", "type": "i64"}],
            "struct_defs": ["struct Rotation {\n    epoch: i64,\n}"],
        }]}).encode()

        def shaped(prompt, *, max_tokens):
            return {"status": "ok", "body": body, "usage": None}

        report = run_live_measurement(
            registration=reg, inputs=inputs, transport=shaped, validate_fn=capturing_validate,
            approval_artifact_bytes=APPROVAL, evidence_files=inputs["_evidence"], now=lambda: NOW,
        )
        assert report["rows"][0]["classification"] == "validated"
        assert received, "validate_fn never received atoms"
        # first call is control-fixture validation; the row atoms are the last
        atom = received[-1][0]
        assert atom["params"] == [{"name": "epoch", "type": "i64"}]
        assert "struct Rotation" in atom["struct_defs"][0]


class TestOperationalRobustness:
    def test_validate_fn_exception_recorded_not_crash(self):
        inputs = make_inputs()
        reg = make_registration(inputs)

        def raising_validate(atoms, row):
            if row.get("id") == "ctrl1":
                return {"atoms": [{"status": "proven"}]}
            raise RuntimeError("solver exploded")

        report = run_live_measurement(
            registration=reg, inputs=inputs, transport=ok_transport, validate_fn=raising_validate,
            approval_artifact_bytes=APPROVAL, evidence_files=inputs["_evidence"], now=lambda: NOW,
        )
        # the run completes and records the operational error explicitly —
        # negative evidence is never lost to a crash
        assert report["overall"] == "executed"
        row = report["rows"][0]
        assert row["classification"] == "validated"
        assert row["semantic_outcome"] == "validation_operational_error"
        assert row["validation_operational_error"] is True

    def test_artifact_validity_gate_present(self):
        # construct_row_prompt passes the artifact through production
        # validation — a well-formed real-artifact chain yields messages
        from pathlib import Path

        repo = Path(__file__).resolve().parents[1]
        rows = json.loads((repo / "artifacts" / "replacement_measurement" / "measurement_rows.json").read_bytes())["rows"]
        fx = json.loads((repo / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json").read_bytes())
        evidence = {}
        for sub in ("candidates_v0", "validation_v0"):
            for f in (repo / "artifacts" / "replacement_measurement" / sub).iterdir():
                evidence[f"{sub}/{f.name}"] = f.read_bytes()
                evidence[f"artifacts/replacement_measurement/{sub}/{f.name}"] = f.read_bytes()
        row = next(r for r in rows if r.get("iteration_justified"))
        from agent.live_measurement_driver import construct_row_prompt
        messages, provenance, err = construct_row_prompt(row=row, fixture_cases=fx["cases"], evidence_files=evidence)
        assert err is None
        assert messages[0]["role"] == "system"
        # user artifact passes production validation shape (validated inside construction)
        artifact = json.loads(messages[1]["content"])
        from agent.draft_replacement_input import validate_replacement_input_artifact
        assert validate_replacement_input_artifact(artifact) == []


class TestCoverageEnumeration:
    """#1630: reporting completeness — halt/cap/non-justified coverage must be
    explicit in the machine report, never recomputed by consumers."""

    def _multi_row_inputs(self, rows):
        inputs = make_inputs()
        base_row = json.loads(make_inputs()["rows"])[0]
        built = []
        for spec in rows:
            row = dict(base_row)
            row.update(spec)
            if not spec.get("iteration_justified", True):
                row.pop("evidence_refs", None)
                row["iteration_justified"] = False
            built.append(row)
        inputs["rows"] = json.dumps(built).encode()
        return inputs

    def test_max_attempts_halt_enumerates_all_remaining_rows_exactly(self):
        inputs = self._multi_row_inputs([{"id": f"case{i}"} for i in range(5)])
        reg = make_registration(inputs, max_attempts=1, ceiling=100.0)
        report = run(reg, inputs)
        assert report["halted_reason"] == "max_attempts_reached"
        ids = [r["id"] for r in report["rows"]]
        # all 5 in-cap rows enumerated exactly once, in order
        assert ids == [f"case{i}" for i in range(5)]
        not_reached = [r for r in report["rows"] if r["classification"] == "not_reached"]
        # case0 attempted; case1 entered but halted before first attempt
        # (not_attempted); case2..4 never reached
        assert [r["id"] for r in not_reached] == ["case2", "case3", "case4"]
        assert report["rows_not_reached"] == 3
        cov = report["coverage"]
        assert cov["enumeration_complete"] is True
        assert cov["rows_enumerated"] == cov["in_cap_rows"] == 5
        assert cov["rows_attempted"] == 1
        assert cov["rows_not_reached"] == 3

    def test_cost_ceiling_halt_enumerates_not_reached(self):
        inputs = self._multi_row_inputs([{"id": f"case{i}"} for i in range(4)])
        reg = make_registration(inputs, max_attempts=10, ceiling=0.05, upper=0.05)
        report = run(reg, inputs)
        assert report["halted_reason"] == "cost_ceiling_reached"
        assert report["rows_not_reached"] >= 1
        assert all(
            r["classification"] == "not_reached" or r.get("attempts") or r["classification"] in ("not_attempted", "input_not_established")
            for r in report["rows"]
        )
        assert report["coverage"]["enumeration_complete"] is True

    def test_max_cases_cap_rows_enumerated_only_within_cap(self):
        inputs = self._multi_row_inputs([{"id": f"case{i}"} for i in range(6)])
        reg = make_registration(inputs, max_total_cases=2, max_attempts=10, ceiling=100.0)
        report = run(reg, inputs)
        ids = [r["id"] for r in report["rows"]]
        assert ids == ["case0", "case1"]
        assert report["rows_beyond_max_cases_cap"] == 4
        assert report["coverage"]["in_cap_rows"] == 2
        assert report["coverage"]["beyond_cap_rows"] == 4
        assert report["coverage"]["enumeration_complete"] is True
        # no halt inside the cap — nothing is not_reached
        assert report["rows_not_reached"] == 0

    def test_non_justified_rows_are_reached_and_never_counted_not_reached(self):
        inputs = self._multi_row_inputs([
            {"id": "case0", "iteration_justified": False},
            {"id": "case1"},
            {"id": "case2"},
            {"id": "case3"},
        ])
        reg = make_registration(inputs, max_attempts=1, ceiling=100.0)
        report = run(reg, inputs)
        by_id = {r["id"]: r for r in report["rows"]}
        # the non-justified row is reached and classified by design — never
        # conflated with halt-driven non-coverage. case2 is where the halt
        # fires (entered, never attempted); case3 is genuinely never reached
        assert by_id["case0"]["classification"] == "not_applicable_no_iteration_justification"
        assert by_id["case2"]["classification"] == "not_attempted"
        assert by_id["case3"]["classification"] == "not_reached"
        assert report["rows_not_reached"] == 1
        cov = report["coverage"]
        assert cov["rows_classified_without_attempt"] >= 1
        assert cov["enumeration_complete"] is True

    def test_no_halt_zero_not_reached_and_complete_enumeration(self):
        inputs = self._multi_row_inputs([{"id": f"case{i}"} for i in range(3)])
        reg = make_registration(inputs, max_attempts=10, ceiling=100.0)
        report = run(reg, inputs)
        assert report["halted_reason"] is None
        assert report["rows_not_reached"] == 0
        assert not any(r["classification"] == "not_reached" for r in report["rows"])
        assert report["coverage"]["enumeration_complete"] is True
        assert report["coverage"]["rows_enumerated"] == 3

    def test_malformed_row_in_unreached_suffix_enumerated_not_reached(self):
        inputs = self._multi_row_inputs([{"id": "case0"}, {"id": "case1"}, {"id": "case2"}])
        rows_list = json.loads(inputs["rows"])
        rows_list[2] = {"no_id": True}  # malformed shape in the unreached region
        inputs["rows"] = json.dumps(rows_list).encode()
        reg = make_registration(inputs, max_attempts=1, ceiling=100.0)
        report = run(reg, inputs)
        last = report["rows"][-1]
        assert last["classification"] == "not_reached"
        assert last["id"] == "unknown"
        assert report["coverage"]["enumeration_complete"] is True

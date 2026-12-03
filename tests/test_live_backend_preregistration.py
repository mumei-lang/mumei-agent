"""#1568 live-backend pre-registration — design/config validation only, no network."""

import json
import socket
from pathlib import Path

from scripts.validate_live_backend_preregistration import (
    HONESTY_BOUNDARY,
    REDACTION_RULES,
    SCHEMA,
    build_live_preregistration,
    validate_live_preregistration,
)

SHA = "a" * 64
PREREQS = [
    "witness/spec-only vacuity design blocker resolved — measurement must exercise a meaningful production path",
    "explicit user approval of network and cost use recorded for the run",
    "deterministic fixture controls published alongside live results",
]


def _valid(**overrides) -> dict:
    config = build_live_preregistration(
        provider="openai-compatible",
        model="example-model",
        benchmark_fixture_sha256=SHA,
        rows_sha256="b" * 64,
        control_fixture_sha256="c" * 64,
        go_no_go_prerequisites=list(PREREQS),
        estimated_cost_ceiling_usd=5.0,
        created_at="2026-01-01T00:00:00Z",
    )
    config.update(overrides)
    return config


class TestValidRegistration:
    def test_valid_config_passes(self) -> None:
        assert validate_live_preregistration(_valid()) == []

    def test_builder_output_is_valid(self) -> None:
        assert validate_live_preregistration(_valid()) == []
        assert _valid()["schema"] == SCHEMA


class TestBackendDisclosure:
    def test_identity_required(self) -> None:
        config = _valid()
        del config["backend"]["model"]
        assert any("model" in p for p in validate_live_preregistration(config))
        config = _valid()
        config["backend"]["provider"] = ""
        assert any("provider" in p for p in validate_live_preregistration(config))

    def test_network_must_be_honest(self) -> None:
        config = _valid()
        config["backend"]["network_used"] = False
        assert any("network" in p for p in validate_live_preregistration(config))

    def test_endpoint_credentials_forbidden(self) -> None:
        config = _valid()
        config["backend"]["endpoint_disclosure"] = "https://user:pass@example.com/v1"
        assert any("userinfo" in p for p in validate_live_preregistration(config))
        config["backend"]["endpoint_disclosure"] = "https://example.com/v1?key=x"
        assert any("userinfo" in p or "query" in p for p in validate_live_preregistration(config))

    def test_non_llm_kind_rejected(self) -> None:
        config = _valid()
        config["backend"]["kind"] = "fixture"
        assert any("llm" in p for p in validate_live_preregistration(config))


class TestCostControls:
    def test_missing_cost_controls_fail_closed(self) -> None:
        config = _valid()
        del config["cost_controls"]
        assert any("cost_controls" in p for p in validate_live_preregistration(config))

    def test_limits_must_be_positive_ints(self) -> None:
        for field in ("max_attempts", "max_iterations_per_case", "max_total_cases"):
            config = _valid()
            config["cost_controls"][field] = 0
            assert any(field in p for p in validate_live_preregistration(config)), field
            config = _valid()
            config["cost_controls"][field] = "5"
            assert any(field in p for p in validate_live_preregistration(config)), field

    def test_iteration_bound_capped_at_loop_bound(self) -> None:
        config = _valid()
        config["cost_controls"]["max_iterations_per_case"] = 99
        assert any("bound" in p for p in validate_live_preregistration(config))

    def test_explicit_approval_required(self) -> None:
        config = _valid()
        config["cost_controls"]["requires_explicit_user_approval"] = False
        assert any("approval" in p for p in validate_live_preregistration(config))


class TestGoNoGo:
    def test_prerequisites_must_be_pinned(self) -> None:
        config = _valid()
        config["go_no_go_prerequisites"] = []
        assert any("go_no_go" in p for p in validate_live_preregistration(config))
        config["go_no_go_prerequisites"] = [""]
        assert any("go_no_go" in p for p in validate_live_preregistration(config))
        config["go_no_go_prerequisites"] = "not-a-list"
        assert any("go_no_go" in p for p in validate_live_preregistration(config))


class TestClassificationAndVocabulary:
    def test_malformed_classification_pinned(self) -> None:
        config = _valid()
        config["malformed_backend_classification"] = "counted_as_failures"
        assert any("separate" in p for p in validate_live_preregistration(config))

    def test_ci_execution_pinned_false(self) -> None:
        config = _valid()
        config["ci_execution"] = True
        assert any("ci_execution" in p for p in validate_live_preregistration(config))
        config["ci_execution"] = "false"
        assert any("ci_execution" in p for p in validate_live_preregistration(config))


class TestRedaction:
    def test_rules_exact(self) -> None:
        config = _valid()
        config["redaction_rules"] = REDACTION_RULES[:-1]  # weakened by omission
        assert any("redaction" in p for p in validate_live_preregistration(config))
        config = _valid()
        config["redaction_rules"] = ["be careful with secrets"]
        assert any("redaction" in p for p in validate_live_preregistration(config))

    def test_no_secret_surface_in_module(self) -> None:
        source = Path("scripts/validate_live_backend_preregistration.py").read_text()
        for token in ("api_key", "OPENAI_API_KEY", "LLM_API_KEY", "urlopen", "requests.", "os.environ"):
            assert token not in source

    def test_module_never_touches_network(self) -> None:
        original = socket.socket.connect
        socket.socket.connect = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network attempted"))
        try:
            validate_live_preregistration(_valid())
            build_live_preregistration(
                provider="p", model="m", benchmark_fixture_sha256=SHA,
                rows_sha256="b" * 64, control_fixture_sha256="c" * 64,
                go_no_go_prerequisites=["x"], estimated_cost_ceiling_usd=1.0, created_at="2026-01-01T00:00:00Z",
            )
        finally:
            socket.socket.connect = original


class TestNegativeResults:
    def test_publish_policy_required(self) -> None:
        config = _valid()
        config["negative_results_policy"]["publish_regardless_of_outcome"] = False
        assert any("negative" in p for p in validate_live_preregistration(config))
        config = _valid()
        del config["negative_results_policy"]["meaning"]
        assert any("meaning" in p for p in validate_live_preregistration(config))

    def test_honesty_boundary_verbatim(self) -> None:
        config = _valid()
        assert config["honesty_boundary"] == HONESTY_BOUNDARY
        assert "untrusted draft bytes" in HONESTY_BOUNDARY
        assert "never evidence" in HONESTY_BOUNDARY
        config["honesty_boundary"] = "weakened"
        assert any("honesty_boundary" in p for p in validate_live_preregistration(config))

    def test_forbidden_claims_absent_from_pinned_texts(self) -> None:
        config = _valid()
        blob = json.dumps({k: v for k, v in config.items() if k not in ("honesty_boundary", "negative_results_policy")}).lower()
        for forbidden in ("acceptance_rate", "defect_proof", "semantic_equivalence"):
            assert forbidden not in blob


class TestCreatedAtHonesty:
    def test_future_timestamp_rejected(self) -> None:
        config = _valid()
        config["created_at"] = "2999-01-01T00:00:00Z"
        assert any("future" in p for p in validate_live_preregistration(config))

    def test_malformed_timestamp_rejected(self) -> None:
        config = _valid()
        config["created_at"] = "not-a-date"
        assert any("ISO" in p for p in validate_live_preregistration(config))
        config["created_at"] = ""
        assert any("created_at" in p for p in validate_live_preregistration(config))

    def test_past_utc_instant_accepted(self) -> None:
        config = _valid()
        config["created_at"] = "2020-01-01T00:00:00Z"
        assert validate_live_preregistration(config) == []

    def test_date_only_acceptable_for_template_not_executable(self) -> None:
        config = _valid()
        config["created_at"] = "2026-12-03"
        assert validate_live_preregistration(config) == []

    def test_date_only_rejected_for_executable(self) -> None:
        config = build_live_preregistration(
            provider="openai-compatible", model="exact-model-v1",
            benchmark_fixture_sha256=SHA, rows_sha256="b" * 64, control_fixture_sha256="c" * 64,
            go_no_go_prerequisites=list(PREREQS), registration_status="exact_identity_pinned",
            estimated_cost_ceiling_usd=5.0, created_at="2026-12-03",
        )
        assert any("instant" in p for p in validate_live_preregistration(config))


class TestStopPolicyPinning:
    def test_stop_policy_required_closed_vocabulary(self) -> None:
        config = _valid()
        del config["stop_policy"]
        assert any("stop_policy" in p for p in validate_live_preregistration(config))
        config["stop_policy"] = "until_it_passes"
        assert any("stop_policy" in p for p in validate_live_preregistration(config))

    def test_iteration_bound_pinned(self) -> None:
        config = _valid()
        del config["iteration_bound"]
        assert any("iteration_bound" in p for p in validate_live_preregistration(config))
        config["iteration_bound"] = 99
        assert any("iteration_bound" in p for p in validate_live_preregistration(config))

    def test_single_step_consistency(self) -> None:
        config = _valid()
        config["stop_policy"] = "single_step"
        config["cost_controls"]["max_iterations_per_case"] = 2
        assert any("single_step" in p for p in validate_live_preregistration(config))
        config["cost_controls"]["max_iterations_per_case"] = 1
        assert validate_live_preregistration(config) == []

    def test_fixed_bound_cap_consistency(self) -> None:
        config = _valid()
        config["stop_policy"] = "fixed_bound"
        config["iteration_bound"] = 2
        config["cost_controls"]["max_iterations_per_case"] = 3
        assert any("iteration_bound" in p for p in validate_live_preregistration(config))


class TestControlDigests:
    def test_rows_and_control_fixture_required(self) -> None:
        for field in ("rows", "control_fixture"):
            config = _valid()
            del config["input_digests"][field]
            assert any(field in p for p in validate_live_preregistration(config)), field
            config = _valid()
            config["input_digests"][field] = "ZZ" * 32
            assert any(field in p for p in validate_live_preregistration(config)), field


class TestRegistrationStatus:
    def test_status_pinned_machine_readable(self) -> None:
        config = _valid()
        del config["registration_status"]
        assert any("registration_status" in p for p in validate_live_preregistration(config))
        config["registration_status"] = "ready-ish"
        assert any("registration_status" in p for p in validate_live_preregistration(config))

    def test_template_must_pin_execution_not_permitted(self) -> None:
        config = _valid()
        config["registration_status"] = "template_not_executable"
        config["execution_permitted"] = True
        assert any("execution_permitted" in p for p in validate_live_preregistration(config))

    def test_executable_rejects_placeholder_identity(self) -> None:
        config = build_live_preregistration(
            provider="openai-compatible",
            model="to-be-pinned-at-execution-time",
            benchmark_fixture_sha256=SHA,
            rows_sha256="b" * 64,
            control_fixture_sha256="c" * 64,
            go_no_go_prerequisites=list(PREREQS),
            registration_status="exact_identity_pinned",
            estimated_cost_ceiling_usd=5.0,
            created_at="2026-01-01T00:00:00Z",
        )
        assert any("placeholder" in p for p in validate_live_preregistration(config))

    def test_executable_with_exact_identity_passes(self) -> None:
        config = build_live_preregistration(
            provider="openai-compatible",
            model="exact-model-v1",
            benchmark_fixture_sha256=SHA,
            rows_sha256="b" * 64,
            control_fixture_sha256="c" * 64,
            go_no_go_prerequisites=list(PREREQS),
            registration_status="exact_identity_pinned",
            estimated_cost_ceiling_usd=5.0,
            created_at="2026-01-01T00:00:00Z",
        )
        assert validate_live_preregistration(config) == []


class TestCostCeiling:
    def test_null_ceiling_rejected(self) -> None:
        config = _valid()
        config["cost_controls"]["estimated_cost_ceiling_usd"] = None
        assert any("unpriced" in p or "positive" in p for p in validate_live_preregistration(config))
        config["cost_controls"]["estimated_cost_ceiling_usd"] = 0
        assert any("positive" in p for p in validate_live_preregistration(config))
        config["cost_controls"]["estimated_cost_ceiling_usd"] = -1
        assert any("positive" in p for p in validate_live_preregistration(config))


class TestCreatedAtShape:
    def test_arbitrary_string_rejected(self) -> None:
        config = _valid()
        config["created_at"] = "now"
        assert any("arbitrary" in p or "ISO" in p for p in validate_live_preregistration(config))


class TestThreeStageReadiness:
    def test_zero_digests_rejected_when_not_template(self) -> None:
        """Blocking 1: zero digests are placeholders, not pins."""
        for status in ("exact_identity_pinned", "approved_for_execution"):
            config = build_live_preregistration(
                provider="openai-compatible", model="exact-model-v1",
                benchmark_fixture_sha256=SHA, rows_sha256="0" * 64, control_fixture_sha256="0" * 64,
                go_no_go_prerequisites=list(PREREQS), registration_status=status,
                approval_artifact_ref="approval.json" if status == "approved_for_execution" else None,
                estimated_cost_ceiling_usd=5.0, created_at="2026-01-01T00:00:00Z",
            )
            problems = validate_live_preregistration(config)
            assert any("zero placeholder" in p for p in problems), status

    def test_approved_requires_external_approval_ref(self) -> None:
        config = build_live_preregistration(
            provider="openai-compatible", model="exact-model-v1",
            benchmark_fixture_sha256=SHA, rows_sha256="b" * 64, control_fixture_sha256="c" * 64,
            go_no_go_prerequisites=list(PREREQS), registration_status="approved_for_execution",
            estimated_cost_ceiling_usd=5.0, created_at="2026-01-01T00:00:00Z",
        )
        assert any("approval_artifact_ref" in p for p in validate_live_preregistration(config))
        # bare string ref is not external evidence — digest-bound object required
        config["approval_artifact_ref"] = "approval-evidence.json"
        assert any("digest-bound object" in p for p in validate_live_preregistration(config))
        # self reference rejected
        config["approval_artifact_ref"] = {"path": "self", "sha256": "0" * 64}
        assert any("never self" in p for p in validate_live_preregistration(config))
        # digest-bound object passes, and execution_permitted true only in this stage
        config["approval_artifact_ref"] = {"path": "approval-evidence.json", "sha256": "d" * 64}
        assert validate_live_preregistration(config) == []
        assert config["execution_permitted"] is True

    def test_non_approved_never_execution_permitted(self) -> None:
        config = _valid()
        assert config["execution_permitted"] is False  # template
        config2 = build_live_preregistration(
            provider="openai-compatible", model="exact-model-v1",
            benchmark_fixture_sha256=SHA, rows_sha256="b" * 64, control_fixture_sha256="c" * 64,
            go_no_go_prerequisites=list(PREREQS), registration_status="exact_identity_pinned",
            estimated_cost_ceiling_usd=5.0, created_at="2026-01-01T00:00:00Z",
        )
        assert config2["execution_permitted"] is False  # structural readiness is not approval

    def test_approval_ref_outside_approved_stage_rejected(self) -> None:
        config = _valid()
        config["approval_artifact_ref"] = "x.json"
        assert any("fail-closed" in p or "meaningless" in p for p in validate_live_preregistration(config))


class TestOutputProvenance:
    def test_provenance_schema_pinned(self) -> None:
        config = _valid()
        prov = config["output_provenance"]
        for key in ("draft_bytes_recorded_as", "backend_response_recorded_as", "model_provider_identity",
                    "input_digest_binding", "timestamp", "cost_metadata", "raw_response_retention"):
            assert key in prov, key
        assert "never" in prov["raw_response_retention"]
        assert "untrusted" in prov["draft_bytes_recorded_as"] or "draft bytes" in prov["draft_bytes_recorded_as"]

    def test_cost_enforcement_owner_pinned(self) -> None:
        config = _valid()
        enf = config["cost_enforcement"]
        assert "hard cap" in enf["ceiling_is"]
        assert "driver" in enf["enforcement_owner"]
        assert "CI" in enf["enforcement_owner"]


class TestParentReproFailClosed:
    def test_provenance_invariants_fail_closed(self) -> None:
        """Parent repro round-4: these were all problems == [] before the fix."""
        config = _valid()
        del config["output_provenance"]
        assert validate_live_preregistration(config) != []
        config = _valid()
        config["output_provenance"] = {"raw_response_retention": "full raw responses stored"}
        assert validate_live_preregistration(config) != []
        config = _valid()
        del config["cost_enforcement"]
        assert validate_live_preregistration(config) != []
        config = _valid()
        config["cost_enforcement"] = {"ceiling_is": "aspirational", "enforcement_owner": "nobody"}
        assert validate_live_preregistration(config) != []

    def test_stage_boolean_exact_correspondence(self) -> None:
        """Parent repro round-4: exact stage/boolean correspondence."""
        # exact_identity_pinned with true/None/"yes" must all fail
        for bad in (True, None, "yes"):
            config = build_live_preregistration(
                provider="openai-compatible", model="exact-model-v1",
                benchmark_fixture_sha256=SHA, rows_sha256="b" * 64, control_fixture_sha256="c" * 64,
                go_no_go_prerequisites=list(PREREQS), registration_status="exact_identity_pinned",
                estimated_cost_ceiling_usd=5.0, created_at="2026-01-01T00:00:00Z",
            )
            config["execution_permitted"] = bad
            assert validate_live_preregistration(config) != [], bad
        # approved with false/None must fail
        for bad in (False, None):
            config = build_live_preregistration(
                provider="openai-compatible", model="exact-model-v1",
                benchmark_fixture_sha256=SHA, rows_sha256="b" * 64, control_fixture_sha256="c" * 64,
                go_no_go_prerequisites=list(PREREQS), registration_status="approved_for_execution",
                approval_artifact_ref={"path": "a.json", "sha256": "d" * 64},
                estimated_cost_ceiling_usd=5.0, created_at="2026-01-01T00:00:00Z",
            )
            config["execution_permitted"] = bad
            assert validate_live_preregistration(config) != [], bad

    def test_cost_enforcement_bounded_not_theater(self) -> None:
        """Hard cap is real: token cap + conservative upper bound + driver rule pinned."""
        config = _valid()
        enf = config["cost_enforcement"]
        assert enf["max_tokens_per_attempt"] > 0
        assert enf["conservative_cost_upper_bound_per_attempt_usd"] > 0
        assert "before every attempt" in enf["driver_rule"]
        # weakening any of them fails closed
        config["cost_enforcement"]["max_tokens_per_attempt"] = 0
        assert validate_live_preregistration(config) != []
        config = _valid()
        del config["cost_enforcement"]["conservative_cost_upper_bound_per_attempt_usd"]
        assert validate_live_preregistration(config) != []
        config = _valid()
        config["cost_enforcement"]["driver_rule"] = "vibes"
        assert validate_live_preregistration(config) != []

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
        go_no_go_prerequisites=list(PREREQS),
        created_at="now",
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
                go_no_go_prerequisites=["x"], created_at="now",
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

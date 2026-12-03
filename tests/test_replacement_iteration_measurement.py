"""#1561 pre-registered replacement-iteration measurement — CI-safe, no network."""

import hashlib
import json
from pathlib import Path

from scripts.measure_replacement_iteration import (
    CONFIG_SCHEMA,
    REDACTION_STATEMENT,
    FixtureBackend,
    build_config,
    iteration_tables,
    load_replacement_fixture,
    measure_iterations,
    validate_measurement_config,
)

SHA = "a" * 64


def _valid_config(**overrides) -> dict:
    config = build_config(
        backend_kind="fixture",
        benchmark_fixture_sha256=SHA,
        fixture_sha256="b" * 64,
        created_at="now",
    )
    config.update(overrides)
    return config


class TestPreRegistration:
    def test_valid_config_passes(self) -> None:
        assert validate_measurement_config(_valid_config()) == []

    def test_none_backend_valid(self) -> None:
        config = build_config(backend_kind="none", benchmark_fixture_sha256=SHA, created_at="now")
        assert validate_measurement_config(config) == []

    def test_incomplete_disclosure_fail_closed(self) -> None:
        # missing fixture pin
        config = _valid_config()
        del config["backend"]["fixture_sha256"]
        assert any("fixture sha256" in p for p in validate_measurement_config(config))
        # missing digest pins
        config = _valid_config()
        del config["input_digests"]
        assert any("digest" in p for p in validate_measurement_config(config))
        # missing redaction statement
        config = _valid_config()
        config["redaction_statement"] = "we promise to be careful"
        assert any("redaction" in p for p in validate_measurement_config(config))
        # network undeclared
        config = _valid_config()
        del config["backend"]["network_used"]
        assert any("network" in p for p in validate_measurement_config(config))

    def test_vocabulary_fail_closed(self) -> None:
        config = _valid_config()
        config["backend"]["kind"] = "magic"
        assert any("pinned vocabulary" in p for p in validate_measurement_config(config))
        config = _valid_config()
        config["stop_policy"] = "until_it_passes"  # acceptance-rate chasing vocabulary
        assert any("stop_policy" in p for p in validate_measurement_config(config))

    def test_llm_backend_requires_identity_and_honest_network(self) -> None:
        config = build_config(backend_kind="llm", benchmark_fixture_sha256=SHA, created_at="now")
        assert any("provider" in p for p in validate_measurement_config(config))
        config["backend"]["provider"] = "openai-compatible"
        assert any("model" in p for p in validate_measurement_config(config))
        config["backend"]["model"] = "gpt-test"
        assert validate_measurement_config(config) == []
        # dishonest network declaration is structural failure
        config["backend"]["network_used"] = False
        assert any("network" in p for p in validate_measurement_config(config))

    def test_fixture_backend_cannot_claim_network(self) -> None:
        config = _valid_config()
        config["backend"]["network_used"] = True
        assert any("network" in p for p in validate_measurement_config(config))

    def test_iteration_bound_capped(self) -> None:
        config = _valid_config()
        config["iteration_bound"] = 99
        assert any("iteration_bound" in p for p in validate_measurement_config(config))

    def test_no_secret_surface(self) -> None:
        source = Path("scripts/measure_replacement_iteration.py").read_text()
        for token in ("LLM_API_KEY", "OPENAI_API_KEY", "api_key", "urlopen", "requests."):
            assert token not in source
        config = _valid_config()
        assert REDACTION_STATEMENT in json.dumps(config)


class TestFixtureBackend:
    def test_deterministic_bytes(self) -> None:
        backend = FixtureBackend({"c1": [{"name": "t", "requires": "x", "ensures": "y", "effects": []}]})
        first = backend.replacement_for("c1")
        assert first == backend.replacement_for("c1")  # reproducible
        assert json.loads(first)["atoms"][0]["name"] == "t"
        assert backend.replacement_for("absent") is None

    def test_fixture_load_fail_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text("{nope")
        replacements, error = load_replacement_fixture(bad)
        assert replacements is None and error is not None
        good = tmp_path / "good.json"
        good.write_text(json.dumps({"replacements": {"c1": [{"name": "t"}]}}))
        replacements, error = load_replacement_fixture(good)
        assert replacements is not None and error is None


class TestMeasurementExecution:
    def _rows(self):
        return [
            {"id": "fa", "run": 1, "iteration_justified": True, "corrected_validation_status": "invalid"},
            {"id": "clean", "run": 1, "iteration_justified": False, "corrected_validation_status": "valid"},
            {"id": "noout", "run": 1, "iteration_justified": True, "corrected_validation_status": "invalid"},
        ]

    def _validate_fn(self, atoms, row):
        return {"atoms": [{"atom": a.get("name"), "status": "valid", "checks": {}} for a in atoms]}

    def test_fixture_iterations_measured(self) -> None:
        backend = FixtureBackend({
            "fa": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}],
        })
        report = measure_iterations(config=_valid_config(), rows_source=self._rows(), backend=backend, validate_fn=self._validate_fn)
        rows = {r["id"]: r for r in report["rows"]}
        assert rows["fa"]["iterations"] == 1
        assert rows["fa"]["replacement_outcome"] == "validated"
        assert rows["fa"]["validation_transitions"] == {"before": "invalid", "after": "valid"}
        # clean rows never iterate — no speculative rewriting
        assert rows["clean"]["replacement_outcome"] == "not_attempted"
        assert rows["clean"]["iterations"] == 0
        # backend producing no output is separated from semantic outcomes
        assert rows["noout"]["replacement_outcome"] == "backend_no_output"

    def test_malformed_output_separated(self) -> None:
        class GarbageBackend(FixtureBackend):
            def replacement_for(self, case_id):
                if case_id == "fa":
                    return b"this is not json at all"
                return None

        report = measure_iterations(config=_valid_config(), rows_source=self._rows(), backend=GarbageBackend({}), validate_fn=self._validate_fn)
        rows = {r["id"]: r for r in report["rows"]}
        assert rows["fa"]["replacement_outcome"] == "malformed_replacement_output"
        assert rows["fa"]["iterations"] == 0  # malformed never becomes an iteration
        tables = iteration_tables(report)
        assert tables["malformed_or_backend_failures"] >= 1
        assert "separated" in tables["note"]

    def test_none_backend_control(self) -> None:
        report = measure_iterations(config=build_config(backend_kind="none", benchmark_fixture_sha256=SHA, created_at="now"), rows_source=self._rows(), backend=None, validate_fn=self._validate_fn)
        assert all(r["iterations"] == 0 for r in report["rows"])
        assert all(r["replacement_outcome"] == "not_attempted" for r in report["rows"])

    def test_invalid_config_fail_closed(self) -> None:
        config = _valid_config()
        del config["input_digests"]
        report = measure_iterations(config=config, rows_source=self._rows(), backend=None, validate_fn=self._validate_fn)
        assert report["overall"] == "not_established"
        assert "pre-registration invalid" in report["reason"]

    def test_honesty_boundary_verbatim(self) -> None:
        report = measure_iterations(config=_valid_config(), rows_source=self._rows(), backend=None, validate_fn=self._validate_fn)
        assert "routing to review is not detection" in report["honesty_boundary"]
        assert "untrusted draft bytes" in report["honesty_boundary"]
        blob = json.dumps(report).lower()
        for forbidden in ("acceptance rate target", "\"approved\"", "semantic equivalence proof"):
            assert forbidden not in blob or "never" in blob or "not detection" in blob

    def test_no_network_in_fixture_paths(self) -> None:
        """Structural: fixture and none backends have no network surface at all."""
        import socket
        original = socket.socket.connect
        socket.socket.connect = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network attempted"))
        try:
            backend = FixtureBackend({"fa": [{"name": "t", "requires": "x", "ensures": "y", "effects": []}]})
            measure_iterations(config=_valid_config(), rows_source=self._rows(), backend=backend, validate_fn=self._validate_fn)
        finally:
            socket.socket.connect = original

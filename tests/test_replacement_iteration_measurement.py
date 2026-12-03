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
        rows_sha256="d" * 64,
        created_at="now",
    )
    config.update(overrides)
    return config


def _bench_bytes() -> bytes:
    return b'{"benchmark": "test fixture bytes"}'


def _rows_bytes(rows) -> bytes:
    return json.dumps(rows).encode()


def _fixture_bytes() -> bytes:
    return b'{"replacements": []}'


def _pinned_config(**overrides):
    """Config pinned to the actual test bytes — digest binding is real."""
    config = build_config(
        backend_kind="fixture",
        benchmark_fixture_sha256=hashlib.sha256(_bench_bytes()).hexdigest(),
        fixture_sha256=hashlib.sha256(_fixture_bytes()).hexdigest(),
        rows_sha256=hashlib.sha256(_rows_bytes([])).hexdigest(),
        created_at="now",
    )
    rows_pin = overrides.pop("rows_sha256", None)
    config.update(overrides)
    if rows_pin is not None:
        config["input_digests"]["rows"] = rows_pin
    return config


class TestPreRegistration:
    def test_valid_config_passes(self) -> None:
        assert validate_measurement_config(_valid_config()) == []

    def test_none_backend_valid(self) -> None:
        config = build_config(backend_kind="none", benchmark_fixture_sha256=SHA, rows_sha256=hashlib.sha256(_rows_bytes([])).hexdigest(), created_at="now")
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
        config["stop_policy"] = "fixed_bound"  # unimplemented in this slice — config theater
        assert any("config theater" in p for p in validate_measurement_config(config))

    def test_llm_backend_requires_identity_and_honest_network(self) -> None:
        config = build_config(backend_kind="llm", benchmark_fixture_sha256=SHA, rows_sha256="d" * 64, created_at="now")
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

    def test_iteration_bound_pinned_to_one(self) -> None:
        """Round-3 blocking 1: unimplemented iteration is config theater."""
        config = _valid_config()
        config["iteration_bound"] = 2
        assert any("config theater" in p for p in validate_measurement_config(config))
        config["iteration_bound"] = 3
        assert any("config theater" in p for p in validate_measurement_config(config))
        config["iteration_bound"] = 1
        assert validate_measurement_config(config) == []

    def test_no_secret_surface(self) -> None:
        source = Path("scripts/measure_replacement_iteration.py").read_text()
        for token in ("LLM_API_KEY", "OPENAI_API_KEY", "api_key", "urlopen", "requests."):
            assert token not in source
        config = _valid_config()
        assert REDACTION_STATEMENT in json.dumps(config)


class TestFixtureBackend:
    def test_deterministic_bytes(self) -> None:
        backend = FixtureBackend({("c1", 1): [{"name": "t", "requires": "x", "ensures": "y", "effects": []}]})
        first = backend.replacement_for("c1", 1)
        assert first == backend.replacement_for("c1", 1)  # reproducible
        assert json.loads(first)["atoms"][0]["name"] == "t"
        assert backend.replacement_for("absent", 1) is None
        # no case-id fallback: a different run of the same case never widens
        assert backend.replacement_for("c1", 2) is None
        assert backend.replacement_for("c1") is None

    def test_fixture_load_fail_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text("{nope")
        replacements, error = load_replacement_fixture(bad)
        assert replacements is None and error is not None
        good = tmp_path / "good.json"
        good.write_text(json.dumps({"replacements": [{"id": "c1", "run": 1, "atoms": [{"name": "t"}]}]}))
        replacements, error = load_replacement_fixture(good)
        assert replacements is not None and error is None
        # legacy bare-case-id mapping schema is refused — keys are row identities
        legacy = tmp_path / "legacy.json"
        legacy.write_text(json.dumps({"replacements": {"c1": [{"name": "t"}]}}))
        replacements, error = load_replacement_fixture(legacy)
        assert replacements is None and error is not None
        # duplicate (id, run) keys fail closed
        dup = tmp_path / "dup.json"
        dup.write_text(json.dumps({"replacements": [
            {"id": "c1", "run": 1, "atoms": []},
            {"id": "c1", "run": 1, "atoms": []},
        ]}))
        replacements, error = load_replacement_fixture(dup)
        assert replacements is None and error is not None
        # missing run fails closed — never widened to a case-level default
        norun = tmp_path / "norun.json"
        norun.write_text(json.dumps({"replacements": [{"id": "c1", "atoms": []}]}))
        replacements, error = load_replacement_fixture(norun)
        assert replacements is None and error is not None


def _measure_pinned(rows, *, backend, validate_fn, kind="fixture"):
    rows_bytes = _rows_bytes(rows)
    kwargs = dict(
        backend=backend,
        validate_fn=validate_fn,
        benchmark_fixture_bytes=_bench_bytes(),
        rows_bytes=rows_bytes,
    )
    if kind == "fixture":
        config = _pinned_config(rows_sha256=hashlib.sha256(rows_bytes).hexdigest())
        kwargs["replacement_fixture_bytes"] = _fixture_bytes()
    else:
        config = build_config(
            backend_kind="none",
            benchmark_fixture_sha256=hashlib.sha256(_bench_bytes()).hexdigest(),
            rows_sha256=hashlib.sha256(rows_bytes).hexdigest(),
            created_at="now",
        )
    return measure_iterations(config=config, **kwargs)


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
            ("fa", 1): [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}],
        })
        report = _measure_pinned(self._rows(), backend=backend, validate_fn=self._validate_fn)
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
            def replacement_for(self, case_id, run=None):
                if case_id == "fa":
                    return b"this is not json at all"
                return None

        report = _measure_pinned(self._rows(), backend=GarbageBackend({}), validate_fn=self._validate_fn)
        rows = {r["id"]: r for r in report["rows"]}
        assert rows["fa"]["replacement_outcome"] == "malformed_replacement_output"
        assert rows["fa"]["iterations"] == 0  # malformed never becomes an iteration
        tables = iteration_tables(report)
        assert tables["malformed_or_backend_failures"] >= 1
        assert "separated" in tables["note"]

    def test_none_backend_control(self) -> None:
        report = _measure_pinned(self._rows(), backend=None, validate_fn=self._validate_fn, kind="none")
        assert all(r["iterations"] == 0 for r in report["rows"])
        assert all(r["replacement_outcome"] == "not_attempted" for r in report["rows"])

    def test_invalid_config_fail_closed(self) -> None:
        config = _valid_config()
        del config["input_digests"]
        report = measure_iterations(config=config, backend=None, validate_fn=self._validate_fn, benchmark_fixture_bytes=_bench_bytes(), rows_bytes=_rows_bytes(self._rows()))
        assert report["overall"] == "not_established"
        assert "pre-registration invalid" in report["reason"]

    def test_honesty_boundary_verbatim(self) -> None:
        report = _measure_pinned(self._rows(), backend=None, validate_fn=self._validate_fn, kind="none")
        assert "routing to review is not detection" in report["honesty_boundary"]
        assert "untrusted draft bytes" in report["honesty_boundary"]
        # per-field unconditional scan: row-level fields must never carry
        # acceptance/adoption vocabulary — the only legitimate occurrence is
        # inside the pinned honesty_boundary text itself
        boundary_text = report["honesty_boundary"]
        blob = json.dumps(report).replace(json.dumps(boundary_text), "").replace(boundary_text, "").lower()
        for forbidden in ('"approved"', '"adopted"', "acceptance_rate"):
            assert forbidden not in blob, forbidden

    def test_config_missing_honesty_boundary_fail_closed(self) -> None:
        config = _pinned_config()
        del config["honesty_boundary"]
        assert any("honesty_boundary" in p for p in validate_measurement_config(config))
        config2 = _pinned_config()
        config2["honesty_boundary"] = "weakened"
        assert any("honesty_boundary" in p for p in validate_measurement_config(config2))

    def test_benchmark_digest_hex_checked(self) -> None:
        config = _valid_config()
        config["input_digests"]["benchmark_fixture"] = "Z" * 64
        assert any("hex" in p for p in validate_measurement_config(config))
        config["input_digests"]["benchmark_fixture"] = "A" * 64  # uppercase
        assert any("hex" in p for p in validate_measurement_config(config))

    def test_digest_binding_enforced(self) -> None:
        """Blocking 1: pins bind actual bytes — mismatched bytes fail closed."""
        backend = FixtureBackend({})
        rows_bytes = _rows_bytes(self._rows())
        config = _pinned_config(rows_sha256=hashlib.sha256(rows_bytes).hexdigest())
        report = measure_iterations(
            config=config, backend=backend,
            validate_fn=self._validate_fn,
            benchmark_fixture_bytes=b"tampered bytes not matching pin",
            rows_bytes=rows_bytes,
            replacement_fixture_bytes=_fixture_bytes(),
        )
        assert report["overall"] == "not_established"
        assert "digest pin" in report["reason"]
        # fixture bytes pin enforced too
        report = measure_iterations(
            config=config, backend=backend,
            validate_fn=self._validate_fn,
            benchmark_fixture_bytes=_bench_bytes(),
            rows_bytes=rows_bytes,
            replacement_fixture_bytes=b"wrong fixture bytes",
        )
        assert report["overall"] == "not_established"
        # rows bytes pin enforced too
        report = measure_iterations(
            config=config, backend=backend,
            validate_fn=self._validate_fn,
            benchmark_fixture_bytes=_bench_bytes(),
            rows_bytes=b"unregistered rows",
            replacement_fixture_bytes=_fixture_bytes(),
        )
        assert report["overall"] == "not_established"

    def test_malformed_rows_input_not_established(self) -> None:
        rows = [{"no_id_field": True}, "not-a-dict", {"id": "ok", "run": 1, "iteration_justified": False}]
        rows_bytes = _rows_bytes(rows)
        report = measure_iterations(
            config=build_config(backend_kind="none", benchmark_fixture_sha256=hashlib.sha256(_bench_bytes()).hexdigest(), rows_sha256=hashlib.sha256(rows_bytes).hexdigest(), created_at="now"),
            backend=None, validate_fn=self._validate_fn,
            benchmark_fixture_bytes=_bench_bytes(), rows_bytes=rows_bytes,
        )
        outcomes = [r["replacement_outcome"] for r in report["rows"]]
        assert outcomes.count("input_not_established") == 2
        assert outcomes.count("not_attempted") == 1

    def test_no_network_in_fixture_paths(self) -> None:
        """Structural: fixture and none backends have no network surface at all."""
        import socket
        original = socket.socket.connect
        socket.socket.connect = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network attempted"))
        try:
            backend = FixtureBackend({"fa": [{"name": "t", "requires": "x", "ensures": "y", "effects": []}]})
            rows_bytes = _rows_bytes(self._rows())
            measure_iterations(config=_pinned_config(rows_sha256=hashlib.sha256(rows_bytes).hexdigest()), backend=backend, validate_fn=self._validate_fn, benchmark_fixture_bytes=_bench_bytes(), rows_bytes=rows_bytes, replacement_fixture_bytes=_fixture_bytes())
        finally:
            socket.socket.connect = original


class TestCli:
    def test_cli_executes_deterministic_measurement(self, tmp_path: Path) -> None:
        """Blocking 4: the script is a usable CLI, not a library masquerade."""
        import subprocess
        import sys

        rows_content = json.dumps([{"id": "c1", "run": 1, "iteration_justified": False}])
        config = build_config(
            backend_kind="none",
            benchmark_fixture_sha256=hashlib.sha256(b"bench").hexdigest(),
            rows_sha256=hashlib.sha256(rows_content.encode()).hexdigest(),
            created_at="now",
        )
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config))
        rows_path = tmp_path / "rows.json"
        rows_path.write_text(rows_content)
        bench_path = tmp_path / "bench.json"
        bench_path.write_bytes(b"bench")
        out_path = tmp_path / "out.json"
        result = subprocess.run(
            [sys.executable, "scripts/measure_replacement_iteration.py",
             "--config", str(config_path), "--rows", str(rows_path),
             "--benchmark-fixture", str(bench_path), "--output", str(out_path)],
            capture_output=True, text=True, cwd=Path(__file__).parent.parent,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(out_path.read_text())
        assert report["rows"][0]["replacement_outcome"] == "not_attempted"

    def test_cli_fail_closed_on_digest_mismatch(self, tmp_path: Path) -> None:
        import subprocess
        import sys

        rows_content = "[]"
        config = build_config(
            backend_kind="none",
            benchmark_fixture_sha256="c" * 64,
            rows_sha256=hashlib.sha256(rows_content.encode()).hexdigest(),
            created_at="now",
        )
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config))
        rows_path = tmp_path / "rows.json"
        rows_path.write_text(rows_content)
        bench_path = tmp_path / "bench.json"
        bench_path.write_bytes(b"not the pinned bytes")
        out_path = tmp_path / "out.json"
        result = subprocess.run(
            [sys.executable, "scripts/measure_replacement_iteration.py",
             "--config", str(config_path), "--rows", str(rows_path),
             "--benchmark-fixture", str(bench_path), "--output", str(out_path)],
            capture_output=True, text=True, cwd=Path(__file__).parent.parent,
        )
        assert result.returncode == 1
        assert "not the registered measurement" in result.stderr


class TestUnsupportedBackend:
    def test_llm_config_never_executes(self) -> None:
        """Blocking 1 (round 2): llm pre-registration fails closed — never
        silently measured as if it were the deterministic backend."""
        rows = [{"id": "c1", "run": 1, "iteration_justified": True}]
        rows_bytes = _rows_bytes(rows)
        config = build_config(
            backend_kind="llm",
            benchmark_fixture_sha256=hashlib.sha256(_bench_bytes()).hexdigest(),
            rows_sha256=hashlib.sha256(rows_bytes).hexdigest(),
            provider="openai-compatible",
            model="gpt-test",
            created_at="now",
        )
        assert validate_measurement_config(config) == []  # registration itself is valid
        report = measure_iterations(
            config=config, backend=None, validate_fn=lambda a, r: {"atoms": []},
            benchmark_fixture_bytes=_bench_bytes(), rows_bytes=rows_bytes,
        )
        assert report["overall"] == "not_established"
        assert "unsupported_backend" in report["reason"]
        assert "rows" not in report  # no rows emitted under an llm label

    def test_rows_pin_missing_is_structural_failure(self) -> None:
        """Blocking 2 (round 2): unpinned rows are a fail-open provenance gap."""
        config = _pinned_config()
        config["input_digests"]["rows"] = ""
        assert any("input_digests.rows" in p for p in validate_measurement_config(config))
        config["input_digests"]["rows"] = "z" * 64
        assert any("input_digests.rows" in p for p in validate_measurement_config(config))

    def test_rows_digest_mismatch_fail_closed(self) -> None:
        rows = [{"id": "c1", "run": 1, "iteration_justified": False}]
        rows_bytes = _rows_bytes(rows)
        config = _pinned_config(rows_sha256=hashlib.sha256(rows_bytes).hexdigest())
        report = measure_iterations(
            config=config, backend=FixtureBackend({}), validate_fn=lambda a, r: {"atoms": []},
            benchmark_fixture_bytes=_bench_bytes(),
            rows_bytes=b"completely different rows",
            replacement_fixture_bytes=_fixture_bytes(),
        )
        assert report["overall"] == "not_established"
        assert "rows" in report["reason"]


class TestBackendConfigConsistency:
    def test_none_config_with_backend_object_fails_closed(self) -> None:
        """Round-3 blocking 2: executed backend must be the registered backend."""
        rows = [{"id": "c1", "run": 1, "iteration_justified": False}]
        rows_bytes = _rows_bytes(rows)
        config = build_config(
            backend_kind="none",
            benchmark_fixture_sha256=hashlib.sha256(_bench_bytes()).hexdigest(),
            rows_sha256=hashlib.sha256(rows_bytes).hexdigest(),
            created_at="now",
        )
        report = measure_iterations(
            config=config, backend=FixtureBackend({}),
            validate_fn=lambda a, r: {"atoms": []},
            benchmark_fixture_bytes=_bench_bytes(), rows_bytes=rows_bytes,
        )
        assert report["overall"] == "not_established"
        assert "provenance falsification" in report["reason"]
        assert "rows" not in report

    def test_fixture_config_without_backend_fails_closed(self) -> None:
        rows = [{"id": "c1", "run": 1, "iteration_justified": True}]
        rows_bytes = _rows_bytes(rows)
        config = _pinned_config(rows_sha256=hashlib.sha256(rows_bytes).hexdigest())
        report = measure_iterations(
            config=config, backend=None,
            validate_fn=lambda a, r: {"atoms": []},
            benchmark_fixture_bytes=_bench_bytes(), rows_bytes=rows_bytes,
            replacement_fixture_bytes=_fixture_bytes(),
        )
        assert report["overall"] == "not_established"
        assert "provenance falsification" in report["reason"]

    def test_success_report_has_overall_with_honest_note(self) -> None:
        report = _measure_pinned(
            [{"id": "c1", "run": 1, "iteration_justified": False}],
            backend=None, validate_fn=lambda a, r: {"atoms": []}, kind="none",
        )
        assert report["overall"] == "established"
        assert "says nothing about whether replacement iteration helps" in report["overall_note"]


class TestCliPinEffectiveness:
    def test_cli_end_to_end_rows_pin_is_enforced(self, tmp_path: Path) -> None:
        """Round-4: the pin is effective end-to-end, not just in unit seams —
        rows file that doesn't match its pin cannot be measured."""
        import subprocess
        import sys

        rows_content = json.dumps([{"id": "c1", "run": 1, "iteration_justified": False}])
        config = build_config(
            backend_kind="none",
            benchmark_fixture_sha256=hashlib.sha256(b"bench").hexdigest(),
            rows_sha256=hashlib.sha256(b"different rows entirely").hexdigest(),
            created_at="now",
        )
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config))
        rows_path = tmp_path / "rows.json"
        rows_path.write_text(rows_content)
        bench_path = tmp_path / "bench.json"
        bench_path.write_bytes(b"bench")
        out_path = tmp_path / "out.json"
        result = subprocess.run(
            [sys.executable, "scripts/measure_replacement_iteration.py",
             "--config", str(config_path), "--rows", str(rows_path),
             "--benchmark-fixture", str(bench_path), "--output", str(out_path)],
            capture_output=True, text=True, cwd=Path(__file__).parent.parent,
        )
        assert result.returncode == 1
        assert "rows" in result.stderr and "digest pin" in result.stderr

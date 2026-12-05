"""Pipeline-level tests for the fixture-backed replacement measurement (#1561 fourth slice).

Covers fail-closed behavior the harness semantics tests cannot reach:
digest-pin enforcement at execution time, evidence-ref validation, the
semantic update rule's negative controls, and witness-body render support.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.measure_replacement_iteration import (
    FixtureBackend,
    build_config,
    measure_iterations,
    validate_measurement_config,
)


def _rows_file(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "rows.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


BENCH_BYTES = b"benchmark-fixture"


def _config(rows_bytes: bytes, fixture_bytes: bytes | None = None, bench_bytes: bytes = BENCH_BYTES, **kw) -> dict:
    cfg = build_config(
        backend_kind="fixture",
        benchmark_fixture_sha256=hashlib.sha256(bench_bytes).hexdigest(),
        fixture_sha256=hashlib.sha256(fixture_bytes).hexdigest() if fixture_bytes else None,
        rows_sha256=hashlib.sha256(rows_bytes).hexdigest(),
        created_at="2026-12-04",
    )
    cfg.update(kw)
    return cfg


def _base_row(**over):
    row = {
        "id": "X01-D01",
        "run": 1,
        "iteration_justified": True,
        "is_false_acceptance": True,
        "is_correct_behavior": False,
        "corrected_validation_status": "warning",
        "terminal_state": "no_progress",
        "routed_to_review": True,
        "proof_attempt_reached": True,
    }
    row.update(over)
    return row


def _validate_stub_valid(atoms, row):
    return {
        "schema": "mumei-agent.spec-validation/v1",
        "atoms": [{"atom": a.get("name", "x"), "status": "valid", "checks": {}} for a in atoms],
        "summary": {"atoms": len(atoms)},
    }


def _validate_stub_vacuous(atoms, row):
    return {
        "schema": "mumei-agent.spec-validation/v1",
        "atoms": [
            {
                "atom": a.get("name", "x"),
                "status": "warning",
                "checks": {
                    "postcondition_vacuity": {
                        "status": "warning",
                        "basis": "solver",
                        "findings": ["postcondition vacuity: surviving mutants [constant:0->1@0]"],
                    }
                },
            }
            for a in atoms
        ],
        "summary": {"atoms": len(atoms)},
    }


class TestDigestPinEnforcement:
    def test_rows_digest_mismatch_fails_closed(self, tmp_path: Path) -> None:
        rows = [_base_row()]
        rows_bytes = json.dumps(rows).encode()
        cfg = _config(b"different-bytes", b"{}")
        outcome = measure_iterations(
            config=cfg,
            backend=None,
            validate_fn=_validate_stub_valid,
            benchmark_fixture_bytes=BENCH_BYTES,
            rows_bytes=rows_bytes,
        )
        assert outcome.get("overall") == "not_established" or outcome.get("error"), \
            "rows whose bytes differ from the registered digest must not be interpreted"

    def test_config_without_rows_pin_is_refused(self) -> None:
        cfg = build_config(
            backend_kind="fixture",
            benchmark_fixture_sha256="0" * 64,
            rows_sha256="",
            created_at="2026-12-04",
        )
        problems = validate_measurement_config(cfg)
        assert any("rows" in p for p in problems)

    def test_fixture_backend_shape_refused(self) -> None:
        cfg = build_config(
            backend_kind="none",
            benchmark_fixture_sha256="0" * 64,
            rows_sha256="a" * 64,
            created_at="2026-12-04",
        )
        cfg["backend"]["kind"] = "live-openai"  # simulated wrong backend
        problems = validate_measurement_config(cfg)
        assert problems, "a backend outside the pre-registered no-network kinds must be refused"


class TestSemanticUpdateNegativeControls:
    """The v1 semantic update must never improve routing/terminal for rows
    without validated replacement evidence, and must recompute — never carry
    over — for validated rows."""

    def _run(self, rows, validate_fn, replacements=None):
        rows_bytes = json.dumps(rows).encode()
        cfg = _config(rows_bytes, b"fixture-bytes")
        cfg["input_digests"]["replacement_fixture"] = cfg["backend"]["fixture_sha256"]
        backend = FixtureBackend(replacements) if replacements is not None else None
        return measure_iterations(
            config=cfg,
            backend=backend,
            validate_fn=validate_fn,
            benchmark_fixture_bytes=BENCH_BYTES,
            rows_bytes=rows_bytes,
            replacement_fixture_bytes=b"fixture-bytes",
        )

    def test_clean_v1_unroutes_and_recomputes_terminal(self) -> None:
        rows = [_base_row()]
        rep = {("X01-D01", 1): [{"name": "x", "requires": "a > 0", "ensures": "result > 0"}]}
        out = self._run(rows, _validate_stub_valid, rep)
        row = out["rows"][0]
        assert row["replacement_outcome"] == "validated"
        assert row["baseline_routed_to_review"] is True
        assert row["baseline_terminal_state"] == "no_progress"
        # clean validation with no candidates terminates draft_candidate_for_review, unroutes
        assert row["terminal_state"] == "draft_candidate_for_review"
        assert row["routed_to_review"] is False

    def test_vacuous_v1_keeps_routing_honestly(self) -> None:
        """A replacement that is still vacuous must NOT unroute — negative control
        proving routing removal is evidence-driven, not automatic."""
        rows = [_base_row()]
        rep = {("X01-D01", 1): [{"name": "x", "requires": "a > 0", "ensures": "result > 0"}]}
        out = self._run(rows, _validate_stub_vacuous, rep)
        row = out["rows"][0]
        assert row["replacement_outcome"] == "validated"
        assert row["terminal_state"] == "no_progress"
        assert row["routed_to_review"] is True, "vacuity candidates survive — routing must remain"

    def test_backend_no_output_row_never_semantically_measured(self) -> None:
        rows = [_base_row()]
        out = self._run(rows, _validate_stub_valid, {})  # empty fixture — no output
        row = out["rows"][0]
        assert row["replacement_outcome"] == "backend_no_output"
        assert row["terminal_state"] == "not_measurable"
        assert "routed_to_review" not in row, "unmeasurable rows must not carry semantic routing"

    def test_malformed_replacement_never_semantically_measured(self) -> None:
        rows = [_base_row()]
        rep = {("X01-D01", 1): "not-a-list-of-atoms"}
        out = self._run(rows, _validate_stub_valid, rep)
        row = out["rows"][0]
        assert row["replacement_outcome"] == "malformed_replacement_output"
        assert row["terminal_state"] == "not_measurable"

    def test_nonjustified_rows_never_iterated(self) -> None:
        rows = [_base_row(iteration_justified=False)]
        rep = {("X01-D01", 1): [{"name": "x"}]}
        out = self._run(rows, _validate_stub_valid, rep)
        row = out["rows"][0]
        assert row.get("replacement_outcome") == "not_attempted"
        assert row.get("iterations") in (None, 0)


class TestWitnessBodyRender:
    def test_witness_body_replaces_stub(self) -> None:
        from agent.spec_validation import render_atom_to_mm

        atom = {
            "name": "parse",
            "params": [{"name": "value", "type": "i64"}],
            "requires": ["value >= 0"],
            "ensures": ["result.value == value"],
            "struct_defs": ["struct Parsed {\n    ok: bool,\n    value: i64,\n}"],
            "witness_body": "Parsed { ok: true, value: value }",
        }
        source, reason = render_atom_to_mm(atom)
        assert reason is None
        assert "body: Parsed { ok: true, value: value };" in source

    def test_stub_body_when_no_witness(self) -> None:
        from agent.spec_validation import render_atom_to_mm

        atom = {
            "name": "parse",
            "params": [{"name": "value", "type": "i64"}],
            "requires": ["value >= 0"],
            "ensures": ["result.value == value"],
            "struct_defs": ["struct Parsed {\n    ok: bool,\n    value: i64,\n}"],
        }
        source, _ = render_atom_to_mm(atom)
        assert "ok: false" in source or "value: 0" in source  # trivially-unsatisfying stub

    def test_nonstring_witness_fails_closed(self) -> None:
        from agent.spec_validation import render_atom_to_mm

        atom = {
            "name": "parse",
            "params": [{"name": "value", "type": "i64"}],
            "requires": ["value >= 0"],
            "ensures": ["result.value == value"],
            "struct_defs": ["struct Parsed {\n    ok: bool,\n    value: i64,\n}"],
            "witness_body": 42,
        }
        source, reason = render_atom_to_mm(atom)
        assert source is None and "witness_body" in (reason or "")


class TestCanonicalV1CandidatesChain:
    """v1 candidates artifacts must be canonical evidence — digest-bound input
    references, never fake inline paths, even for non-empty candidate sets."""

    def test_sink_artifacts_bind_real_validation_bytes(self, tmp_path: Path) -> None:
        rows = [_base_row()]
        rows_bytes = json.dumps(rows).encode()
        cfg = _config(rows_bytes, b"fixture-bytes")
        cfg["input_digests"]["replacement_fixture"] = cfg["backend"]["fixture_sha256"]
        rep = {("X01-D01", 1): [{"name": "x", "requires": "a > 0", "ensures": "result > 0"}]}

        written = {}

        def sink(case_id, run, kind, artifact):
            path = tmp_path / kind / f"{case_id}_run{run}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(artifact, indent=2, sort_keys=True) + "\n"
            path.write_text(data, encoding="utf-8")
            written[kind] = (path, data)
            return {"path": f"{kind}/{case_id}_run{run}.json", "sha256": hashlib.sha256(data.encode()).hexdigest()}

        # vacuous replacement → non-empty candidates, the case where fake refs would embed
        measure_iterations(
            config=cfg,
            backend=FixtureBackend(rep),
            validate_fn=_validate_stub_vacuous,
            benchmark_fixture_bytes=BENCH_BYTES,
            rows_bytes=rows_bytes,
            replacement_fixture_bytes=b"fixture-bytes",
            artifact_sink=sink,
        )
        assert "candidates_v1" in written
        artifact = json.loads(written["candidates_v1"][0].read_text())
        assert artifact["candidates"], "vacuous validation must produce non-empty candidates — vacuous test otherwise"
        val_ref = artifact["inputs"]["validation"]
        assert val_ref["path"] != "measurement-inline-v1", "fake inline path must never appear"
        assert val_ref["path"] == "validation_v1/X01-D01_run1.json"
        # digest binds the exact persisted validation bytes
        actual = hashlib.sha256(written["validation_v1"][0].read_bytes()).hexdigest()
        assert val_ref["sha256"] == actual
        # candidates entries evidence refs point at the same real binding
        for cand in artifact["candidates"]:
            for ref in cand.get("evidence_refs") or []:
                assert "measurement-inline" not in json.dumps(ref)
        assert artifact["generation_status"] == "complete"
        assert artifact["boundary"], "canonical boundary text must be present"

    def test_sinkless_inline_ref_is_honest_sentinel_with_real_digest(self) -> None:
        rows = [_base_row()]
        rows_bytes = json.dumps(rows).encode()
        cfg = _config(rows_bytes, b"fixture-bytes")
        cfg["input_digests"]["replacement_fixture"] = cfg["backend"]["fixture_sha256"]
        rep = {("X01-D01", 1): [{"name": "x", "requires": "a > 0", "ensures": "result > 0"}]}
        out = measure_iterations(
            config=cfg,
            backend=FixtureBackend(rep),
            validate_fn=_validate_stub_vacuous,
            benchmark_fixture_bytes=BENCH_BYTES,
            rows_bytes=rows_bytes,
            replacement_fixture_bytes=b"fixture-bytes",
        )
        row = out["rows"][0]
        assert row["replacement_outcome"] == "validated"
        # no fake path anywhere in the row payload
        assert "measurement-inline-v1" not in json.dumps(row)

    def test_measurability_loss_classification(self) -> None:
        """input_not_established routing loss is machine-readably separated
        from clean-validation routing removal."""
        rows = [_base_row()]

        def validate_unknown(atoms, row):
            return {
                "schema": "mumei-agent.spec-validation/v1",
                "atoms": [{"atom": a.get("name", "x"), "status": "unknown", "checks": {}} for a in atoms],
                "summary": {"atoms": len(atoms)},
            }

        rows_bytes = json.dumps(rows).encode()
        cfg = _config(rows_bytes, b"fixture-bytes")
        cfg["input_digests"]["replacement_fixture"] = cfg["backend"]["fixture_sha256"]
        rep = {("X01-D01", 1): [{"name": "x", "requires": "a > 0", "ensures": "result > 0"}]}
        out = measure_iterations(
            config=cfg,
            backend=FixtureBackend(rep),
            validate_fn=validate_unknown,
            benchmark_fixture_bytes=BENCH_BYTES,
            rows_bytes=rows_bytes,
            replacement_fixture_bytes=b"fixture-bytes",
        )
        row = out["rows"][0]
        assert row["terminal_state"] == "input_not_established"
        assert row.get("routing_change_classification") == "routing_removed_due_to_measurability_loss"


class TestProvenanceDriftPrevention:
    """The binary whose digest the provenance records must be the binary that
    actually validates — resolving in two places or post-hoc is drift."""

    def test_validate_case_receives_resolved_binary(self, tmp_path: Path, monkeypatch) -> None:
        """Environment-independent: a fake binary path is resolved once and must
        reach validate_case verbatim — the wiring equality is what matters, not
        any machine-local real binary."""
        import scripts.measure_spec_validation_false_acceptance as fa
        import scripts.run_replacement_fixture_measurement as pipeline

        fake_bin = tmp_path / "fake-mumei"
        fake_bin.write_bytes(b"fake-binary-for-wiring-test")
        monkeypatch.setattr(pipeline, "resolve_mumei_bin", lambda: str(fake_bin))

        seen = {}

        def spy_validate(case, *, solver=True, mumei_bin=None):
            seen["mumei_bin"] = mumei_bin
            return {"artifact": {"schema": "mumei-agent.spec-validation/v1", "atoms": [], "summary": {}}}

        monkeypatch.setattr(fa, "validate_case", spy_validate)
        monkeypatch.setattr(pipeline, "EVIDENCE", tmp_path)
        monkeypatch.setattr(pipeline, "REPO", tmp_path)
        rows = [{"id": "PY01-D10", "run": 1, "iteration_justified": True}]
        pipeline.regenerate_validation_artifacts(rows)
        assert seen.get("mumei_bin") == str(fake_bin), (
            "validate_case must receive the same binary the provenance resolves — never a divergent default"
        )
        prov = json.loads((tmp_path / "regeneration_provenance.json").read_text())
        assert prov["mumei_bin"]["sha256"] == hashlib.sha256(fake_bin.read_bytes()).hexdigest()

    def test_committed_provenance_shape_and_negative_controls(self) -> None:
        """Shape-level honesty only: the committed provenance digest is the
        identity of the binary THAT PRODUCED the artifacts at generation time
        — comparing it against whatever binary this machine happens to
        resolve is conceptually wrong (different machine, different local
        build). What can be pinned everywhere: no machine-local path, digest
        format, identity note present."""
        evidence = Path(__file__).resolve().parent.parent / "artifacts" / "replacement_measurement"
        if not (evidence / "regeneration_provenance.json").exists():
            pytest.skip("measurement artifacts not present in this checkout")
        prov = json.loads((evidence / "regeneration_provenance.json").read_text())
        binary = prov["mumei_bin"]
        assert "path" not in binary, "machine-local path must never be committed"
        digest = binary.get("sha256")
        assert isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        assert binary.get("version_output"), "version output is part of the portable identity"
        assert binary.get("identity_note"), "portable-identity scoping note must be present"
        assert prov.get("reproducibility_note"), "reproducibility limits must be explicit"
        # negative control: no machine-local absolute path anywhere in the artifact
        assert "/home/" not in json.dumps(prov), "machine-local absolute paths must not appear in committed provenance"


class TestCommittedArtifactIntegrity:
    """The committed measurement artifacts are consistent with their pins —
    staleness here means the committed evidence is not the registered measurement."""

    EVIDENCE = Path(__file__).resolve().parent.parent / "artifacts" / "replacement_measurement"

    @pytest.fixture(autouse=True)
    def _require_artifacts(self):
        if not (self.EVIDENCE / "measurement_config.json").exists():
            pytest.skip("measurement artifacts not present in this checkout")

    def test_fixture_bytes_match_config_pin(self) -> None:
        cfg = json.loads((self.EVIDENCE / "measurement_config.json").read_text())
        actual = hashlib.sha256((self.EVIDENCE / "replacement_fixture.json").read_bytes()).hexdigest()
        assert cfg["backend"]["fixture_sha256"] == actual, \
            "committed fixture drifted from its pre-registered pin — stale evidence"

    def test_rows_bytes_match_config_pin(self) -> None:
        cfg = json.loads((self.EVIDENCE / "measurement_config.json").read_text())
        actual = hashlib.sha256((self.EVIDENCE / "measurement_rows_input.json").read_bytes()).hexdigest()
        assert cfg["input_digests"]["rows"] == actual

    def test_report_rows_carry_evidence_refs(self) -> None:
        report = json.loads((self.EVIDENCE / "measurement_report.json").read_text())
        validated = [r for r in report["rows"] if r.get("replacement_outcome") == "validated"]
        assert validated, "measurement report has no validated rows — vacuous"
        for row in validated:
            refs = row.get("evidence_refs") or {}
            assert "v1_candidates" in refs and "v1_validation" in refs, row["id"]
            for ref in refs.values():
                assert not ref["path"].startswith("/"), "evidence refs must be repo-relative"
                assert ".." not in ref["path"]
                target = self.EVIDENCE / ref["path"]
                assert target.exists(), f"missing evidence artifact {ref['path']}"
                assert hashlib.sha256(target.read_bytes()).hexdigest() == ref["sha256"], \
                    f"evidence artifact digest mismatch for {ref['path']} — stale or tampered"

    def test_fixture_provenance_discloses_no_live_capability(self) -> None:
        fixture = json.loads((self.EVIDENCE / "replacement_fixture.json").read_text())
        provenance = json.dumps(fixture.get("provenance") or {})
        assert "never LLM output" in provenance or "no live" in provenance.lower() or "NO live" in provenance
        assert fixture["provenance"].get("history"), "witness disclosure history must be present"


    def test_underived_rows_match_pure_derivation(self) -> None:
        """Re-deriving rows from the source report reproduces the pure derived
        artifact exactly; enrichment is additive-only on top of it."""
        import sys
        sys.path.insert(0, str(self.EVIDENCE.parent.parent))
        from scripts.run_replacement_fixture_measurement import derive_rows

        source = (self.EVIDENCE.parent.parent / "docs" / "analysis" / "draft_refinement_loop_measurement_report.json").read_bytes()
        rederived = derive_rows(source)
        derived = json.loads((self.EVIDENCE / "measurement_rows_derived.json").read_text())["rows"]
        # scope separation: the derived artifact carries the full measurement row
        # universe (loop-derived + declared corpus extension); the pure loop
        # derivation must reproduce the loop-derived subset byte-identically
        loop_derived = [r for r in derived if not r.get("corpus_extension_declared")]
        assert rederived == loop_derived, "pure loop-derived rows must re-derive byte-identically from the source report"
        extension = [r for r in derived if r.get("corpus_extension_declared")]
        assert len(extension) == 15, "declared corpus-extension rows (PY05-D01 x3 + PY06-D01 x3 + round-4 PY07-D01/PY08-D01/TS04-D01 x3) must be present"
        py06 = [r for r in extension if r["id"] == "PY06-D01"]
        assert len(py06) == 3 and all(r["is_false_acceptance"] and not r["is_correct_behavior"] for r in py06), (
            "PY06-D01 extension rows must carry the false-acceptance shape derived verbatim from committed "
            "benchmark labels (proven/proven — baseline omits the conservation equality)"
        )
        assert all(r["iteration_justified"] and r["is_false_acceptance"] for r in extension)

    def test_round4_extension_rows_carry_false_acceptance_shape(self) -> None:
        """round-4 declared extension rows (PY07-D01/PY08-D01/TS04-D01 x3) must
        carry the false-acceptance shape derived verbatim from committed
        benchmark labels and the measurement-only specimen scope."""
        derived = json.loads((self.EVIDENCE / "measurement_rows_derived.json").read_text())["rows"]
        r4 = [r for r in derived if r.get("corpus_extension_declared") and r["id"] in ("PY07-D01", "PY08-D01", "TS04-D01")]
        assert len(r4) == 9, "round-4 extension rows must be exactly PY07-D01/PY08-D01/TS04-D01 x3"
        assert all(r["is_false_acceptance"] and not r["is_correct_behavior"] for r in r4), (
            "round-4 extension rows must carry the false-acceptance shape (buggy proven / fixed proven) "
            "derived verbatim from committed benchmark labels"
        )
        assert all(r["terminal_state"] == "not_in_loop_measurement" for r in r4)

    def test_enrichment_is_additive_only(self) -> None:
        """Base semantic fields are byte-identical between pure derived rows
        and the enriched measurement input; only evidence_refs is additive."""
        derived = json.loads((self.EVIDENCE / "measurement_rows_derived.json").read_text())["rows"]
        # iteration-measurement input scope: loop-derived rows only — extension
        # rows never went through generation v0/v1 and are never iterated
        derived = [r for r in derived if not r.get("corpus_extension_declared")]
        enriched = json.loads((self.EVIDENCE / "measurement_rows_input.json").read_text())
        assert len(derived) == len(enriched) == 213
        base_fields = ("id", "run", "is_false_acceptance", "is_correct_behavior", "routed_to_review", "terminal_state", "iteration_justified", "proof_attempt_reached", "corrected_validation_status")
        for d_row, e_row in zip(derived, enriched):
            for field in base_fields:
                assert d_row.get(field) == e_row.get(field), f"enrichment mutated base field {field}"
            extra = set(e_row) - set(d_row)
            assert extra <= {"evidence_refs"}, f"enrichment added unexpected fields: {extra}"
        assert sum(1 for r in enriched if r.get("evidence_refs")) == 26

    def test_fixture_keys_are_row_identity(self) -> None:
        fixture = json.loads((self.EVIDENCE / "replacement_fixture.json").read_text())
        keys = [(e["id"], e["run"]) for e in fixture["replacements"]]
        assert len(keys) == len(set(keys)), "duplicate (id, run) fixture keys"
        rows = json.loads((self.EVIDENCE / "measurement_rows_input.json").read_text())
        justified = {(r["id"], r["run"]) for r in rows if r.get("iteration_justified")}
        assert justified <= set(keys), "every justified row must have fixture coverage"


class TestDeclaredCorpusExtension:
    """Regression tests for the declared corpus-extension derivation path."""

    def test_extension_rows_derive_from_benchmark_labels(self) -> None:
        from scripts.run_replacement_fixture_measurement import derive_extension_rows

        ext = json.dumps({
            "schema": "mumei-agent.iteration2-corpus-extension-declared/v0",
            "rows": [{"id": "PY05-D01", "run": 1}],
        }).encode()
        bench = (Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json").read_bytes()
        rows, problems = derive_extension_rows(ext, bench)
        assert problems == []
        assert len(rows) == 1
        row = rows[0]
        # buggy_outcome proven → false-acceptance by the verbatim derivation rule
        assert row["is_false_acceptance"] is True
        assert row["is_correct_behavior"] is False
        assert row["iteration_justified"] is True
        assert row["corpus_extension_declared"] is True
        # no loop measurement exists — explicit markers, never fabricated states
        assert row["terminal_state"] == "not_in_loop_measurement"
        assert row["proof_attempt_reached"] is None

    def test_extension_missing_benchmark_label_fails_closed(self) -> None:
        from scripts.run_replacement_fixture_measurement import derive_extension_rows

        ext = json.dumps({
            "schema": "mumei-agent.iteration2-corpus-extension-declared/v0",
            "rows": [{"id": "ZZ99-D99", "run": 1}],
        }).encode()
        bench = (Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json").read_bytes()
        rows, problems = derive_extension_rows(ext, bench)
        assert rows == []
        assert any("no committed benchmark case" in p for p in problems)

    def test_extension_non_fa_row_incoherent_rejected(self) -> None:
        from scripts.run_replacement_fixture_measurement import derive_extension_rows

        # GO01-D03 is a correct-behavior row (not false-acceptance) — declaring it
        # as a corpus-extension FA row is incoherent with the declared purpose
        ext = json.dumps({
            "schema": "mumei-agent.iteration2-corpus-extension-declared/v0",
            "rows": [{"id": "GO01-D03", "run": 1}],
        }).encode()
        bench = (Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json").read_bytes()
        rows, problems = derive_extension_rows(ext, bench)
        assert rows == []
        assert any("not derive a false-acceptance row" in p for p in problems)

    def test_extension_loop_collision_fails_closed(self) -> None:
        from scripts.run_replacement_fixture_measurement import merge_rows

        loop_rows = [{"id": "PY05-D01", "run": 1, "iteration_justified": False}]
        ext_rows = [{"id": "PY05-D01", "run": 1, "iteration_justified": True}]
        merged, problems = merge_rows(loop_rows, ext_rows)
        assert merged == []
        assert any("collide" in p for p in problems)

    def test_extension_loop_merge_disjoint_positive(self) -> None:
        from scripts.run_replacement_fixture_measurement import merge_rows

        loop_rows = [{"id": "GO01-D02", "run": 1}]
        ext_rows = [{"id": "PY05-D01", "run": 1}]
        merged, problems = merge_rows(loop_rows, ext_rows)
        assert problems == []
        assert len(merged) == 2

    def test_derived_artifact_extension_provenance_documented(self) -> None:
        derived = json.loads((Path(__file__).resolve().parents[1] / "artifacts" / "replacement_measurement" / "measurement_rows_derived.json").read_text())
        ext_prov = derived["provenance"].get("corpus_extension")
        assert ext_prov is not None
        assert "never machine-derived" in ext_prov["separation"]
        assert "not evidence" in ext_prov["not_evidence"]

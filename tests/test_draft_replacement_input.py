"""#1551 bounded LLM-assisted replacement input — fake/mocked LLM, no network."""

import argparse
import hashlib
import json
from pathlib import Path

from agent.draft_replacement_input import (
    BOUNDARY,
    PROHIBITIONS,
    build_messages,
    build_replacement_input,
    extract_draft_bytes,
    iteration_justified,
    request_replacement,
    validate_replacement_input_artifact,
)
from agent.spec_discovery import build_parser, main

SECRET_SENTINEL = "sk-test-obviously-fake-sentinel-value-1551"


def _validation_with_contradiction() -> dict:
    return {
        "schema": "mumei-agent.spec-validation/v1",
        "atoms": [{"atom": "transfer", "checks": {"contradiction": {"status": "fail", "findings": ["requires clause is self-contradictory"]}}}],
    }


def _candidates() -> dict:
    return {"schema": "mumei-agent.spec-refinement-candidates/v1",
            "candidates": [{"atom": "transfer", "kind": "resolve_contradiction", "clause": "requires", "rationale": "contradiction evidence",
                            "proposed_clause_text": None, "evidence_refs": []}]}


class FakeProvider:
    def __init__(self, output: str, fail: bool = False) -> None:
        self.output = output
        self.fail = fail
        self.calls: list[list[dict]] = []

    def complete(self, messages, model: str) -> str:
        self.calls.append(messages)
        if self.fail:
            raise RuntimeError("backend exploded")
        return self.output


class TestArtifact:
    def test_artifact_quotes_evidence_and_prohibitions(self) -> None:
        artifact = build_replacement_input(
            draft_bytes=b'{"atoms": []}', validation=_validation_with_contradiction(),
            candidates=_candidates(), classification=None, created_at="now",
        )
        assert validate_replacement_input_artifact(artifact) == []
        assert artifact["iteration_justified"] is True
        assert artifact["prohibitions"] == list(PROHIBITIONS)
        assert artifact["boundary"] == BOUNDARY
        findings = artifact["machine_evidence"]["validation"]["quoted_findings"]
        assert any("self-contradictory" in f["finding"] for f in findings)
        assert artifact["machine_evidence"]["refinement_candidates"]["quoted_candidates"][0]["kind"] == "resolve_contradiction"

    def test_clean_draft_not_justified(self) -> None:
        justified, reason = iteration_justified({"candidates": []})
        assert justified is False and "not justified" in reason
        justified, _ = iteration_justified(None)
        assert justified is False
        # non-contradiction/vacuity kinds do not justify either
        justified, _ = iteration_justified({"candidates": [{"kind": "human_decision_required"}]})
        assert justified is False

    def test_validator_rejects_weakened_prohibitions(self) -> None:
        artifact = build_replacement_input(
            draft_bytes=b"{}", validation=_validation_with_contradiction(),
            candidates=_candidates(), classification=None, created_at="now",
        )
        artifact["prohibitions"] = artifact["prohibitions"][:-1]
        assert any("prohibitions" in p for p in validate_replacement_input_artifact(artifact))
        artifact2 = build_replacement_input(
            draft_bytes=b"{}", validation=_validation_with_contradiction(),
            candidates=_candidates(), classification=None, created_at="now",
        )
        artifact2["boundary"] = "weakened"
        assert validate_replacement_input_artifact(artifact2)


class TestExtraction:
    def test_valid_output_extracted(self) -> None:
        out = extract_draft_bytes(json.dumps({"atoms": [{"name": "t", "requires": "x > 0", "ensures": "y", "effects": []}]}))
        assert out is not None
        assert json.loads(out)["atoms"][0]["name"] == "t"

    def test_markdown_fence_stripped(self) -> None:
        out = extract_draft_bytes('```json\n{"atoms": [{"name": "t", "requires": "x", "ensures": "y"}]}\n```')
        assert out is not None

    def test_malformed_output_fails_closed(self) -> None:
        assert extract_draft_bytes("not json at all") is None
        assert extract_draft_bytes("") is None
        assert extract_draft_bytes('{"no_atoms": true}') is None
        assert extract_draft_bytes('{"atoms": []}') is None

    def test_schema_invalid_atoms_fail_closed(self) -> None:
        assert extract_draft_bytes(json.dumps({"atoms": [{"requires": "x", "ensures": "y"}]})) is None  # no name
        assert extract_draft_bytes(json.dumps({"atoms": [{"name": "t"}]})) is None  # missing clauses
        assert extract_draft_bytes(json.dumps({"atoms": ["just a string"]})) is None

    def test_never_executes_text(self) -> None:
        # Text is parsed as JSON only — even executable-looking content in string
        # fields is data, never evaluation input.
        evil = json.dumps({"atoms": [{"name": "t", "requires": "__import__('os').system('id')", "ensures": "x", "effects": []}]})
        out = extract_draft_bytes(evil)
        assert out is not None  # shape-valid data, carried inertly

    def test_request_replacement_structured_outcomes(self) -> None:
        """#1554 review 3: backend failure and malformed output are distinct
        machine-readable outcomes — never conflated."""
        artifact = build_replacement_input(draft_bytes=b"{}", validation={}, candidates=_candidates(), classification=None, created_at="now")
        malformed = request_replacement(FakeProvider("garbage"), artifact, model="m")
        assert malformed["status"] == "malformed_or_schema_invalid_output" and malformed["bytes"] is None
        failure = request_replacement(FakeProvider("", fail=True), artifact, model="m")
        assert failure["status"] == "backend_failure" and failure["bytes"] is None
        empty = request_replacement(FakeProvider(""), artifact, model="m")
        assert empty["status"] == "backend_failure"
        good = json.dumps({"atoms": [{"name": "t", "requires": "x", "ensures": "y", "effects": []}]})
        obtained = request_replacement(FakeProvider(good), artifact, model="m")
        assert obtained["status"] == "bytes_obtained" and obtained["bytes"] is not None


class TestPromptSafety:
    def test_prompt_contains_evidence_and_prohibitions_but_no_secrets_or_env(self, monkeypatch) -> None:
        monkeypatch.setenv("LLM_API_KEY", SECRET_SENTINEL)
        monkeypatch.setenv("HOME", "/home/secretuser")
        artifact = build_replacement_input(
            draft_bytes=b'{"atoms": [{"name": "transfer", "requires": "a", "ensures": "b"}]}',
            validation=_validation_with_contradiction(), candidates=_candidates(),
            classification=None, created_at="now",
        )
        messages = build_messages(artifact)
        payload = json.dumps(messages)
        assert "weaken" in payload and "self-contradictory" in payload
        assert SECRET_SENTINEL not in payload
        assert "/home/" not in payload  # no checkout-local paths
        import os
        for key in os.environ:
            if key.endswith(("_KEY", "_TOKEN", "_SECRET")):
                continue
        assert "PATH=" not in payload  # no env dump

    def test_provider_messages_are_exactly_artifact_content(self) -> None:
        artifact = build_replacement_input(draft_bytes=b"{}", validation={}, candidates=_candidates(), classification=None, created_at="now")
        provider = FakeProvider(json.dumps({"atoms": [{"name": "t", "requires": "x", "ensures": "y", "effects": []}]}))
        request_replacement(provider, artifact, model="m")
        assert len(provider.calls) == 1
        assert provider.calls[0][0]["role"] == "system"
        assert "prohibitions" in provider.calls[0][1]["content"]


def _pipeline(tmp_path: Path, *extra: str) -> tuple[Path, int | None]:
    md = tmp_path / "in.md"
    md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]}))
    out = tmp_path / "out"
    parser = argparse.ArgumentParser()
    build_parser(parser)
    main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                            "--validate-spec", "--no-solver", "--draft-loop", *extra]))
    return out, None


class TestCliWiring:
    def test_generate_replacement_input_emits_artifact_no_network(self, tmp_path: Path) -> None:
        out, _ = _pipeline(tmp_path, "--generate-replacement-input")
        artifact = json.loads((out / "replacement-input.json").read_text())
        assert validate_replacement_input_artifact(artifact) == []
        assert artifact["boundary"] == BOUNDARY
        # deterministic artifact only — no replacement bytes, no LLM call, no v1 artifacts
        assert not (out / "spec-validation-v1.json").exists()

    def test_flags_require_draft_loop(self, tmp_path: Path, capsys) -> None:
        import pytest
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": []}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        with pytest.raises(SystemExit):
            main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                    "--generate-replacement-input"]))
        assert "require --draft-loop" in capsys.readouterr().err

    def test_alternative_sources_rejected(self, tmp_path: Path, capsys) -> None:
        import pytest
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": []}))
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": []}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        with pytest.raises(SystemExit):
            main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                    "--draft-loop", "--replacement-draft", str(replacement), "--llm-replacement"]))
        assert "alternative replacement sources" in capsys.readouterr().err

    def test_llm_replacement_valid_bytes_flow_through_harness(self, tmp_path: Path, monkeypatch) -> None:
        """End-to-end with a fake backend: valid bytes independently validated
        and packaged exactly like an operator replacement. Iteration justification
        needs real contradiction evidence, so this test uses the solver binary
        when present and skips honestly when not."""
        import pytest
        from tests.test_spec_discovery import _solver_binary
        binary = _solver_binary()
        if binary is None:
            pytest.skip("solver binary unavailable")
        import os
        monkeypatch.setenv("MUMEI_BIN", binary)
        from agent.draft_replacement_input import extract_draft_bytes
        monkeypatch.setenv("LLM_API_KEY", SECRET_SENTINEL)
        good_output = json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]})

        from agent import draft_replacement_input as dri

        def fake_request(provider, artifact, *, model):
            return {"status": "bytes_obtained", "bytes": extract_draft_bytes(good_output)}

        monkeypatch.setattr(dri, "request_replacement", fake_request)
        monkeypatch.setattr("agent.llm_provider.OpenAILLMProvider", lambda config: object())
        # pipeline without --no-solver
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                "--validate-spec", "--draft-loop", "--llm-replacement"]))
        monkeypatch.undo()
        assert (out / "spec-validation-v1.json").exists()
        assert (out / "spec-refinement-candidates-v1.json").exists()
        assert (out / "replacement-input.json").exists()
        report = json.loads((out / "loop-report.json").read_text())
        assert report["iterations"] == 1
        assert SECRET_SENTINEL not in json.dumps(report)
        assert SECRET_SENTINEL not in (out / "replacement-input.json").read_text()
        # LLM bytes validated through the same function semantics as operator bytes
        v1 = json.loads((out / "spec-validation-v1.json").read_text())
        assert v1["spec_source"]["extraction_provenance"] == "none"

    def test_llm_bytes_share_operator_validation_semantics(self) -> None:
        """Boundary check: bytes from extract_draft_bytes are the same untrusted
        class as operator file bytes — no provenance privilege."""
        from agent.spec_validation import validate_extracted_atoms
        llm_bytes = extract_draft_bytes(json.dumps({"atoms": [{"name": "t", "requires": "x > 0", "ensures": "y >= 0", "effects": []}]}))
        assert llm_bytes is not None
        atoms = json.loads(llm_bytes)["atoms"]
        validation = validate_extracted_atoms(atoms, extraction_provenance="none", source_description="t", solver=False)
        assert validation["spec_source"]["extraction_provenance"] == "none"

    def test_llm_replacement_unconfigured_fails_closed(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        out, _ = _pipeline(tmp_path, "--llm-replacement")
        # no crash, no replacement — fail closed
        assert not (out / "spec-validation-v1.json").exists()
        assert (out / "loop-report.json").exists()
        report = json.loads((out / "loop-report.json").read_text())
        assert report["approval"] == {"state": "unreviewed"}

    def test_no_network_in_default_flow(self, tmp_path: Path, monkeypatch) -> None:
        """--generate-replacement-input must never touch the network even with a key set."""
        monkeypatch.setenv("LLM_API_KEY", SECRET_SENTINEL)
        import socket

        def no_connect(*a, **k):
            raise AssertionError("network access attempted")

        monkeypatch.setattr(socket.socket, "connect", no_connect)
        out, _ = _pipeline(tmp_path, "--generate-replacement-input")
        assert (out / "replacement-input.json").exists()


class TestReviewFixes1554:
    def test_replacement_input_bound_in_loop_report(self, tmp_path: Path) -> None:
        """#1554 review: replacement-input.json is digest-bound in loop report
        inputs with stable output-relative path — prompt/input provenance is
        traceable from the terminal evidence package."""
        out, _ = _pipeline(tmp_path, "--generate-replacement-input")
        report = json.loads((out / "loop-report.json").read_text())
        ref = report["inputs"]["replacement_input"]
        assert ref["path"] == "replacement-input.json"
        assert "discover-spec-" not in ref["path"]
        actual = (out / "replacement-input.json").read_bytes()
        assert hashlib.sha256(actual).hexdigest() == ref["sha256"]

    def test_evidence_refs_are_exact_bytes_digests(self, tmp_path: Path) -> None:
        """#1554 review: machine_evidence artifact_ref binds exact bytes sha256
        at stable paths — quoted evidence is a prompt auxiliary only."""
        out, _ = _pipeline(tmp_path, "--generate-replacement-input")
        artifact = json.loads((out / "replacement-input.json").read_text())
        vref = artifact["machine_evidence"]["validation"]["artifact_ref"]
        assert vref["path"] == "spec-validation.json"
        assert hashlib.sha256((out / "spec-validation.json").read_bytes()).hexdigest() == vref["sha256"]
        cref = artifact["machine_evidence"]["refinement_candidates"]["artifact_ref"]
        assert cref["path"] == "spec-refinement-candidates.json"
        assert hashlib.sha256((out / "spec-refinement-candidates.json").read_bytes()).hexdigest() == cref["sha256"]
        assert "auxiliary" in artifact["machine_evidence"]["validation"]["role"]

    def test_llm_provenance_honest_in_report(self, tmp_path: Path, monkeypatch) -> None:
        """#1554 review: LLM replacements never recorded as operator-supplied —
        provenance comes from the call path, never byte content."""
        import pytest
        from tests.test_spec_discovery import _solver_binary
        binary = _solver_binary()
        if binary is None:
            pytest.skip("solver binary unavailable")
        monkeypatch.setenv("MUMEI_BIN", binary)
        monkeypatch.setenv("LLM_API_KEY", SECRET_SENTINEL)
        from agent.draft_replacement_input import extract_draft_bytes
        # byte-identical to what an operator might supply — provenance must
        # still say untrusted LLM output
        good_output = json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]})
        from agent import draft_replacement_input as dri

        monkeypatch.setattr(dri, "request_replacement", lambda provider, artifact, *, model: {"status": "bytes_obtained", "bytes": extract_draft_bytes(good_output)})
        monkeypatch.setattr("agent.llm_provider.OpenAILLMProvider", lambda config: object())
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                "--validate-spec", "--draft-loop", "--llm-replacement"]))
        report = json.loads((out / "loop-report.json").read_text())
        v1 = next(v for v in report["draft_versions"] if v["version"] == 1)
        assert v1["source"] == "untrusted LLM output"
        assert "operator-supplied" not in json.dumps(v1)
        # terminal reason must not claim operator provenance either
        assert "operator-supplied replacement draft validated" not in report["terminal_reason"]

    def test_operator_provenance_unchanged(self, tmp_path: Path) -> None:
        """Operator harness vocabulary is exactly as before — review constraint."""
        replacement = tmp_path / "replacement.json"
        replacement.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
        out, _ = _pipeline(tmp_path, "--replacement-draft", str(replacement))
        report = json.loads((out / "loop-report.json").read_text())
        v1 = next(v for v in report["draft_versions"] if v["version"] == 1)
        assert v1["source"] == "operator-supplied replacement draft"


class TestGenerationOutcomeReview:
    def test_unconfigured_backend_records_machine_readable_outcome(self, tmp_path: Path, monkeypatch) -> None:
        """#1554 review 4: opted-in but failed generation is machine-readable
        in the report and terminal is input_not_established, not silent fallback."""
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        out, _ = _pipeline(tmp_path, "--llm-replacement")
        report = json.loads((out / "loop-report.json").read_text())
        gen = report["replacement_generation"]
        assert gen["opted_in"] is True
        assert gen["outcome"] in ("backend_not_configured", "not_justified")
        assert SECRET_SENTINEL not in json.dumps(gen)
        if gen["outcome"] != "not_justified":
            assert report["terminal_state"] == "input_not_established"
            assert "no usable replacement bytes" in report["terminal_reason"]

    def test_malformed_output_recorded(self, tmp_path: Path, monkeypatch) -> None:
        import pytest
        from tests.test_spec_discovery import _solver_binary
        binary = _solver_binary()
        if binary is None:
            pytest.skip("solver binary unavailable")
        monkeypatch.setenv("MUMEI_BIN", binary)
        monkeypatch.setenv("LLM_API_KEY", SECRET_SENTINEL)
        from agent import draft_replacement_input as dri
        monkeypatch.setattr(dri, "request_replacement", lambda provider, artifact, *, model: {"status": "malformed_or_schema_invalid_output", "bytes": None})
        monkeypatch.setattr("agent.llm_provider.OpenAILLMProvider", lambda config: object())
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                "--validate-spec", "--draft-loop", "--llm-replacement"]))
        report = json.loads((out / "loop-report.json").read_text())
        assert report["replacement_generation"]["outcome"] == "malformed_or_schema_invalid_output"
        assert report["terminal_state"] == "input_not_established"
        assert "machinery" not in report["terminal_reason"]

    def test_no_machinery_vocabulary_gone(self, tmp_path: Path) -> None:
        """Review 4: the stale 'no replacement-draft machinery' claim is gone
        from every terminal path — the implementation has the machinery."""
        out, _ = _pipeline(tmp_path)
        report = json.loads((out / "loop-report.json").read_text())
        assert "no replacement-draft machinery" not in report["terminal_reason"]

    def test_prompt_is_full_artifact(self) -> None:
        """#1554 review 5: prompt is exactly the full artifact — no subset
        discrepancy between docs and implementation."""
        artifact = build_replacement_input(draft_bytes=b"{}", validation={}, candidates=_candidates(), classification=None, created_at="now")
        messages = build_messages(artifact)
        payload = json.loads(messages[1]["content"])
        assert payload["boundary"] == artifact["boundary"]
        assert payload["prohibitions"] == artifact["prohibitions"]
        assert payload["schema"] == artifact["schema"]
        assert "never use this flow on secret-bearing drafts" in payload["boundary"]


class TestReview1554Round2:
    def test_not_justified_clean_draft_not_input_not_established(self, tmp_path: Path, monkeypatch) -> None:
        """#1554 review 1: clean draft + not justified → normal v0 terminal,
        never false input_not_established evidence."""
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        # clean draft — no contradiction, no vacuity
        spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "amount > 0", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                "--validate-spec", "--no-solver", "--draft-loop", "--llm-replacement"]))
        report = json.loads((out / "loop-report.json").read_text())
        assert report["replacement_generation"]["outcome"] == "not_justified"
        assert report["terminal_state"] != "input_not_established"

    def test_refused_traceability_never_calls_provider(self, tmp_path: Path, monkeypatch) -> None:
        """#1554 review 2: admission refusal happens before any network call —
        reviewed/approved/malformed traceability never reaches the backend."""
        monkeypatch.setenv("LLM_API_KEY", SECRET_SENTINEL)
        calls = []

        class SnoopingProvider:
            def __init__(self, config) -> None:
                pass

            def complete(self, messages, model):
                calls.append(messages)
                return "{}"

        monkeypatch.setattr("agent.llm_provider.OpenAILLMProvider", SnoopingProvider)
        # requirements lacking modal markers produce no traceability entries;
        # craft a pipeline whose traceability carries reviewed approval instead —
        # simplest honest reproduction: directly test the pre-check gate
        from agent.draft_refinement_loop import check_admission
        admitted_reviewed, _ = check_admission({"schema": "mumei-agent.requirement-traceability/v1", "entries": [{"requirement_id": "r", "approval": {"state": "reviewed"}}]})
        admitted_approved, _ = check_admission({"schema": "mumei-agent.requirement-traceability/v1", "entries": [{"requirement_id": "r", "approval": {"state": "approved"}}]})
        admitted_malformed, _ = check_admission({"entries": []})
        assert admitted_reviewed is False and admitted_approved is False and admitted_malformed is False
        # end-to-end: force admission refusal in the pre-check and prove the
        # provider is never invoked and no artifact is generated
        import agent.draft_refinement_loop as drl
        monkeypatch.setattr(drl, "check_admission", lambda traceability: (False, "forced refusal for boundary test"))
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                "--validate-spec", "--no-solver", "--draft-loop", "--llm-replacement"]))
        assert calls == []
        assert not (out / "replacement-input.json").exists()
        report = json.loads((out / "loop-report.json").read_text())
        assert report["replacement_generation"]["outcome"] == "admission_refused_no_call"
        # admission refusal dominates the terminal ordering
        assert report["terminal_state"] == "input_not_established"
        assert "unreviewed" in report["terminal_reason"] or "refus" in report["terminal_reason"].lower()

    def test_artifact_ref_shape_validation(self) -> None:
        """#1554 review 4: artifact_ref shape structurally validated."""
        base = build_replacement_input(draft_bytes=b"{}", validation={}, candidates=_candidates(), classification=None, created_at="now")
        assert validate_replacement_input_artifact(base) == []
        # tampered path variants
        for bad_path in ("/abs/path.json", "../escape.json", "discover-spec-abc123/spec-validation.json"):
            tampered = json.loads(json.dumps(base))
            tampered["machine_evidence"]["validation"] = {"artifact_ref": {"path": bad_path, "sha256": "a" * 64}}
            assert any("artifact_ref" in p for p in validate_replacement_input_artifact(tampered)), bad_path
        # bad digest variants
        for bad_sha in ("A" * 64, "xyz", "a" * 63):
            tampered = json.loads(json.dumps(base))
            tampered["machine_evidence"]["validation"] = {"artifact_ref": {"path": "spec-validation.json", "sha256": bad_sha}}
            assert any("artifact_ref" in p for p in validate_replacement_input_artifact(tampered)), bad_sha
        # tampered draft_sha256
        tampered = json.loads(json.dumps(base))
        tampered["draft_sha256"] = "ZZ" * 32
        assert any("draft_sha256" in p for p in validate_replacement_input_artifact(tampered))

    def test_backend_failure_vs_malformed_distinguished_end_to_end(self, tmp_path: Path, monkeypatch) -> None:
        """#1554 review 3: provider raising is backend_failure, garbage is malformed."""
        import pytest
        from tests.test_spec_discovery import _solver_binary
        binary = _solver_binary()
        if binary is None:
            pytest.skip("solver binary unavailable")
        monkeypatch.setenv("MUMEI_BIN", binary)
        monkeypatch.setenv("LLM_API_KEY", SECRET_SENTINEL)
        from agent import draft_replacement_input as dri
        monkeypatch.setattr(dri, "request_replacement", lambda provider, artifact, *, model: {"status": "backend_failure", "detail": "RuntimeError", "bytes": None})
        monkeypatch.setattr("agent.llm_provider.OpenAILLMProvider", lambda config: object())
        md = tmp_path / "in.md"
        md.write_text("# R\n\n- [REQ-001] The system shall validate inputs.\n")
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"atoms": [{"name": "transfer", "requires": "false", "ensures": "result >= 0", "effects": []}]}))
        out = tmp_path / "out"
        parser = argparse.ArgumentParser()
        build_parser(parser)
        main(parser.parse_args(["--input", str(md), "--output-dir", str(out), "--spec-file", str(spec),
                                "--validate-spec", "--draft-loop", "--llm-replacement"]))
        report = json.loads((out / "loop-report.json").read_text())
        assert report["replacement_generation"]["outcome"] == "backend_failure"
        assert report["terminal_state"] == "input_not_established"


class TestGenerationValidation1554:
    def _report_with_generation(self, generation) -> dict:
        from agent.draft_refinement_loop import SCHEMA, BOUNDARY, TERMINAL_STATES
        return {
            "schema": SCHEMA,
            "created_at": "now",
            "admission": {"admitted": True, "reason": "ok"},
            "inputs": {},
            "draft_versions": [],
            "iterations": 0,
            "iteration_bound": 3,
            "terminal_state": "draft_candidate_for_review",
            "terminal_reason": "x",
            "approval": {"state": "unreviewed"},
            "boundary": BOUNDARY,
            "replacement_generation": generation,
        }

    def test_valid_generation_passes(self) -> None:
        from agent.draft_refinement_loop import validate_loop_report
        report = self._report_with_generation({"opted_in": True, "iteration_justified": True, "outcome": "bytes_obtained"})
        assert not any("replacement_generation" in p for p in validate_loop_report(report))
        # absence is backward-compatible
        report2 = self._report_with_generation(None)
        del report2["replacement_generation"]
        assert not any("replacement_generation" in p for p in validate_loop_report(report2))

    def test_unknown_outcome_structural_failure(self) -> None:
        from agent.draft_refinement_loop import validate_loop_report
        report = self._report_with_generation({"opted_in": True, "iteration_justified": True, "outcome": "backend_failure:RuntimeError"})
        assert any("outside pinned vocabulary" in p for p in validate_loop_report(report))
        report = self._report_with_generation({"opted_in": True, "iteration_justified": None, "outcome": "invented"})
        assert any("outside pinned vocabulary" in p for p in validate_loop_report(report))

    def test_shape_failures(self) -> None:
        from agent.draft_refinement_loop import validate_loop_report
        for bad in (
            {"opted_in": "yes", "outcome": "bytes_obtained"},
            {"opted_in": True, "iteration_justified": "yes", "outcome": "bytes_obtained"},
            {"opted_in": True, "outcome": "bytes_obtained", "secret_notes": "freeform"},
            {"opted_in": True, "outcome": "backend_failure", "detail": "the api key was sk-abc and it failed badly"},
        ):
            report = self._report_with_generation(bad)
            assert any("replacement_generation" in p for p in validate_loop_report(report)), bad
        # pinned outcome + short machine-ish detail passes
        report = self._report_with_generation({"opted_in": True, "iteration_justified": True, "outcome": "backend_failure", "detail": "RuntimeError"})
        assert not any("replacement_generation" in p for p in validate_loop_report(report))

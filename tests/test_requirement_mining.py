"""Tests for deterministic requirement mining (Specification Discovery candidates)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.requirement_mining import (
    candidates_to_json,
    mine_requirements_file,
    mine_requirements_text,
)
from agent.requirement_traceability import TraceabilityError, load_requirements_file

FIXTURE = """# Payment requirements

## Overview

The transfer amount must be positive.
A transfer must not exceed the account balance.
Refunds should be processed within five business days.
The system is expected to settle batches overnight.
Settlement is a complex topic with no marker here.

- the ledger never goes negative.
- operators always confirm large transfers.

```
this_code_line_must_not_be_mined_even_with_the_word_must()
```

1. The API shall reject malformed payloads.
2. Responses should not leak internal identifiers.

Some closing prose without any obligation language at all.
"""


class TestFixtureMining:
    def test_candidates_in_document_order_with_stable_ids(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        ids = [c.requirement_id for c in candidates]
        assert ids == [f"REQ-{i:03d}" for i in range(1, len(ids) + 1)]
        assert len(candidates) == 8

    def test_extracted_texts_match_source(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        texts = [c.extracted_text for c in candidates]
        assert "The transfer amount must be positive." in texts
        assert "A transfer must not exceed the account balance." in texts
        assert "the ledger never goes negative." in texts
        assert "The API shall reject malformed payloads." in texts

    def test_explicit_vs_inferred_classification(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        by_text = {c.extracted_text: c.status for c in candidates}
        assert by_text["The transfer amount must be positive."] == "needs_review"
        assert by_text["Refunds should be processed within five business days."] == "assumed"
        assert by_text["The system is expected to settle batches overnight."] == "assumed"
        assert by_text["Responses should not leak internal identifiers."] == "assumed"

    def test_nothing_is_formalized(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        assert all(c.status in ("needs_review", "assumed") for c in candidates)
        assert all(not c.linked_clauses for c in candidates)

    def test_source_refs_carry_line_numbers(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        first = candidates[0]
        assert first.source == "fixture.md#L5"
        lines = FIXTURE.splitlines()
        for candidate in candidates:
            lineno = int(candidate.source.split("#L")[1])
            assert candidate.extracted_text.strip() in lines[lineno - 1].replace("- ", "", 1) or \
                candidate.extracted_text.split()[0].lower() in lines[lineno - 1].lower()

    def test_code_fence_content_not_mined(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        assert not any("this_code_line" in c.extracted_text for c in candidates)

    def test_prose_without_markers_not_mined(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        assert not any("complex topic" in c.extracted_text for c in candidates)
        assert not any("closing prose" in c.extracted_text for c in candidates)

    def test_headings_not_mined(self):
        text = "# Transfers must be fast\n\nThe body must be mined.\n"
        candidates = mine_requirements_text(text, source_name="x.md")
        assert len(candidates) == 1
        assert "body" in candidates[0].extracted_text

    def test_bullet_and_numbered_lines_mined(self):
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        texts = [c.extracted_text for c in candidates]
        assert any("never goes negative" in t for t in texts)
        assert any("shall reject malformed" in t for t in texts)


class TestFailClosed:
    def test_unrelated_prose_yields_error_not_candidates(self):
        """Negative control: prose with no markers must not fabricate candidates."""
        with pytest.raises(TraceabilityError, match="no requirement candidates"):
            mine_requirements_text("The weather is nice. Birds sing in the morning.", source_name="x.md")

    def test_empty_input_rejected(self):
        with pytest.raises(TraceabilityError, match="empty"):
            mine_requirements_text("   \n  ", source_name="x.md")

    def test_missing_file_rejected(self, tmp_path):
        with pytest.raises(TraceabilityError, match="cannot read"):
            mine_requirements_file(str(tmp_path / "nope.md"))

    def test_binary_input_rejected(self, tmp_path):
        path = tmp_path / "bin.md"
        path.write_bytes(b"\x00\x01\x02 must be binary")
        with pytest.raises(TraceabilityError):
            mine_requirements_file(str(path))

    def test_tiny_fragments_not_mined(self):
        candidates = mine_requirements_text("Must x.\nIt must comply fully with rules.", source_name="x.md")
        assert len(candidates) == 1
        assert "comply" in candidates[0].extracted_text


class TestArtifactCompatibility:
    def test_output_roundtrips_through_load_requirements_file(self, tmp_path):
        """#1484 compatibility: mined output must load in the traceability wiring."""
        candidates = mine_requirements_text(FIXTURE, source_name="fixture.md")
        path = tmp_path / "reqs.json"
        path.write_text(candidates_to_json(candidates), encoding="utf-8")
        loaded = load_requirements_file(str(path))
        assert len(loaded) == len(candidates)
        assert loaded[0].requirement_id == "REQ-001"
        assert loaded[0].status == "needs_review"
        assert loaded[0].source == "fixture.md#L5"

    def test_output_is_valid_json_list(self):
        payload = json.loads(candidates_to_json(mine_requirements_text(FIXTURE, source_name="f.md")))
        assert isinstance(payload, list)
        assert all(set(e) >= {"requirement_id", "source", "extracted_text", "status"} for e in payload)

    def test_no_clause_links_in_output(self):
        payload = json.loads(candidates_to_json(mine_requirements_text(FIXTURE, source_name="f.md")))
        assert all("linked_clauses" not in e or not e["linked_clauses"] for e in payload)

    def test_ids_sequential_no_padding_gaps(self):
        payload = json.loads(candidates_to_json(mine_requirements_text(FIXTURE, source_name="f.md")))
        ids = [e["requirement_id"] for e in payload]
        assert ids == sorted(ids)
        assert len(set(ids)) == len(ids)


class TestCli:
    def test_main_writes_output(self, tmp_path, capsys):
        from agent.requirement_mining import main
        src = tmp_path / "in.md"
        src.write_text(FIXTURE, encoding="utf-8")
        out = tmp_path / "deep" / "out.json"
        import argparse
        parser = argparse.ArgumentParser()
        from agent.requirement_mining import build_parser as bp
        bp(parser)
        args = parser.parse_args(["--input", str(src), "--output", str(out)])
        main(args)
        assert out.exists()
        assert json.loads(out.read_text(encoding="utf-8"))
        assert "discovery candidates" in capsys.readouterr().out

    def test_main_fails_closed_on_empty_extraction(self, tmp_path, capsys):
        import argparse
        from agent.requirement_mining import build_parser as bp, main
        src = tmp_path / "in.md"
        src.write_text("prose without markers", encoding="utf-8")
        parser = argparse.ArgumentParser()
        bp(parser)
        args = parser.parse_args(["--input", str(src), "--output", str(tmp_path / "out.json")])
        with pytest.raises(SystemExit) as exc:
            main(args)
        assert exc.value.code == 1
        assert "no requirement candidates" in capsys.readouterr().err
        assert not (tmp_path / "out.json").exists()

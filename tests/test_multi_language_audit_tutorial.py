"""Keep the tutorial's displayed examples and deterministic audit results in sync."""

import ast
import json
import re
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent.assurance_diff import diff_assurance_reports
from agent.audit import AuditPipeline, AuditResult
from agent.audit_reporting import _format_result
from agent.config import AgentConfig
from agent.report_formatter import format_result_report
from agent.strategies.foreign_code_strategy import ForeignCodeVerifier
from agent.tree_sitter_extract import parse

DOCS = Path(__file__).resolve().parents[1] / "docs"
TUTORIAL = DOCS / "tutorials" / "multi-language-audit.md"


@pytest.mark.parametrize(
    ("language", "extension", "function", "witness", "finding"),
    [
        ("go", "go", "First", {"len_values": 0}, "without a bounds contract"),
        ("rust", "rs", "divide", {"b": 0}, "without an enforced non-zero precondition"),
        ("python", "py", "divide", {"b": 0}, "without an enforced non-zero precondition"),
        ("typescript", "ts", "size", {"values_is_null": True}, "without a non-null contract"),
        ("solidity", "sol", "valueAt", {"index": 0, "len_values": 0}, "without a bounds contract"),
    ],
    ids=["go", "rust", "python", "typescript", "solidity"],
)
def test_tutorial_audit_before_and_after(
    tmp_path: Path, language: str, extension: str, function: str, witness: dict, finding: str,
) -> None:
    doc = TUTORIAL.read_text(encoding="utf-8")
    snippets = re.findall(rf"^```{language}\n(.*?)^```$", doc, re.M | re.S)
    assert len(snippets) == 2
    assert f'mumei-agent audit --code-file "$stage/example.{extension}"' in doc

    # Stub only the external Mumei process, not extraction, static analysis, or Z3 findings.
    mumei = Mock()
    mumei.verify.return_value = {"success": True, "report": {}, "stdout": "", "stderr": ""}
    pipeline = AuditPipeline(
        AgentConfig(api_key=""),
        mumei_client=mumei,
        foreign_code_verifier=ForeignCodeVerifier(mumei_client=mumei),
    )
    path = tmp_path / f"example.{extension}"
    reports = []
    for stage, snippet in zip(("before", "after"), snippets, strict=True):
        fixture_path = TUTORIAL.parent / "examples" / stage / path.name
        source = fixture_path.read_text(encoding="utf-8")
        assert snippet == source
        if language == "python":
            ast.parse(source)
        else:
            tree, _ = parse(source, language)
            assert tree is not None and not tree.root_node.has_error

        path.write_text(source, encoding="utf-8")
        result = pipeline.audit_file(path)
        assert isinstance(result, AuditResult)
        assert not result.errors and result.spec_extracted
        assert result.language == language and result.spec_extraction_llm is False

        summary = format_result_report(result, "human", lang="en")
        assert "Audit evidence scope" in summary
        assert "deterministic extraction lane" in summary
        assert "trusted/empty-body boundary" in summary
        reports.append(json.loads(_format_result(result, "json")))

    before, after = reports
    assert before["verification_status"] == "refuted"
    assert {"function_name": function, "counterexample": witness} in before["counterexample_values"]
    assert after["verification_status"] == "verified"
    assert after["verification_violations"] == []

    diff = diff_assurance_reports(before, after)
    assert diff["extraction"]["baseline"] == diff["extraction"]["head"] == "deterministic"
    assert diff["refutations"]["introduced"] == []
    assert any(
        row["source"] == "verification_violations" and finding in row["subject"]
        for row in diff["refutations"]["resolved"]
    )


def test_tutorial_links() -> None:
    guide = (DOCS / "CLI_GUIDE.md").read_text(encoding="utf-8")
    assert f"]({TUTORIAL.relative_to(DOCS).as_posix()})" in guide
    links = re.findall(r"\]\(([^)]+)\)", TUTORIAL.read_text(encoding="utf-8"))
    assert links
    for target in links:
        assert (TUTORIAL.parent / target).is_file(), target

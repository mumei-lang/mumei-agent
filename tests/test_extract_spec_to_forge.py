"""Tests for extract-spec → forge pipeline wiring."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from openai import AuthenticationError

from agent.config import AgentConfig
from agent.extract_spec import build_parser, main


def _make_response(text: str) -> MagicMock:
    message = MagicMock()
    message.content = text
    choice = MagicMock()
    choice.message = message
    response = MagicMock()
    response.choices = [choice]
    return response


def _mock_client(response_text: str) -> MagicMock:
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response(response_text)
    return client


@pytest.fixture
def no_llm_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


@pytest.mark.parametrize(
    ("filename", "language", "source_text"),
    [
        ("lib.py", None, "def identity(x: int) -> int:\n    return x\n"),
        ("lib.txt", "python", "def identity(x: int) -> int:\n    return x\n"),
        ("lib.ts", "typescript", "function identity(x: number): number { return x; }"),
        ("lib.js", None, "function identity(x) { return x; }"),
        ("lib.go", None, "package lib\nfunc identity(x int64) int64 { return x }\n"),
        ("lib.rs", None, "pub fn identity(x: i64) -> i64 { x }"),
    ],
)
def test_standalone_code_extraction_without_llm_key(
    tmp_path, monkeypatch, capsys, no_llm_key, filename, language, source_text,
):
    source = tmp_path / filename
    source.write_text(source_text, encoding="utf-8")
    output = tmp_path / "spec.json"
    create_client = MagicMock(side_effect=AssertionError("unexpected LLM client"))
    monkeypatch.setattr(AgentConfig, "create_client", create_client)
    args = ["--code-file", str(source), "--output", str(output)]
    if language:
        args.extend(["--code-language", language])

    main(build_parser().parse_args(args))
    first = output.read_bytes()
    main(build_parser().parse_args(args))

    assert output.read_bytes() == first
    assert [(a["name"], a["ensures"]) for a in json.loads(first)["atoms"]] == [
        ("identity", "result == x")
    ]
    assert "LLM extraction skipped" in capsys.readouterr().err
    create_client.assert_not_called()


def test_extract_spec_cli_disambiguates_python_methods(tmp_path, no_llm_key):
    source = tmp_path / "methods.py"
    source.write_text(
        "class First:\n    def calculate(self, x): return x + 1\n"
        "class Second:\n    def calculate(self, x): return x + 2\n", encoding="utf-8",
    )
    output = tmp_path / "spec.json"
    cli = subprocess.run(
        [sys.executable, "-m", "agent", "extract-spec", "--code-file", str(source), "--output", str(output)],
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True, text=True, check=True, timeout=30,
    )
    assert "LLM extraction skipped" in cli.stderr
    assert [(a["name"], a["ensures"]) for a in json.loads(output.read_text())["atoms"]] == [
        ("First_calculate", "result == x + 1"), ("Second_calculate", "result == x + 2"),
    ]


@pytest.mark.parametrize(
    ("flag", "value", "source_text", "extra", "error"),
    [
        ("--text", "  ", None, (), "natural_language must be non-empty"),
        ("--text", "Return the input", None, (), "LLM_API_KEY (or OPENAI_API_KEY) is not set"),
        ("--text-file", "missing.md", None, (), "Failed to read --text-file"),
        ("--text-file", "invalid.md", b"\xff", (), "Failed to read --text-file"),
        ("--text-file", "blank.md", b"\n", (), "natural_language must be non-empty"),
        ("--text-file", "input.md", b"Return the input", (), "LLM_API_KEY (or OPENAI_API_KEY) is not set"),
        ("--code-file", "", None, (), "--code-file must be a non-empty path"),
        ("--code-file", "missing.py", None, (), "File not found"),
        ("--code-file", "missing.py", None, ("--forge",), "File not found"),
        ("--code-file", "empty.py", b"# no functions\n", (), "no function contracts could be extracted"),
        ("--code-file", "unsupported.c", b"int id(int x) { return x; }", (), "Deterministic extraction unavailable"),
        ("--code-file", "src", b"def id(x): return x\n", (), "LLM_API_KEY (or OPENAI_API_KEY) is not set"),
        ("--code-file", "empty-dir", None, (), "no supported source-code files found"),
        ("--code-file", "lib.py", b"def id(x): return x\n", ("--forge",), "LLM_API_KEY (or OPENAI_API_KEY) is not set"),
        (
            "--code-file", "lib.py", b"def id(x): return x\n",
            ("--generate", "--generate-output", "generated.mm"), "LLM_API_KEY (or OPENAI_API_KEY) is not set",
        ),
    ],
    ids=[
        "inline-blank", "inline-valid", "text-missing", "text-invalid-encoding", "text-blank",
        "text-valid", "code-empty-path", "code-missing", "forge-code-missing", "code-no-functions",
        "code-unsupported", "directory-merge", "directory-empty", "forge-needs-key", "generate-needs-key",
    ],
)
def test_standalone_no_key_fail_closed_after_input_validation(
    tmp_path, monkeypatch, capsys, no_llm_key, flag, value, source_text, extra, error,
):
    monkeypatch.chdir(tmp_path)
    if value in ("src", "empty-dir"):
        Path(value).mkdir()
        if source_text is not None:
            (Path(value) / "lib.py").write_bytes(source_text)
    elif source_text is not None:
        Path(value).write_bytes(source_text)

    with pytest.raises(SystemExit) as exc:
        main(build_parser().parse_args([flag, value, "--output", "spec.json", *extra]))

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert error in captured.err
    assert "Traceback" not in captured.err
    assert not Path("spec.json").exists()
    assert not Path("generated.mm").exists()
    assert not Path("forge_tasks").exists()


def test_standalone_no_key_forge_dry_run(tmp_path, monkeypatch, capsys, no_llm_key):
    monkeypatch.chdir(tmp_path)
    Path("lib.py").write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")
    create_client = MagicMock(side_effect=AssertionError("unexpected LLM client"))
    monkeypatch.setattr(AgentConfig, "create_client", create_client)

    main(build_parser().parse_args([
        "--code-file", "lib.py", "--output", "spec.json", "--forge", "--forge-dry-run",
    ]))

    spec = json.loads(Path("spec.json").read_text(encoding="utf-8"))
    assert json.loads(Path("forge_tasks/code-lib.json").read_text(encoding="utf-8")) == spec
    assert "Forge result: code-lib skipped (dry-run)" in capsys.readouterr().out
    create_client.assert_not_called()


def test_standalone_no_key_contradiction_report(tmp_path, monkeypatch, no_llm_key):
    source = tmp_path / "lib.py"
    source.write_text("def identity(x: int) -> int:\n    return x\n", encoding="utf-8")
    output = tmp_path / "report.json"
    create_client = MagicMock(side_effect=AssertionError("unexpected LLM client"))
    monkeypatch.setattr(AgentConfig, "create_client", create_client)
    check = MagicMock(return_value={
        "contradiction_found": False,
        "natural_language_explanation": "No contradiction.",
    })
    monkeypatch.setattr("agent.extract_spec.check_spec_contradiction_from_spec", check)

    main(build_parser().parse_args([
        "--code-file", str(source), "--output", str(output), "--check-contradiction-only",
    ]))

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["spec"] == check.call_args.args[0]
    assert report["spec"]["atoms"][0]["ensures"] == "result == x"
    assert report["contradiction_found"] is False
    create_client.assert_not_called()


def test_standalone_text_provider_error_omits_credentials(tmp_path, monkeypatch, capsys, caplog):
    sentinel = "sentinel-test-only"
    monkeypatch.setenv("LLM_API_KEY", sentinel)
    client = MagicMock()
    client.chat.completions.create.side_effect = AuthenticationError(
        f"Rejected {sentinel}", response=MagicMock(status_code=401), body=None,
    )
    monkeypatch.setattr(AgentConfig, "create_client", lambda self: client)
    output = tmp_path / "spec.json"
    args = build_parser().parse_args(["--text", "Return the input", "--output", str(output)])

    with pytest.raises(SystemExit) as exc:
        main(args)

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "LLM provider error (status 401)" in captured.err
    assert sentinel not in captured.out + captured.err + caplog.text
    assert not output.exists()


def test_extract_spec_forge_option_parses() -> None:
    args = build_parser().parse_args(
        [
            "--text",
            "絶対値関数。結果は常に非負。",
            "--domain",
            "math",
            "--output",
            "spec.json",
            "--forge",
            "--forge-dry-run",
        ]
    )

    assert args.forge is True
    assert args.forge_dry_run is True
    assert args.domain == "math"


def test_extract_spec_code_file_option_parses() -> None:
    args = build_parser().parse_args(
        [
            "--code-file",
            "tests/fixtures/code_samples/simple_add.rs",
            "--code-language",
            "rust",
            "--domain",
            "math",
            "--output",
            "spec.json",
        ]
    )

    assert args.code_file == "tests/fixtures/code_samples/simple_add.rs"
    assert args.code_language == "rust"
    assert args.domain == "math"


def test_extract_spec_code_directory_merges_file_specs(tmp_path: Path) -> None:
    source_dir = tmp_path / "code"
    (source_dir / "src").mkdir(parents=True)
    (source_dir / "src" / "simple_add.rs").write_text(
        "pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n",
        encoding="utf-8",
    )
    (source_dir / "lib.py").write_text(
        "def negate(x: int) -> int:\n    return -x\n",
        encoding="utf-8",
    )
    (source_dir / "README.md").write_text("not source code\n", encoding="utf-8")

    merged_spec = {
        "task_id": "merged-code-spec",
        "target_file": "std/math/merged.mm",
        "mode": "create",
        "atoms": [],
    }
    output_path = tmp_path / "merged.json"

    fake_config = MagicMock()
    fake_config.model = "test-model"
    fake_config.max_retries = 2
    fake_config.mumei_bin = "mumei"
    fake_config.create_client.return_value = _mock_client(json.dumps(merged_spec))

    fake_extractor = MagicMock()
    py_result = MagicMock()
    py_result.success = True
    py_result.natural_language_spec = "negate returns the additive inverse of x."
    py_result.forge_task_spec = {"task_id": "code-negate", "atoms": []}
    py_result.detected_language = "python"
    py_result.warnings = []
    py_result.errors = []
    rs_result = MagicMock()
    rs_result.success = True
    rs_result.natural_language_spec = "simple_add returns a + b."
    rs_result.forge_task_spec = {"task_id": "code-simple-add", "atoms": []}
    rs_result.detected_language = "rust"
    rs_result.warnings = []
    rs_result.errors = []
    fake_extractor.extract_from_file.side_effect = [py_result, rs_result]

    args = build_parser().parse_args(
        [
            "--code-file",
            str(source_dir),
            "--domain",
            "math",
            "--output",
            str(output_path),
        ]
    )

    with (
        patch("agent.extract_spec.AgentConfig", return_value=fake_config),
        patch("agent.extract_spec.create_mumei_client", return_value=MagicMock()),
        patch("agent.code_to_spec.CodeToSpecExtractor") as mock_extractor_class,
        patch("agent.extract_spec.extract_spec", return_value=merged_spec) as mock_merge,
    ):
        mock_extractor_class.EXTENSION_MAP = {".rs": "rust", ".py": "python"}
        mock_extractor_class.return_value = fake_extractor
        main(args)

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert [file["relative_path"] for file in payload["files"]] == [
        "lib.py",
        "src/simple_add.rs",
    ]
    assert payload["merged_spec"] == merged_spec
    assert fake_extractor.extract_from_file.call_count == 2
    merged_prompt = mock_merge.call_args.args[2]
    assert "lib.py" in merged_prompt
    assert "src/simple_add.rs" in merged_prompt
    assert "simple_add returns a + b" in merged_prompt


def test_extract_spec_to_forge_to_verify_with_mocks(tmp_path: Path) -> None:
    spec = {
        "task_id": "nl-abs-i64",
        "target_file": "std/math/abs_i64.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "abs_i64",
                "description": "Absolute value for i64",
                "inputs": [{"name": "x", "type": "i64"}],
                "return_type": "i64",
                "requires": "x > i64::MIN",
                "ensures": "result >= 0",
                "effects": [],
            }
        ],
        "max_retries": 2,
        "auto_commit": False,
    }
    generated_code = "atom abs_i64(x: i64)\n    requires: x > i64::MIN;\n    ensures: result >= 0;\n    body: if x < 0 { -x } else { x };\n"
    output_path = tmp_path / "extracted.json"
    tasks_dir = tmp_path / "forge_tasks"
    mumei_repo = tmp_path / "mumei"
    (mumei_repo / "std" / "math").mkdir(parents=True)
    log_path = tmp_path / "forge_log.json"

    fake_config = MagicMock()
    fake_config.model = "test-model"
    fake_config.max_retries = 2
    fake_config.mumei_bin = "mumei"
    fake_config.create_client.return_value = _mock_client(json.dumps(spec))

    mumei_client = MagicMock()
    mumei_client.verify.return_value = {"success": True, "report": {}, "stdout": "", "stderr": ""}

    args = build_parser().parse_args(
        [
            "--text",
            "絶対値関数。負の入力は正に変換し、結果は常に非負。",
            "--domain",
            "math",
            "--output",
            str(output_path),
            "--forge",
            "--forge-tasks-dir",
            str(tasks_dir),
            "--mumei-repo",
            str(mumei_repo),
            "--forge-log-path",
            str(log_path),
        ]
    )

    with patch("agent.extract_spec.AgentConfig", return_value=fake_config), patch(
        "agent.extract_spec.create_mumei_client", return_value=mumei_client
    ), patch("agent.forge.generate_code", return_value=(generated_code, True)) as mock_generate:
        main(args)

    assert json.loads(output_path.read_text(encoding="utf-8")) == spec
    forge_spec_path = tasks_dir / "nl-abs-i64.json"
    assert json.loads(forge_spec_path.read_text(encoding="utf-8")) == spec

    target_path = mumei_repo / "std" / "math" / "abs_i64.mm"
    assert target_path.read_text(encoding="utf-8") == generated_code
    mumei_client.verify.assert_called_once_with(
        str(target_path),
        collect_decidable_metrics=True,
    )
    mock_generate.assert_called_once()
    assert mock_generate.call_args.kwargs["mumei_client"] is mumei_client

    forge_log = json.loads(log_path.read_text(encoding="utf-8"))
    assert forge_log["runs"][0]["task_id"] == "nl-abs-i64"
    assert forge_log["runs"][0]["status"] == "success"


def test_extract_spec_generate_and_forge_uses_raw_forge_spec(tmp_path: Path) -> None:
    spec = {
        "task_id": "nl-abs-i64",
        "target_file": "std/math/abs_i64.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "abs_i64",
                "description": "Absolute value for i64",
                "inputs": [{"name": "x", "type": "i64"}],
                "return_type": "i64",
                "requires": "x > i64::MIN",
                "ensures": "result >= 0",
                "effects": [],
            }
        ],
    }
    normalized_spec = {
        "name": "abs_i64",
        "description": "Absolute value for i64",
        "params": [{"name": "x", "type": "i64"}],
        "return_type": "i64",
        "requires": "x > i64::MIN",
        "ensures": "result >= 0",
    }
    generated_code = "atom abs_i64(x: i64) -> i64 { if x < 0 { -x } else { x } }\n"
    forge_code = "atom abs_i64(x: i64)\n    ensures: result >= 0;\n    body: if x < 0 { -x } else { x };\n"
    output_path = tmp_path / "generated_spec.json"
    generate_output_path = tmp_path / "generated.mm"
    tasks_dir = tmp_path / "forge_tasks"
    mumei_repo = tmp_path / "mumei"
    (mumei_repo / "std" / "math").mkdir(parents=True)
    log_path = tmp_path / "forge_log.json"

    fake_config = MagicMock()
    fake_config.model = "test-model"
    fake_config.max_retries = 2
    fake_config.mumei_bin = "mumei"
    fake_config.create_client.return_value = _mock_client(json.dumps(spec))

    mumei_client = MagicMock()
    mumei_client.verify.return_value = {"success": True, "report": {}, "stdout": "", "stderr": ""}

    args = build_parser().parse_args(
        [
            "--text",
            "絶対値関数。負の入力は正に変換し、結果は常に非負。",
            "--domain",
            "math",
            "--output",
            str(output_path),
            "--generate",
            "--generate-output",
            str(generate_output_path),
            "--forge",
            "--forge-tasks-dir",
            str(tasks_dir),
            "--mumei-repo",
            str(mumei_repo),
            "--forge-log-path",
            str(log_path),
        ]
    )

    with patch("agent.extract_spec.AgentConfig", return_value=fake_config), patch(
        "agent.extract_spec.create_mumei_client", return_value=mumei_client
    ), patch(
        "agent.strategies.spec_refinement.run_refinement_loop",
        return_value=(generated_code, True, normalized_spec),
    ), patch("agent.forge.generate_code", return_value=(forge_code, True)):
        main(args)

    assert json.loads(output_path.read_text(encoding="utf-8")) == normalized_spec
    assert generate_output_path.read_text(encoding="utf-8") == generated_code
    forge_spec_path = tasks_dir / "nl-abs-i64.json"
    assert json.loads(forge_spec_path.read_text(encoding="utf-8")) == spec
    assert (mumei_repo / "std" / "math" / "abs_i64.mm").read_text(encoding="utf-8") == forge_code
    forge_log = json.loads(log_path.read_text(encoding="utf-8"))
    assert forge_log["runs"][0]["status"] == "success"


def test_extract_spec_domain_hint_warns_missing_conditions(
    tmp_path: Path, capsys
) -> None:
    """V1-A-2 follow-up: extract-spec --domain prints domain checklist gaps as
    warnings; the spec payload itself is unchanged."""
    spec = {
        "task_id": "nl-withdraw",
        "target_file": "std/financial/withdraw.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "withdraw",
                "inputs": [
                    {"name": "balance", "type": "i64"},
                    {"name": "amount", "type": "i64"},
                ],
                "return_type": "i64",
                "requires": "amount > 0",
                "ensures": "result == balance - amount",
            }
        ],
    }
    output_path = tmp_path / "extracted.json"

    fake_config = MagicMock()
    fake_config.model = "test-model"
    fake_config.max_retries = 2
    fake_config.mumei_bin = "mumei"
    fake_config.create_client.return_value = _mock_client(json.dumps(spec))

    args = build_parser().parse_args(
        [
            "--text",
            "withdraw moves funds between accounts.",
            "--domain",
            "financial",
            "--output",
            str(output_path),
        ]
    )

    with (
        patch("agent.extract_spec.AgentConfig", return_value=fake_config),
        patch("agent.extract_spec.create_mumei_client", return_value=MagicMock()),
        patch("agent.extract_spec.extract_spec", return_value=spec),
    ):
        main(args)

    captured = capsys.readouterr()
    assert "domain-completeness: financial spec lacks balance conservation" in (
        captured.err
    )
    # The written spec artifact carries no extra keys.
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["task_id"] == "nl-withdraw"
    assert "domain_warnings" not in payload


def test_extract_spec_without_domain_hint_emits_no_domain_warnings(
    tmp_path: Path, capsys
) -> None:
    spec = {"task_id": "nl-add", "mode": "create", "atoms": []}
    output_path = tmp_path / "extracted.json"

    fake_config = MagicMock()
    fake_config.model = "test-model"
    fake_config.max_retries = 2
    fake_config.mumei_bin = "mumei"
    fake_config.create_client.return_value = _mock_client(json.dumps(spec))

    args = build_parser().parse_args(
        [
            "--text",
            "add returns the sum.",
            "--output",
            str(output_path),
        ]
    )

    with (
        patch("agent.extract_spec.AgentConfig", return_value=fake_config),
        patch("agent.extract_spec.create_mumei_client", return_value=MagicMock()),
        patch("agent.extract_spec.extract_spec", return_value=spec),
    ):
        main(args)

    assert "domain-completeness" not in capsys.readouterr().err

"""Tests for source-code to natural-language spec extraction."""
from __future__ import annotations

import json
import typing
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent.code_to_spec import (
    CodeToSpecConverter, CodeToSpecExtractor, Language, _spec_cache_key, _write_spec_cache,
)
from agent.config import AgentConfig


def _make_response(text: str) -> MagicMock:
    message = MagicMock()
    message.content = text
    choice = MagicMock()
    choice.message = message
    response = MagicMock()
    response.choices = [choice]
    return response


def test_detect_language_from_extension() -> None:
    extractor = CodeToSpecExtractor(AgentConfig(api_key="test"))

    assert extractor._detect_language(Path("simple_add.rs"), "") == "rust"
    assert extractor._detect_language(Path("simple_add.c"), "") == "c"
    assert extractor._detect_language(Path("simple_add.py"), "") == "python"
    assert extractor._detect_language(Path("simple_add.go"), "") == "go"
    assert extractor._detect_language(Path("simple_add.ts"), "") == "typescript"


def test_detect_language_from_content() -> None:
    extractor = CodeToSpecExtractor(AgentConfig(api_key="test"))

    assert extractor._detect_language(Path("unknown"), "fn main() {}") == "rust"
    assert extractor._detect_language(Path("unknown"), "#include <stdio.h>\nint main() {}") == "c"
    assert extractor._detect_language(Path("unknown"), "package main\nfunc add() {}") == "go"
    assert extractor._detect_language(Path("unknown"), "def simple_add(a, b):\n    return a + b") == "python"
    assert extractor._detect_language(Path("unknown"), "function simpleAdd(a, b) { return a + b; }") == "javascript"


def test_detect_language_solidity_from_extension_and_content() -> None:
    extractor = CodeToSpecExtractor(AgentConfig(api_key="test"))

    assert extractor._detect_language(Path("Ledger.sol"), "") == "solidity"
    assert extractor._detect_language(
        Path("unknown"),
        "pragma solidity ^0.8.0;\nfunction add(uint256 a) {}",
    ) == "solidity"
    assert extractor._detect_language(
        Path("unknown"),
        "contract Ledger {\n    function add() public {}\n}",
    ) == "solidity"


def test_convert_source_layer_b_solidity_succeeds() -> None:
    converter = CodeToSpecConverter(AgentConfig())
    result = converter.convert_source(
        "function add(uint256 a, uint256 b) public pure returns (uint256) {\n"
        "    return a + b;\n"
        "}\n",
        "solidity",
    )

    assert result.success is True
    assert result.detected_language == "solidity"
    assert result.atoms[0].name == "add"


def test_extract_from_file_with_mock_llm(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.rs"
    source.write_text("pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n", encoding="utf-8")

    forge_spec = {
        "task_id": "code-simple-add",
        "target_file": "std/math/simple_add.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "simple_add",
                "description": "Add two signed integers",
                "inputs": [{"name": "a", "type": "i64"}, {"name": "b", "type": "i64"}],
                "return_type": "i64",
                "requires": "a + b <= i64::MAX && a + b >= i64::MIN",
                "ensures": "result == a + b",
                "effects": [],
            }
        ],
    }
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response(
        "The simple_add function returns the sum of two i64 inputs. "
        "The addition must not overflow, and the result equals a + b. "
        "It has no side effects."
    )
    config = AgentConfig(api_key="test", model="test-model")
    config.create_client = MagicMock(return_value=client)
    extractor = CodeToSpecExtractor(config)

    with patch("agent.spec_extractor.extract_spec", return_value=forge_spec) as mock_extract:
        result = extractor.extract_from_file(source)

    assert result.success is True
    assert result.detected_language == "rust"
    assert "result equals a + b" in result.natural_language_spec
    assert result.forge_task_spec == forge_spec
    client.chat.completions.create.assert_called_once()
    mock_extract.assert_called_once()
    assert mock_extract.call_args.kwargs["domain_hint"] == ""


def test_extract_from_file_uses_spec_cache(tmp_path: Path) -> None:
    """Second run of the same source+model is served from the on-disk cache."""
    source = tmp_path / "simple_add.rs"
    source.write_text("pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n", encoding="utf-8")
    forge_spec = {
        "task_id": "code-simple-add",
        "target_file": "std/math/simple_add.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "simple_add",
                "description": "Add two signed integers",
                "inputs": [{"name": "a", "type": "i64"}, {"name": "b", "type": "i64"}],
                "return_type": "i64",
                "requires": "a + b <= i64::MAX",
                "ensures": "result == a + b",
                "effects": [],
            }
        ],
    }
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response("Adds two integers.")
    cache_dir = tmp_path / "spec-cache"
    config = AgentConfig(
        api_key="test", model="test-model", spec_cache_dir=str(cache_dir)
    )
    config.create_client = MagicMock(return_value=client)

    with patch("agent.spec_extractor.extract_spec", return_value=forge_spec) as mock_extract:
        first = CodeToSpecExtractor(config).extract_from_file(source)
    assert first.success is True
    assert mock_extract.call_count == 1
    assert list(cache_dir.glob("*.json")), "cache entry should be persisted"

    second = CodeToSpecExtractor(config).extract_from_file(source)
    assert second.success is True
    assert second.forge_task_spec == forge_spec
    assert client.chat.completions.create.call_count == 1
    assert any("served from cache" in w for w in second.warnings)


def test_python_converter_emits_distinct_method_atoms() -> None:
    result = CodeToSpecConverter().convert_source(
        "class First:\n    def calculate(self, x): return x + 1\n"
        "class Second:\n    def calculate(self, x): return x + 2\n", "python",
    )

    assert result.success
    assert "trusted atom First_calculate(x: i64) -> i64 {\n    requires: true;\n    ensures: result == x + 1;" in result.mumei_source
    assert "trusted atom Second_calculate(x: i64) -> i64 {\n    requires: true;\n    ensures: result == x + 2;" in result.mumei_source
    assert "trusted atom calculate(" not in result.mumei_source


def test_python_llm_alignment_matches_qualified_methods_without_guessing(tmp_path: Path) -> None:
    source = tmp_path / "methods.py"
    source.write_text(
        "class First:\n    def calculate(self, x): return x + 1\n"
        "class Second:\n    def calculate(self, x): return x + 2\n", encoding="utf-8",
    )
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response("Calculate the result.")
    config = AgentConfig(api_key="sentinel-test-only", spec_cache_dir="")
    llm_atoms = [
        {"name": "calculate", "ensures": "result == 99"},
        {"name": "Second.calculate", "ensures": "result > x"},
    ]
    with patch("agent.spec_extractor.extract_spec", return_value={"atoms": llm_atoms}) as extract:
        result = CodeToSpecExtractor(config, client=client).extract_from_file(source)

    assert result.success
    assert [(a["name"], a["ensures"]) for a in result.forge_task_spec["atoms"]] == [
        ("First_calculate", "result == x + 1"), ("Second_calculate", "result > x"),
    ]
    assert "Dropping spec atom 'calculate' with no matching source function." in result.warnings
    context = extract.call_args.kwargs["extra_context"]
    assert "`First.calculate` → `First_calculate`" in context
    assert "`Second.calculate` → `Second_calculate`" in context


def test_python_chunked_llm_cannot_claim_another_chunks_colliding_method(tmp_path: Path) -> None:
    source = tmp_path / "methods.py"
    source.write_text(
        "class First:\n    def calculate(self, x): return x + 1\n"
        "class Second:\n    def calculate(self, x): return x + 2\n"
        "def calculate(x): return x + 3\n", encoding="utf-8",
    )
    client = MagicMock()

    def describe_chunk(*, messages, **_):
        prompt = messages[-1]["content"]
        if "class First:" in prompt:
            assert "`First.calculate` → `First_calculate`" in prompt
            assert "Second.calculate" not in prompt
            return _make_response("first")
        if "class Second:" in prompt:
            assert "`Second.calculate` → `Second_calculate`" in prompt
            assert "First.calculate" not in prompt
            return _make_response("second")
        return _make_response("module")

    client.chat.completions.create.side_effect = describe_chunk

    def infer_chunk(_client, _model, description, *, extra_context, **_):
        if description == "first":
            assert "`First.calculate` → `First_calculate`" in extra_context
            assert "Second.calculate" not in extra_context
            return {"atoms": [
                {"name": "First_calculate", "ensures": "result > x"},
                {"name": "Second_calculate", "ensures": "result == 99"},
                {"name": "calculate", "ensures": "result == 99"},
            ]}
        if description == "second":
            return {"atoms": [{"name": "Second_calculate", "ensures": "result == x + 2"}]}
        assert description == "module"
        return {"atoms": [{"name": "calculate", "ensures": "result == x + 3"}]}

    config = AgentConfig(api_key="sentinel-test-only", spec_cache_dir="", spec_split_chars=40)
    with patch("agent.spec_extractor.extract_spec", side_effect=infer_chunk):
        result = CodeToSpecExtractor(config, client=client).extract_from_file(source, domain_hint="general")

    assert result.success
    assert [(a["name"], a["ensures"]) for a in result.forge_task_spec["atoms"]] == [
        ("First_calculate", "result > x"), ("Second_calculate", "result == x + 2"),
        ("calculate", "result == x + 3"),
    ]


def test_python_chunked_llm_keeps_method_contract_with_trailing_decorator(tmp_path: Path) -> None:
    source = tmp_path / "methods.py"
    source.write_text(
        "class First:\n    def calculate(self, x): return x + 1\n"
        "@decorate\nclass Second:\n    def calculate(self, x): return x + 2\n",
        encoding="utf-8",
    )
    client = MagicMock()
    client.chat.completions.create.side_effect = lambda *, messages, **_: _make_response(
        "first" if "class First:" in messages[-1]["content"] else "second",
    )

    def infer_chunk(_client, _model, description, *, extra_context, **_):
        if description == "first":
            assert "`First.calculate` → `First_calculate`" in extra_context
            return {"atoms": [{"name": "First_calculate", "ensures": "result > x"}]}
        assert description == "second"
        return {"atoms": [{"name": "Second_calculate", "ensures": "result == x + 2"}]}

    config = AgentConfig(api_key="sentinel-test-only", spec_cache_dir="", spec_split_chars=40)
    with patch("agent.spec_extractor.extract_spec", side_effect=infer_chunk):
        result = CodeToSpecExtractor(config, client=client).extract_from_file(source, domain_hint="general")

    assert result.success
    assert [(a["name"], a["ensures"]) for a in result.forge_task_spec["atoms"]] == [
        ("First_calculate", "result > x"), ("Second_calculate", "result == x + 2"),
    ]


def test_python_spec_cache_replaces_legacy_private_function_name(tmp_path: Path) -> None:
    source = tmp_path / "normalizer.py"
    code = "def _normalize(value: int) -> int:\n    return -value\n"
    source.write_text(code, encoding="utf-8")
    cache_dir = tmp_path / "spec-cache"
    cache_dir.mkdir()
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response(
        "_normalize: requires true; ensures result >= 0."
    )
    config = AgentConfig(api_key="sentinel-test-only", model="test-model", spec_cache_dir=str(cache_dir))
    extractor = CodeToSpecExtractor(config, client=client)
    private_atom = {
        "name": "_normalize",
        "inputs": [{"name": "value", "type": "i64"}],
        "return_type": "i64",
        "requires": "true",
        "ensures": "result >= 0",
    }
    with patch("agent.code_to_spec._SPEC_CACHE_SCHEMA_VERSION", 1):
        legacy_key = _spec_cache_key(code, "python", config.model, "")
    (cache_dir / f"{legacy_key}.json").write_text(
        json.dumps({
            "natural_language_spec": "_normalize: requires true; ensures result >= 0.",
            "forge_task_spec": {"atoms": [{**private_atom, "name": "normalize"}]},
        }),
        encoding="utf-8",
    )

    with patch("agent.spec_extractor.extract_spec", return_value={"atoms": [private_atom]}) as extract:
        fresh = extractor.extract_from_file(source)
        warm = extractor.extract_from_file(source)

    assert fresh.success and warm.success
    assert fresh.forge_task_spec["atoms"] == [private_atom]
    assert warm.forge_task_spec == fresh.forge_task_spec
    extract.assert_called_once()
    assert not any("served from cache" in w for w in fresh.warnings)
    assert any("served from cache" in w for w in warm.warnings)


def test_extract_from_file_uses_context_instead_of_warm_cache(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.rs"
    source.write_text("pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n", encoding="utf-8")
    forge_spec = {
        "task_id": "code-simple-add",
        "target_file": "std/math/simple_add.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "simple_add",
                "description": "Add two signed integers",
                "inputs": [{"name": "a", "type": "i64"}, {"name": "b", "type": "i64"}],
                "return_type": "i64",
                "requires": "a + b <= i64::MAX",
                "ensures": "result == a + b",
                "effects": [],
            }
        ],
    }
    natural_language = "Adds two integers and returns their sum."
    client = MagicMock()
    client.chat.completions.create.side_effect = [
        _make_response(natural_language),
        _make_response(json.dumps(forge_spec)),
        _make_response(natural_language),
        _make_response(json.dumps(forge_spec)),
    ]
    cache_dir = tmp_path / "spec-cache"
    config = AgentConfig(
        api_key="test", model="test-model", spec_cache_dir=str(cache_dir)
    )
    config.create_client = MagicMock(return_value=client)
    extractor = CodeToSpecExtractor(config)

    first = extractor.extract_from_file(source, max_retries=1)
    checker = MagicMock(return_value=([], []))
    context = "# Observed test behavior\nsimple_add(2, 3) == 5"
    contextual = extractor.extract_from_file(
        source,
        max_retries=1,
        spec_checker=checker,
        extra_context=context,
    )
    plain_again = extractor.extract_from_file(source, max_retries=1)

    assert first.success is True
    assert contextual.success is True
    assert checker.call_count == 1
    assert client.chat.completions.create.call_count == 4
    context_prompt = client.chat.completions.create.call_args_list[3].kwargs[
        "messages"
    ][1]["content"]
    assert context_prompt.endswith(context)
    assert plain_again.success is True
    assert any("served from cache" in warning for warning in plain_again.warnings)
    assert client.chat.completions.create.call_count == 4


def test_extract_from_file_spec_checker_bypasses_warm_cache(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.rs"
    source.write_text(
        "pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n",
        encoding="utf-8",
    )
    forge_spec = {
        "task_id": "code-simple-add",
        "target_file": "std/math/simple_add.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "simple_add",
                "description": "Add two signed integers",
                "inputs": [
                    {"name": "a", "type": "i64"},
                    {"name": "b", "type": "i64"},
                ],
                "return_type": "i64",
                "requires": "a + b <= i64::MAX",
                "ensures": "result == a + b",
                "effects": [],
            }
        ],
    }
    client = MagicMock()
    client.chat.completions.create.side_effect = [
        _make_response("Adds two integers."),
        _make_response("Adds two integers."),
    ]
    config = AgentConfig(
        api_key="test",
        model="test-model",
        spec_cache_dir=str(tmp_path / "spec-cache"),
    )
    config.create_client = MagicMock(return_value=client)
    extractor = CodeToSpecExtractor(config)
    checker = MagicMock(return_value=([], []))

    def fake_extract(*_args, **kwargs):
        if kwargs.get("spec_checker") is not None:
            kwargs["spec_checker"](forge_spec)
        return forge_spec

    with patch("agent.spec_extractor.extract_spec", side_effect=fake_extract) as extract:
        first = extractor.extract_from_file(source)
        second = extractor.extract_from_file(source, spec_checker=checker)

    assert first.success is True
    assert second.success is True
    assert extract.call_count == 2
    assert checker.call_count == 1
    assert client.chat.completions.create.call_count == 2
    assert not any("served from cache" in warning for warning in second.warnings)


def test_extract_from_file_cache_key_tracks_content(tmp_path: Path) -> None:
    """Editing the source must miss the cache written for the old content."""
    source = tmp_path / "simple_add.rs"
    source.write_text("pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n", encoding="utf-8")
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response("Adds integers.")
    config = AgentConfig(
        api_key="test", model="test-model", spec_cache_dir=str(tmp_path / "cache")
    )
    config.create_client = MagicMock(return_value=client)

    spec = {"task_id": "t", "target_file": "std/x.mm", "mode": "create", "atoms": []}
    with patch("agent.spec_extractor.extract_spec", return_value=spec):
        CodeToSpecExtractor(config).extract_from_file(source)
        source.write_text(
            "pub fn simple_sub(a: i64, b: i64) -> i64 { a - b }\n", encoding="utf-8"
        )
        CodeToSpecExtractor(config).extract_from_file(source)
    assert client.chat.completions.create.call_count == 2


def test_extract_from_shift_jis_file_with_mock_llm(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.rs"
    source.write_bytes(
        "// 日本語コメント\npub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n".encode("cp932")
    )

    forge_spec = {
        "task_id": "code-simple-add",
        "target_file": "std/math/simple_add.mm",
        "mode": "create",
        "atoms": [],
    }
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response("Add two signed integers.")
    config = AgentConfig(api_key="test", model="test-model")
    config.create_client = MagicMock(return_value=client)
    extractor = CodeToSpecExtractor(config)

    with patch("agent.spec_extractor.extract_spec", return_value=forge_spec):
        result = extractor.extract_from_file(source)

    assert result.success is True
    assert result.detected_language == "rust"
    prompt = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert "日本語コメント" in prompt


def test_detect_language_from_extension_java_cpp() -> None:
    """Layer A languages: Java and C++ are detected from extensions."""
    extractor = CodeToSpecExtractor(AgentConfig(api_key="test"))

    assert extractor._detect_language(Path("Main.java"), "") == "java"
    assert extractor._detect_language(Path("lib.cpp"), "") == "cpp"
    assert extractor._detect_language(Path("lib.cc"), "") == "cpp"
    assert extractor._detect_language(Path("lib.cxx"), "") == "cpp"
    assert extractor._detect_language(Path("header.hpp"), "") == "cpp"
    assert extractor._detect_language(Path("app.js"), "") == "javascript"
    assert extractor._detect_language(Path("app.jsx"), "") == "javascript"


def test_detect_language_from_content_java_cpp() -> None:
    """Layer A languages: Java and C++ are detected from content heuristics."""
    extractor = CodeToSpecExtractor(AgentConfig(api_key="test"))

    assert extractor._detect_language(
        Path("unknown"),
        "public static void main(String[] args) {}",
    ) == "java"
    assert extractor._detect_language(
        Path("unknown"),
        '#include <vector>\nstd::vector<int> v;\nnamespace demo {}',
    ) == "cpp"


def test_extract_from_file_layer_a_java(tmp_path: Path) -> None:
    """Layer A extraction works for Java (no LLM, deterministic fallback)."""
    source = tmp_path / "Main.java"
    source.write_text(
        "public class Main {\n"
        "    public static int add(int a, int b) { return a + b; }\n"
        "}\n",
        encoding="utf-8",
    )
    config = AgentConfig(api_key="")
    extractor = CodeToSpecExtractor(config)

    result = extractor.extract_from_file(source)

    assert result.detected_language == "java"


def test_convert_source_layer_b_unsupported_returns_layer_a_hint() -> None:
    """convert_source for a Layer-A-only language returns a helpful error."""
    converter = CodeToSpecConverter(AgentConfig())
    result = converter.convert_source("class Main {}", "java")

    assert result.success is False
    assert "spec extraction (Layer A)" in result.errors[0]
    assert "Z3 strict verification (Layer B)" in result.errors[0]
    assert result.detected_language == "java"


def test_convert_source_layer_b_supported_succeeds() -> None:
    """convert_source for a Layer B language succeeds."""
    converter = CodeToSpecConverter(AgentConfig())
    result = converter.convert_source(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        "python",
    )

    assert result.success is True
    assert result.detected_language == "python"


def test_extension_map_matches_language_type() -> None:
    """EXTENSION_MAP values are a subset of the Language literal."""
    allowed = set(typing.get_args(Language))
    ext_languages = set(CodeToSpecExtractor.EXTENSION_MAP.values())
    assert ext_languages <= allowed, f"EXTENSION_MAP has languages not in Language type: {ext_languages - allowed}"


def test_align_llm_spec_maps_safe_prefix_and_drops_hallucinated_atoms() -> None:
    """Issue 3: hallucinated safe_* atoms and generate_* atoms are reconciled."""
    from agent.code_to_spec import _align_llm_spec_with_source

    code = """
function toBeforeSwapDelta(int128 a, int128 b) pure returns (BeforeSwapDelta) {
    return BeforeSwapDelta.wrap(0);
}
function getSpecifiedDelta(BeforeSwapDelta d) internal pure returns (int128) {
    return 0;
}
function getUnspecifiedDelta(BeforeSwapDelta d) internal pure returns (int128) {
    return 0;
}
"""
    deterministic = CodeToSpecConverter(AgentConfig()).convert_source(code, "solidity")
    llm_spec = {
        "task_id": "x",
        "target_file": "std/x.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "safe_swapping_delta",
                "description": "d",
                "inputs": [{"name": "a", "type": "i64"}, {"name": "b", "type": "i64"}],
                "return_type": "i64",
                "requires": "true",
                "ensures": "true",
                "effects": [],
            },
            {
                "name": "generate_pool_key",
                "description": "d",
                "inputs": [],
                "return_type": "i64",
                "requires": "true",
                "ensures": "true",
                "effects": [],
            },
        ],
    }
    warnings: list[str] = []
    aligned = _align_llm_spec_with_source(
        llm_spec, deterministic.atoms, Path("x.sol"), warnings
    )
    names = [atom["name"] for atom in aligned["atoms"]]
    assert "toBeforeSwapDelta" in names
    assert "getSpecifiedDelta" in names
    assert "getUnspecifiedDelta" in names
    assert "safe_swapping_delta" not in names
    assert "generate_pool_key" not in names
    assert any("generate_pool_key" in w for w in warnings)


def test_extract_from_file_skips_llm_for_struct_only_solidity(
    tmp_path: Path,
) -> None:
    """Struct-only .sol files should not trigger expensive LLM extraction."""
    source = tmp_path / "PoolOperation.sol"
    source.write_text(
        "pragma solidity >=0.6.2;\n"
        "\n"
        "struct PoolOperation {\n"
        "    int128 amount0;\n"
        "    int128 amount1;\n"
        "}\n",
        encoding="utf-8",
    )
    config = AgentConfig(api_key="test")
    extractor = CodeToSpecExtractor(config)

    result = extractor.extract_from_file(source, language="solidity")

    assert result.success is True
    assert result.forge_task_spec is not None
    assert result.forge_task_spec.get("atoms") == []
    assert any("no inferable functions" in w for w in result.warnings)


def test_align_llm_spec_maps_safe_constant_time_compare() -> None:
    """Issue 3: safe_constant_time_compare should map to ConstantTimeCompare."""
    from agent.code_to_spec import _align_llm_spec_with_source

    code = """
func ConstantTimeCompare(x, y []byte) int { return 0 }
"""
    deterministic = CodeToSpecConverter(AgentConfig()).convert_source(code, "go")
    llm_spec = {
        "task_id": "x",
        "target_file": "std/x.mm",
        "mode": "create",
        "atoms": [
            {
                "name": "safe_constant_time_compare",
                "description": "d",
                "inputs": [
                    {"name": "x", "type": "i64"},
                    {"name": "y", "type": "i64"},
                ],
                "return_type": "i64",
                "requires": "true",
                "ensures": "true",
                "effects": [],
            }
        ],
    }
    aligned = _align_llm_spec_with_source(llm_spec, deterministic.atoms, Path("x.go"), [])
    assert [atom["name"] for atom in aligned["atoms"]] == ["ConstantTimeCompare"]


def test_split_code_chunks_groups_functions() -> None:
    from agent.code_to_spec import _split_code_chunks

    code = (
        "package p\nimport \"fmt\"\n\n"
        "func a() { fmt.Println(1) }\n\n"
        "func b() { fmt.Println(2) }\n\n"
        "func c() { fmt.Println(3) }\n"
    )
    chunks = _split_code_chunks(code, "go", max_chars=60)
    assert len(chunks) >= 2
    assert all("package p" in c for c in chunks)
    assert "".join(chunks).count("func") == 3


def test_split_code_chunks_single_function_no_split() -> None:
    from agent.code_to_spec import _split_code_chunks

    code = "package p\nfunc a() {}\n"
    assert _split_code_chunks(code, "go", max_chars=10) == []


def test_merge_forge_task_specs_dedupes_atoms() -> None:
    from agent.code_to_spec import _merge_forge_task_specs

    a = {"task_id": "t", "atoms": [{"name": "f1", "requires": "true"}]}
    b = {"task_id": "t", "atoms": [{"name": "f1"}, {"name": "f2"}]}
    merged = _merge_forge_task_specs([a, b])
    assert [atom["name"] for atom in merged["atoms"]] == ["f1", "f2"]


def test_llm_profile_applies_preset(monkeypatch) -> None:
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_MAX_TOKENS", raising=False)
    monkeypatch.setenv("MUMEI_LLM_PROFILE", "local-large")
    from agent.config import AgentConfig

    config = AgentConfig()
    assert config.model == "qwen2.5-coder:7b"
    assert config.llm_max_tokens == 4096


def test_llm_profile_env_override_wins(monkeypatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "explicit-model")
    monkeypatch.setenv("MUMEI_LLM_PROFILE", "local-large")
    from agent.config import AgentConfig

    assert AgentConfig().model == "explicit-model"


def test_llm_profile_unknown_rejected(monkeypatch) -> None:
    import pytest

    monkeypatch.setenv("MUMEI_LLM_PROFILE", "bogus")
    from agent.config import AgentConfig

    with pytest.raises(ValueError, match="MUMEI_LLM_PROFILE"):
        AgentConfig()


def test_spec_cache_key_includes_pinned_temperature_only() -> None:
    code, lang, model = "fn f() {}", "rust", "m"
    unpinned = _spec_cache_key(code, lang, model, "")
    assert _spec_cache_key(code, lang, model, "", None) == unpinned
    zero = _spec_cache_key(code, lang, model, "", 0.0)
    assert zero != unpinned
    assert zero != _spec_cache_key(code, lang, model, "", 0.7)
    assert zero == _spec_cache_key(code, lang, model, "", 0.0)


def test_extract_from_file_cache_misses_when_temperature_changes(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.rs"
    source.write_text("pub fn simple_add(a: i64, b: i64) -> i64 { a + b }\n", encoding="utf-8")
    atom = {"name": "simple_add", "inputs": [{"name": "a", "type": "i64"}, {"name": "b", "type": "i64"}],
            "return_type": "i64", "requires": "true", "ensures": "result == a + b"}
    client = MagicMock()
    client.chat.completions.create.return_value = _make_response("simple_add: ensures result == a + b.")

    def extractor(temperature):
        config = AgentConfig(api_key="sentinel-test-only", model="test-model",
                             spec_cache_dir=str(tmp_path / "cache"))
        config.llm_temperature = temperature
        return CodeToSpecExtractor(config, client=client)

    with patch("agent.spec_extractor.extract_spec", return_value={"atoms": [atom]}) as extract:
        default_run = extractor(None).extract_from_file(source)
        pinned_run = extractor(0.0).extract_from_file(source)
        pinned_again = extractor(0.0).extract_from_file(source)

    assert default_run.success and pinned_run.success and pinned_again.success
    assert extract.call_count == 2
    assert not any("served from cache" in w for w in pinned_run.warnings)
    assert any("served from cache" in w for w in pinned_again.warnings)


class FakeProviderError(Exception):
    def __init__(self, status_code: int):
        super().__init__("provider rejected request")
        self.status_code = status_code


def test_extract_from_file_provider_403_fails_closed(tmp_path: Path, capsys) -> None:
    source = tmp_path / "simple_add.py"
    source.write_text("def simple_add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    client = MagicMock()
    client.chat.completions.create.side_effect = FakeProviderError(403)
    cache_dir = tmp_path / "spec-cache"
    config = AgentConfig(api_key="sentinel-test-only", model="test-model", spec_cache_dir=str(cache_dir))
    extractor = CodeToSpecExtractor(config, client=client)

    result = extractor.extract_from_file(source)

    assert result.success is False
    assert result.forge_task_spec is None
    assert result.errors == ["LLM provider error (status 403); requested LLM extraction did not run"]
    assert "used deterministic code parser" not in " ".join(result.warnings)
    captured = capsys.readouterr()
    assert "sentinel-test-only" not in json.dumps(result.__dict__)
    assert "sentinel-test-only" not in captured.out
    assert "sentinel-test-only" not in captured.err
    assert not cache_dir.exists() or not list(cache_dir.iterdir())


def test_extract_from_file_provider_error_statuses_fail_closed(tmp_path: Path) -> None:
    for status in (401, 403, 429, 500, 503):
        source = tmp_path / f"simple_add_{status}.py"
        source.write_text("def simple_add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        client = MagicMock()
        client.chat.completions.create.side_effect = FakeProviderError(status)
        result = CodeToSpecExtractor(
            AgentConfig(api_key="sentinel-test-only"), client=client
        ).extract_from_file(source)
        assert result.success is False
        assert f"status {status}" in result.errors[0]


def test_extract_from_file_without_llm_key_keeps_deterministic_mode(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.py"
    source.write_text("def simple_add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    result = CodeToSpecExtractor(AgentConfig(api_key=None)).extract_from_file(source)

    assert result.success is True
    assert result.forge_task_spec is not None
    assert any("LLM extraction skipped" in warning for warning in result.warnings)


def test_no_key_does_not_consume_llm_cache_when_deterministic_extraction_is_unavailable(
    tmp_path: Path,
) -> None:
    source = tmp_path / "lib.c"
    code = "int identity(int x) { return x; }"
    source.write_text(code, encoding="utf-8")
    config = AgentConfig(api_key="", spec_cache_dir=str(tmp_path))
    cache_key = _spec_cache_key(code, "c", config.model, "", config.llm_temperature)
    cached_spec = {"atoms": [{"name": "identity"}]}
    _write_spec_cache(config.spec_cache_dir, cache_key, "Returns the input", cached_spec)

    offline = CodeToSpecExtractor(config).extract_from_file(source)
    assert not offline.success
    assert offline.forge_task_spec is None
    assert "Deterministic extraction unavailable" in offline.errors[0]

    config.api_key = "sentinel-test-only"
    client = MagicMock()
    online = CodeToSpecExtractor(config, client=client).extract_from_file(source)
    assert online.success
    assert online.forge_task_spec == cached_spec
    client.chat.completions.create.assert_not_called()


def test_extract_from_file_non_provider_llm_failure_still_uses_deterministic_fallback(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.py"
    source.write_text("def simple_add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    client = MagicMock()
    client.chat.completions.create.side_effect = RuntimeError("malformed local transport")

    result = CodeToSpecExtractor(
        AgentConfig(api_key="sentinel-test-only"), client=client
    ).extract_from_file(source)

    assert result.success is True
    assert result.forge_task_spec is not None
    assert any("used deterministic code parser" in warning for warning in result.warnings)


def test_split_extraction_provider_error_does_not_become_partial_success(tmp_path: Path) -> None:
    source = tmp_path / "split.py"
    source.write_text(
        "def first(a: int) -> int:\n    return a + 1\n\n"
        "def second(b: int) -> int:\n    return b + 2\n",
        encoding="utf-8",
    )
    client = MagicMock()
    client.chat.completions.create.side_effect = FakeProviderError(403)
    config = AgentConfig(api_key="sentinel-test-only", spec_split_chars=40)

    result = CodeToSpecExtractor(config, client=client).extract_from_file(source)

    assert result.success is False
    assert result.errors == ["LLM provider error (status 403); requested LLM extraction did not run"]


def test_spec_cache_schema_invalidates_pre_fail_closed_entries() -> None:
    import agent.code_to_spec as code_to_spec

    assert code_to_spec._SPEC_CACHE_SCHEMA_VERSION >= 4


def test_spec_cache_key_changes_from_v3_to_v4() -> None:
    import agent.code_to_spec as code_to_spec

    with patch("agent.code_to_spec._SPEC_CACHE_SCHEMA_VERSION", 3):
        v3_key = code_to_spec._spec_cache_key("def f(x): return x", "python", "m", "")
    v4_key = code_to_spec._spec_cache_key("def f(x): return x", "python", "m", "")
    assert v4_key != v3_key


def test_stale_schema_cache_entry_is_not_reused(tmp_path: Path) -> None:
    source = tmp_path / "simple_add.py"
    source.write_text("def simple_add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    import agent.code_to_spec as code_to_spec

    # Construct the version-2 key directly: stale entries must not satisfy a
    # version-3 lookup even though their payload shape is otherwise valid.
    import hashlib

    digest = hashlib.sha256()
    for part in ("2", "test-model", "python", "", source.read_text()):
        digest.update(str(part).encode())
        digest.update(b"\x00")
    old_key = digest.hexdigest()
    (cache_dir / f"{old_key}.json").write_text(json.dumps({
        "natural_language_spec": "partial stale spec",
        "forge_task_spec": {"atoms": []},
    }))
    client = MagicMock()
    client.chat.completions.create.side_effect = FakeProviderError(403)
    config = AgentConfig(api_key="sentinel-test-only", model="test-model", spec_cache_dir=str(cache_dir))

    result = CodeToSpecExtractor(config, client=client).extract_from_file(source)

    assert result.success is False
    assert result.natural_language_spec != "partial stale spec"
    assert result.errors[0].startswith("LLM provider error (status 403)")

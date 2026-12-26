import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import extract_spec
from agent.target_signature import (
    MAX_SIGNATURE_FILE_BYTES,
    check_target_signature,
    extract_mm_atom_signatures,
    parse_target_signature,
)


_TARGET = "identity(value: i64) -> i64"
_MATCH = f"atom {_TARGET}\n    ensures: result == value;\n    body: value;"
_WRONG = "atom identity(x: bool, y: bool) -> bool\n    ensures: result == x;\n    body: x;"
_SPEC = {
    "task_id": "identity",
    "target_file": "std/identity.mm",
    "mode": "create",
    "atoms": [{
        "name": "inferred_identity",
        "inputs": [{"name": "x", "type": "bool"}],
        "return_type": "bool",
        "ensures": "result == x",
    }],
}


@pytest.fixture
def generation(tmp_path, monkeypatch):
    llm = Mock()
    completion = llm.chat.completions.create
    verifier = Mock()
    verifier.check.return_value = {"success": True, "stdout": "", "stderr": ""}
    verifier.verify.side_effect = lambda path, **kw: {
        "success": True, "stdout": "", "stderr": "", "report": {},
    }
    monkeypatch.setattr(
        extract_spec, "AgentConfig",
        lambda: SimpleNamespace(
            model="offline", max_retries=1, mumei_bin="unused", api_key="test-only",
            create_client=lambda: llm,
        ),
    )
    monkeypatch.setattr(extract_spec, "create_mumei_client", lambda _: verifier)
    monkeypatch.setattr(extract_spec, "extract_spec", lambda *args, **kw: _SPEC)
    monkeypatch.setenv("ENABLE_DENSE_PROPERTIES", "false")

    spec_out = tmp_path / "spec.json"
    code_out = tmp_path / "generated.mm"

    def run(replies, *signature_options, source_options=("--text", "Return the input.")):
        completion.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])
            for reply in replies
        ]
        args = extract_spec.build_parser().parse_args([
            *source_options, "--output", str(spec_out), "--generate",
            "--generate-output", str(code_out), *signature_options,
        ])
        extract_spec.main(args)

    return SimpleNamespace(
        run=run, completion=completion, verifier=verifier, spec_out=spec_out, code_out=code_out,
    )


def _prompt(call):
    return call.kwargs["messages"][-1]["content"]


def test_generate_matches_target_on_first_try(generation):
    generation.run([_MATCH], "--target-signature", f"atom {_TARGET}")

    assert generation.code_out.read_text(encoding="utf-8") == _MATCH
    assert f"Required target atom signature\n`atom {_TARGET}`" in _prompt(generation.completion.call_args)
    generation.completion.assert_called_once()
    generation.verifier.verify.assert_called_once()


def test_generate_repairs_mismatch_from_code_file(generation, tmp_path, monkeypatch):
    source = tmp_path / "identity.py"
    source.write_text("def identity(x): return x\n", encoding="utf-8")
    signature_file = tmp_path / "signature.txt"
    signature_file.write_text("identity(\n value : i64\n ) -> i64\n", encoding="utf-8")
    helper = "\n\natom zero() -> i64\n    ensures: result == 0;\n    body: 0;"
    spec = {**_SPEC, "atoms": [*_SPEC["atoms"], {"name": "zero", "return_type": "i64"}]}
    extractor = Mock()
    extractor.extract_from_file.return_value = SimpleNamespace(
        detected_language="python", forge_task_spec=spec, warnings=[], success=True,
        natural_language_spec="Return the input.",
    )
    monkeypatch.setattr("agent.code_to_spec.CodeToSpecExtractor", lambda _: extractor)

    generation.run(
        [_WRONG + helper, _MATCH + helper],
        "--target-signature-file", str(signature_file),
        source_options=("--code-file", str(source)),
    )

    assert generation.code_out.read_text(encoding="utf-8") == _MATCH + helper
    first_prompt, retry_prompt = map(_prompt, generation.completion.call_args_list)
    assert f"atom {_TARGET}" in first_prompt and f"atom {_TARGET}" in retry_prompt
    assert '"error": "signature_mismatch"' in retry_prompt
    assert '"param_count": {"expected": 1, "found": 2}' in retry_prompt
    generation.verifier.verify.assert_called_once()
    generation.verifier.check.assert_not_called()


@pytest.mark.parametrize("reply", [_WRONG, ""], ids=["wrong-signature", "empty-generation"])
def test_generate_fails_closed_after_signature_retries(generation, capsys, reply):
    with pytest.raises(SystemExit) as exc:
        generation.run([reply, reply], "--target-signature", _TARGET)

    assert exc.value.code == 1
    report = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert report == {
        "error": "signature_mismatch",
        "expected": {"name": "identity", "params": [["value", "i64"]], "return_type": "i64"},
        "found": [
            {"name": "identity", "params": [["x", "bool"], ["y", "bool"]], "return_type": "bool"},
        ] if reply else [],
        "diffs": {
            "param_count": {"expected": 1, "found": 2},
            "param_names": {"expected": ["value"], "found": ["x", "y"]},
            "param_types": {"expected": ["i64"], "found": ["bool", "bool"]},
            "return_type": {"expected": "i64", "found": "bool"},
        } if reply else {"name": {"expected": "identity", "found": []}},
    }
    assert generation.completion.call_count == 2
    generation.verifier.verify.assert_not_called()
    generation.verifier.check.assert_not_called()
    assert not generation.code_out.exists()
    assert not generation.spec_out.exists()


def test_generate_rechecks_signature_after_parse_repair(generation, capsys):
    generation.verifier.check.return_value = {"success": False, "stdout": "", "stderr": "syntax error"}
    with pytest.raises(SystemExit) as exc:
        generation.run([_MATCH, _WRONG], "--target-signature", _TARGET)

    assert exc.value.code == 1
    assert f"atom {_TARGET}" in _prompt(generation.completion.call_args)
    assert '"error": "signature_mismatch"' in capsys.readouterr().err
    generation.verifier.verify.assert_not_called()
    assert not generation.code_out.exists()


def test_signature_mismatch_with_zero_retries_keeps_existing_outputs(generation, capsys, monkeypatch):
    sentinel = "test-secret-sentinel-should-not-reach-model"
    monkeypatch.setenv("LLM_API_KEY", sentinel)
    generation.code_out.write_text("existing code", encoding="utf-8")
    generation.spec_out.write_text("existing spec", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        generation.run([_WRONG], "--target-signature", _TARGET, "--max-generation-retries", "0")

    stderr = capsys.readouterr().err
    assert exc.value.code == 1
    assert json.loads(stderr.strip().splitlines()[-1])["error"] == "signature_mismatch"
    generation.completion.assert_called_once()
    assert sentinel not in _prompt(generation.completion.call_args) + stderr
    generation.verifier.verify.assert_not_called()
    assert generation.code_out.read_text(encoding="utf-8") == "existing code"
    assert generation.spec_out.read_text(encoding="utf-8") == "existing spec"


def test_generate_without_target_preserves_existing_behavior(generation):
    unanchored = _WRONG.replace("atom identity", "atom inferred_identity")
    generation.run([unanchored])

    assert generation.code_out.read_text(encoding="utf-8") == unanchored
    assert "Required target atom signature" not in _prompt(generation.completion.call_args)
    generation.verifier.verify.assert_called_once()


@pytest.mark.parametrize(
    "raw",
    ["", "foo", "foo -> i64", "foo()", "bad-name() -> i64", "foo(: i64) -> i64",
     "foo(a:) -> i64", "foo(a: i64, a: i64) -> i64", "foo() -> i64 extra", "foo() -> [i64"],
)
def test_rejects_malformed_signature_before_config(monkeypatch, tmp_path, capsys, raw):
    config = Mock()
    monkeypatch.setattr(extract_spec, "AgentConfig", config)
    args = extract_spec.build_parser().parse_args([
        "--text", "Requirements", "--output", str(tmp_path / "spec.json"),
        "--generate", "--generate-output", str(tmp_path / "generated.mm"), "--target-signature", raw,
    ])

    with pytest.raises(SystemExit) as exc:
        extract_spec.main(args)

    assert exc.value.code == 1
    assert "invalid target signature" in capsys.readouterr().err
    config.assert_not_called()


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--target-signature", _TARGET], "require --generate"),
        (["--target-signature-file", "missing.txt"], "require --generate"),
        (["--generate", "--generate-output", "code.mm", "--target-signature-file", "missing.txt"],
         "cannot read target signature file"),
        (["--generate", "--generate-output", "code.mm", "--target-signature", _TARGET,
          "--target-signature-file", "missing.txt"], "not allowed with argument"),
    ],
)
def test_rejects_invalid_target_options(monkeypatch, tmp_path, capsys, flags, message):
    monkeypatch.chdir(tmp_path)
    config = Mock()
    monkeypatch.setattr(extract_spec, "AgentConfig", config)
    with pytest.raises(SystemExit) as exc:
        args = extract_spec.build_parser().parse_args(["--text", "Requirements", "--output", "spec.json", *flags])
        extract_spec.main(args)
    assert exc.value.code == (2 if "not allowed" in message else 1)
    assert message in capsys.readouterr().err
    config.assert_not_called()
    assert not Path("code.mm").exists()


@pytest.mark.parametrize("kind", ["oversized", "directory", "invalid-utf8", "fifo"])
def test_rejects_unsafe_signature_files_before_config(monkeypatch, tmp_path, capsys, kind):
    path = tmp_path / "test-signature-path-sentinel"
    if kind == "oversized":
        path.write_bytes(b" " * MAX_SIGNATURE_FILE_BYTES + b"x")
    elif kind == "directory":
        path.mkdir()
    elif kind == "invalid-utf8":
        path.write_bytes(b"test-secret-file-content-sentinel\xff")
    else:
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO requires mkfifo")
        os.mkfifo(path)
    config = Mock()
    monkeypatch.setattr(extract_spec, "AgentConfig", config)
    args = extract_spec.build_parser().parse_args([
        "--text", "Requirements", "--output", str(tmp_path / "spec.json"),
        "--generate", "--generate-output", str(tmp_path / "code.mm"),
        "--target-signature-file", str(path),
    ])

    with pytest.raises(SystemExit) as exc:
        extract_spec.main(args)

    assert exc.value.code == 1
    stderr = capsys.readouterr().err
    assert "cannot read target signature file" in stderr
    assert path.name not in stderr and "test-secret-file-content-sentinel" not in stderr
    config.assert_not_called()


@pytest.mark.parametrize(
    ("header", "source"),
    [
        ("増加(値: i64) -> i64", "atom 増加(値: i64) -> i64 body: 値;"),
        ("atom() -> i64", "atom atom() -> i64 body: 0;"),
        ("identity(x: NonZero) -> NonZero", "type NonZero = i64 where v != 0;\n"
         "atom identity(x: NonZero) -> NonZero body: x;"),
        ("apply(f: atom_ref(i64) -> i64 with [Network, Crypto]) -> i64",
         "atom apply(f: atom_ref( i64 )-> i64 with [Network,Crypto]) -> i64 body: 0;"),
    ],
)
def test_checks_valid_mumei_type_and_identifier_spellings(header, source):
    assert check_target_signature(source, parse_target_signature(header)).matches


def test_extracts_only_real_top_level_headers():
    source = """
// atom bogus() -> bool
/* atom bogus() -> bool */
trusted async atom
    main(
        pair: Pair < [i64], bool >, // parameter comment
    ) -> [ i64 ]
    body: { "atom bogus() -> bool"; pair };
atom empty() -> i64
    body: 0;
"""
    signatures = extract_mm_atom_signatures(source)

    assert signatures == [
        parse_target_signature("main(pair: Pair<[i64], bool>) -> [i64]"),
        parse_target_signature("atom empty() -> i64"),
    ]
    assert check_target_signature(source, signatures[0]).matches
    assert check_target_signature(source, parse_target_signature("bogus() -> bool")).diffs == {
        "name": {"expected": "bogus", "found": ["main", "empty"]},
    }
    assert check_target_signature(source + "\natom main() body: 0;", signatures[0]).diffs == {
        "atom_count": {"expected": 1, "found": 2},
    }


def test_does_not_find_atoms_in_escaped_or_unterminated_string():
    source = 'atom first() -> Str body: "escaped \\" quote";\n'
    source += 'atom second() -> Str body: "unterminated\natom hidden() -> i64'
    assert [signature.name for signature in extract_mm_atom_signatures(source)] == ["first", "second"]

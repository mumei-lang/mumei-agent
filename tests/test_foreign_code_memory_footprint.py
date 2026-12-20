from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from agent import tree_sitter_extract
from agent.strategies.foreign_code_strategy import (
    ForeignCodeExtractor,
    ForeignCodeSpec,
    export_memory_footprints,
    summarize_memory_footprint,
)


# The producer's schema from PR #2099 is checked in as a test-only snapshot
# so the normal unit lane does not need a second checkout or network access.
SCHEMA = Path(__file__).parent / "fixtures" / "extern-memory-footprint-v1.schema.json"
UNKNOWN = {
    "access": "unknown",
    "count": {"kind": "unknown"},
    "nullability": "unknown",
    "overlap": "unknown",
    "partial_write": {"kind": "unknown"},
}
CONSERVATIVE = {
    "access": "unknown",
    "conservative": True,
    "is_noop": False,
    "may_read": True,
    "may_write": True,
    "may_retain": True,
    "may_alias": True,
}


@pytest.fixture
def schema():
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def extract_one(source, language="python"):
    spec, = ForeignCodeExtractor().extract(source, language)
    return spec


def footprint_by_name(spec):
    return {row["name"]: row for row in spec.memory_footprint["parameters"]}


@pytest.mark.parametrize("fallback", [False, True], ids=["normal", "regex-fallback"])
@pytest.mark.parametrize(
    ("language", "source", "known", "unknown"),
    [
        (
            "rust",
            "fn buffers(src: &[u8], dst: &mut [u8], text: &str, p: *const u8, q: *mut u8, "
            "cell: &[Cell<u8>], opaque: &Handle, kept: &'static [u8], n: usize) {}",
            {"src": "read", "dst": "update", "text": "read"},
            ["p", "q", "cell", "opaque", "kept"],
        ),
        (
            "go",
            "package buffers\nfunc buffers(src, β []byte, generic []Item, p *Item, alias CustomBuffer, n int) {}",
            {},
            ["src", "β", "generic", "p", "alias"],
        ),
        (
            "typescript",
            "export function buffers(src: ReadonlyArray<number>, β: Uint8Array, raw: Buffer, "
            "list: Array<number>, opaque: View, mixed: ReadonlyArray<number> | Array<number>, n: number) {}",
            {},
            ["src", "β", "raw", "list", "opaque", "mixed"],
        ),
        (
            "python",
            "def buffers(src: 'bytes', dst: bytearray, view: memoryview, any_: Any, "
            "opaque: View, untyped, n: int):\n    return None",
            {},
            ["src", "dst", "view", "any_", "opaque", "untyped"],
        ),
    ],
)
def test_signature_footprints(schema, monkeypatch, language, source, known, unknown, fallback):
    if fallback:
        monkeypatch.setattr(tree_sitter_extract, "extract_functions", lambda *args: None)
    spec = extract_one(source, language)
    rows = footprint_by_name(spec)
    assert set(rows) == set(known) | set(unknown)
    assert spec.memory_footprint["return_borrow"] == {"kind": "unknown"}
    summary = summarize_memory_footprint(spec)
    assert set(summary["known"]) == set(known)
    assert set(summary["unknown"]) == set(unknown)
    for name, access in known.items():
        assert rows[name]["access"] == access
        assert summary["known"][name]["access"] == access
        assert summary["known"][name]["conservative"] is False
        assert summary["known"][name]["is_noop"] is False
        if access == "read":
            assert rows[name]["partial_write"] == {"kind": "none"}
            assert summary["known"][name]["may_write"] is False
    for name in unknown:
        assert rows[name] == {"name": name, **UNKNOWN}
        assert summary["unknown"][name] == CONSERVATIVE
    if language == "rust":
        assert rows["dst"]["overlap"] == "disjoint"
        assert rows["dst"]["nullability"] == "non_null"
        assert summary["known"]["dst"]["may_read"] is True
        assert summary["known"]["dst"]["may_write"] is True
        assert summary["known"]["dst"]["may_alias"] is False
    schema.validate(export_memory_footprints([spec]))


@pytest.mark.parametrize("fallback", [False, True], ids=["normal", "regex-fallback"])
@pytest.mark.parametrize(
    ("language", "source", "first"),
    [
        ("go", "package p\nfunc f(ch <-chan byte, buf []byte) {}", "ch"),
        ("typescript", "function f(flag = 1 < 2, buf: Uint8Array) {}", "flag"),
        ("typescript", "function f(pair: Pair<X, Y> = [1, 2], buf: Uint8Array) {}", "pair"),
        ("typescript", 'function f(label = "a,<", buf: Uint8Array) {}', "label"),
    ],
)
def test_parameter_splitting_preserves_trailing_buffer(schema, monkeypatch, language, source, first, fallback):
    if fallback:
        monkeypatch.setattr(tree_sitter_extract, "extract_functions", lambda *args: None)
    spec = extract_one(source, language)
    assert list(spec.params) == [first, "buf"]
    assert list(footprint_by_name(spec)) == [first, "buf"]
    assert summarize_memory_footprint(spec)["unknown"]["buf"] == CONSERVATIVE
    schema.validate(export_memory_footprints([spec]))


def test_rust_borrow_in_result_does_not_assume_no_retention(schema):
    spec = extract_one("fn first(src: &[u8]) -> &[u8] { src }", "rust")
    assert summarize_memory_footprint(spec)["unknown"]["src"] == CONSERVATIVE
    schema.validate(export_memory_footprints([spec]))


@pytest.mark.parametrize(
    ("language", "source", "names"),
    [
        ("go", "package p\nfunc f(_ []byte, ch chan<- int, arg0 *int, _ *int) {}", ["arg0_", "ch", "arg0", "arg3"]),
        ("rust", "fn f(_: *const u8, _: *mut u8, arg0: *const u8) {}", ["arg0_", "arg1", "arg0"]),
        ("rust", "struct F; impl F { fn consume(self) {} }", ["self"]),
        ("typescript", "function f({buf}: {buf: Uint8Array}, arg0: Uint8Array) {}", ["arg0_", "arg0"]),
        ("typescript", "class F { constructor(readonly buf: Uint8Array) {} }", ["buf"]),
        (
            "python",
            "def f(p: memoryview, *buffers: bytes, **options: Any):\n    pass",
            ["p", "buffers", "options"],
        ),
    ],
)
def test_nonstandard_parameters_still_have_footprints(schema, language, source, names):
    spec = extract_one(source, language)
    rows = footprint_by_name(spec)
    assert list(rows) == names
    assert all(rows[name] == {"name": name, **UNKNOWN} for name in names)
    assert summarize_memory_footprint(spec)["unknown"] == dict.fromkeys(names, CONSERVATIVE)
    if language == "python":
        assert set(spec.params) == {"p"}
    schema.validate(export_memory_footprints([spec]))


def test_annotations_preserve_case_and_accept_surrounding_whitespace(schema):
    spec = extract_one('''
def view(buf: memoryview):
    """@footprint BUF: write
    @footprint\tbuf :\t retain
    @return-borrow : borrows_param source_param=BUF
    """
    return buf
''')
    assert footprint_by_name(spec) == {"buf": {"name": "buf", **UNKNOWN, "access": "retain"}}
    assert spec.memory_footprint["return_borrow"] == {"kind": "unknown"}
    schema.validate(export_memory_footprints([spec]))


@pytest.mark.parametrize(
    ("language", "source"),
    [
        ("python", '''
def view(buf: Any):
    """@footprint buf: read count=fixed:8 unit=bytes nullability=non_null overlap=disjoint
    @return-borrow borrows_param source_param=buf lifetime="during the call"
    """
    return buf
'''),
        ("rust", '''
/// @footprint buf: read count=fixed:8 unit=bytes nullability=non_null overlap=disjoint
/// @return-borrow borrows_param source_param=buf lifetime="during the call"
#[inline]
fn view(buf: *const u8) -> *const u8 { buf }
'''),
        ("go", '''
package sample
// @footprint buf: read count=fixed:8 unit=bytes nullability=non_null overlap=disjoint
// @return-borrow borrows_param source_param=buf lifetime="during the call"
func view(buf []byte) []byte { return buf }
'''),
        ("typescript", '''
/**
 * @footprint buf: read count=fixed:8 unit=bytes nullability=non_null overlap=disjoint
 * @return-borrow borrows_param source_param=buf lifetime="during the call"
 */
export const view = (buf: Uint8Array) => buf;
'''),
    ],
)
@pytest.mark.parametrize("fallback", [False, True], ids=["normal", "regex-fallback"])
def test_doc_annotation_in_all_frontends(schema, monkeypatch, language, source, fallback):
    if fallback:
        monkeypatch.setattr(tree_sitter_extract, "extract_functions", lambda *args: None)
    spec = extract_one(source, language)
    assert footprint_by_name(spec)["buf"] == {
        "name": "buf",
        "access": "read",
        "count": {"kind": "fixed", "value": 8, "unit": "bytes"},
        "nullability": "non_null",
        "overlap": "disjoint",
        "partial_write": {"kind": "none"},
    }
    assert spec.memory_footprint["return_borrow"] == {
        "kind": "borrows_param", "source_param": "buf", "lifetime": "during the call",
    }
    schema.validate(export_memory_footprints([spec]))


def test_other_explicit_access_counts_and_partial_writes(schema):
    spec = extract_one('''
def fill(dst: bytearray, length: int, n: int, consumed: memoryview, context: Any, text: bytes):
    """
    @requires length >= 0
    @footprint dst: write count=bounded_by_param:length unit=bytes nullability=nullable overlap=may_alias partial_write=prefix_by_out_param:n
    @footprint n: write count=fixed:1 unit=elements partial_write=none
    @footprint consumed: update count=param:length overlap=same_object partial_write=arbitrary
    @footprint context: retain count=unknown partial_write=unknown
    @footprint text: read count=null_terminated
    @return-borrow: owned
    """
    return dst
''')
    rows = footprint_by_name(spec)
    assert spec.preconditions == ["length >= 0"]
    assert rows["dst"] == {
        "name": "dst",
        "access": "write",
        "count": {"kind": "bounded_by_param", "param": "length", "unit": "bytes"},
        "nullability": "nullable",
        "overlap": "may_alias",
        "partial_write": {"kind": "prefix_by_out_param", "out_param": "n"},
    }
    assert rows["length"] == {"name": "length", **UNKNOWN}
    assert rows["n"]["count"] == {"kind": "fixed", "value": 1, "unit": "elements"}
    assert rows["consumed"]["count"] == {"kind": "param", "param": "length"}
    assert rows["consumed"]["partial_write"] == {"kind": "arbitrary"}
    assert rows["consumed"]["overlap"] == "same_object"
    assert rows["text"]["count"] == {"kind": "null_terminated"}
    assert spec.memory_footprint["return_borrow"] == {"kind": "owned"}
    summary = summarize_memory_footprint(spec)
    assert summary["known"]["dst"]["may_read"] is False
    assert summary["known"]["consumed"]["may_write"] is True
    assert summary["known"]["context"]["may_retain"] is True
    schema.validate(export_memory_footprints([spec]))


@pytest.mark.parametrize(
    "marker",
    [
        "@footprint buf: noop",
        "@footprint buf read",
        "@footprint buf:",
        "@footprint buf: write count=fixed",
        "@footprint buf: write count=fixed:-1",
        "@footprint buf: write count=param:other",
        "@footprint buf: write count=unknown:1",
        "@footprint buf: write unit=characters",
        "@footprint buf: write nullability=maybe",
        "@footprint buf: write overlap=never",
        "@footprint buf: read partial_write=prefix_by_return",
        "@footprint buf: write partial_write=prefix_by_out_param:absent",
        "@footprint buf: write partial_write=prefix_by_out_param:buf",
        "@footprint buf: write partial_write=prefix_by_out_param:reader",
        "@footprint buf: write partial_write=prefix_by_out_param:empty",
        "@footprint buf: read count=unknown count=fixed:0",
        '@footprint buf: read count="unclosed',
        "@footprint buf: read\n@footprint buf: update",
    ],
)
def test_bad_markers_downgrade_affected_parameter(schema, marker):
    spec = extract_one(
        'def fill(buf: bytes, reader: bytes, empty: bytearray):\n'
        f'    """{marker}\n@footprint reader: read\n@footprint empty: write count=fixed:0\n"""\n'
        '    return None\n'
    )
    rows = footprint_by_name(spec)
    assert rows["buf"] == {"name": "buf", **UNKNOWN}
    assert rows["reader"]["access"] == "read"
    assert rows["empty"]["count"] == {"kind": "fixed", "value": 0}
    schema.validate(export_memory_footprints([spec]))


@pytest.mark.parametrize(
    ("marker", "borrow"),
    [
        ("@return-borrow borrows_param", {"kind": "unknown"}),
        ("@return-borrow borrows_param source_param=missing", {"kind": "unknown"}),
        ("@return-borrow owned source_param=buf", {"kind": "unknown"}),
        ("@return-borrow static\n@return-borrow none", {"kind": "unknown"}),
        ("@return-borrow:", {"kind": "unknown"}),
        ("@return-borrow:static", {"kind": "static"}),
        ("@return-borrow none", {"kind": "none"}),
    ],
)
def test_return_borrow_markers(schema, marker, borrow):
    spec = extract_one(f'def get(buf: bytes):\n    """{marker}"""\n    return buf\n')
    assert spec.memory_footprint["return_borrow"] == borrow
    schema.validate(export_memory_footprints([spec]))


def test_write_prefix_by_return_and_unknown_annotation(schema):
    spec = extract_one('''
def get(buf: memoryview, context: Any):
    """
    @footprint buf: write partial_write=prefix_by_return
    @footprint context: unknown overlap=disjoint
    @footprint missing: retain
    """
    return 0
''')
    rows = footprint_by_name(spec)
    assert set(rows) == {"buf", "context"}
    assert rows["buf"]["partial_write"] == {"kind": "prefix_by_return"}
    assert rows["context"]["overlap"] == "disjoint"
    assert summarize_memory_footprint(spec)["unknown"]["context"] == CONSERVATIVE
    schema.validate(export_memory_footprints([spec]))


def test_export_handles_defaults_and_rejects_duplicate_names(schema):
    spec = ForeignCodeSpec("legacy", {"n": "i64"}, "i64", [], [], 1, [])
    assert spec.memory_footprint is None
    assert extract_one("def scalar(n: int) -> int:\n    return n").memory_footprint is None
    assert summarize_memory_footprint(spec) == {"known": {}, "unknown": {}}
    assert export_memory_footprints([]) == {
        "schema_version": "mumei.extern-memory-footprint/v1",
        "unannotated_policy": "conservative",
        "functions": [],
    }
    doc = export_memory_footprints([spec])
    assert doc["functions"] == [{"name": "legacy", "parameters": [], "return_borrow": {"kind": "unknown"}}]
    schema.validate(doc)
    with pytest.raises(ValueError, match="duplicate function name"):
        export_memory_footprints([spec, spec])


def test_export_is_detached_and_marker_text_does_not_add_a_go_precondition(schema):
    spec = extract_one('''
package sample
// @return-borrow borrows_param source_param=buf lifetime="buf must not be empty"
func view(buf []byte) []byte { return buf }
''', "go")
    assert spec.preconditions == []
    doc = export_memory_footprints([spec])
    assert doc["functions"][0] == spec.memory_footprint
    schema.validate(doc)
    doc["functions"][0]["parameters"][0]["access"] = "retain"
    assert footprint_by_name(spec)["buf"]["access"] == "unknown"

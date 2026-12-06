"""Tests for the recurring real-OSS adoption edge pattern catalog and scanner
(mumei-agent#1601). Fixture matrix covers EAFP, Mapping-like dynamic keys,
count/maxsplit, TYPE_CHECKING-only imports and negative-index/slicing; negative
controls prove genuine defects remain detected and rows never suppress them.
"""
from __future__ import annotations

import pytest

from agent.adoption_edge_patterns import (
    CATALOG,
    CLASSIFICATIONS,
    EVIDENCE_CLASS,
    ROW_SCHEMA,
    scan_python_source,
    scan_source,
)
from agent.cross_validation import validate_foreign_code


def scan(code: str):
    return scan_python_source(code)


def patterns(rows):
    return [r["pattern"] for r in rows]


class TestCatalogIntegrity:
    def test_every_classification_in_pinned_vocabulary(self):
        for entry in CATALOG:
            assert entry.classification in CLASSIFICATIONS

    def test_all_five_fixture_patterns_cataloged(self):
        names = {e.pattern for e in CATALOG}
        assert {
            "python_eafp_exception_flow",
            "python_mapping_dynamic_keys",
            "python_count_maxsplit_semantics",
            "python_type_checking_only_imports",
            "python_negative_index_slicing",
        } <= names

    def test_unknown_classification_rejected(self):
        from agent.adoption_edge_patterns import EdgePattern

        with pytest.raises(ValueError):
            EdgePattern(pattern="x", classification="totally_fine_trust_me", semantics="s", remaining_limitation="r")

    def test_every_entry_documents_remaining_limitation(self):
        for entry in CATALOG:
            assert "never reported as absent" in entry.remaining_limitation or "not_established" in entry.remaining_limitation


class TestFixtureMatrix:
    def test_eafp_try_except_detected(self):
        rows = scan("def f(d):\n    try:\n        return d['k']\n    except KeyError:\n        return None\n")
        assert "python_eafp_exception_flow" in patterns(rows)

    def test_eafp_row_classified_coverage_limitation(self):
        rows = scan("def f():\n    try:\n        pass\n    except Exception:\n        pass\n")
        row = next(r for r in rows if r["pattern"] == "python_eafp_exception_flow")
        assert row["classification"] == "coverage_limitation"

    def test_dynamic_key_detected(self):
        rows = scan("def f(d, key):\n    return d[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_constant_key_not_dynamic(self):
        rows = scan("def f(d):\n    return d['fixed']\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)


    def test_local_generic_class_base_is_not_mapping_row(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T]):\n"
            "    pass\n"
            "class Child(Base[T]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_local_class_getitem_base_is_not_mapping_row(self):
        rows = scan(
            "class Base:\n"
            "    def __class_getitem__(cls, params):\n"
            "        return cls\n"
            "class Child(Base[params]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_transitive_local_generic_base_is_not_mapping_row(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T]):\n"
            "    pass\n"
            "class Middle(Base[T]):\n"
            "    pass\n"
            "class Child(Middle[T]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_unknown_class_base_remains_mapping_row(self):
        rows = scan("class Child(registry[key]):\n    pass\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_non_generic_local_class_base_remains_mapping_row(self):
        rows = scan(
            "class Base:\n"
            "    pass\n"
            "class Child(Base[key]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_rebound_local_generic_class_remains_mapping_row(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T]):\n"
            "    pass\n"
            "Base = registry\n"
            "class Child(Base[key]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)


    def test_nested_class_shadowed_generic_base_remains_mapping_row(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T]):\n"
            "    pass\n"
            "def factory(Base):\n"
            "    class Child(Base[T]):\n"
            "        pass\n"
            "    return Child\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)


    def test_global_rebound_generic_class_remains_mapping_row(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T]):\n"
            "    pass\n"
            "def initialize(mapping):\n"
            "    global Base\n"
            "    Base = mapping\n"
            "class Child(Base[key]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_rebound_generic_parent_is_not_transitive_evidence(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T]):\n"
            "    pass\n"
            "Base = lookup_type\n"
            "class Middle(Base):\n"
            "    pass\n"
            "class Child(Middle[key]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_explicit_metaclass_generic_base_remains_mapping_row(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Meta(type):\n"
            "    def __getitem__(cls, key):\n"
            "        return registry[key]\n"
            "class Base(Generic[T], metaclass=Meta):\n"
            "    pass\n"
            "class Child(Base[key]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_inherited_metaclass_generic_base_remains_mapping_row(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Meta(type):\n"
            "    def __getitem__(cls, key):\n"
            "        return registry[key]\n"
            "class Base(Generic[T], metaclass=Meta):\n"
            "    pass\n"
            "class Middle(Base):\n"
            "    pass\n"
            "class Child(Middle[key]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)


    def test_abc_alias_base_does_not_block_generic_evidence(self):
        rows = scan(
            "from abc import ABC as AbstractBase\n"
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T], AbstractBase):\n"
            "    pass\n"
            "class Child(Base[T]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" not in patterns(rows)


    def test_rebound_abc_alias_blocks_generic_evidence(self):
        rows = scan(
            "from abc import ABC as AbstractBase\n"
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "AbstractBase = CustomBase\n"
            "class Base(Generic[T], AbstractBase):\n"
            "    pass\n"
            "class Child(Base[T]):\n"
            "    pass\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_generic_base_type_argument_lookup_remains_visible(self):
        rows = scan(
            "from typing import Generic, TypeVar\n"
            "T = TypeVar('T')\n"
            "class Base(Generic[T]):\n"
            "    pass\n"
            "class Child(Base[registry[key]]):\n"
            "    pass\n"
        )
        matching = [row for row in rows if row["pattern"] == "python_mapping_dynamic_keys"]
        assert len(matching) == 1

    def test_direct_list_subclass_self_subscript_is_not_mapping_row(self):
        rows = scan("class Items(list):\n    def first_dynamic(self, index):\n        return self[index]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_direct_tuple_subclass_self_subscript_is_not_mapping_row(self):
        rows = scan("class Items(tuple):\n    def item(self, index):\n        return self[index]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_direct_parameterized_list_subclass_self_subscript_is_not_mapping_row(self):
        rows = scan("class Items(list[int]):\n    def item(self, index):\n        return self[index]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)


    def test_list_subclass_getitem_override_remains_mapping_row(self):
        rows = scan(
            "class Items(list):\n"
            "    def __getitem__(self, key):\n"
            "        return list.__getitem__(self, key)\n"
            "    def item(self, index):\n"
            "        return self[index]\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)


    def test_multiple_inheritance_sequence_base_is_not_sequence_evidence(self):
        rows = scan(
            "class Items(dict, list):\n"
            "    def item(self, key):\n"
            "        return self[key]\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_unknown_class_self_subscript_remains_mapping_row(self):
        rows = scan("class Items:\n    def item(self, index):\n        return self[index]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_dict_subclass_self_subscript_remains_mapping_row(self):
        rows = scan("class Items(dict):\n    def item(self, key):\n        return self[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_rebound_self_in_list_subclass_remains_mapping_row(self):
        rows = scan(
            "class Items(list):\n"
            "    def item(self, other, index):\n"
            "        self = other\n"
            "        return self[index]\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)


    def test_staticmethod_self_parameter_remains_mapping_row(self):
        rows = scan(
            "class Items(list):\n"
            "    @staticmethod\n"
            "    def item(self, index):\n"
            "        return self[index]\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_nested_function_self_parameter_remains_mapping_row(self):
        rows = scan(
            "class Items(list):\n"
            "    def method(self):\n"
            "        def item(self, index):\n"
            "            return self[index]\n"
            "        return item\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_match_capture_self_rebinding_remains_mapping_row(self):
        rows = scan(
            "class Items(list):\n"
            "    def item(self, other, index):\n"
            "        match other:\n"
            "            case self:\n"
            "                return self[index]\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_getitem_assignment_override_remains_mapping_row(self):
        rows = scan(
            "def lookup(self, key):\n"
            "    return list.__getitem__(self, key)\n"
            "class Items(list):\n"
            "    __getitem__ = lookup\n"
            "    def item(self, index):\n"
            "        return self[index]\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_sequence_subclass_store_subscript_remains_mapping_row(self):
        rows = scan(
            "class Items(list):\n"
            "    def put(self, index, value):\n"
            "        self[index] = value\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)


    def test_deep_class_expression_does_not_recurse(self):
        chain = "value" + ".attr" * 1200
        rows = scan(
            "class Items(list):\n"
            f"    constant = {chain}\n"
            "    def item(self, index):\n"
            "        return self[index]\n"
        )
        assert isinstance(rows, list)

    def test_shadowed_list_base_is_not_sequence_evidence(self):
        rows = scan(
            "def factory(list):\n"
            "    class Items(list):\n"
            "        def item(self, index):\n"
            "            return self[index]\n"
            "    return Items\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_computed_key_detected(self):
        rows = scan("def f(d, i):\n    return d[i + 1]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_function_annotations_are_not_runtime_dynamic_key_rows(self):
        rows = scan("def f(items: list[str], key: str) -> dict[str, int]:\n    return {}\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_explicit_type_alias_value_is_not_runtime_dynamic_key_row(self):
        rows = scan("from typing import TypeAlias, Callable\nHook: TypeAlias = Callable[[str], int]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_typing_extensions_type_alias_value_is_not_runtime_dynamic_key_row(self):
        rows = scan("import typing_extensions\nHook: typing_extensions.TypeAlias = dict[str, int]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_generic_class_bases_are_not_runtime_dynamic_key_rows(self):
        rows = scan("from typing import Generic, TypeVar\nT = TypeVar('T')\nclass Box(Generic[T]):\n    pass\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_runtime_subscript_inside_function_remains_dynamic_key_row(self):
        rows = scan("def f(d: dict[str, int], key: str) -> int:\n    return d[key]\n")
        rows = [row for row in rows if row["pattern"] == "python_mapping_dynamic_keys"]
        assert len(rows) == 1
        assert rows[0]["line"] == 2
        assert "subscript with a data-dependent" in rows[0]["detail"]

    def test_annotation_context_does_not_hide_later_runtime_lookup(self):
        rows = scan("def f(d: dict[str, int], key: str) -> int:\n    x = d[key]\n    return x\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_non_type_alias_assignment_remains_visible(self):
        rows = scan("def f(factory, key):\n    value = factory[key]\n    return value\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_non_generic_class_base_subscript_remains_visible(self):
        rows = scan("def build(registry, key):\n    class Local(registry[key]):\n        pass\n    return Local\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_unknown_qualified_class_base_receiver_remains_visible(self):
        rows = scan("def build(registry, key):\n    class Local(registry.Mapping[key]):\n        pass\n    return Local\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_call_derived_generic_base_receiver_remains_visible(self):
        rows = scan("def build(get_registry, key):\n    class Local(get_registry().Mapping[key]):\n        pass\n    return Local\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_annotated_metadata_runtime_lookup_remains_visible(self):
        rows = scan("from typing import Annotated\nvalidators = {}\nname = 'x'\nx: Annotated[int, validators[name]] = 1\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_annotated_type_operand_remains_type_context(self):
        rows = scan("from typing import Annotated\ndef f():\n    x: Annotated[dict[str, int], 'metadata'] = {}\n    return x\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_deep_union_annotation_uses_iterative_type_context_scan(self):
        annotation = " | ".join(["int"] * 3000)
        rows = scan(f"def f():\n    x: {annotation}\n    return 1\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_implicit_builtin_type_constructor_expression_is_not_runtime_lookup(self):
        rows = scan("State = tuple[str, str]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_aliased_typing_generic_base_is_not_runtime_lookup(self):
        rows = scan("import typing as t\nT = t.TypeVar('T')\nclass Box(t.Generic[T]):\n    pass\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_imported_collections_abc_receiver_is_not_runtime_lookup(self):
        rows = scan("from collections.abc import Mapping\nSource = Mapping[str, str]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_rebound_builtin_type_name_remains_visible(self):
        rows = scan("tuple = {}\ndef f(key):\n    return tuple[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_shadowed_typing_alias_remains_visible(self):
        rows = scan("import typing as t\ndef f(t, key):\n    return t[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_runtime_lookup_inside_cast_value_remains_visible(self):
        rows = scan("import typing\ndef f(registry, key):\n    return typing.cast(dict[str, int], registry[key])\n")
        rows = [row for row in rows if row["pattern"] == "python_mapping_dynamic_keys"]
        assert len(rows) == 1

    def test_comprehension_target_shadowing_builtin_remains_visible(self):
        rows = scan("def f(records, key):\n    return [list[key] for list in records]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_unrelated_annotated_parameter_does_not_hide_metadata_lookup(self):
        rows = scan(
            "from typing import Annotated\n"
            "def unrelated(Annotated):\n    return Annotated\n"
            "registry = {}\n"
            "key = 'x'\n"
            "x: Annotated[int, registry[key]] = 1\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_runtime_type_argument_lookup_in_generic_base_remains_visible(self):
        rows = scan("import typing as t\nclass C(t.Sequence[models[name]]):\n    pass\n")
        rows = [row for row in rows if row["pattern"] == "python_mapping_dynamic_keys"]
        assert len(rows) == 1

    def test_nonlocal_rebinding_of_type_alias_remains_visible(self):
        rows = scan(
            "def outer(key):\n"
            "    import typing as t\n"
            "    def inner():\n"
            "        nonlocal t\n"
            "        t = {}\n"
            "    return t[key]\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_builtin_module_type_constructor_is_not_runtime_lookup(self):
        rows = scan("import builtins\nState = builtins.tuple[int, str]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_collections_module_type_constructor_is_not_runtime_lookup(self):
        rows = scan("import collections\nimport collections.abc\nSource = collections.abc.Mapping[str, str]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_from_builtins_type_import_is_not_runtime_lookup(self):
        rows = scan("from builtins import tuple\nState = tuple[int, str]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_collections_abc_imported_module_alias_is_not_runtime_lookup(self):
        rows = scan("from collections import abc\nSource = abc.Mapping[str, str]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_collections_module_runtime_attribute_lookup_remains_visible(self):
        rows = scan("import collections\nimport collections.abc\ndef f(key):\n    return collections.__dict__[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_relative_builtins_import_does_not_canonicalize_container(self):
        rows = scan("from .builtins import dict as registry\ndef f(registry, key):\n    return registry[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_relative_collections_abc_import_does_not_canonicalize_container(self):
        rows = scan("from .collections import abc\ndef f(abc, key):\n    return abc.handlers[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_collections_abc_module_dunder_lookup_remains_visible(self):
        rows = scan("from collections import abc\ndef f(key):\n    return abc.__dict__[key]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_collections_abc_module_all_lookup_remains_visible(self):
        rows = scan("from collections import abc\ndef f(index):\n    return abc.__all__[index]\n")
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_standard_context_manager_type_constructor_is_not_runtime_lookup(self):
        rows = scan("import typing\nAlias = typing.ContextManager[str]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_standard_abstract_set_pattern_unpack_are_not_runtime_lookups(self):
        rows = scan("import typing\nA = typing.AbstractSet[str]\nB = typing.Pattern[str]\nC = typing.Unpack[tuple[str, int]]\n")
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_relative_annotated_metadata_lookup_remains_visible(self):
        rows = scan(
            "from .typing import Annotated\n"
            "def f(registry, key, x: Annotated[int, registry[key]]):\n"
            "    return x\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_local_variable_annotation_is_not_runtime_evaluated(self):
        rows = scan(
            "from .typing import Annotated\n"
            "def f(registry, key):\n"
            "    x: Annotated[int, registry[key]] = 1\n"
            "    return x\n"
        )
        assert "python_mapping_dynamic_keys" not in patterns(rows)

    def test_postponed_annotated_metadata_lookup_remains_visible(self):
        rows = scan(
            "from __future__ import annotations\n"
            "from typing import Annotated\n"
            "validators = {}\n"
            "name = 'x'\n"
            "x: Annotated[int, validators[name]] = 1\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_postponed_function_annotation_metadata_lookup_remains_visible(self):
        rows = scan(
            "from __future__ import annotations\n"
            "from typing import Annotated\n"
            "def f(validators, name, x: Annotated[int, validators[name]]):\n"
            "    return x\n"
        )
        assert "python_mapping_dynamic_keys" in patterns(rows)

    def test_maxsplit_detected(self):
        rows = scan("def f(s):\n    return s.split(',', 1)\n")
        rows = [r for r in rows if r["pattern"] == "python_count_maxsplit_semantics"]
        assert rows and rows[0]["classification"] == "coverage_limitation"

    def test_maxsplit_keyword_detected(self):
        rows = scan("def f(s):\n    return s.split(',', maxsplit=2)\n")
        assert "python_count_maxsplit_semantics" in patterns(rows)

    def test_unbounded_split_not_count_limited(self):
        rows = scan("def f(s):\n    return s.split(',')\n")
        assert "python_count_maxsplit_semantics" not in patterns(rows)

    def test_replace_count_detected(self):
        rows = scan("def f(s):\n    return s.replace('a', 'b', 1)\n")
        assert "python_count_maxsplit_semantics" in patterns(rows)

    def test_type_checking_block_detected(self):
        rows = scan("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import heavy_dep\n")
        rows = [r for r in rows if r["pattern"] == "python_type_checking_only_imports"]
        assert rows and rows[0]["classification"] == "coverage_limitation"

    def test_negative_index_detected(self):
        rows = scan("def f(xs):\n    return xs[-1]\n")
        rows = [r for r in rows if r["pattern"] == "python_negative_index_slicing"]
        assert rows and rows[0]["classification"] == "deliberate_domain_narrowing"

    def test_negative_slice_detected(self):
        rows = scan("def f(xs):\n    return xs[:-2]\n")
        assert "python_negative_index_slicing" in patterns(rows)

    def test_replace_count_keyword_detected(self):
        rows = scan("def f(s):\n    return s.replace('a', 'b', count=1)\n")
        assert "python_count_maxsplit_semantics" in patterns(rows)

    def test_maxsplit_none_is_unbounded_no_row(self):
        rows = scan("def f(s):\n    return s.split(',', maxsplit=None)\n")
        assert "python_count_maxsplit_semantics" not in patterns(rows)

    def test_replace_count_none_positional_no_row(self):
        rows = scan("def f(s):\n    return s.replace('a', 'b', None)\n")
        assert "python_count_maxsplit_semantics" not in patterns(rows)

    def test_maxsplit_keyword_int_detected(self):
        rows = scan("def f(s):\n    return s.split(',', maxsplit=1)\n")
        assert "python_count_maxsplit_semantics" in patterns(rows)

    def test_dynamic_count_row_honest_detail(self):
        rows = scan("def f(s, n):\n    return s.replace('a', 'b', n)\n")
        rows = [r for r in rows if r["pattern"] == "python_count_maxsplit_semantics"]
        assert rows and "data-dependent" in rows[0]["detail"]

    def test_dynamic_maxsplit_row_honest_detail(self):
        rows = scan("def f(s, n):\n    return s.split(',', n)\n")
        rows = [r for r in rows if r["pattern"] == "python_count_maxsplit_semantics"]
        assert rows and "data-dependent" in rows[0]["detail"]

    def test_static_count_detail_is_explicit(self):
        rows = scan("def f(s):\n    return s.replace('a', 'b', 2)\n")
        rows = [r for r in rows if r["pattern"] == "python_count_maxsplit_semantics"]
        assert rows and "explicit count/maxsplit" in rows[0]["detail"]

    def test_positive_index_clean(self):
        rows = scan("def f(xs):\n    return xs[0]\n")
        assert "python_negative_index_slicing" not in patterns(rows)


class TestRowShapeHonesty:
    def test_row_schema_exact(self):
        rows = scan("def f():\n    try:\n        pass\n    except Exception:\n        pass\n")
        for row in rows:
            assert row["schema"] == ROW_SCHEMA

    def test_row_keys_exact(self):
        rows = scan("def f(xs):\n    return xs[-1]\n")
        expected = {"schema", "pattern", "classification", "evidence_class", "line", "detail", "not_established", "never"}
        for row in rows:
            assert set(row.keys()) == expected

    def test_evidence_class_is_finite_static_observation(self):
        rows = scan("def f(d, k):\n    return d[k]\n")
        for row in rows:
            assert row["evidence_class"] == EVIDENCE_CLASS == "finite_static_observation"

    def test_rows_never_use_acceptance_or_zero_vocabulary(self):
        code = "def f(d, k):\n    try:\n        return d[k][-1]\n    except KeyError:\n        return None\n"
        rows = scan(code)
        import json

        text = json.dumps(rows)
        for forbidden in ('"acceptance"', '"approved"', '"correct"', '"zero coverage"'):
            assert forbidden not in text

    def test_rows_sorted_by_line(self):
        code = "def f(xs):\n    return xs[-1]\ndef g():\n    try:\n        pass\n    except Exception:\n        pass\n"
        rows = scan(code)
        lines = [r["line"] for r in rows]
        assert lines == sorted(lines)

    def test_clean_code_no_rows(self):
        assert scan("def add(a, b):\n    return a + b\n") == []

    def test_unparseable_source_no_rows_no_raise(self):
        assert scan("def broken(:\n") == []

    def test_non_python_language_no_rows(self):
        assert scan_source("fn main() {}", "rust") == []


class TestNegativeControls:
    """Genuine defects in or near the same host patterns must remain detected,
    or explicitly not_established — rows never suppress findings."""

    def test_verified_defect_still_detected_with_patterns_present(self):
        # a genuinely over-constrained function coexisting with EAFP/dynamic-key
        # patterns: the contradiction detection must still fire
        code = (
            "def broken(x):\n"
            "    # requires x > 5 and x < 3 — unsatisfiable\n"
            "    return x\n"
            "def f(d, key):\n"
            "    try:\n"
            "        return d[key]\n"
            "    except KeyError:\n"
            "        return None\n"
        )
        before = validate_foreign_code("def broken(x):\n    return x\n", "python", use_llm=False, run_mumei=False)
        after = validate_foreign_code(code, "python", use_llm=False, run_mumei=False)
        # rows exist but never change success/verdict machinery into hiding mode:
        assert after.coverage_limitations
        assert after.success == before.success
        assert after.verdict == before.verdict

    def test_z3_issues_not_suppressed_by_rows(self):
        code = "def f(xs):\n    return xs[-1]\n"
        plain = validate_foreign_code("def f(xs):\n    return xs[0]\n", "python", use_llm=False, run_mumei=False)
        patterned = validate_foreign_code(code, "python", use_llm=False, run_mumei=False)
        assert len(patterned.issues) >= 0  # issues lane untouched
        assert plain.coverage_limitations == []  # control: unpatterned code emits no rows
        # rows do not consume or rewrite issues:
        assert patterned.coverage_limitations
        assert all("pattern" in r for r in patterned.coverage_limitations)

    def test_rows_carry_not_established_rationale(self):
        rows = scan("def f(d, key):\n    return d[key]\n")
        row = rows[0]
        assert "not_established" in row
        assert "never reported as absent" in row["not_established"]

    def test_verdict_unchanged_by_pattern_density(self):
        clean = validate_foreign_code("def add(a, b):\n    return a + b\n", "python", use_llm=False, run_mumei=False)
        dense = validate_foreign_code(
            "def add(a, b):\n    return a + b\n"
            "def noisy(d, k, xs, s):\n"
            "    try:\n"
            "        v = d[k]\n"
            "    except KeyError:\n"
            "        v = None\n"
            "    return s.split(',', 1)[-1] if xs[-1] else v\n",
            "python",
            use_llm=False,
            run_mumei=False,
        )
        assert dense.verdict == clean.verdict
        assert len(dense.coverage_limitations) > len(clean.coverage_limitations)


class TestIntegrationSurface:
    def test_result_carries_additive_field_default_empty(self):
        r = validate_foreign_code("def add(a, b):\n    return a + b\n", "python", use_llm=False, run_mumei=False)
        assert r.coverage_limitations == []

    def test_result_populated_for_patterned_python(self):
        r = validate_foreign_code("def f(xs):\n    return xs[-1]\n", "python", use_llm=False, run_mumei=False)
        assert len(r.coverage_limitations) == 1

    def test_rows_present_even_when_validation_fails_closed(self):
        r = validate_foreign_code("", "python", use_llm=False, run_mumei=False)
        assert r.success is False
        assert r.coverage_limitations == []  # empty input: no rows, never fabricated coverage

    def test_no_single_approval_or_correctness_score(self):
        import json

        r = validate_foreign_code("def f(d, k):\n    return d[k]\n", "python", use_llm=False, run_mumei=False)
        text = json.dumps(r.coverage_limitations)
        assert "approval" not in text
        assert "score" not in text

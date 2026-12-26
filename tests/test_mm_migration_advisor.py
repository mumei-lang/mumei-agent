"""Tests for .mm migration suggestions."""
from __future__ import annotations

import sys
from pathlib import Path

from agent.__main__ import main as agent_cli_main
from agent.mm_migration_advisor import (
    suggest_migration,
    suggest_migration_for_file,
)


def test_suggest_migration_python_generates_skeleton() -> None:
    source = "def add(a: int, b: int) -> int:\n    return a + b\n"

    hint = suggest_migration(
        "add",
        source,
        "python",
        [{"kind": "drift", "location": "add", "message": "Spec drift detected."}],
    )

    assert hint.function_name == "add"
    assert "atom add(a: i64, b: i64) -> i64" in hint.skeleton
    assert "trusted atom" not in hint.skeleton
    assert hint.skeleton == (
        "atom add(a: i64, b: i64) -> i64 {\n"
        "    requires: true;\n"
        "    ensures: result == a + b;\n"
        "    body: {\n"
        "        0\n"
        "    }\n"
        "}"
    )
    assert "uv run python -m agent generate --spec-file <extracted_spec.json>" in hint.next_step


def test_clause_labels_only_label_existing_preconditions_and_escape_messages() -> None:
    source = (Path(__file__).parent / "fixtures" / "sample_python.py").read_text(
        encoding="utf-8"
    )
    issues = [
        {
            "kind": "postcondition_violated",
            "location": "safe_divide",
            "message": 'Divisor "must be nonzero"\nfor this call',
            "required_contracts": [" b != 0; ", "a > 0"],
        },
        {
            "kind": "drift",
            "location": "safe_divide",
            "message": "Second issue label",
            "required_contracts": ["b != 0"],
        },
    ]

    hint = suggest_migration(
        "safe_divide",
        source,
        "python",
        issues,
        clause_labels=True,
    )

    assert 'requires "Divisor \\"must be nonzero\\" for this call": b != 0;' in hint.skeleton
    assert "requires: b != 0;" not in hint.skeleton
    assert "a > 0" not in hint.skeleton


def test_clause_labels_do_not_add_requirements_to_skeletons() -> None:
    source = "def add(a: int, b: int) -> int:\n    return a + b\n"

    hint = suggest_migration(
        "add",
        source,
        "python",
        [
            {
                "kind": "drift",
                "location": "add",
                "message": "External requirement",
                "required_contracts": ["a > 0"],
            }
        ],
        clause_labels=True,
    )

    assert "requires: true;" in hint.skeleton
    assert "a > 0" not in hint.skeleton


def test_migrate_suggest_cli_passes_clause_labels(tmp_path: Path, monkeypatch, capsys) -> None:
    source = tmp_path / "code.py"
    source.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    received: dict[str, object] = {}

    def fake_suggest_migration_for_file(
        code_file: str,
        language: str,
        validation_result: dict,
        *,
        clause_labels: bool = False,
    ) -> list:
        received["code_file"] = code_file
        received["language"] = language
        received["clause_labels"] = clause_labels
        return []

    monkeypatch.setattr(
        "agent.mm_migration_advisor.suggest_migration_for_file",
        fake_suggest_migration_for_file,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent",
            "migrate-suggest",
            "--code-file",
            str(source),
            "--language",
            "python",
            "--issues-json",
            '[{"kind":"drift","location":"add"}]',
            "--clause-labels",
        ],
    )

    agent_cli_main()
    capsys.readouterr()

    assert received["code_file"] == str(source.resolve())
    assert received["language"] == "python"
    assert received["clause_labels"] is True


def test_migration_priority_high_for_postcondition_violated() -> None:
    source = "def add(a: int, b: int) -> int:\n    return a + b\n"

    hint = suggest_migration(
        "add",
        source,
        "python",
        [{"kind": "postcondition_violated", "location": "add"}],
    )

    assert hint.priority == "high"


def test_suggest_migration_for_file_returns_hints(tmp_path: Path) -> None:
    source = tmp_path / "code.py"
    source.write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def sub(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )

    hints = suggest_migration_for_file(
        str(source),
        "python",
        {
            "issues": [
                {
                    "kind": "postcondition_violated",
                    "location": "add",
                    "message": "Postcondition does not hold.",
                }
            ]
        },
    )

    assert [hint.function_name for hint in hints] == ["add"]
    assert hints[0].priority == "high"


def test_migration_selects_qualified_python_method(tmp_path: Path) -> None:
    source = (
        "def call(flag: bool) -> bool:\n    return flag\n\n"
        "class Other:\n    def call(self, flag: bool) -> bool:\n        return flag\n\n"
        "class Service:\n    def call(self, amount: int) -> int:\n        return amount\n"
    )
    path = tmp_path / "service.py"
    path.write_text(source, encoding="utf-8")
    issues = [{"kind": "alignment", "location": "Service.call", "message": "Guard missing."}]

    hints = suggest_migration_for_file(str(path), "python", {"issues": issues})
    assert [hint.function_name for hint in hints] == ["Service.call"]
    assert "atom call_(amount: i64) -> i64" in hints[0].skeleton
    assert suggest_migration("Service.call", source, "python", issues) == hints[0]


def test_suggest_migration_for_file_returns_no_hints_without_issues(tmp_path: Path) -> None:
    source = tmp_path / "code.py"
    source.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    hints = suggest_migration_for_file(str(source), "python", {"issues": []})

    assert hints == []


# --- suitability-based discovery (mumei-agent#1508) -------------------------

from agent.mm_migration_advisor import (
    classify_function_suitability,
    suitability_verdicts,
)
import ast as _ast


def _verdict(source: str) -> dict:
    node = _ast.parse(source).body[0]
    return classify_function_suitability(node)


EASTER_LIKE = """def easter_computer(y):
    g = y % 19
    c = y // 100
    h = (c - c // 4 - (8 * c + 13) // 25 + 19 * g + 15) % 30
    i = h - (h // 28) * (1 - (h // 28) * (29 // (h + 1)) * ((21 - g) // 11))
    j = (y + y // 4 + i + 2 - c + c // 4) % 7
    p = i - j
    d = 1 + (p + 27 + (p + 6) // 40) % 31
    m = 3 + (p + 26) // 30
    return m * 100 + d
"""


def test_pure_arithmetic_is_suitable() -> None:
    verdict = _verdict(EASTER_LIKE)
    assert verdict["suitable"] is True
    assert verdict["arithmetic_op_count"] >= 10
    assert verdict["disqualifying_features"] == []


def test_state_transition_loop_is_suitable() -> None:
    verdict = _verdict(
        "def gcd(a, b):\n"
        "    while b:\n"
        "        a, b = b, a % b\n"
        "    return a + (a // 2) - (a * 0)\n"
    )
    assert verdict["suitable"] is True


def test_string_manipulation_not_promoted() -> None:
    verdict = _verdict(
        "def normalize(name):\n"
        "    parts = name.split(',')\n"
        "    return '-'.join(p.strip().upper() for p in parts) + str(len(parts) * 2)\n"
    )
    assert verdict["suitable"] is False
    assert any("string method" in f for f in verdict["disqualifying_features"])


def test_regex_use_not_promoted() -> None:
    verdict = _verdict(
        "def extract_number(line):\n"
        "    m = re.match(r'(\\d+)', line)\n"
        "    g = int(m.group(1))\n"
        "    return g * 2 + g // 3 - g % 7\n"
    )
    assert verdict["suitable"] is False
    assert any("regex" in f for f in verdict["disqualifying_features"])


def test_object_mutation_not_promoted() -> None:
    verdict = _verdict(
        "def accumulate(c, x):\n"
        "    c.total = x * 2 + x // 3 - x % 7\n"
        "    return c.total\n"
    )
    assert verdict["suitable"] is False
    assert any("attribute mutation" in f for f in verdict["disqualifying_features"])


def test_io_not_promoted() -> None:
    verdict = _verdict(
        "def compute(x):\n"
        "    print(x)\n"
        "    return x * 2 + x // 3 - x % 7 + 1\n"
    )
    assert verdict["suitable"] is False


def test_trivial_passthrough_not_promoted() -> None:
    verdict = _verdict("def passthrough(x):\n    return x\n")
    assert verdict["suitable"] is False
    assert verdict["arithmetic_op_count"] < 3


def test_constructor_call_recorded_as_boundary_not_disqualifier() -> None:
    verdict = _verdict(
        "def compute(y):\n"
        "    d = 1 + (y + 27 + (y + 6) // 40) % 31\n"
        "    m = 3 + (y + 26) // 30\n"
        "    return Result(m, d)\n"
    )
    assert verdict["suitable"] is True
    assert any("Result" in note for note in verdict["boundary_notes"])
    assert any("deliberate refinement" in note for note in verdict["boundary_notes"])


def test_non_python_language_yields_no_verdicts() -> None:
    assert suitability_verdicts("function f() { return 1; }", "javascript") == {}


def test_syntax_error_yields_no_verdicts() -> None:
    assert suitability_verdicts("def broken(:", "python") == {}


def test_suitability_hint_is_triage_not_approval(tmp_path) -> None:
    target = tmp_path / "calc.py"
    target.write_text(EASTER_LIKE, encoding="utf-8")
    hints = suggest_migration_for_file(str(target), "python", {"issues": []})
    assert len(hints) == 1
    hint = hints[0]
    assert hint.function_name == "easter_computer"
    assert hint.priority == "triage"
    assert "recall-oriented migration triage" in hint.reason
    assert "not defect evidence" in hint.reason
    assert "not approval evidence" in hint.reason
    assert hint.skeleton  # skeleton still generated


def test_string_heavy_file_yields_no_candidates(tmp_path) -> None:
    target = tmp_path / "textual.py"
    target.write_text(
        "def normalize(name):\n"
        "    parts = name.split(',')\n"
        "    return '-'.join(p.strip() for p in parts)\n",
        encoding="utf-8",
    )
    assert suggest_migration_for_file(str(target), "python", {"issues": []}) == []


def test_defect_driven_hints_unchanged_and_take_precedence(tmp_path) -> None:
    target = tmp_path / "calc.py"
    target.write_text(EASTER_LIKE, encoding="utf-8")
    issues = [{"kind": "drift", "location": "easter_computer", "message": "drifted"}]
    hints = suggest_migration_for_file(str(target), "python", {"issues": issues})
    assert len(hints) == 1
    # the defect-driven hint wins; no duplicate triage hint for the same function
    assert hints[0].priority == "medium"
    assert "suitability-based discovery" not in hints[0].reason


def test_defect_in_other_function_does_not_mask_suitable(tmp_path) -> None:
    target = tmp_path / "mixed.py"
    target.write_text(
        EASTER_LIKE
        + "\ndef parse(text):\n"
        + "    return text.strip()\n",
        encoding="utf-8",
    )
    issues = [{"kind": "drift", "location": "parse", "message": "drifted"}]
    hints = suggest_migration_for_file(str(target), "python", {"issues": issues})
    by_name = {h.function_name: h for h in hints}
    assert by_name["parse"].priority == "medium"
    assert by_name["easter_computer"].priority == "triage"

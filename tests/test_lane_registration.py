"""Tests for the CI lane registration completeness gate.

The gate itself runs against the real repository (``test_repo_suite_is_fully_registered``)
and the negative controls prove it detects each structural hole it exists
for: a lane-less test file, a lane-less integration test, and exemption
file corruption. Fixture trees are synthetic and self-contained.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_test_lane_registration as gate  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_fixture_tree(tmp_path: Path, *, workflow_text: str, test_files: dict[str, str]) -> Path:
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text(workflow_text)
    (tmp_path / "tests").mkdir(exist_ok=True)
    for name, content in test_files.items():
        (tmp_path / "tests" / name).write_text(content)
    return tmp_path


SIMPLE_WORKFLOW = """
jobs:
  test:
    steps:
      - run: uv run pytest tests/ -v -m "not integration"
"""

PLAIN_TEST = "def test_plain():\n    assert True\n"
INTEGRATION_TEST = "import pytest\n\n@pytest.mark.integration\ndef test_needs_binary():\n    pass\n"
MODULE_MARKED_TEST = "import pytest\npytestmark = pytest.mark.integration\n\ndef test_whole_file():\n    pass\n"


class TestMarkerExtraction:
    def test_plain_function_has_no_marks(self, tmp_path):
        path = tmp_path / "test_x.py"
        path.write_text(PLAIN_TEST)
        items = gate.scan_test_file(path, tmp_path)
        assert len(items) == 1
        assert items[0].markers == set()
        assert items[0].nodeid.endswith("test_x.py::test_plain")

    def test_decorator_mark_picked_up(self, tmp_path):
        path = tmp_path / "test_x.py"
        path.write_text(INTEGRATION_TEST)
        items = gate.scan_test_file(path, tmp_path)
        assert items[0].markers == {"integration"}

    def test_module_pytestmark_cascades(self, tmp_path):
        path = tmp_path / "test_x.py"
        path.write_text(MODULE_MARKED_TEST)
        items = gate.scan_test_file(path, tmp_path)
        assert "integration" in items[0].markers

    def test_class_and_method_marks_merge(self, tmp_path):
        path = tmp_path / "test_x.py"
        path.write_text(
            "import pytest\n\n"
            "@pytest.mark.integration\n"
            "class TestSuite:\n"
            "    @pytest.mark.benchmark\n"
            "    def test_both(self):\n"
            "        pass\n"
            "    def test_class_only(self):\n"
            "        pass\n"
        )
        items = gate.scan_test_file(path, tmp_path)
        by_name = {item.nodeid.split("::")[-1]: item for item in items}
        assert by_name["test_both"].markers == {"integration", "benchmark"}
        assert by_name["test_class_only"].markers == {"integration"}

    def test_module_pytestmark_list_form(self, tmp_path):
        path = tmp_path / "test_x.py"
        path.write_text(
            "import pytest\npytestmark = [pytest.mark.integration, pytest.mark.benchmark]\n\n"
            "def test_x():\n    pass\n"
        )
        items = gate.scan_test_file(path, tmp_path)
        assert items[0].markers == {"integration", "benchmark"}

    def test_non_test_functions_ignored(self, tmp_path):
        path = tmp_path / "test_x.py"
        path.write_text("def helper():\n    pass\n\nclass Helper:\n    def test_not_collected(self):\n        pass\n")
        assert gate.scan_test_file(path, tmp_path) == []


class TestMarkerExpression:
    @pytest.mark.parametrize(
        ("expr", "markers", "expected"),
        [
            ("", set(), True),
            ("not integration", set(), True),
            ("not integration", {"integration"}, False),
            ("integration", {"integration"}, True),
            ("integration", set(), False),
            ("benchmark", {"benchmark"}, True),
            ("not integration", {"benchmark"}, True),
            ("integration or benchmark", {"benchmark"}, True),
            ("integration or benchmark", set(), False),
            ("not (integration or benchmark)", {"integration"}, False),
            ("not (integration or benchmark)", set(), True),
        ],
    )
    def test_evaluation(self, expr, markers, expected):
        assert gate.marker_expr_selects(expr, markers) is expected

    def test_unknown_tokens_fail_closed(self):
        assert gate.marker_expr_selects("@@@", {"integration"}) is False

    def test_dangling_operator_fails_closed(self):
        """A truncated expression like a bare 'not' must never select anything —
        regression test for a quoting bug that once produced exactly this token
        stream and vacuously counted every item as covered."""
        assert gate.marker_expr_selects("not", set()) is False
        assert gate.marker_expr_selects("not", {"integration"}) is False
        assert gate.marker_expr_selects("integration or", {"integration"}) is False


class TestLaneParsing:
    def test_dir_invocation_covers_all_files(self, tmp_path):
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "ci.yml").write_text(SIMPLE_WORKFLOW)
        lanes = gate.parse_lanes(tmp_path / ".github" / "workflows")
        assert len(lanes) == 1
        assert lanes[0].covers_file("tests/test_anything.py")

    def test_explicit_file_covers_only_itself(self, tmp_path):
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
            "jobs:\n  t:\n    steps:\n      - run: uv run pytest tests/test_one.py\n"
        )
        lanes = gate.parse_lanes(tmp_path / ".github" / "workflows")
        assert lanes[0].covers_file("tests/test_one.py")
        assert not lanes[0].covers_file("tests/test_two.py")

    def test_multiline_invocation_joined(self, tmp_path):
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
            "jobs:\n  t:\n    steps:\n      - run: |\n"
            "          uv run pytest \\\n"
            "            tests/test_a.py \\\n"
            "            tests/test_b.py \\\n"
            "            -m integration --run-integration\n"
        )
        lanes = gate.parse_lanes(tmp_path / ".github" / "workflows")
        assert len(lanes) == 1
        assert lanes[0].run_integration is True
        assert lanes[0].markexpr == "integration"
        assert lanes[0].covers_file("tests/test_b.py")

    def test_quoted_markexpr_parsed_as_unit(self, tmp_path):
        """Shell quoting must survive tokenization: -m \"not integration\" is
        one shell word, and splitting naively on whitespace once corrupted it
        into a dangling 'not'."""
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
            'jobs:\n  t:\n    steps:\n      - run: uv run pytest tests/ -m "not integration"\n'
        )
        lanes = gate.parse_lanes(tmp_path / ".github" / "workflows")
        assert lanes[0].markexpr == "not integration"
        integration_item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py", markers={"integration"})
        assert not gate.item_executes_in_lane(integration_item, lanes[0])
        plain_item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py")
        assert gate.item_executes_in_lane(plain_item, lanes[0])

    def test_comment_mentioning_pytest_is_not_a_lane(self, tmp_path):
        """Comments merely mentioning an invocation carry no execution evidence."""
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
            "jobs:\n  t:\n    steps:\n"
            "      # run integration tests locally with: uv run pytest tests/test_x.py --run-integration\n"
            "      - run: echo hello\n"
        )
        lanes = gate.parse_lanes(tmp_path / ".github" / "workflows")
        assert lanes == []

    def test_k_filter_lane_ignored_for_coverage(self, tmp_path):
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
            'jobs:\n  t:\n    steps:\n      - run: uv run pytest tests/ -k "guard_trace"\n'
        )
        lanes = gate.parse_lanes(tmp_path / ".github" / "workflows")
        item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py")
        assert not gate.item_executes_in_lane(item, lanes[0])


class TestCoverageDecisions:
    def _lane(self, **kwargs):
        defaults = dict(workflow="ci.yml", paths=["tests/"], markexpr="", run_integration=False, has_k_filter=False)
        defaults.update(kwargs)
        return gate.Lane(**defaults)

    def test_plain_item_covered_by_plain_lane(self):
        item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py")
        assert gate.item_executes_in_lane(item, self._lane(markexpr="not integration"))

    def test_integration_item_needs_run_integration_flag(self):
        item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py", markers={"integration"})
        lane = self._lane(markexpr="integration", run_integration=True)
        assert gate.item_executes_in_lane(item, lane)
        lane_no_flag = self._lane(markexpr="integration", run_integration=False)
        assert not gate.item_executes_in_lane(item, lane_no_flag)

    def test_integration_item_collected_but_skipped_is_not_coverage(self):
        """A dir-wide lane without --run-integration collects integration items
        but skips them — collection is not execution, so it is not coverage."""
        item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py", markers={"integration"})
        assert not gate.item_executes_in_lane(item, self._lane(markexpr=""))

    def test_benchmark_item_needs_positive_benchmark_selection(self):
        item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py", markers={"benchmark"})
        assert not gate.item_executes_in_lane(item, self._lane(markexpr="not integration"))
        assert gate.item_executes_in_lane(item, self._lane(markexpr="benchmark"))

    def test_file_outside_lane_paths_not_covered(self):
        item = gate.TestItem(nodeid="tests/test_x.py::test_y", file="tests/test_x.py")
        lane = self._lane(paths=["tests/test_other.py"])
        assert not gate.item_executes_in_lane(item, lane)


class TestNegativeControls:
    def test_unregistered_plain_test_detected(self, tmp_path):
        """The core negative control: a test file no lane mentions must fail the gate."""
        tree = _write_fixture_tree(
            tmp_path,
            workflow_text="jobs:\n  t:\n    steps:\n      - run: uv run pytest tests/test_registered.py\n",
            test_files={"test_registered.py": PLAIN_TEST, "test_orphan.py": PLAIN_TEST},
        )
        lanes = gate.parse_lanes(tree / ".github" / "workflows")
        items = gate.scan_tests(tree / "tests", tree)
        uncovered = gate.find_uncovered(items, lanes, [])
        assert [item.nodeid for item in uncovered] == ["tests/test_orphan.py::test_plain"]

    def test_unregistered_integration_test_detected(self, tmp_path):
        """The 2026-12-02 incident shape: integration-marked, in a dir-covered file,
        but every lane either deselects or skips it."""
        tree = _write_fixture_tree(
            tmp_path,
            workflow_text=SIMPLE_WORKFLOW,
            test_files={"test_x.py": INTEGRATION_TEST},
        )
        lanes = gate.parse_lanes(tree / ".github" / "workflows")
        items = gate.scan_tests(tree / "tests", tree)
        uncovered = gate.find_uncovered(items, lanes, [])
        assert len(uncovered) == 1

    def test_integration_lane_covers_integration_test(self, tmp_path):
        workflow = (
            SIMPLE_WORKFLOW
            + "\n# second workflow content merged for fixture simplicity:\n"
        )
        tree = _write_fixture_tree(
            tmp_path,
            workflow_text=workflow,
            test_files={"test_x.py": INTEGRATION_TEST},
        )
        (tree / ".github" / "workflows" / "native.yml").write_text(
            "jobs:\n  t:\n    steps:\n      - run: uv run pytest tests/test_x.py -m integration --run-integration\n"
        )
        lanes = gate.parse_lanes(tree / ".github" / "workflows")
        items = gate.scan_tests(tree / "tests", tree)
        assert gate.find_uncovered(items, lanes, []) == []

    def test_exemption_suppresses_but_must_be_wellformed(self, tmp_path):
        tree = _write_fixture_tree(
            tmp_path,
            workflow_text="jobs:\n  t:\n    steps:\n      - run: uv run pytest tests/test_registered.py\n",
            test_files={"test_registered.py": PLAIN_TEST, "test_orphan.py": PLAIN_TEST},
        )
        lanes = gate.parse_lanes(tree / ".github" / "workflows")
        items = gate.scan_tests(tree / "tests", tree)
        exemption = gate.Exemption(
            nodeid_prefix="tests/test_orphan.py", reason="requires hardware HSM", owner="sec-ops", review_date="2027-01-01"
        )
        assert gate.find_uncovered(items, lanes, [exemption]) == []

    def test_exemption_missing_fields_rejected(self, tmp_path):
        path = tmp_path / "exemptions.yaml"
        path.write_text("- nodeid: tests/test_x.py\n  reason: incomplete entry\n")
        _, problems = gate.load_exemptions(path)
        assert problems and "owner" in problems[0]

    def test_exemption_malformed_yaml_structure_rejected(self, tmp_path):
        path = tmp_path / "exemptions.yaml"
        path.write_text("not-a-list: true\n")
        _, problems = gate.load_exemptions(path)
        assert problems

    def test_benchmark_only_lane_leaves_plain_benchmark_uncovered(self, tmp_path):
        benchmark_test = "import pytest\n\n@pytest.mark.benchmark\ndef test_llm():\n    pass\n"
        tree = _write_fixture_tree(
            tmp_path,
            workflow_text=SIMPLE_WORKFLOW,
            test_files={"test_x.py": benchmark_test},
        )
        lanes = gate.parse_lanes(tree / ".github" / "workflows")
        items = gate.scan_tests(tree / "tests", tree)
        assert len(gate.find_uncovered(items, lanes, [])) == 1
        (tree / ".github" / "workflows" / "bench.yml").write_text(
            "jobs:\n  t:\n    steps:\n      - run: uv run pytest -m benchmark tests/test_x.py\n"
        )
        lanes = gate.parse_lanes(tree / ".github" / "workflows")
        assert gate.find_uncovered(items, lanes, []) == []


class TestRepoSuite:
    def test_repo_suite_is_fully_registered(self):
        """The gate itself: every test item in this repository executes in at
        least one GitHub Actions lane (or carries a documented exemption)."""
        lanes = gate.parse_lanes(REPO_ROOT / ".github" / "workflows")
        items = gate.scan_tests(REPO_ROOT / "tests", REPO_ROOT)
        exemptions, problems = gate.load_exemptions(REPO_ROOT / "tests" / "lane_registration_exemptions.yaml")
        assert not problems, f"exemption file problems: {problems}"
        uncovered = gate.find_uncovered(items, lanes, exemptions)
        assert uncovered == [], (
            f"{len(uncovered)} test items execute in no CI lane: "
            + ", ".join(item.nodeid for item in uncovered[:5])
        )

    def test_checker_cli_exit_zero_on_repo(self):
        assert gate.main(["--repo-root", str(REPO_ROOT)]) == 0

    def test_gate_inventories_a_meaningful_share_of_the_suite(self):
        """Guard against the scanner silently missing most of the suite — an
        empty inventory would vacuously 'pass' the gate."""
        items = gate.scan_tests(REPO_ROOT / "tests", REPO_ROOT)
        assert len(items) > 5000, f"only {len(items)} items inventoried — scanner regression?"

    def test_gate_finds_the_real_lanes(self):
        lanes = gate.parse_lanes(REPO_ROOT / ".github" / "workflows")
        workflows = {lane.workflow for lane in lanes}
        assert "ci.yml" in workflows
        assert "native-real-core.yml" in workflows

    def test_exemption_file_entries_all_used_or_file_absent(self):
        """Exemptions that match nothing are stale documentation — flag them."""
        path = REPO_ROOT / "tests" / "lane_registration_exemptions.yaml"
        exemptions, problems = gate.load_exemptions(path)
        assert not problems
        if not exemptions:
            return
        items = gate.scan_tests(REPO_ROOT / "tests", REPO_ROOT)
        lanes = gate.parse_lanes(REPO_ROOT / ".github" / "workflows")
        for exemption in exemptions:
            matching = [item for item in items if item.nodeid.startswith(exemption.nodeid_prefix)]
            assert matching, f"exemption for {exemption.nodeid_prefix} matches no test item — stale?"
            still_uncovered = [
                item for item in matching if not any(gate.item_executes_in_lane(item, lane) for lane in lanes)
            ]
            assert still_uncovered, (
                f"exemption for {exemption.nodeid_prefix} is unnecessary — items are lane-covered now; remove it"
            )

"""CI lane registration completeness gate for the pytest suite.

Every test item under ``tests/`` must actually *execute* in at least one
GitHub Actions lane. The 2026-12-02 incident — integration-marked tests
that were failing locally but belonged to no CI lane — is the structural
problem this gate prevents from recurring: a test that no lane selects
is invisible to CI, so "CI green" silently stops meaning what it should.

The checker works in three passes:

1. workflow inventory: every pytest invocation in ``.github/workflows/*.yml``
   becomes a lane with its path arguments, ``-m`` marker expression and
   ``--run-integration`` flag. Lanes using ``-k`` are ignored: they are
   subset selectors that can never be the *only* coverage an item has in
   a healthy configuration, and treating them as coverage would hide gaps.
2. test inventory: a static AST scan of ``tests/test_*.py`` yields every
   test item with its effective markers (module ``pytestmark``, class-level
   marks and decorators cascade).
3. coverage check: an item is covered when at least one lane includes its
   file (or exact node id), the lane's marker expression selects it, and
   the lane's execution conditions unskip it — integration-marked items
   need ``--run-integration``, benchmark-marked items need a marker
   expression that positively mentions ``benchmark``.

Intentional exceptions live in ``tests/lane_registration_exemptions.yaml``
with mandatory reason/owner/review date. An exemption is a documented
decision, never silence.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
TESTS_DIR = REPO_ROOT / "tests"
EXEMPTIONS_FILE = TESTS_DIR / "lane_registration_exemptions.yaml"

REGISTERED_MARKERS = {"integration", "benchmark"}


@dataclass
class Lane:
    """One pytest invocation extracted from a workflow."""

    workflow: str
    paths: list[str]  # positional test path / node-id arguments
    markexpr: str
    run_integration: bool
    has_k_filter: bool

    def covers_file(self, relpath: str) -> bool:
        for path in self.paths:
            base = path.split("::")[0].rstrip("/")
            if base.endswith("/") or base == "tests" or base == "tests/":
                if relpath.startswith(base.rstrip("/") + "/"):
                    return True
            if "::" not in path and relpath == base:
                return True
            if base in ("tests", "tests/") and relpath.startswith("tests/"):
                return True
        return False

    def covers_node(self, nodeid: str) -> bool:
        return any("::" in path and nodeid.startswith(path.split("[")[0]) for path in self.paths)


@dataclass
class TestItem:
    nodeid: str
    file: str
    markers: set[str] = field(default_factory=set)


def _extract_pytest_invocations(workflow_text: str) -> list[list[str]]:
    """Flatten each workflow run block into shell words of pytest invocations."""
    invocations: list[list[str]] = []
    # join line continuations inside run blocks
    text = workflow_text.replace("\\\n", " ")
    for match in re.finditer(r"(?:uv run pytest|python(?:3)? -m pytest)\s+([^\n&|;]+)", text):
        words = match.group(1).split()
        invocations.append(words)
    return invocations


def parse_lanes(workflows_dir: Path) -> list[Lane]:
    lanes: list[Lane] = []
    for workflow in sorted(workflows_dir.glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        for words in _extract_pytest_invocations(text):
            paths: list[str] = []
            markexpr = ""
            run_integration = False
            has_k = False
            i = 0
            while i < len(words):
                word = words[i]
                if word in ("-m", "--markexpr") and i + 1 < len(words):
                    markexpr = words[i + 1].strip("\"'")
                    i += 2
                    continue
                if word.startswith("-m") and len(word) > 2:
                    markexpr = word[2:].strip("\"'")
                    i += 1
                    continue
                if word == "--run-integration":
                    run_integration = True
                    i += 1
                    continue
                if word == "-k":
                    has_k = True
                    i += 2
                    continue
                if word.startswith("-k"):
                    has_k = True
                    i += 1
                    continue
                if word.startswith("tests"):
                    paths.append(word)
                i += 1
            if paths:
                lanes.append(
                    Lane(
                        workflow=workflow.name,
                        paths=paths,
                        markexpr=markexpr,
                        run_integration=run_integration,
                        has_k_filter=has_k,
                    )
                )
    return lanes


def marker_expr_selects(markexpr: str, markers: set[str]) -> bool:
    """Evaluate a pytest -m expression against a marker set.

    Supports the small grammar this repository uses: bare marker names,
    ``not``, ``and``, ``or`` and parentheses. Unknown tokens fail closed
    (the item is treated as not selected), because an unevaluable lane
    must never count as coverage.
    """
    if not markexpr:
        return True
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*|\(|\)", markexpr)
    if not tokens:
        return False
    pos = 0

    def parse_or() -> bool:
        nonlocal pos
        value = parse_and()
        while pos < len(tokens) and tokens[pos] == "or":
            pos += 1
            value = parse_and() or value
        return value

    def parse_and() -> bool:
        nonlocal pos
        value = parse_not()
        while pos < len(tokens) and tokens[pos] == "and":
            pos += 1
            value = parse_not() and value
        return value

    def parse_not() -> bool:
        nonlocal pos
        if pos < len(tokens) and tokens[pos] == "not":
            pos += 1
            return not parse_not()
        return parse_atom()

    def parse_atom() -> bool:
        nonlocal pos
        if pos >= len(tokens):
            return False
        token = tokens[pos]
        if token == "(":
            pos += 1
            value = parse_or()
            if pos < len(tokens) and tokens[pos] == ")":
                pos += 1
            return value
        pos += 1
        return token in markers

    try:
        result = parse_or()
    except (IndexError, RecursionError):
        return False
    return result


def _names_of_pytestmark(assign: ast.Assign) -> list[str]:
    marks: list[str] = []
    value = assign.value
    nodes = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
    for node in nodes:
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "pytest"
        ):
            marks.append(node.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            if (
                isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "pytest"
            ):
                marks.append(func.attr)
    return marks


def _marks_from_decorators(decorators: list[ast.expr]) -> set[str]:
    marks: set[str] = set()
    for deco in decorators:
        target = deco.func if isinstance(deco, ast.Call) else deco
        # @pytest.mark.<name> or @pytest.mark.<name>(...)
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "mark"
            and isinstance(target.value.value, ast.Name)
            and target.value.value.id == "pytest"
        ):
            marks.add(target.attr)
    return marks


def scan_test_file(path: Path, repo_root: Path) -> list[TestItem]:
    """Yield test items with effective markers via static AST analysis."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    relpath = path.relative_to(repo_root).as_posix()
    module_marks: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            module_marks.update(_names_of_pytestmark(node))
    items: list[TestItem] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
            marks = module_marks | _marks_from_decorators(node.decorator_list)
            items.append(TestItem(nodeid=f"{relpath}::{node.name}", file=relpath, markers=marks))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            class_marks = set(module_marks) | _marks_from_decorators(node.decorator_list)
            for sub in node.body:
                if isinstance(sub, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "pytestmark" for t in sub.targets
                ):
                    class_marks.update(_names_of_pytestmark(sub))
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name.startswith("test"):
                    marks = class_marks | _marks_from_decorators(sub.decorator_list)
                    items.append(
                        TestItem(nodeid=f"{relpath}::{node.name}::{sub.name}", file=relpath, markers=marks)
                    )
    return items


def scan_tests(tests_dir: Path, repo_root: Path) -> list[TestItem]:
    items: list[TestItem] = []
    for path in sorted(tests_dir.glob("test_*.py")):
        items.extend(scan_test_file(path, repo_root))
    return items


def item_executes_in_lane(item: TestItem, lane: Lane) -> bool:
    if lane.has_k_filter:
        return False
    if not (lane.covers_file(item.file) or lane.covers_node(item.nodeid)):
        return False
    if not marker_expr_selects(lane.markexpr, item.markers):
        return False
    if "integration" in item.markers and not lane.run_integration:
        return False
    if "benchmark" in item.markers:
        positive = "benchmark" in lane.markexpr and "not benchmark" not in lane.markexpr
        if not positive:
            return False
    return True


@dataclass
class Exemption:
    nodeid_prefix: str
    reason: str
    owner: str
    review_date: str


def load_exemptions(path: Path) -> tuple[list[Exemption], list[str]]:
    problems: list[str] = []
    if not path.is_file():
        return [], []
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return [], []
    if not isinstance(data, list):
        return [], ["exemptions file must be a YAML list"]
    exemptions: list[Exemption] = []
    for index, entry in enumerate(data):
        if not isinstance(entry, dict):
            problems.append(f"exemption {index} must be a mapping")
            continue
        missing = [key for key in ("nodeid", "reason", "owner", "review_date") if not entry.get(key)]
        if missing:
            problems.append(f"exemption {index} missing required fields: {', '.join(missing)}")
            continue
        exemptions.append(
            Exemption(
                nodeid_prefix=str(entry["nodeid"]),
                reason=str(entry["reason"]),
                owner=str(entry["owner"]),
                review_date=str(entry["review_date"]),
            )
        )
    return exemptions, problems


def find_uncovered(
    items: list[TestItem], lanes: list[Lane], exemptions: list[Exemption]
) -> list[TestItem]:
    uncovered: list[TestItem] = []
    for item in items:
        if any(lane for lane in lanes if item_executes_in_lane(item, lane)):
            continue
        if any(item.nodeid.startswith(exemption.nodeid_prefix) for exemption in exemptions):
            continue
        uncovered.append(item)
    return uncovered


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--json", action="store_true", help="emit machine-readable coverage report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.repo_root.resolve()
    lanes = parse_lanes(root / ".github" / "workflows")
    items = scan_tests(root / "tests", root)
    exemptions, problems = load_exemptions(root / "tests" / "lane_registration_exemptions.yaml")
    uncovered = find_uncovered(items, lanes, exemptions)

    if args.json:
        import json

        print(
            json.dumps(
                {
                    "lanes": len(lanes),
                    "items": len(items),
                    "exemptions": len(exemptions),
                    "exemption_problems": problems,
                    "uncovered": [item.nodeid for item in uncovered],
                },
                indent=2,
            )
        )
    for problem in problems:
        print(f"exemption problem: {problem}", file=sys.stderr)
    if uncovered:
        print(f"lane registration gate: {len(uncovered)} test item(s) execute in no CI lane:", file=sys.stderr)
        for item in uncovered[:50]:
            print(f"  {item.nodeid}", file=sys.stderr)
        if len(uncovered) > 50:
            print(f"  … and {len(uncovered) - 50} more", file=sys.stderr)
        return 1
    if problems:
        return 1
    print(f"lane registration gate ok: {len(items)} items covered across {len(lanes)} lanes")
    return 0


if __name__ == "__main__":
    sys.exit(main())

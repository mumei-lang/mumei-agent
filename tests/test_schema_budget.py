"""Tests for the standalone schema-family budget."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INVENTORY_PATH = REPO_ROOT / "inventory" / "schema-budget.v1.json"
CHECKER_PATH = REPO_ROOT / "scripts" / "check_schema_budget.py"
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from check_schema_budget import check_schema_budget  # noqa: E402


def _temporary_repo(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    repo_root = tmp_path / "repo"
    schema_dir = repo_root / "schema"
    inventory_dir = repo_root / "inventory"
    schema_dir.mkdir(parents=True)
    inventory_dir.mkdir()

    for schema_path in (REPO_ROOT / "schema").glob("*.schema.json"):
        shutil.copy2(schema_path, schema_dir / schema_path.name)

    inventory = json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))
    return repo_root, inventory


def _write_inventory(repo_root: Path, inventory: dict[str, Any]) -> None:
    inventory_path = repo_root / "inventory" / "schema-budget.v1.json"
    inventory_path.write_text(json.dumps(inventory, indent=2), encoding="utf-8")


def test_real_repository_schema_budget_passes() -> None:
    inventory = json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))

    assert check_schema_budget(REPO_ROOT, inventory) == []


def test_rejects_unregistered_schema(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    (repo_root / "schema" / "extra.schema.json").write_text("{}", encoding="utf-8")

    errors = check_schema_budget(repo_root, inventory)

    assert "unregistered schema files: schema/extra.schema.json" in errors


def test_rejects_missing_registered_schema(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    missing_file = inventory["schemas"][0]["file"]
    (repo_root / missing_file).unlink()

    errors = check_schema_budget(repo_root, inventory)

    assert f"registered schema files not found: {missing_file}" in errors


def test_rejects_duplicate_registered_schema(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    inventory["schemas"].append(inventory["schemas"][0].copy())

    errors = check_schema_budget(repo_root, inventory)

    assert "schemas contains duplicate file entries" in errors


def test_rejects_missing_status_with_index_and_file(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    schema = inventory["schemas"][0]
    schema.pop("status")

    errors = check_schema_budget(repo_root, inventory)

    assert any(
        "schemas[0]" in error
        and schema["file"] in error
        and "status None" in error
        for error in errors
    )


def test_rejects_unknown_status_with_index_and_file(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    schema = inventory["schemas"][0]
    schema["status"] = "experimental"

    errors = check_schema_budget(repo_root, inventory)

    assert any(
        "schemas[0]" in error
        and schema["file"] in error
        and "status 'experimental'" in error
        for error in errors
    )


def test_rejects_active_count_over_budget(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    active_count = sum(schema["status"] == "active" for schema in inventory["schemas"])
    expected_max_active = active_count + 1
    last_history_index = len(inventory["budget_history"]) - 1
    inventory["max_active"] = expected_max_active
    inventory["budget_history"][last_history_index]["max_active"] = expected_max_active

    errors = check_schema_budget(repo_root, inventory)

    assert (
        f"active schema count {active_count} does not equal "
        f"max_active {expected_max_active}"
    ) in errors


def test_legitimate_schema_budget_raise_passes(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    extra_schema = "schema/extra.schema.json"
    (repo_root / extra_schema).write_text("{}", encoding="utf-8")
    inventory["schemas"].append(
        {"file": extra_schema, "family": "extra", "status": "active"}
    )
    raised_max_active = sum(
        schema["status"] == "active" for schema in inventory["schemas"]
    )
    inventory["max_active"] = raised_max_active
    inventory["budget_history"].append(
        {"max_active": raised_max_active, "reason": "test raise"}
    )

    assert check_schema_budget(repo_root, inventory) == []


def test_rejects_empty_history_reason(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    last_history_index = len(inventory["budget_history"]) - 1
    inventory["budget_history"][last_history_index]["reason"] = ""

    errors = check_schema_budget(repo_root, inventory)

    assert (
        f"budget_history[{last_history_index}].reason must be a non-empty string"
    ) in errors


def test_rejects_missing_history_reason(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    last_history_index = len(inventory["budget_history"]) - 1
    inventory["budget_history"][last_history_index].pop("reason")

    errors = check_schema_budget(repo_root, inventory)

    assert (
        f"budget_history[{last_history_index}].reason must be a non-empty string"
    ) in errors


def test_rejects_last_history_budget_mismatch(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    inventory["budget_history"][-1]["max_active"] -= 1

    errors = check_schema_budget(repo_root, inventory)

    assert "last budget_history max_active does not match max_active" in errors


def test_cli_uses_default_inventory_path(tmp_path: Path) -> None:
    repo_root, inventory = _temporary_repo(tmp_path)
    _write_inventory(repo_root, inventory)

    result = subprocess.run(
        [sys.executable, str(CHECKER_PATH), "--repo-root", str(repo_root)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "schema budget ok"

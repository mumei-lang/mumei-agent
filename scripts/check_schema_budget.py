#!/usr/bin/env python3
"""Validate the registered schema-family budget."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]


def check_schema_budget(repo_root: Path, inventory: dict[str, Any]) -> list[str]:
    if not isinstance(inventory, dict):
        return ["inventory must be an object"]

    errors: list[str] = []
    schemas = inventory.get("schemas")
    if not isinstance(schemas, list):
        schemas = []
        errors.append("schemas must be an array")

    registered_files: list[str] = []
    active_count = 0
    for index, schema in enumerate(schemas):
        if not isinstance(schema, dict):
            errors.append(f"schemas[{index}] file '<missing file>' must be an object")
            continue

        file_name = schema.get("file")
        if not isinstance(file_name, str):
            errors.append(f"schemas[{index}].file must be a string")
            file_label = f"<invalid file: {file_name!r}>"
        else:
            registered_files.append(file_name)
            file_label = file_name

        status = schema.get("status")
        if status not in ("active", "deprecated"):
            errors.append(
                f"schemas[{index}] file {file_label!r} has status {status!r}; "
                "expected 'active' or 'deprecated'"
            )
        elif status == "active":
            active_count += 1

    registered_set = set(registered_files)
    if len(registered_files) != len(registered_set):
        errors.append("schemas contains duplicate file entries")

    schema_directory = repo_root / "schema"
    if not schema_directory.is_dir():
        errors.append("schema directory does not exist")
    else:
        actual_files = {
            path.relative_to(repo_root).as_posix()
            for path in schema_directory.glob("*.schema.json")
            if path.is_file()
        }
        unregistered = sorted(actual_files - registered_set)
        missing = sorted(registered_set - actual_files)
        if unregistered:
            errors.append(f"unregistered schema files: {', '.join(unregistered)}")
        if missing:
            errors.append(f"registered schema files not found: {', '.join(missing)}")

    max_active = inventory.get("max_active")
    if not isinstance(max_active, int) or isinstance(max_active, bool):
        errors.append("max_active must be an integer")
    elif active_count != max_active:
        errors.append(f"active schema count {active_count} does not equal max_active {max_active}")

    history = inventory.get("budget_history")
    if not isinstance(history, list) or not history:
        errors.append("budget_history must have a final object entry")
    else:
        for index, entry in enumerate(history):
            if not isinstance(entry, dict):
                errors.append(f"budget_history[{index}] must be an object")
                continue

            entry_max_active = entry.get("max_active")
            if not isinstance(entry_max_active, int) or isinstance(
                entry_max_active, bool
            ):
                errors.append(f"budget_history[{index}].max_active must be an integer")

            reason = entry.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                errors.append(
                    f"budget_history[{index}].reason must be a non-empty string"
                )

        if isinstance(history[-1], dict) and history[-1].get("max_active") != max_active:
            errors.append("last budget_history max_active does not match max_active")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--inventory",
        type=Path,
        default=Path("inventory/schema-budget.v1.json"),
        help="inventory JSON path, relative to --repo-root unless absolute",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="repository root containing schema/",
    )
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    inventory_path = args.inventory
    if not inventory_path.is_absolute():
        inventory_path = repo_root / inventory_path

    try:
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot load inventory: {exc}", file=sys.stderr)
        return 1

    errors = check_schema_budget(repo_root, inventory)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    print("schema budget ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

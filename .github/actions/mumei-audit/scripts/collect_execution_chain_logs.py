#!/usr/bin/env python3
"""Collect mumei execution-chain logs into the audit action artifact.

mumei verify invocations append hash-chained entries to
``.mumei/execution-log.jsonl`` relative to each invocation's working
directory. The audit pipeline does not control those working directories,
so this script scans the caller workspace after the audit and stages every
log it finds into the evidence artifact under ``execution-chain/``,
preserving enough path context for the consumer to treat each log as its
own independent chain. Values reported are entry counts and file presence
only; no secret material is read or written.
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

SCHEMA = "mumei.execution-chain-collection/v1"


def _write_outputs(path: str, values: dict[str, object]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def find_execution_logs(workspace: Path) -> list[Path]:
    logs = []
    for candidate in sorted(workspace.rglob("execution-log.jsonl")):
        if candidate.parent.name != ".mumei":
            continue
        if not candidate.is_file() or candidate.is_symlink():
            continue
        if candidate.stat().st_size == 0:
            continue
        logs.append(candidate)
    return logs


def count_entries(log_path: Path) -> int:
    count = 0
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            count += 1
    return count


def collect(workspace: Path, state_dir: Path) -> dict[str, object]:
    logs = find_execution_logs(workspace)
    total_entries = 0
    staged: list[dict[str, object]] = []
    target_root = state_dir / "execution-chain"
    for index, log in enumerate(logs):
        entries = count_entries(log)
        total_entries += entries
        try:
            relative = log.parent.parent.relative_to(workspace)
            label = str(relative).replace("/", "__") or "root"
        except ValueError:
            label = f"log{index}"
        if label in (".", ""):
            label = "root"
        target_dir = target_root / label
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(log, target_dir / "execution-log.jsonl")
        staged.append({"label": label, "entries": entries})
    manifest = {
        "schema": SCHEMA,
        "chains": staged,
        "total_entries": total_entries,
        "note": "each label is an independent chain rooted at its own verify working directory",
    }
    if staged:
        (target_root / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--github-output", default="")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    state_dir = Path(args.state_dir)
    manifest = collect(workspace, state_dir)
    _write_outputs(
        args.github_output,
        {
            "execution_log_entries": manifest["total_entries"],
            "execution_log_chain_count": len(manifest["chains"]),
        },
    )
    print(
        f"execution chain collection: {len(manifest['chains'])} chain(s), "
        f"{manifest['total_entries']} entries"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

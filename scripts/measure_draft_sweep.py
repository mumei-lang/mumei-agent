#!/usr/bin/env python3
"""Compare fixed draft omissions and paste-back against the reviewed baseline."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent.draft_sweep import sweep
from agent.paste_back_measurement import load_json

BASELINE = Path(__file__).resolve().parents[1] / "tests/fixtures/draft_sweep.json"


class _Parser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        self.exit(2, f"{self.prog}: invalid arguments or baseline; see --help\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="measure_draft_sweep.py", description=__doc__)
    parser.add_argument("mumei_root", type=Path, help="trusted checkout with the original sources")
    parser.add_argument("mumei_bin", type=Path, help="absolute path to a trusted verifier executable")
    args = parser.parse_args(argv)
    try:
        result = sweep(args.mumei_root, args.mumei_bin, load_json(BASELINE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        parser.error("invalid baseline or tool path")
    print(json.dumps(result, indent=2))
    return int(result["regressions"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Run the baseline paste-back measurement on a trusted fixture corpus."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent.paste_back_measurement import load_json, measure

DEFAULT_CORPUS = Path(__file__).resolve().parents[1] / "tests/fixtures/paste_back/corpus.json"


class _Parser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        # argparse's default error text echoes invalid arguments verbatim.
        self.exit(2, f"{self.prog}: invalid arguments or corpus; see --help\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="measure_paste_back.py", description=__doc__)
    parser.add_argument("corpus", type=Path, nargs="?", default=DEFAULT_CORPUS,
                        help="trusted corpus JSON (default: checked-in baseline)")
    parser.add_argument("--mumei-bin", type=Path, help="absolute path to a trusted Mumei binary")
    parser.add_argument("--lean-bin", type=Path, help="absolute path to a trusted Lean binary")
    args = parser.parse_args(argv)
    try:
        if not args.corpus.is_file():
            raise ValueError("corpus must be a regular file")
        corpus = load_json(args.corpus.read_text(encoding="utf-8"))
        result = measure(corpus, mumei_bin=args.mumei_bin, lean_bin=args.lean_bin)
    except (OSError, ValueError):
        parser.error("invalid corpus or tool paths")
    print(json.dumps(result, indent=2))
    return int(result["overall"]["expectations"]["mismatched"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())

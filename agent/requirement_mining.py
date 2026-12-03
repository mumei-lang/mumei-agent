"""Deterministic requirement mining for Specification Discovery candidates.

Mines atomic requirement *candidates* from Markdown/plain-text input using
fixed lexical rules — no LLM, no inference beyond modal-verb detection.
The output is the requirements-file format consumed by
``extract-spec --requirements-file`` (#1484).

Trust boundary: mined candidates are discovery input for human review,
never approved specifications. Explicit-modal candidates start as
``needs_review``; weak-modal ones as ``assumed``. Nothing mined here is
ever ``formalized`` — that status requires a validated clause link, which
mining does not produce.

Fail-closed rules: unreadable/non-text input, empty extraction and
duplicate ids are errors, not warnings. Prose without requirement markers
yields zero candidates and therefore an error — the operator must
confirm the input actually carries requirements rather than silently
accepting an empty artifact.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict

from agent.requirement_traceability import RequirementInput, TraceabilityError, validate_requirement_input

# Strong obligation/prohibition markers -> explicit requirement candidates.
STRONG_MARKERS = (
    "must not", "shall not", "must", "shall",
    "is required to", "are required to", "never", "always",
)
# Weak expectation markers -> inferred assumptions.
WEAK_MARKERS = ("should not", "should", "is expected to", "are expected to", "ought")

_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _strip_markdown_inline(text: str) -> str:
    text = re.sub(r"`[^`]*`", lambda m: m.group(0)[1:-1], text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    return text.strip()


def _classify(sentence: str) -> str | None:
    lowered = sentence.lower()
    for marker in STRONG_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", lowered):
            return "needs_review"
    for marker in WEAK_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", lowered):
            return "assumed"
    return None


def mine_requirements_text(text: str, *, source_name: str) -> list[RequirementInput]:
    """Mine atomic requirement candidates from Markdown/plain text.

    One candidate per sentence carrying a modal marker, in document order,
    with stable sequential ids (REQ-001, REQ-002, ...) and line-level
    source references. Headings, code-fence content, blank lines and HTML
    comments are not mined.
    """
    if not isinstance(text, str) or not text.strip():
        raise TraceabilityError("input text is empty — nothing to mine")

    candidates: list[RequirementInput] = []
    in_fence = False
    seq = 0
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped or _HEADING.match(raw_line) or stripped.startswith("<!--"):
            continue
        body = _BULLET.sub("", raw_line)
        body = _strip_markdown_inline(body)
        for sentence in _SENTENCE_SPLIT.split(body):
            sentence = sentence.strip()
            if len(sentence) < 8:
                continue
            status = _classify(sentence)
            if status is None:
                continue
            seq += 1
            candidates.append(
                RequirementInput(
                    requirement_id=f"REQ-{seq:03d}",
                    source=f"{source_name}#L{lineno}",
                    extracted_text=sentence,
                    status=status,
                )
            )

    if not candidates:
        raise TraceabilityError(
            "no requirement candidates found — input carries no modal markers; "
            "refusing to emit an empty artifact"
        )
    for candidate in candidates:
        validate_requirement_input(candidate)
    ids = [c.requirement_id for c in candidates]
    if len(set(ids)) != len(ids):
        raise TraceabilityError("duplicate requirement ids produced — mining output is inconsistent")
    return candidates


def mine_requirements_file(path: str) -> list[RequirementInput]:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise TraceabilityError(f"cannot read mining input: {exc}") from exc
    if "\x00" in text:
        raise TraceabilityError("input contains NUL bytes — not a text document")
    return mine_requirements_text(text, source_name=path)


def candidates_to_json(candidates: list[RequirementInput]) -> str:
    """Serialize candidates to the requirements-file JSON format (#1484)."""
    payload = []
    for candidate in candidates:
        entry = asdict(candidate)
        if not entry.get("linked_clauses"):
            entry.pop("linked_clauses", None)  # mining never produces clause links
        if entry["status"] is None:
            entry.pop("status")
        for key in ("approval_actor", "rationale"):
            if entry[key] is None:
                entry.pop(key)
        payload.append(entry)
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def build_parser(parser):
    parser.add_argument("--input", required=True, help="Markdown/plain-text file to mine")
    parser.add_argument("--output", required=True, help="Output path for the requirements-file JSON")
    return parser


def main(args) -> None:
    import sys
    from pathlib import Path

    try:
        candidates = mine_requirements_file(args.input)
    except TraceabilityError as exc:
        print(f"Error: requirement mining failed: {exc}", file=sys.stderr)
        sys.exit(1)
    output_path = Path(args.output).expanduser()
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(candidates_to_json(candidates), encoding="utf-8")
    except OSError as exc:
        print(f"Error: cannot write requirements file: {exc}", file=sys.stderr)
        sys.exit(1)
    print(
        f"Mined {len(candidates)} requirement candidates written to {args.output} "
        "(discovery candidates — human review required before use)"
    )

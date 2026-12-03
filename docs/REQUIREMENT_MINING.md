# Requirement mining (Specification Discovery candidates)

`python -m agent mine-requirements` turns Markdown/plain-text input into
atomic requirement *candidates* in the requirements-file format consumed
by `extract-spec --requirements-file` (#1484).

## Trust boundary

Mined output is **discovery input for human review, not approved
specification**. The miner is deliberately deterministic and lexical: it
detects modal obligation language, it does not understand the text.

- strong markers (`must`, `shall`, `must not`, `shall not`,
  `is/are required to`, `never`, `always`) → status `needs_review`
- weak markers (`should`, `should not`, `is/are expected to`, `ought`)
  → status `assumed`
- nothing is ever mined as `formalized` — that status requires a
  validated clause link, which mining does not produce
- approval of any mined candidate is a human decision recorded later in
  the traceability artifact, never a mining output

## Mining rules

- one candidate per sentence carrying a modal marker, in document order
- stable sequential ids (`REQ-001`, `REQ-002`, ...) with line-level
  source references (`path#L<n>`) so every candidate traces back to the
  input text
- ATX headings, fenced code blocks, blank lines and HTML comments are
  not mined; inline markdown (bold, code spans, links) is stripped
- bullet and numbered-list lines are mined with their marker removed

## Fail-closed behavior

- empty input, unreadable files, non-text (NUL bytes) → error exit 1
- input with no modal markers yields **zero candidates and an error**:
  the operator must confirm the input actually carries requirements
  rather than silently accepting an empty artifact. Unrelated prose
  never fabricates candidates
- malformed output (duplicate ids, invalid entries) is impossible by
  construction and validated anyway

## Usage

```bash
python -m agent mine-requirements --input requirements.md --output requirements.json
python -m agent extract-spec --text-file requirements.md --output spec.json \
  --requirements-file requirements.json --traceability-output traceability.json
```

The mined candidates then appear in the traceability artifact as
`needs_review`/`assumed` entries — visibly unapproved — until a human
reviews them.

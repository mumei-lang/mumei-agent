# Specification Discovery pipeline

`python -m agent discover-spec` chains the deterministic miner (#1486)
with spec acquisition and traceability emission (#1477/#1484) behind one
additive command:

```bash
python -m agent discover-spec --input requirements.md --output-dir out/ \
  [--spec-file spec.json] [--reviewed-requirements overlay.json]
```

Outputs in `--output-dir`: `requirements.json` (mined candidates),
`spec.json` (the spec used), `traceability.json`
(`mumei-agent.requirement-traceability/v1`).

## Why a wrapper, not a single extraction CLI

Mining is lexical and deterministic, extraction is LLM-dependent, and
traceability validation is structural. Folding all three into one CLI
would conflate distinct failure domains: a mining failure (no modal
markers), an extraction failure (LLM/backend) and a validation failure
(dangling clause link) need unambiguous attribution. The wrapper stages
each step and names the failing stage in its error.

## Trust boundary

The chain produces **discovery/refinement evidence, not approved
specification evidence**:

- mined candidates stay `needs_review`/`assumed`; nothing is
  auto-approved (`approval.state` is `unreviewed` throughout unless a
  reviewer explicitly records otherwise)
- the only path to `formalized` is the reviewer-controlled overlay
  (`--reviewed-requirements`) supplying clause links — and the emitter
  still validates each link verbatim against the spec
- reviewer-supplied links supersede the mined status (the emitter
  derives `formalized`); a reviewer can also set `status` explicitly,
  e.g. `unformalized` for a recognized-but-not-yet-formalized candidate
- overlay entries cannot change identity fields (id, source, extracted
  text); unknown ids are an error, so a typo never silently drops a link

## Fail-closed pipeline

All stages run in a temporary staging directory. Outputs move into
`--output-dir` only after the final artifact passes `validate_artifact`.
Any stage failure exits 1 and leaves no partial artifacts:

- mining failure: input has no modal markers or is unreadable
- overlay failure: unknown id or malformed file
- extraction failure: LLM/backend error (in-process `extract-spec` path)
- validation failure: dangling clause link or invalid artifact

The deterministic path (`--spec-file`) skips LLM extraction entirely and
is what the end-to-end fixture uses.

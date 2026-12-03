# Agent guidelines

These rules are for coding agents and harnesses that work in this repository (Devin, Codex, Claude Code, Cursor and others). [`.claude/CLAUDE.md`](.claude/CLAUDE.md) covers MCP setup and the forge workflow. The rules below apply in addition to it.

## Fast path

```bash
uv sync --extra test            # test extra only, matching CI; all extras pull in dashboard deps
uvx ruff==0.17.6 check         # lint baseline, pinned to match pre-commit/CI
PYTHONPATH=$PWD .venv/bin/python -m pytest -q tests/          # unit suite
```

Known gotchas:

- `uv run pytest` fails to collect tests in this repo; use `PYTHONPATH=$PWD .venv/bin/python -m pytest`. On a branch/worktree, `PYTHONPATH` must point at that checkout — the `.venv` has the main checkout installed editable.
- Tests marked `integration` need a *trusted absolute* `MUMEI_BIN` plus `--run-integration`; they silently skip otherwise. Check `-rs` skip reasons before claiming real-CLI evidence.
- Every test item must execute in at least one GitHub Actions lane — `tests/test_lane_registration.py` enforces this in the default CI lane. When you add a test file, or mark tests `integration`/`benchmark` in a file no integration lane lists, check `python3 scripts/check_test_lane_registration.py` still passes; register the file in the appropriate workflow or add a documented exemption to `tests/lane_registration_exemptions.yaml` (reason, owner and review date are mandatory).
- Optional Go tests (`tests/test_go_*.py`) need Go 1.26+ at `~/.local/go/bin` (not on PATH): `PATH="$HOME/.local/go/bin:$PATH"`.
- Parametrized tests with large inputs need short explicit `ids=` — pytest embeds values in test IDs and stalls the verbose CI run.
- Pre-commit hooks (ruff + hygiene) are configured in `.pre-commit-config.yaml`; `pre-commit install` once.

## Secrets and sensitive data

These rules follow the OWASP Logging and Secrets Management cheat sheets, CWE-200, CWE-532 and CWE-798.

- Never write a secret value to any output. That includes:
  - CLI text and JSON
  - logs, OpenTelemetry spans and attributes
  - MCP tool results and the MCP log (`MUMEI_AGENT_MCP_LOG`)
  - latent-protocol audit logs (`LATENT_PROTOCOL_AUDIT_LOG`)
  - forge/heal/audit reports, `forge_log.json` and Lean evidence directories
  - exception messages, test snapshots, PR descriptions and commit messages

  Report only whether the secret is set.
- Don't mask secrets with `***` or by showing the first or last characters. Leave the value out entirely. A mask still says something about the value, and masking rules are easy to get wrong.
- Classify every environment variable that can hold a credential as `sensitive=True` in [`agent/env_reference.py`](agent/env_reference.py). Today that is `GITHUB_TOKEN`, `LATENT_PROTOCOL_KEY`, `LLM_API_KEY` and `OPENAI_API_KEY`. The registry test fails when a name looks like a credential (TOKEN, KEY, SECRET, PASSWORD, AUTH, ...) but is neither classified as sensitive nor listed as a reviewed exception, so each new variable gets an explicit decision.
- Print URL values (for example `LLM_BASE_URL` and `OTEL_EXPORTER_OTLP_ENDPOINT`) without userinfo, query or fragment, because those parts can carry credentials. `python -m agent config` already does this.
- Only print environment variables that are in the registry. Never dump the whole environment. Passing `os.environ` to a subprocess is fine. Echoing it is not.
- Don't commit credentials. `.env` is gitignored. Keep [`.env.example`](.env.example) to placeholders.
- Tests that touch secret handling use an obviously fake sentinel value and assert that it never appears in stdout, stderr or written files.

## LLM and MCP guardrails

- Never put secret values or environment dumps into LLM prompts, sampling requests or MCP tool results. Model input and output end up in logs, reports, PR comments and evidence directories.
- Treat model output as untrusted. Don't let it pick which environment variables or files get read or printed.
- Build logs and failure messages that go to a model or into a report must have checkout-local paths redacted first, as `agent/lean_ai_proof.py` does.

## When you change an output surface

When a change adds or widens an output surface, check it against the rules above before opening the PR. Output surfaces include a command, a report field, a log line, an MCP tool, a prompt template and a JSON schema. Don't paste secret values into chat, issues, PRs or tool arguments that may be logged. To check a credential, check whether it is set.

## Adding or renaming flags and environment variables

- Read [`docs/NAMING.md`](docs/NAMING.md) before choosing a flag or environment-variable name.
- Never rename an existing name in place; add an alias and deprecate the old name; remove it only at 1.0 (after 1.0, at the next major release).
- Register every environment variable in `agent/env_reference.py` with its category, default, description, and `sensitive` classification; regenerate references with `PYTHONPATH=$PWD .venv/bin/python scripts/gen_reference_docs.py`.
- Run `PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_naming.py tests/test_reference_docs.py tests/test_config_report.py -q`.
- Use the [adding CLI flags and environment variables skill](.agents/skills/adding-cli-flags-and-env-vars/SKILL.md).

## Agent skills layout

Two skill directories exist and they serve different audiences:

- [`.github/skills/`](.github/skills/README.md) — the public skill catalog (heal, generate, forge, extract-spec, proliferate, health). These ship with the repository for agents *using* mumei-agent workflows.
- [`.agents/skills/`](.agents/skills/) — contributor-facing skills for working *on* this repository (testing recipes, authoring guides). Internal only.

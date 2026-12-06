# LLM provider fail-closed regression evidence (2026-12-06)

## Scope

This note vendors the raw regression-test evidence requested for the #1684
fail-closed behavior at source commit
`d2dedf7901fda84b416241375f0f53faadb8c20c`. The tests were rerun on that exact
commit with `LLM_API_KEY` and `OPENAI_API_KEY` explicitly empty. No live
provider, credential, or secret value was used.

## Reproduced regression coverage

The `pytest -rA -q` invocation covered:

- fake provider 403 fail-closed extraction;
- fake provider 401/403/429/500/503 fail-closed statuses;
- explicit no-key deterministic extraction mode;
- split-chunk provider failure not becoming partial success;
- audit pipeline fail-closed status and operational exit code;
- provider 429 retaining rate-limit classification.

All seven selected tests passed and the recorded process exit code was `0`.
`pytest-stderr.txt` is an empty byte artifact.

## Artifact pins

| file | sha256 | bytes |
|---|---|---:|
| `command.txt` | `cd16521aeaf5efb03e590ded819e3d344091098dca567a6f5554b37017c0466c` | 737 |
| `exit-code.txt` | `9a271f2a916b0b6ee6cecb2426f0b3206ef074578be55d9bc94f6f3fe3ab86aa` | 2 |
| `pytest-stderr.txt` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | 0 |
| `pytest-stdout.txt` | `35d5c0d9389d5684200b75da8bd45109e0f89687bc59dbc424147de6625173ce` | 899 |
| `source-commit.txt` | `4081198d6ee06fa15de988dcd6164e440c81107ca186e38cccdb0f6e5407e5f3` | 41 |

`artifact-hashes.json` sha256
`c375094e6ea48db7f3cf3af3762c6b6b43cdfc785e2069b34e65877f952c8101`, bytes 633.

## Boundary

These bytes establish only that the selected regression tests passed once on
the pinned source commit in this environment. They are independent rerunnable
evidence for consumer review, not correctness, adequacy, recall, coverage, or
proof that every provider failure shape is handled.

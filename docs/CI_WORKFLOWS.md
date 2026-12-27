# CI Workflows

## SI-5 Autonomous Proliferation

`.github/workflows/proliferate.yml` runs the scheduled autonomous stdlib
proliferation loop and can also be launched with `workflow_dispatch`.

Lean fallback is enabled by default in the `python -m agent proliferate` CLI and
therefore in CI. The workflow:

1. checks out `mumei-agent`, `mumei`, and best-effort `mumei-lean`;
2. installs Python and the mumei compiler dependencies;
3. installs Lean/Lake with `elan`;
4. verifies `lean --version` and `lake --version` for diagnostics;
5. runs proliferation with `--output-json /tmp/proliferate/summary.json`;
6. reports `lean_fallback_attempted`, `lean_fallback_proved`,
   `lean_fallback_failed`, and `lean_fallback_success_rate` to the job summary;
7. fails the workflow when Lean fallback attempted Z3 `unknown` atoms but proved
   fewer than 70% of them.

When Lean is unavailable, the agent does not abort the forge run. Instead,
`summary.json` records a per-result `lean_fallback.error_code` such as
`lean_unavailable` or `lake_missing`, and the atom-level failures contribute to
the fallback metrics.

See [Lean Fallback Troubleshooting](./LEAN_FALLBACK_TROUBLESHOOTING.md) for
diagnostic codes and remediation steps.

## Agent README CI Verification Gate

## CI Verification Gate

mumei-agent includes a CI verification pipeline that automatically verifies `.mm` files in pull requests.

### Usage in your project

Add to your `.github/workflows/verify.yml`:

```yaml
name: Mumei Verify
on: [pull_request]
jobs:
  verify:
    uses: mumei-lang/mumei-agent/.github/workflows/mumei-verify.yml@develop
    with:
      proof-cert: true
```

Or use the standalone script:

```bash
python scripts/ci_verify.py src/*.mm --proof-cert
```

## Existing-code audit composite action

`.github/actions/mumei-audit` is a composite action for repositories that do
not yet use `.mm`. It:

1. Installs the mumei binary and sets up Python/uv, with a dependency cache
   keyed by this repository's `uv.lock`.
2. Runs `python -m agent audit` and writes JSON and SARIF evidence.
3. Uploads SARIF to code scanning when present.
4. Appends a concise audit summary and timing to `GITHUB_STEP_SUMMARY`.

The uploaded artifact keeps audit evidence at the top level: `audit.json`,
`audit.sarif`, audit logs, timing files, and `generated-baseline.json` when
`--write-baseline` is used.

Opt-in migration evidence is separate under `migration-execution/`. It
contains the upstream `migration_execution.json`, a machine-readable
`status.json`, and copies of generated artifacts. Generated `.mm` proof
artifacts are not audit proof certificates or evidence of host semantic
equivalence.

### Minimal caller workflow

For a copyable payment/ledger starting point, use the validated repo-root
starter in [`mumei-demo/templates/payment-ledger-starter`](https://github.com/mumei-lang/mumei-demo/tree/main/templates/payment-ledger-starter).
It includes the canonical payment fixture, an empty audit baseline, a two-job
audit/download-verification workflow, a reviewer checklist, and migration
evidence boundaries.

The starter's offline verification job is a fixture smoke test only.
Real repositories with zero migration candidates are outside the current
artifact verifier contract.

The action also emits `evidence_verifier_ref`:

- For an action pinned to an immutable commit, it is the full lowercase
  40-hex SHA of the running revision.
- For a local-path invocation, tag, or branch ref, it is empty.

Downstream verification jobs can use this output to fetch the evidence
verifier script from the same revision that produced the artifact. This avoids
maintaining two pins by hand.

This output only helps prevent accidental revision skew. It is not a trust
anchor for artifact producer authenticity or malicious tamper: a compromised
or misreferenced action can report any value. The verifier's own fail-closed
checks are the integrity boundary.

The artifact verifier (`verify_audit_evidence_artifact.py`) checks layout,
metadata, counts, and companion hashes by default. Passing
`--mumei-bin <trusted mumei binary>` also runs `mumei verify-cert --strict` on
every validated generated-`.mm`/proof-certificate pair in the artifact.

Strict mode verifies certificate/source correspondence only. It does not
re-prove with Z3, establish host semantic equivalence, or assess contract
vacuity. It fails closed if:

- Any candidate lacks a validated pair, or there are no pairs.
- The binary is missing, is not executable, or resolves inside the untrusted
  artifact.
- `verify-cert` exits nonzero or times out.

The example uses `@develop` only to illustrate bootstrap setup. Before
production use, review the action and pin it to a full immutable commit SHA
or immutable release ref, as the starter does. A moving branch pin is not
reproducible supply-chain policy.

```yaml
name: Mumei audit
on: [pull_request]

permissions:
  contents: read
  security-events: write  # required only for SARIF code-scanning upload

jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: mumei-lang/mumei-agent/.github/actions/mumei-audit@develop
        with:
          code-file: src/
          language: python
          audit-args: --baseline audit-baseline.json --write-baseline .mumei-audit/generated-baseline.json --fail-on high-confidence
          # Optional: collect upstream generated-.mm migration execution evidence.
          migration-execution-output: .mumei-audit/migration_execution.json
```

The `audit-args` example uses the merged baseline contract:

- `audit-baseline.json` is a copyable `mumei.audit-baseline/v1` file, such as
  `{"version":"mumei.audit-baseline/v1","fingerprints":[]}`.
- `--write-baseline` refreshes the fingerprint set for review.
- `--fail-on high-confidence` keeps informational and model-limitation
  evidence visible without failing the job on lower-confidence findings.

Keep `audit-args` on one line. The action treats it as a space-separated
argument list.

Relevant inputs:

| Input | Default | Meaning |
|---|---:|---|
| `code-file` | required | Source file or directory to audit |
| `language` | auto-detect | Optional audit language override |
| `mumei-version` | `latest` | Version passed to the mumei installer |
| `audit-args` | empty | Extra space-separated `mumei-agent audit` arguments |
| `audit-output` | `.mumei-audit/audit.json` | Stable audit JSON artifact |
| `sarif-output` | `.mumei-audit/audit.sarif` | SARIF artifact for code scanning |
| `migration-execution-output` | empty (disabled) | Workspace-contained migration execution JSON path; enables collection |
| `upload-sarif` | `true` | Upload SARIF when produced |
| `upload-sarif-required` | `false` | Fail the action on upload failure instead of warning |
| `sarif-category` | empty | Category passed through to the code scanning upload |

### SARIF upload and annotations

Code scanning allows one upload per job per tool/category. If a job invokes
the action more than once, give each run a distinct `sarif-category` (for
example, `initial` and `baselined`) to upload separate analysis streams.
Leaving it empty preserves single-category behavior.

Common reasons for an upload failure include missing `security-events: write`
permission or a private repository without GitHub Advanced Security.

- **Default:** The action emits a `warning` annotation and continues.
  Upload is an information lane and does not change the audit verdict.
- **Required upload:** Set `upload-sarif-required: true` if publication is
  mandatory. An upload failure then fails the action.

The SARIF file remains in the evidence artifact either way.

The action emits `notice` annotations for active findings (a `baseline`
other than `suppressed`). It never annotates baseline-suppressed findings.
It only attaches a file location when `source_file` resolves to a path
relative to the workspace, so runner absolute paths never appear.

Finding annotations are review signals, not proof or verification verdicts.
They never use `warning` or `error` severity and do not affect audit exit
classification or `--fail-on` policy.

The `audit_exit_code` output preserves the audit CLI classification:

- `0`: No failing code findings.
- `1`: Code evidence.
- `2`: Operational or extraction error.

The step fails on nonzero classification after writing artifacts and the
summary.

LLM keys are optional. Without `LLM_API_KEY` or `OPENAI_API_KEY`, audit uses
deterministic extraction and records that limitation in the existing audit
keys. To opt into LLM-backed extraction, configure secrets at the job or
environment level. Do not pass secret values through action inputs.

### Opt-in migration execution

When `migration-execution-output` is set, the action:

1. Resolves the output inside the caller workspace. It rejects traversal,
   symlinked output directories, and pre-existing output paths rather than
   deleting caller-controlled files.
2. Adds `--auto-migrate` if the caller did not supply it. It passes
   `--migration-execution-output` only after probing the bundled audit CLI.
3. Copies the upstream JSON and non-symlink files from the generated-artifact
   directory into `migration-execution/`.
4. Exposes `migration_execution_status`, `migration_execution_ready_count`,
   and `migration_execution_operational_error_count`.

Missing, malformed, schema-inconsistent, escaping, or unsupported migration
output is an operational error, not silently absent evidence. Because the
caller requested this evidence, candidate-level `operational_error` states
also fail the action after artifacts are copied. `blocked` and
`ready_for_human_review` are review evidence and do not fail the action.
The step summary reports counts for all three states, `review_required`,
and this consumer policy.

The evidence describes only whether generated `.mm` artifacts were accepted
or blocked as written. It does not prove host-language semantic equivalence
or change the audit exit-code, baseline, fail-on, or formal verdict semantics.

### Timing

The self-test workflow `.github/workflows/mumei-audit-selftest.yml` runs the
action against `examples/ci-small-repo` and publishes `setup_seconds`,
`audit_seconds`, and `total_seconds` in each job summary.

Initial local timings for that small fixture on the validation VM:

- `0.01s` dependency setup with a warm uv cache.
- `1.23s` audit execution.
- `1.24s` dependency setup plus audit.

On GitHub-hosted runners, the action's `setup_seconds` also includes Python
setup and mumei installation.

## 外部コード dogfooding 集計層

> **ステータス: ✅ Implemented** — 実装は `scripts/dogfood_triage_gate.py` と
> `.github/workflows/dogfood-triage.yml`。受け入れ条件は
> [`docs/ROADMAP.md`](./ROADMAP.md) の「外部コード dogfooding 堅牢性拡張」項目2を参照。

ディレクトリ / コーパス dogfood の出力を、既存の verdict
（`verified` / `refuted` / `unverifiable`）で集計する。

- `refuted`（実バグ候補）のみを、既存の人手レビューの入口
  （`next_steps` と `verification_violations`）に出す。
- `unverifiable` は、原因別に集計する。`skipped_rate_limited`、`timeout`、
  `no_function_declarations`、`encoding_gap`、`other` のいずれかに分類する。

集計は 8 固定キー契約（`AUDIT_SCHEMA_KEYS`）と既存の verdict を使用する。
新規分類や別名は導入しない。

### スケジュール実行ワークフロー

`.github/workflows/dogfood-triage.yml` は `proliferate.yml` と同じ構成で実行する。
mumei-agent と mumei をチェックアウトし、mumei コンパイラのビルド、
`uv sync`、LLM の準備の順で進める。

- **起動:** 毎週水曜 02:00 UTC の cron、または `workflow_dispatch`。
- **既定:** `ollama-local`（ローカル Ollama サーバ）。外部依存やシークレットは不要。
- **リモート:** `llm_profile: remote` を選んだときだけ
  `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` を参照する。

`workflow_dispatch` 入力:

| 入力 | 既定値 | 用途 |
|------|--------|------|
| `corpus_paths` | `tests/corpora/oss` | 監査対象ディレクトリ（空白区切りで複数指定可） |
| `llm_profile` | `ollama-local` | LLM バックエンド（`ollama-local` / `remote`） |
| `llm_model` | `qwen3.5:4b` | モデルタグ |
| `fail_on_refuted` | `false` | `refuted` が 1 件でもあればジョブを失敗させる |
| `per_file_timeout` | `300` | 1 ファイルの監査上限秒数。超過したファイルは `unverifiable` / `timeout` として打ち切る |

結果は job summary に verdict バケット表として出力され、`dogfood-triage` アーティファクトとして
`triage.json` / `triage.md` / `triage.log` / `verdict_history.json` がアップロードされる。

### per-file timeout 監視

`--per-file-timeout` を指定すると、ファイルごとに子プロセス
（`agent/dogfood_timeout.py`）で監査する。予算を超えたファイルだけを強制終了し、
残りの監査は続行する。打ち切ったファイルは、既存の `unverifiable` の
`timeout` に分類する。

job summary には、遅いファイルの秒数と構造上のリスクの目印
（`large_function` / `inline_assembly` / `complex_generics`）を表示する。
コーパスを拡大するとき、どの構造に時間がかかるかを再実行せずに確認できる。

### verdict バケットの時系列

`--history-file` で指定した JSON に各 run の verdict 件数が追記され（ワークフローでは `actions/cache` で
保持）、job summary に時系列表とアラートが出力される。検知は 2 種で、いずれも `::warning::` 注釈と
なりジョブの成否には影響しない:

- **`refuted` 急増** — 直前複数 run の平均に対して `--refuted-spike-min-delta`（既定 2 件）以上かつ
  50% 以上増えたとき。
- **`unverifiable` サブカテゴリの偏り** — 1 つの原因が `--unverifiable-skew-share`（既定 60%）以上を
  占め、かつベースライン比で 20 ポイント以上増えたとき。

履歴ファイルは助言情報なので、欠損・壊れていてもゲートは失敗せず、その run の時系列が短くなるだけである。

### ローカル実行

```bash
MUMEI_BIN=/path/to/mumei uv run python scripts/dogfood_triage_gate.py \
  tests/corpora/oss \
  --json-output /tmp/dogfood/triage.json \
  --markdown-output /tmp/dogfood/triage.md \
  --per-file-timeout 300 \
  --slow-file-threshold 30 \
  --history-file /tmp/dogfood/verdict_history.json \
  --fail-on-refuted
```

`--fail-on-refuted` を省略すると `refuted` があっても終了コードは 0 のままで、`::warning::`
注釈のみを出力する（観測モード）。`GITHUB_STEP_SUMMARY` が設定されている場合は Markdown が
自動で追記される。

### トリアージ結果の読み方

- `refuted` の増加 → 決定的抽出のリグレッション、または実際のバグ検出。`next_steps` に従い
  `migrate-suggest` → `heal` を回す。
- `unverifiable` の偏り → 環境要因（`timeout` は Z3 予算、`skipped_rate_limited` は LLM レート制限、
  `no_function_declarations` は抽出対象なし、`encoding_gap` は lowering 未対応）。
- `verified` は集計値のみを追う（個別ファイルは列挙しない）。

コーパス自体の妥当性（`requires` / `ensures` が既存 oracle を満たすこと）は
`tests/test_foreign_code_oss_corpus.py`、集計 / ゲート層の挙動は
`tests/test_dogfood_triage_gate.py`、per-file timeout 監視は `tests/test_dogfood_timeout.py`、
時系列と急増 / 偏り検知は `tests/test_dogfood_trend.py` が push ごとに回帰テストする。

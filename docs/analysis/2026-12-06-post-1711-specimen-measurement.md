# Post-#1711 specimen detection measurement

No-LLM specimen measurement at mumei-agent merge commit `5cc8dd59b8512d70a1a161183449d75aa6f74269` (#1711). The pre-#1711 current-develop baseline at `9d4ea3f7268e86a804d10aa69262c9cff1c0d830` was 49/171 on the original 16-specimen corpus.

## Digest pins

- raw archive `evidence/specimen-measurement/post-1711-specimen-measurement.tar.gz`: sha256 `58f643e49339c42fe490df6bcdbf360295cbe94713074adfdd008c5024dd8dae`, bytes 283765
- internal `specimen1711-evidence/artifact-hashes.json`: sha256 `2e82481e63c9c1ed8bd131e7ad827e04c37251f7eaeba3a27d4cd0c2ee726959`, bytes 21399
- run log `specimen1711-evidence/run.log`: sha256 `4233913762dfc3a6c5bb941cc2593ba82e6df7cef1a198f566b6be236f0d1a8a`, bytes 2309

The archive contains the run log, measurement metadata, scoreboard adjudications, specimen `DEFECTS.json`/`fixed.patch` bytes where present, and the no-LLM `audit/audit.json`, `audit/audit.md`, `audit/coverage.json`, `audit/fixed/audit.json`, and `audit/fixed/audit.md` bytes generated for the original 16 specimens. These bytes are measurement evidence only, not correctness, adequacy, precision, recall, false-alarm-zero, or defect-absence evidence.

## Result summary

Original 16-specimen total: **50/171 detected**. This is a finite no-LLM measurement at the pinned commit, not a correctness or adequacy claim.

| specimen | detected | fixed false alarms |
|---|---:|---:|
| go-01-inventory-api | 6/11 | 0 |
| go-02-logscan-cli | 4/10 | 0 |
| go-03-auth-gateway | 4/11 | 0 |
| py-01-expense-tracker | 4/11 | 0 |
| py-02-report-cli | 2/9 | 0 |
| py-03-ledger-api | 0/10 | 0 |
| py-04-doc-vault | 2/11 | 0 |
| rs-01-bank-core | 4/12 | 0 |
| rs-02-kv-server | 2/11 | 0 |
| rs-03-matrix-tool | 1/11 | 0 |
| sol-01-token-vault | 5/10 | 1 |
| sol-02-auction | 4/11 | 0 |
| sol-03-staking-rewards | 6/10 | 0 |
| ts-01-task-board | 1/12 | 0 |
| ts-02-url-shortener | 3/11 | 0 |
| ts-03-invoice-cli | 2/10 | 0 |

The go-02 row moved from 3/10 in the pre-#1711 measurement to 4/10 here; its fixed variant had 0 false alarms in this run. The remaining sol-01 fixed row is still present and is not claimed as a false-alarm-zero result.

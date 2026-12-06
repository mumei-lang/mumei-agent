# Controlled remeasurement after swallowed parse/decode error evidence (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned Python revisions as the prior batches. Before pin `1268c3bd55834f5d5ac6db8efc0978db707c2a98` (immediate pre-#1705 develop state); after pin `837122a4f245d08ae94f10131f31d8f31c23c95f` (#1705 merge state). All ten invocations exited 0. No procedure was changed between lanes.

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`, requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3 `b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil `a78cbd81d5d03b5f126eb36edb92bca78972c804`.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 191 | 191 | 0 | 0 | 0 |
| requests | 134 | 134 | 0 | 0 | 0 |
| click | 159 | 159 | 0 | 0 | 0 |
| urllib3 | 168 | 168 | 0 | 0 | 0 |
| dateutil | 332 | 332 | 0 | 0 | 0 |

All before/after `audit.json` byte pairs are identical in this Python-only corpus. This is a non-interference observation for the Python lane only; it is not evidence that the Rust/Go/TypeScript specimen shapes are correct or that malformed-input defects are absent elsewhere.

## Artifact pins

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `35f00cc2d0fe4ac4ef8402d3ed2b68e49eb271d8127a2f42249331ca9af0b21c` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `be848cf47d4bdfbb1e1bec25d0d4dd5f2531cfec215c6acaa219b81340f9bfa0` | `2bc163b3b17e4effe3bbab4b7b1b8c2cba47c1e2cd2682f4115b6b847081b629` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |
| after | `35f00cc2d0fe4ac4ef8402d3ed2b68e49eb271d8127a2f42249331ca9af0b21c` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `be848cf47d4bdfbb1e1bec25d0d4dd5f2531cfec215c6acaa219b81340f9bfa0` | `2bc163b3b17e4effe3bbab4b7b1b8c2cba47c1e2cd2682f4115b6b847081b629` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |

Durable raw evidence archive: `evidence/noise-remeasurement/error-swallow-remeasurement.tar.gz`, sha256 `e923c47857c43e799bf709d07ee30a73291d773b38c49d1a46452073890dba06`, bytes 705382. Internal `remeasure18/artifact-hashes.json`: sha256 `1966037cbd60c7ada08d70745a602e1e4ad8380b6c1c6027db2d083bc0537c3f`, bytes 7345. The archive preserves per-lane/target `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, `stderr.txt`, scripts, comparison output, and run log bytes.

## Interpretation ceiling

These are byte-preservation and row-presence observations only. They are not proof that swallowed-error detection is semantically correct, not proof that reported rows are exploitable defects, and not a correctness, adequacy, precision, recall, or false-alarm-zero measurement.

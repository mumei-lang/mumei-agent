# Controlled remeasurement after precondition wording and tx-origin evidence (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned Python revisions as the prior batches. Before pin `a0fc7cae4cad752a64e35c25f1201a5b3577b915` (immediate post-#1696 develop state); after pin `855bac4ce798403fd3e3d614a5b4ed43d656fde8` (#1698 merge state, including #1697). All ten invocations exited 0. No procedure was changed between lanes.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 190 | 190 | 0 | 0 | 0 |
| requests | 134 | 134 | 0 | 0 | 0 |
| click | 159 | 159 | 0 | 0 | 0 |
| urllib3 | 167 | 167 | 0 | 0 | 0 |
| dateutil | 332 | 332 | 0 | 0 | 0 |

No row-presence, fingerprint, verification-status, extraction-status, or spec-gap transition was observed. In fact each target's `audit.json` bytes were identical across the two lanes in this Python-only corpus. Because the tx-origin detector is Solidity-specific and the precondition wording change did not alter any observed row in these targets, this is non-interference evidence only.

## Artifact pins

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`, requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3 `b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil `a78cbd81d5d03b5f126eb36edb92bca78972c804`.

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `be848cf47d4bdfbb1e1bec25d0d4dd5f2531cfec215c6acaa219b81340f9bfa0` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |
| after | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `be848cf47d4bdfbb1e1bec25d0d4dd5f2531cfec215c6acaa219b81340f9bfa0` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |

Durable raw evidence archive: `evidence/noise-remeasurement/precondition-txorigin-remeasurement.tar.gz`, sha256 `7d296675b3e57e6701c4c919a5907c9c77a2c3cd8080323cc3212fa6f29395c4`, bytes 703165. Internal `remeasure16/artifact-hashes.json`: sha256 `6822a35ea592b5de71d2ce65ff6f0debe3b0da4ecfa8c323644ac5b61377a34f`, bytes 7176. The archive preserves per-lane/target `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, `stderr.txt`, scripts, comparison output, and run log bytes.

## Interpretation ceiling

These are byte-preservation and row-presence observations only. They are not proof that precondition wording or tx-origin detection is semantically correct, not proof that remaining rows are true defects, and not a correctness, adequacy, precision, recall, or false-alarm-zero measurement.

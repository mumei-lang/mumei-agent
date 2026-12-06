# Controlled remeasurement after SQL/weak-hash/HTML evidence batch (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned Python revisions as the prior batches. Before pin `877147fc945d9ae6c2a31a082c2caa7ca9dec1ea` (immediate post-#1700 develop state); after pin `a3709b4208e7fbed783de6ab84232cf750c7e247` (#1702 merge state, including #1701 and #1703). All ten invocations exited 0. No procedure was changed between lanes.

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`, requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3 `b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil `a78cbd81d5d03b5f126eb36edb92bca78972c804`.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 190 | 191 | 0 | 1 | 0 |
| requests | 134 | 134 | 0 | 0 | 0 |
| click | 159 | 159 | 0 | 0 | 0 |
| urllib3 | 167 | 168 | 0 | 1 | 0 |
| dateutil | 332 | 332 | 0 | 0 | 0 |

The two added rows are both cataloged `html_text_injection_sink` coverage/info rows with `unsupported_extraction` evidence tier:

- packaging `markers.py`, fingerprint prefix `bca20b7418`: Python `_evaluate_markers` HTML-text interpolation shape.
- urllib3 `connection.py`, fingerprint prefix `f650538cb3`: Python `__repr__` HTML-text interpolation shape.

No SQL-construction or weak-hash rows were emitted in this Python-only corpus. Those detectors' SQL, TypeScript, and Go shapes are therefore non-interference observations here, not evidence of absence in applicable languages.

## Artifact pins

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `be848cf47d4bdfbb1e1bec25d0d4dd5f2531cfec215c6acaa219b81340f9bfa0` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |
| after | `35f00cc2d0fe4ac4ef8402d3ed2b68e49eb271d8127a2f42249331ca9af0b21c` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `be848cf47d4bdfbb1e1bec25d0d4dd5f2531cfec215c6acaa219b81340f9bfa0` | `2bc163b3b17e4effe3bbab4b7b1b8c2cba47c1e2cd2682f4115b6b847081b629` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |

Durable raw evidence archive: `evidence/noise-remeasurement/detector-batch-remeasurement.tar.gz`, sha256 `10026e6b1bb68d6becb08e29a6b9fca7d2df17326f880a7df67462dfd2f52a62`, bytes 704620. Internal `remeasure17/artifact-hashes.json`: sha256 `65c01f42c9a1cefc98af2061072eaad8e19ad262738ec511be6cf8056410f48f`, bytes 7344. The archive preserves per-lane/target `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, `stderr.txt`, scripts, comparison output, and run log bytes.

## Interpretation ceiling

These are byte-preservation and row-presence observations only. They are not proof that SQL, weak-hash, or HTML interpolation detection is semantically correct, not proof that the added rows are exploitable defects, and not a correctness, adequacy, precision, recall, or false-alarm-zero measurement.

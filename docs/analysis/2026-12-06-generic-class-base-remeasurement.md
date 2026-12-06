# Controlled remeasurement after generic class-base row refinement (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned revisions as the prior batches. Before pin `a61335f4368f06a0c66ff71966b09d4be94b9d48` (immediate pre-#1695 develop state); after pin `4c25e28605180f6244f3f0c840e7ae30fb5f1175` (#1695 merge state). All ten invocations exited 0. No procedure was changed between lanes.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 190 | 190 | 0 | 0 | 0 |
| requests | 134 | 134 | 0 | 0 | 0 |
| click | 176 | 159 | 15 | 0 | 0 |
| urllib3 | 167 | 167 | 0 | 0 | 0 |
| dateutil | 332 | 332 | 0 | 0 | 0 |

Only click changed: fifteen `python_mapping_dynamic_keys` coverage rows in `types.py` were removed after module-local generic class-base parameterization was distinguished from instance container subscripts. No verification-status, extraction-status, or spec-gap transition was observed. These row removals are finite static row-presence observations, not proof that the parameterized classes or their runtime behavior are safe.

## Artifact pins

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`, requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3 `b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil `a78cbd81d5d03b5f126eb36edb92bca78972c804`.

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `1e41a24d600ecd4ac5c64c7b71fd5f251a972720bae595d17f1cd90ebc960885` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |
| after | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `be848cf47d4bdfbb1e1bec25d0d4dd5f2531cfec215c6acaa219b81340f9bfa0` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |

Durable raw evidence archive: `evidence/noise-remeasurement/generic-class-base-remeasurement.tar.gz`, sha256 `d66f2446a2843e4b37cab2618e5cf5881a3a3cc766d98f13ac3359962ba38eae`, bytes 705539. Internal `remeasure15/artifact-hashes.json`: sha256 `a53ea96139b7ad2e7158e54fd8af4f911d71d49ff58b18d655c954c40e0226aa`, bytes 7175. The archive preserves per-lane/target `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, `stderr.txt`, scripts, comparison output, and run log bytes.

## Interpretation ceiling

These are row-presence and fingerprint observations only. They are not proof that generic class-base classification is semantically correct, not proof that remaining rows are true defects, and not a correctness, adequacy, precision, recall, or false-alarm-zero measurement.

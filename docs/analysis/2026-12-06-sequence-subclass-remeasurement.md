# Controlled remeasurement after sequence-subclass row refinement (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned revisions as the prior batches. Before pin `c0469ce69d195b95a0b3258844a1a32c12e36441` (immediate pre-#1693 develop state); after pin `a6d1a791bdec80e021712dc055f27d1812681eac` (#1693 merge state). All ten invocations exited 0. No procedure was changed between lanes.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 190 | 190 | 0 | 0 | 0 |
| requests | 134 | 134 | 0 | 0 | 0 |
| click | 176 | 176 | 0 | 0 | 0 |
| urllib3 | 167 | 167 | 0 | 0 | 0 |
| dateutil | 337 | 332 | 5 | 0 | 0 |

Only dateutil changed: five `python_mapping_dynamic_keys` coverage rows in `parser/_parser.py` were removed after exact direct `list` subclass `self[...]` reads were classified as nominal sequence accesses. No verification-status, extraction-status, or spec-gap transition was observed. These row removals are finite static row-presence observations, not proof that the indexed operations are safe.

## Artifact pins

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`, requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3 `b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil `a78cbd81d5d03b5f126eb36edb92bca78972c804`.

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `1e41a24d600ecd4ac5c64c7b71fd5f251a972720bae595d17f1cd90ebc960885` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `989af1c1107709ec32afc5df5fb30eeb326b1022cf4003882fe34ef2e203d5d2` |
| after | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `1e41a24d600ecd4ac5c64c7b71fd5f251a972720bae595d17f1cd90ebc960885` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `8ef00b4831c5829ed52c5dac869ad3667e4e6f84b72b54d7a85d7470934559ab` |

Durable raw evidence archive: `evidence/noise-remeasurement/sequence-subclass-remeasurement.tar.gz`, sha256 `4bfd93936cecdd38ef00d63aa88370dbc4bff644f0ba91306b303abd139c21ac`, bytes 706726. Internal `remeasure14/artifact-hashes.json`: sha256 `b35a445419034ddce13ae7bedd92fa424c86819703ba231ff975acf0ce81e32b`, bytes 7175. The archive preserves per-lane/target `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, `stderr.txt`, scripts, comparison output, and run log bytes.

## Interpretation ceiling

These are row-presence and fingerprint observations only. They are not proof that sequence-subclass classification is semantically correct, not proof that remaining rows are true defects, and not a correctness, adequacy, precision, recall, or false-alarm-zero measurement.

# Controlled remeasurement after type-constructor subscript noise correction (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned revisions as the prior batches. Before pin `d2dedf7901fda84b416241375f0f53faadb8c20c` (immediate pre-#1682 develop state); after pin `edbb0fb6614c095c570f0216063039ad9611e255` (#1682 merge state). All ten invocations exited 0. No procedure was changed between lanes.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 220 | 190 | 21 | 0 | 0 |
| requests | 134 | 134 | 0 | 0 | 0 |
| click | 196 | 176 | 14 | 0 | 0 |
| urllib3 | 211 | 167 | 32 | 0 | 0 |
| dateutil | 337 | 337 | 0 | 0 | 0 |

The removed fingerprints observed in the transition listing are `python_mapping_dynamic_keys` coverage rows. The correction excludes type-constructor subscripts such as builtin/typing generic construction from runtime key/index coverage rows while keeping unresolved or shadowed receiver shapes visible. Verification statuses, extraction statuses (`full` for every file), spec-gap counts (0), and exit codes (0) were unchanged in every target. requests and dateutil had no row or fingerprint delta under this lexical criterion.

## Artifact pins

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`, requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3 `b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil `a78cbd81d5d03b5f126eb36edb92bca78972c804`.

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `0c12233c9d6a21fdf97b62f4c3087b2a96024b6850c3ca6a6a8b114ffd7d2b11` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `927d8c6ae4b23b91c6144ae69525fce0e14461141660084a2d86c00eb2198c29` | `72887952b0da033beac629525671096dd49d7ce2f25c03022ca854b9cda1fb0d` | `989af1c1107709ec32afc5df5fb30eeb326b1022cf4003882fe34ef2e203d5d2` |
| after | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `1e41a24d600ecd4ac5c64c7b71fd5f251a972720bae595d17f1cd90ebc960885` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `989af1c1107709ec32afc5df5fb30eeb326b1022cf4003882fe34ef2e203d5d2` |

Durable raw evidence archive: `evidence/noise-remeasurement/type-constructor-remeasurement.tar.gz`, sha256 `ba2edde74b825a1e68ca96f42b03f4529d7fcf3f50efa3f56ac87a735120d329`, bytes 719305. Internal `remeasure10/artifact-hashes.json`: sha256 `d9cd0968937c8cdcc04f0693da54bdb5b4535b7abafb726201d8d91474508200`, bytes 7177. The archive preserves per-lane/target `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, `stderr.txt`, scripts, comparison output, and run log bytes.

## Interpretation ceiling

These are row-presence and fingerprint transitions only. They are not proof that remaining rows are true defects, not proof that removed rows were false alarms in every possible semantic context, and not a correctness, adequacy, precision, recall, or false-alarm-zero measurement.

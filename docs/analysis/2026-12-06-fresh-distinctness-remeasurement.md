# Controlled remeasurement after fresh-receiver distinctness implementation (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned revisions as the prior batches. Before pin `31478674fb1143405db41ed38ddff9411bf37853` (immediate pre-#1691 develop state); after pin `73c1175714191935e69543e4a76f59d9fe3497a3` (#1691 merge state). All ten invocations exited 0. No procedure was changed between lanes.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 190 | 190 | 0 | 0 | 0 |
| requests | 134 | 134 | 0 | 0 | 0 |
| click | 176 | 176 | 0 | 0 | 0 |
| urllib3 | 167 | 167 | 0 | 0 | 0 |
| dateutil | 337 | 337 | 0 | 0 | 0 |

No row, fingerprint, verification-status, extraction-status, or spec-gap transition was observed. The before and after `audit.json` bytes are identical for every target under this fixed corpus. This means fresh-receiver distinctness did not change observable rows on these pinned inputs; it does not mean the lattice is unused in all possible inputs.

## Artifact pins

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`, requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3 `b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil `a78cbd81d5d03b5f126eb36edb92bca78972c804`.

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `1e41a24d600ecd4ac5c64c7b71fd5f251a972720bae595d17f1cd90ebc960885` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `989af1c1107709ec32afc5df5fb30eeb326b1022cf4003882fe34ef2e203d5d2` |
| after | `9cc4d47d42f9a886d87e47f7c860e5c1b42c35774449be7d0cfba256967f3d8d` | `a0a52b8893d47074ad731e7667b52c4e4bb309e0e6d640afff413c4eff45f0b7` | `1e41a24d600ecd4ac5c64c7b71fd5f251a972720bae595d17f1cd90ebc960885` | `6912d5e1c09f94fab125fb790740a163072299f54ea9f402b3cb1cb56dd7150f` | `989af1c1107709ec32afc5df5fb30eeb326b1022cf4003882fe34ef2e203d5d2` |

Durable raw evidence archive: `evidence/noise-remeasurement/fresh-distinctness-remeasurement.tar.gz`, sha256 `724ee9be364a997000000a82d15a49bb54dca09852612cf78b90212c93637940`, bytes 706744. Internal `remeasure13/artifact-hashes.json`: sha256 `ce3f8d991a3006595a0f42f0c7e60fcb26b555a53288026be097ee01cae2261b`, bytes 7176. The archive preserves per-lane/target `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, `stderr.txt`, scripts, comparison output, and run log bytes.

## Interpretation ceiling

These are row-presence, fingerprint, and byte-equality observations only. They are not proof that fresh-receiver distinctness is semantically correct, not proof that remaining rows are true defects, and not a correctness, adequacy, precision, recall, or false-alarm-zero measurement.

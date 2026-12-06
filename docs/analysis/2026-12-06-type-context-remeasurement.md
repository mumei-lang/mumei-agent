# Controlled remeasurement after type-context noise correction (2026-12-06)

## Method

Controlled before/after no-LLM directory audits on the same five real-OSS pinned
revisions as the prior batch. Before pin `453ea5e13fd2974d26cee39f204fa3690fac70eb`
(#1676 merge state); after pin `ac17b7cee6a4403960f29908e13d1127ae26c00a`
(#1677 merge state). All ten invocations exited 0. No procedure was changed
between lanes.

## Row-presence result

| target | before rows | after rows | removed fingerprints | added fingerprints | verification-status transitions |
|---|---:|---:|---:|---:|---:|
| packaging | 772 | 220 | 441 | 0 | 0 |
| requests | 381 | 134 | 198 | 0 | 0 |
| click | 734 | 196 | 443 | 0 | 0 |
| urllib3 | 415 | 211 | 170 | 0 | 0 |
| dateutil | 337 | 337 | 0 | 0 | 0 |

The removed fingerprints observed in the transition listing are
`python_mapping_dynamic_keys` coverage rows. The correction removes rows whose
subscripts occur in type-expression contexts (annotations, type aliases, and
recognized parameterized generic bases), not runtime key/index behavior.
Verification statuses, extraction statuses (`full` for every file), spec-gap
counts (0), and exit codes (0) were unchanged in every target. dateutil had no
row or fingerprint delta because its scanned shapes were not type-context-only
under this lexical criterion.

## Artifact pins

Target source pins: packaging `19a13d0652ab358ac6be3f069a7fb2f1b304ac73`,
requests `6e83187b8feb273ed4c6cdab5efd8d54901dfab3`, click
`cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, urllib3
`b1d30ab61fe0db8f11092805e8c5ac43e091064a`, dateutil
`a78cbd81d5d03b5f126eb36edb92bca78972c804`.

`audit.json` sha256 values:

| lane | packaging | requests | click | urllib3 | dateutil |
|---|---|---|---|---|---|
| before | `16dc628f33a2c93c2e984515eab67310459f27963f8fa4abb9ba16ea6ec5f930` | `77b0bce368e8f5354ff2afc0a972fb0d74f452b193545d8f23ce3809276b16d4` | `c8edd80a89fce9e4f9cbf55b6fac5335250f99f87f22442744d9a5a83ae76074` | `722d8070717a4c9ee94d46aa2f8744c304976f67dee631946b8d109c2cec836e` | `0f7dc9e8992ad0bcc3ab1e57e19052c5c7a452cc58c46c325999b704af956d86` |
| after | `c73ad96d26caac1cd0055aa086ba6bef097ee0bf65eee2b01cee97c3d7e8a439` | `6c32229983ef9c1187c7dbbc3e8a68975465bf2342a456ce1336ac3e8eb9e83f` | `f28615c44da022ab46d3b8ae75485c0a3088ccec0d450356eea51006c71db8c4` | `fb6fa66c88ac97bc25b8bb5e6ede4da8277ec1c17d869e3df483627f0477adb4` | `0f7dc9e8992ad0bcc3ab1e57e19052c5c7a452cc58c46c325999b704af956d86` |

Full local artifact manifest `/home/ubuntu/remeasure9/artifact-hashes.json`:
sha256 `b50f5f4c38562a98fcaafb09966524ee78c1ea98add0cf13a26dd12466765094`,
bytes 7180.

## Interpretation ceiling

These are row-presence and fingerprint transitions only. They are not proof
that remaining rows are true defects, not proof that removed rows were false
alarms in every possible semantic context, and not a correctness, adequacy,
precision, recall, or false-alarm-zero measurement.

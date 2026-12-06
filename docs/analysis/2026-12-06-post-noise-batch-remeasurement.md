# Post-noise-batch controlled remeasurement (2026-12-06)

## Scope and evidence boundary

This note records a deterministic no-LLM before/after comparison for the
mapping noise-reduction batch consisting of:

- `#1674` direct `.get(key, default)` exit-guard evidence
- `#1675` exact single-write branch-join receiver-state evidence

It records only row-presence, fingerprint, extraction-status, and
verification-status transitions. It does not claim correctness, adequacy,
precision, recall, defect absence, or suppression quality.

## Controlled inputs

Procedure was fixed before execution and not changed during the run. Both lanes
used `LLM_API_KEY=''`, `OPENAI_API_KEY=''`, the same local mumei binary
`/home/ubuntu/repos/mumei/target/debug/mumei`, `--language python`, `--json`,
`--sarif-output`, and `--fail-on never`.

Agent pins:

- before: `c9abf1ba54e934856d40664830d4aca5f0df923b` (immediate pre-batch
  develop state after `#1672`)
- after: `5e58bfc78e2640dcb86235ff11c2232f5056c106` (post-`#1675` develop state)

Target pins:

| target | revision |
|---|---|
| packaging | `19a13d0652ab358ac6be3f069a7fb2f1b304ac73` |
| requests | `6e83187b8feb273ed4c6cdab5efd8d54901dfab3` |
| click | `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` |
| urllib3 | `b1d30ab61fe0db8f11092805e8c5ac43e091064a` |
| dateutil | `a78cbd81d5d03b5f126eb36edb92bca78972c804` |

## Result

All ten audit invocations exited `0`. For every target, before/after row count,
fingerprint set, extraction status, verification status distribution, and
verification-status transitions were unchanged:

| target | before rows | after rows | removed fingerprints | added fingerprints | extraction | status transitions |
|---|---:|---:|---:|---:|---|---|
| packaging | 772 | 772 | 0 | 0 | all `full` | none |
| requests | 381 | 381 | 0 | 0 | all `full` | none |
| click | 734 | 734 | 0 | 0 | all `full` | none |
| urllib3 | 415 | 415 | 0 | 0 | all `full` | none |
| dateutil | 337 | 337 | 0 | 0 | all `full` | none |

The `audit.json` bytes are byte-identical between lanes for each target; only
`meta.json` differs because it records the lane pin.

A lexical candidate scan over the same pinned targets found zero direct
`.get(key, default) is/== default` top-level exit-guard candidates and zero
exact single-write if/else receiver-write join candidates under the syntactic
scan used for this note. The scan is not a general absence proof, especially
for join candidates involving freshly initialized local dictionaries, but it is
consistent with the observed zero transition count.

## Raw artifact hashes

Primary raw `audit.json` hashes:

| lane | target | sha256 | bytes |
|---|---|---|---:|
| before | packaging | `16dc628f33a2c93c2e984515eab67310459f27963f8fa4abb9ba16ea6ec5f930` | 2347827 |
| after | packaging | `16dc628f33a2c93c2e984515eab67310459f27963f8fa4abb9ba16ea6ec5f930` | 2347827 |
| before | requests | `77b0bce368e8f5354ff2afc0a972fb0d74f452b193545d8f23ce3809276b16d4` | 1200991 |
| after | requests | `77b0bce368e8f5354ff2afc0a972fb0d74f452b193545d8f23ce3809276b16d4` | 1200991 |
| before | click | `c8edd80a89fce9e4f9cbf55b6fac5335250f99f87f22442744d9a5a83ae76074` | 2149449 |
| after | click | `c8edd80a89fce9e4f9cbf55b6fac5335250f99f87f22442744d9a5a83ae76074` | 2149449 |
| before | urllib3 | `722d8070717a4c9ee94d46aa2f8744c304976f67dee631946b8d109c2cec836e` | 1549457 |
| after | urllib3 | `722d8070717a4c9ee94d46aa2f8744c304976f67dee631946b8d109c2cec836e` | 1549457 |
| before | dateutil | `0f7dc9e8992ad0bcc3ab1e57e19052c5c7a452cc58c46c325999b704af956d86` | 1145936 |
| after | dateutil | `0f7dc9e8992ad0bcc3ab1e57e19052c5c7a452cc58c46c325999b704af956d86` | 1145936 |

A full local manifest covering `audit.json`, `audit.sarif`, `meta.json`,
`stdout.txt`, and `stderr.txt` for all ten lane/target pairs was written at
`/home/ubuntu/remeasure8/artifact-hashes.json` with sha256
`fd50d4eba7c9711fafcd88414eea9722a3d3c5059b9a4d9a230b3878194ace3e` and 7182
bytes. Empty stdout/stderr files have the standard empty-file sha256
`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.

## Interpretation ceiling

The zero delta means only that this batch had no observable row-presence effect
on these five pinned targets under this exact no-LLM procedure. It does not
invalidate the narrow correctness of the implemented shapes, does not prove the
shapes can never occur in real code, and does not move any measured detection
or precision target by itself.

# Noise remeasurement evidence publication (2026-12-06)

## Purpose

This note publishes the raw controlled-lane artifacts backing three noise remeasurement reports in durable repository bytes. Earlier reports pinned hashes but referred to local `/home/ubuntu/remeasure*` paths, so independent consumers could not recompute row-level transitions. This publication closes that evidence-availability gap; it does not change any measurement result.

## Published archives

Machine-readable index: `evidence/noise-remeasurement/manifest.json`.

| report | archive | sha256 | bytes |
|---|---|---|---:|
| `2026-12-06-adoption-noise-reduction-remeasurement.md` | `evidence/noise-remeasurement/adoption-noise-reduction-remeasurement.tar.gz` | `f2f3f012ecbfa06512d93089a25f452a11040b598e010c8b48ea8f2d75593b81` | 189149 |
| `2026-12-06-post-noise-batch-remeasurement.md` | `evidence/noise-remeasurement/post-noise-batch-remeasurement.tar.gz` | `0dc94149c00b9e92c1b41eb9fc1c2cc6d3d699a68fe0dc05878c5a2f728525be` | 1097273 |
| `2026-12-06-type-context-remeasurement.md` | `evidence/noise-remeasurement/type-context-remeasurement.tar.gz` | `2f019b961c95f7b8e04136aac05af51a1740cfa8bbb0d58c62ba59a902aa1a21` | 926605 |

The `remeasure8` and `remeasure9` archives contain, for each before/after lane and target, `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, and `stderr.txt`, plus the corresponding `artifact-hashes.json` and measurement scripts/logs. The older adoption archive preserves its original file layout (`<target>.json`, `.sarif`, `.stdout`, `.stderr`, `.exit`) and includes a newly generated `artifact-hashes.json` indexing those immutable bytes.

Internal artifact manifests:

| archive | internal manifest sha256 | bytes |
|---|---|---:|
| adoption noise reduction | `0e8753e9511f4c1f5610dc683d2e91bebb35570b8186625903ac0a5ce966de1e` | 6902 |
| post-noise batch | `fd50d4eba7c9711fafcd88414eea9722a3d3c5059b9a4d9a230b3878194ace3e` | 7182 |
| type context | `b50f5f4c38562a98fcaafb09966524ee78c1ea98add0cf13a26dd12466765094` | 7180 |

## Correction

The type-context report's after-lane `audit.json` hashes for packaging, requests, click, and urllib3 are corrected to the values matching the raw bytes and `remeasure9/artifact-hashes.json`. The click value is `f28615c44da022ab46d3b8ae75485c0a3088ccec0d450356eea51006c71db8c4`.

## Boundary

These bytes make the reported row-presence comparisons independently reproducible. They are not correctness, adequacy, precision, recall, false-alarm-zero, or defect-absence evidence. Empty stdout/stderr files remain empty byte artifacts; no output is reconstructed or inferred.

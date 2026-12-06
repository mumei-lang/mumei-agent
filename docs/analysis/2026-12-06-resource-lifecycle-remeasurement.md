# Resource lifecycle adoption remeasurement

Controlled no-LLM adoption remeasurement for #1708. Before pin `63e7f5490078a413053ab92e822d422a0a42c2d1`; after pin `ac7ae8ef7b6deada804dc71b99ada0d48cfba56d`.

## Digest pins

- raw archive `evidence/noise-remeasurement/resource-lifecycle-remeasurement.tar.gz`: sha256 `a423d804dc9f6071c899c94b68a834602dab85a7d27e51a3574183fedfbc96a0`, bytes 693881
- internal `remeasure20/artifact-hashes.json`: sha256 `76731d5b8e14f6dc3793251fb87bf00ce8c0e4f92cbafd60697b0ae1ed284a8c`, bytes 7972

The archive contains lane/repo `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, and `stderr.txt` bytes for five Python adoption targets. These bytes are measurement evidence only, not correctness, adequacy, precision, recall, false-alarm-zero, or defect-absence evidence.

## Result summary

All five repos had exit 0 in both lanes, row counts unchanged (packaging 191, requests 134, click 159, urllib3 168, dateutil 332), zero coverage-row fingerprint additions/removals, and zero verification-status transitions.

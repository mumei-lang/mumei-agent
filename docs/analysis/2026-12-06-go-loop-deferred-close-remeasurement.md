# Go loop-deferred close adoption remeasurement

Controlled no-LLM adoption remeasurement for #1711. Before pin `9d4ea3f7268e86a804d10aa69262c9cff1c0d830`; after pin `5cc8dd59b8512d70a1a161183449d75aa6f74269`.

## Digest pins

- raw archive `evidence/noise-remeasurement/go-loop-deferred-close-remeasurement.tar.gz`: sha256 `e6da515eca33a4f29c21b0b84bd65977add85d41c9eba62faee7a14080b4f4ef`, bytes 966168
- internal `remeasure21/artifact-hashes.json`: sha256 `13d87b968a2427ed373c5c8ae75879605b964d1a62249399c7151ff7dd033b12`, bytes 7973

The archive contains lane/repo `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, and `stderr.txt` bytes for five Python adoption targets. These bytes are measurement evidence only, not correctness, adequacy, precision, recall, false-alarm-zero, or defect-absence evidence.

## Result summary

All five repos had exit 0 in both lanes, row counts unchanged (packaging 191, requests 134, click 159, urllib3 168, dateutil 332), zero coverage-row fingerprint additions/removals, zero verification-status transitions, and byte-identical `audit.json` files in each before/after pair.

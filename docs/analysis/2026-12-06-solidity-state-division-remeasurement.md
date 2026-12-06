# Solidity state division adoption remeasurement

Controlled no-LLM adoption remeasurement for #1706. Before pin `5b05b508064568aec867eadae1911d183d67e0f1`; after pin `ab9d0b6f9b677b95899f90d33b0816ae4960a877`.

## Digest pins

- raw archive `evidence/noise-remeasurement/solidity-state-division-remeasurement.tar.gz`: sha256 `b80740eba9b42225b6dbf5c3092bf5d0019b6ba8f370991832eec516e42ffa33`, bytes 693949
- internal `remeasure19/artifact-hashes.json`: sha256 `0b1b3c92934d6b50e6f43153bdb4326251b9af3ec4a073bcfc33ecfc6940e47b`, bytes 7972

The archive contains lane/repo `audit.json`, `audit.sarif`, `meta.json`, `stdout.txt`, and `stderr.txt` bytes for five Python adoption targets. These bytes are measurement evidence only, not correctness, adequacy, precision, recall, false-alarm-zero, or defect-absence evidence.

## Result summary

```text

 packaging
exit 0 0 rows 191 191 fpdelta 0 0
status Counter({'unverifiable': 15, 'verified': 5, 'no_runtime_atoms': 2}) Counter({'unverifiable': 15, 'verified': 5, 'no_runtime_atoms': 2}) extraction Counter({'full': 22}) summary full_success
specgaps 0
transitions []

 requests
exit 0 0 rows 134 134 fpdelta 0 0
status Counter({'verified': 13, 'no_runtime_atoms': 3, 'unverifiable': 3}) Counter({'verified': 13, 'no_runtime_atoms': 3, 'unverifiable': 3}) extraction Counter({'full': 19}) summary full_success
specgaps 0
transitions []

 click
exit 0 0 rows 159 159 fpdelta 0 0
status Counter({'unverifiable': 9, 'verified': 8}) Counter({'unverifiable': 9, 'verified': 8}) extraction Counter({'full': 17}) summary full_success
specgaps 0
transitions []

 urllib3
exit 0 0 rows 168 168 fpdelta 0 0
status Counter({'verified': 23, 'unverifiable': 9, 'no_runtime_atoms': 3}) Counter({'verified': 23, 'unverifiable': 9, 'no_runtime_atoms': 3}) extraction Counter({'full': 35}) summary full_success
specgaps 0
transitions []

 dateutil
exit 0 0 rows 332 332 fpdelta 0 0
status Counter({'unverifiable': 9, 'verified': 8, 'refuted': 2, 'no_runtime_atoms': 1}) Counter({'unverifiable': 9, 'verified': 8, 'refuted': 2, 'no_runtime_atoms': 1}) extraction Counter({'full': 20}) summary full_success
specgaps 0
transitions []
```
All five repos had exit 0 in both lanes, zero coverage-row fingerprint additions/removals, and zero verification-status transitions.

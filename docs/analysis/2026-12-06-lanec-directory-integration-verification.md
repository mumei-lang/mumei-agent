# Lane C directory integration verification (2026-12-06)

## Scope

This note records an end-to-end synthetic directory-audit verification of the
extraction-robustness reporting path. The planted specimens corpus was not
used or modified.

## Synthetic shape

A temporary directory contains two Rust-labelled files. The mocked extraction
layer returns a normal spec for one file and a spec whose `ensures` clause is
`balance ==> result >= 0` for the other. The audit then runs through the real
`AuditPipeline.audit_file` partial-extraction logic and real
`AuditPipeline.audit_directory` aggregation logic; only LLM extraction and the
external verifier are mocked.

## Machine-checked expectations

The test asserts that:

1. the normal file reaches the directory artifact with
   `extraction_status="full"` and no extraction gaps;
2. the corrupted file reaches the directory artifact with
   `extraction_status="partial"` and exactly one `spec_extraction_gaps` row
   (`operators=["==>"]`, `action="clause_not_extracted"`);
3. directory-level `extraction_summary.status` is `partial`;
4. `full_files`, `partial_files`, and `failed_count=0` are machine-readable in
   the formatted JSON artifact.

## Boundary

This verifies production artifact propagation for the synthetic corruption
shape. It does not measure real rs-01/sol-03 specimens, LLM prompt behavior,
extraction recall, correctness, or Lane C adequacy.

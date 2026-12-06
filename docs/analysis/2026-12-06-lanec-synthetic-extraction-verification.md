# Lane C synthetic garbled-operator verification (2026-12-06)

## Scope

This note records direct synthetic verification of the extraction-robustness
path relevant to the Lane C rs-01/sol-03 failure signature. The planted
specimens corpus was not read as a fixture, copied, or modified.

## Synthetic input shape

The tests construct mocked extraction results whose `ensures` clause contains
the observed non-Mumei operator corruption shape:

```text
balance ==> result >= 0
```

They exercise Rust-labelled and Solidity-labelled audit inputs end-to-end
through `AuditPipeline.audit_file`, plus a direct transformation check. The
surrounding `requires` clause is valid and must remain unchanged.

## Machine-checked expectations

The tests assert that:

1. audit completes as a partial extraction rather than an operational
   extraction failure (`extraction_status="partial"`);
2. `verification_status` is downgraded to `unverifiable` rather than claimed as
   fully verified;
3. exactly one `spec_extraction_gaps` row is emitted for the corrupted
   `ensures` clause with `operators=["==>"]` and
   `action="clause_not_extracted"`;
4. the valid `requires` clause is preserved unchanged;
5. no operator normalization or semantic replacement is represented in the
   evidence row.

## Boundary

This is direct evidence about the synthetic corruption shape only. It does not
measure the real rs-01/sol-03 specimens, LLM retry behavior, extraction recall,
or adequacy of Lane C. Lane C re-measurement remains a separate harness-side
task.

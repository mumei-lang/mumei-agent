# Adoption-noise longitudinal controlled-measurement analysis (2026-12-06)

## Scope

This note consolidates the controlled real-OSS re-measurement evidence produced
across noise-reduction batches 1-8. It compares only machine-visible row
presence, row counts, exact fingerprints, evidence classification, file-status
counts, extraction metadata and process exits at pinned inputs. It is not a
manual TP/FP adjudication, not proof of correctness for audited projects, and
not an adequacy claim for the detector.

## Input continuity

The controlled measurements used the same five pinned repositories/revisions:

| Repository | Pinned revision | Target |
|---|---|---|
| packaging | `19a13d0652ab358ac6be3f069a7fb2f1b304ac73` | `src/packaging` |
| requests | `6e83187b8feb273ed4c6cdab5efd8d54901dfab3` | `src/requests` |
| click | `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` | `src/click` |
| urllib3 | `b1d30ab61fe0db8f11092805e8c5ac43e091064a` | `src/urllib3` |
| dateutil | `a78cbd81d5d03b5f126eb36edb92bca78972c804` | `src/dateutil` |

All controlled lanes documented here used deterministic no-LLM audit,
`--fail-on never`, the same `mumei 0.7.1` binary hash recorded in the source
documents, and no planted specimens.

## Time series of controlled measurements

Not every batch has a controlled before/after real-OSS pair. Missing cells are
measurement gaps, not zero effect.

| Batch / measurement PR | Controlled delta under measurement | Machine-visible row result |
|---|---|---|
| batch 1 fixes #1640/#1641/#1642, measured in #1643 | immediate pre-fix `a9fc266d...` -> post-fix `3cd149c4...` | packaging rows 7 -> 6; urllib3 rows 4 -> 5; requests/click/dateutil row counts unchanged. `_lookup_environment` defect fingerprint `3a009c7786...` left the code lane and became explicit EAFP coverage fingerprint `ec879b6c82...`; `parse_wheel_filename` defect fingerprint `102afd6e85...` had no replacement row; urllib3 TYPE_CHECKING-only module gained explicit coverage fingerprint `01a18c8312...`; dateutil bare-except row `8ecc056d23...` was unchanged. |
| batch 2 #1644-#1646 | no controlled real-OSS before/after pair in the batch | wide/bare EAFP remained design-separated; runtime-empty status and boolean-boundary implementation were not isolated by a controlled five-repo measurement. |
| batch 3 #1647-#1649 | no controlled real-OSS before/after pair in the batch | negative-index design, Mapping integer-index boundary and refinement-candidate emitter were not isolated by a controlled five-repo measurement. |
| batch 4 #1650/#1651/#1652, measured in #1655 | `b7221595...` -> `886be8b0...` | no row presence, exact fingerprint, row composition, exit-code or file-status delta in any of the five repos. Dateutil empty-container negative-index rows intentionally persisted. The pinned sources did not expose a row transition for narrow `.get(key, default)` Mapping modeling. |
| batch 5 #1653-#1655 | no new controlled pair beyond the batch-4 measurement document | underspecified grouping and audit-tier CLI design were output/triage machinery rather than isolated host-noise modeling changes. |
| batch 6 #1656-#1658 | no controlled real-OSS before/after pair in the batch | generic coverage-row forwarding and audit-tier validation CLI changed production visibility/validation surfaces; their cumulative effect is visible only in later artifact shape, not in a dedicated controlled pair. |
| batch 7 #1659-#1662, measured in #1664 | `0babab40...` -> `4f59d7b1...` | click rows 735 -> 734 with exactly one removed fingerprint `690c363295...` (`core.py parse_args` encoding gap); no added fingerprint. packaging/requests/urllib3/dateutil exact fingerprint sets unchanged. Every after file had `extraction_status="full"`; every directory was `full_success`; `spec_extraction_gaps=0`; deterministic no-LLM lane did not exercise garbled `==>`. |
| batch 8 #1663-#1666 | no controlled five-repo measurement yet | Mapping receiver-state implementation and lifecycle/callgraph prerequisites post-date the latest controlled measurement. |

## Cumulative quantification of machine-visible noise-row movement

Across the two dedicated controlled row-level measurements that isolated host
noise modeling (batch 1 and batch 7), the cumulative exact-fingerprint movement
is small but nonzero:

- **2 defect-lane fingerprints removed with no replacement defect row**:
  - packaging `parse_wheel_filename` `102afd6e85...` in batch 1;
  - click `parse_args` encoding-gap `690c363295...` in batch 7.
- **1 defect row reclassified into explicit coverage evidence**:
  - packaging `_lookup_environment` `3a009c7786...` -> coverage fingerprint
    `ec879b6c82...` in batch 1.
- **1 previously silent coverage absence made explicit**:
  - urllib3 `_base_connection.py` TYPE_CHECKING-only coverage fingerprint
    `01a18c8312...` in batch 1.
- **0 exact fingerprint deltas** in the batch-4 controlled pair.
- **5 repositories remained exit 0** in the controlled batch-1, batch-4 and
  batch-7 pairs where exits were recorded.

These are counts of artifact transitions only. They are not counts of true or
false positives and must not be read as proof of upstream correctness.

## Persistent residual noise/evidence boundaries

The longitudinal documents repeatedly identify these unresolved classes:

1. bare/wide-exception EAFP, especially dateutil `name_from_string`;
2. empty-container negative-index shapes that intentionally remain visible;
3. broad `underspecified_intent` volume, reduced in presentation grouping but
   not semantically eliminated;
4. Python lifecycle/call-graph evidence needed before resource-state modeling;
5. transparent-body accessor/delegation shapes blocked by receiver-state and
   call-resolution prerequisites;
6. production visibility versus semantic reduction: several batches made rows
   more explicit or machine-readable without reducing row counts.

## Honest conclusion

The cumulative machine-visible effect through batch 7 is targeted rather than
broad: a small number of exact noise-row fingerprints were removed or visibly
reclassified, while most adoption rows remained stable. The largest quantitative
change in batch 7 was not row reduction but machine-readable extraction
completeness metadata. Batch 8 receiver-state implementation has not yet been
measured in a controlled five-repo pair, so no cumulative effect is claimed for
it here.

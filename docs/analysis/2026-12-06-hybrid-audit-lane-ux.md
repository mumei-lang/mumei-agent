# Hybrid audit verified/hypothesis lane UX (2026-12-06)

## Scope

This note records the hybrid audit reporting UX separation between verifier-backed defect evidence and LLM-influenced hypotheses. It is presentation-only. It is not a proof, correctness, adequacy, false-alarm-rate, or manual adjudication claim.

## Implemented behavior

Human/markdown audit reports now include an **Evidence lane separation** section whenever finding rows are present:

- `verified defect evidence lane (default CI gate)` — count and up to five row previews for rows already tiered `verified_defect_evidence`;
- `LLM hypothesis lane (report-only)` — count and up to five row previews for rows already tiered `llm_hypothesis`;
- `other review-only evidence` — count for spec-quality, extraction, environment and refinement rows outside those two lanes;
- an explicit boundary that hypotheses never become verified without independent verifier-backed evidence and that lane counts are not a measured false-alarm-zero claim.

The section uses the existing `findings` rows. It does not create, erase, re-rank, or re-tier rows and does not change fingerprints, SARIF failure policy, exit codes, or JSON schema. Nested scan-and-fix audit payloads use the same separation when their audit payload carries findings.

Text audit reports also print a compact `evidence_lanes:` count line beside the existing `evidence_tiers:` line.

## Rationale

Before this change, the machine-readable tier existed but human output showed only aggregate counts. That made it easy to misread solver-backed rows derived from LLM-influenced extraction as if they had the same evidentiary status as deterministic/native-replay evidence. The new section makes the lane boundary visible at the point of review while preserving the full unfiltered findings list below it.

## Boundary and non-goals

- No claim is made that the verified lane has a measured fixed false-alarm count of zero.
- No LLM-only or LLM-influenced row is admitted to the verified lane.
- No row is suppressed from the full findings section.
- No production fail policy is weakened or strengthened by the display.
- The lane labels classify evidence machinery, not defect truth.

## Negative controls and unreachable cases

Tests cover:

1. English direct audit payloads with verified, hypothesis and other rows;
2. Japanese wording and boundary language;
3. nested scan-and-fix audit findings;
4. compact text-report lane counts;
5. omission of the section when no finding rows exist.

Cases intentionally not covered by this slice:

- interactive filtering or collapsing UI controls;
- changing SARIF consumer policy;
- measured precision/false-alarm-rate display;
- manual TP/FP adjudication;
- promotion of hypotheses into verified evidence.

## Five-pass self-review record

Five separate reviews were performed before opening the PR:

1. semantic boundary: no false-alarm-zero or correctness claim is implied;
2. evidence discipline: rows are not retiered, erased, deduplicated, or fingerprinted differently;
3. consumer compatibility: existing JSON rows and tier validation are unchanged;
4. output coverage: human/markdown, Japanese, nested scan-and-fix, and plain text surfaces behave consistently;
5. regression coverage: targeted lane tests and existing report-formatter tests pass locally.

CI and Devin Review remain authoritative.

## Follow-up: per-finding tier labels (mumei-lang/mumei-agent#1673)

The lane section alone still left the status block and the per-finding lists unlabelled: `verification_status: refuted` and the `verification_violations` entries read the same whether the evidence was verified or an LLM hypothesis. Human/markdown reports now also:

- print `evidence_tiers:` (verified and hypothesis counts always, other tiers when non-zero) next to `finding_counts`, from `finding_summary.by_tier` or the rows;
- qualify a `refuted` status with its basis — verified/hypothesis counts, an explicit "rests only on LLM hypothesis rows" note when no verified row exists, or a note that no row in either lane backs it;
- prefix each `verification_violations`, `spec_health_issues` and `cross_validation_gaps` entry (findings section and review entrypoints) with the tier of its matching `findings` row, matched by exact message, directory file-label prefix, or path-redacted message;
- break the "other review-only evidence" count down by tier.

Entries without a matching row stay untagged; an equal message that maps to several tiers shows all of them; unknown or missing tiers are shown verbatim as unknown and never as verified. JSON, SARIF, the text report and `--fail-on` exits are unchanged.

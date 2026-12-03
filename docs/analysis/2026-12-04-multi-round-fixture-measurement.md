# Deterministic multi-round replacement-iteration fixture measurement — #1594

Date: 2026-12-04. Executor: Devin session (roadmap execution assignee). This document records exact inputs, results, negative results, and the interpretation ceiling of the first deterministic multi-round fixture measurement. Nothing here is adoption, approval, correctness, defect detection, semantic equivalence, false-acceptance resolution, or specification adequacy evidence.

## Inputs (digest-pinned)

- Fixture: `fixtures/multi_round_measurement_fixture.json` — schema `mumei-agent.multi-round-fixture/v1`, six rows. The report pins `input_digests.fixture_sha256`; the fixture bytes are committed, so reproduction is `python3 scripts/run_multi_round_fixture_measurement.py --fixture fixtures/multi_round_measurement_fixture.json --output-dir <dir>`.
- Semantics under test: `agent/multi_round_measurement.py` (#1586/#1591), `agent/iteration_semantics.py` (#1569), `agent/replacement_draft_burden.py` (#1570/#1581).
- No network, no LLM credentials, no solver involvement: validation outcomes are replayed pinned bytes, never fresh verification.

## Fixture contract decision (judgment call, recommended option taken)

Attempts are replayed **in order, one per measurement round**, including retries of one version (infrastructure failures consume an attempt without committing a version). Fixture exhaustion ends the series `generation_not_available` and is recorded as an explicit negative result — never silently padded. Alternative considered: keying attempts by version index; rejected because retries share the version index and positional honesty about attempt ordering is the lesser abstraction.

## Results

| row | stop_reason | versions | burden_established | series validation problems |
|---|---|---|---|---|
| clean-termination | terminal_state_final | 2 | True | 0 |
| stationary-fixpoint | no_progress_stationary | 2 | True | 0 |
| no-progress-cap | no_progress_cap | 3 | True | 0 |
| sparse-burden | no_progress_cap | 3 | **False** | 0 |
| infrastructure-failure | backend_failure_cap | 1 | True | 0 |
| admission-stops-clean | admission_not_justified | 2 | True | 0 |

Reviewer-burden threading over 13 committed-draft references: `partially_established` — drafts_resolved 1, unresolved 11, duplicates_collapsed 1. The one resolved draft is the schema-conforming `replacement-draft/v1` text of the clean-termination row; plain-text drafts honestly fail resolution (resolution failure is `not_established`, never zero burden). The collapsed duplicate is the stationary-fixpoint row whose v1 is byte-identical to v0 — the dedup visibility working as designed on real measurement output.

## Negative results (explicit, never hidden)

1. Three of six rows stopped at a cap or bound (`no_progress_cap` ×2, `backend_failure_cap` ×1). A cap stop is never evidence of defect or quality — it is the honest bound of what the replayed input could show.
2. `sparse-burden` row: v1 carries no numeric burden. The series records `burden_established: False` with machine-readable `burden_coverage.missing_versions` — partial coverage never presents as a complete monotone series.
3. 11 of 13 committed drafts are not schema-conforming `replacement-draft/v1` JSON (the fixture uses plain-text drafts). Their burden contribution is unresolved/`not_established` — absence of evidence, not zero load. Reviewer-burden evidence for multi-round measurement is only as strong as draft schema conformance; making drafts schema-native is consumer follow-up, not something this measurement silently repairs.
4. Escape and witness additive evidence are recorded **not_applicable** for this slice: both require verifier-executed evidence about atom-shaped drafts, while this runner replays validation outcomes deterministically without verifier execution. Recorded openly in the report under `additive_evidence_applicability` — absence is not zero and not strength. Scoping judgment call: the integrations *could* be executed over atom-shaped committed drafts in a follow-up where solver provenance is digest-pinned; the narrowest-slice reading of #1594 is measurement of iteration process, and this document flags the decision for reviewer override.
5. `infrastructure-failure` row committed no version beyond v0 — infrastructure rounds are partitioned out of semantic accounting (`accounting.infrastructure.backend_failure: 2`, empty semantic partition), never misclassified as semantic no-progress.

## Non-vacuity of the negative tests

30 tests in `tests/test_multi_round_fixture_measurement.py`, including end-to-end CLI runs. Each negative test asserts the specific machine-readable shape, not merely a non-empty problems list: stale-evidence admission stops at exactly `versions == 2` (the unconsumed attempt proves iteration halted), stationary detection requires digest equality of input/output, sparse burden asserts `burden_established is False` plus populated `missing_versions`, duplicate-identity overwrite prevention verifies distinct paths plus on-disk digest equality per ref, and the forbidden-claims test scans the whole report blob for positive approval/correctness/defect vocabulary.

## Interpretation ceiling (verbatim from the report)

> this report measures the iteration process on deterministic replayed inputs only — a validated replacement is never adoption, approval, correctness, defect detection, semantic equivalence, false-acceptance resolution, or specification adequacy; evidence absence is never zero and never strength; no acceptance-rate target exists and nothing herein is tuned against known benchmark outcomes

## Residual limits

- The fixture is hand-authored to exercise stop rules; it is not benchmark-derived. Generalizing fixture derivation from benchmark rows is separate follow-up and must not become acceptance-rate tuning.
- Draft schema conformance (point 3) means burden evidence is mostly unresolved for plain-text drafts — honest, but thin. Consumers wanting burden measurement must produce schema-native drafts.
- Review coverage: Devin Review API is billing-unavailable in this environment; CI runs it automatically. Alternative coverage: parent review, independent review norms, and the 5-pass self-review recorded in the PR.

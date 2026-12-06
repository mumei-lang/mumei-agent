# Adoption noise reduction re-measurement (2026-12-06)

This note records a deterministic re-measurement of the real-source adoption rows discussed in `mumei-demo/docs/ADOPTION_EVIDENCE.md` after the three mumei-agent noise-reduction changes in #1640, #1641 and #1642. It is a machine comparison of emitted row classifications. It is not a manual true-positive/false-positive re-adjudication, not proof of correctness for the audited projects, and not an adequacy claim for the detector.

## Measurement boundary

Target repositories were checked out at the exact revisions already pinned by the adoption evidence:

| Repository | Pinned revision | Audit target |
|---|---|---|
| `pypa/packaging` | tag `26.4`, commit `19a13d0652ab358ac6be3f069a7fb2f1b304ac73` | `src/packaging` |
| `psf/requests` | tag `v2.34.2`, commit `6e83187b8feb273ed4c6cdab5efd8d54901dfab3` | `src/requests` |
| `pallets/click` | tag `8.5.1`, commit `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` | `src/click` |
| `urllib3/urllib3` | tag `2.8.0`, commit `b1d30ab61fe0db8f11092805e8c5ac43e091064a` | `src/urllib3` |
| `dateutil/dateutil` | tag `4.0.0`, commit `a78cbd81d5d03b5f126eb36edb92bca78972c804` | `src/dateutil` |

The controlled mumei-agent comparison uses the immediate pre-fix develop commit and the merge commit containing exactly the three independent noise-reduction PRs:

- before: `a9fc266d47bdf79bd914a637eca0dce6a8c0c6dd`
- after: `3cd149c4cce498ba8e229f6bf376816a033c9d56`
- first-parent delta between them: only #1640, #1642 and #1641 merge commits
- verifier binary: `mumei 0.7.1`, mumei checkout `257de2029df9bface1c4be92cb0098ed7beef9a4`, binary sha256 `61c61d097d0bd516a661468ce709c1f0c7934477ff3aa3b0bf69ba3d72a46dfc`
- Python: `3.12.16`
- no LLM/API lane: `LLM_API_KEY` and `OPENAI_API_KEY` were set to empty values
- finding policy: `--fail-on never`; migration execution was not enabled; planted specimens were not used or modified

Representative command per repository and lane:

```bash
env LLM_API_KEY= OPENAI_API_KEY= MUMEI_BIN=/path/to/mumei PYTHONPATH=/path/to/mumei-agent-checkout \
  python -m agent audit \
  --code-file /path/to/repository/src/package \
  --language python \
  --json \
  --output audit.json \
  --sarif-output audit.sarif \
  --fail-on never
```

The historical adoption-evidence page was measured at older mumei-agent pin `9611ed96fe7c91460d654cfdab0441589ae1c127`. Many unrelated detector and extraction changes landed between that pin and the immediate pre-fix commit, so the table below uses `a9fc266d` as the controlled before lane. Historical rows are used only to identify the adoption-noise targets, not as a controlled isolation of these three PRs.

## Aggregate machine comparison

| Repository | Before exit / rows | After exit / rows | Machine-visible change |
|---|---:|---:|---|
| packaging | `0` / 7 rows (2 code, 2 spec, 3 model limitation) | `0` / 6 rows (0 code, 2 spec, 3 model limitation, 1 coverage) | two code rows left the code lane: one became explicit EAFP coverage evidence, one had no replacement row after count/maxsplit arithmetic |
| requests | `0` / 2 rows (1 spec, 1 model limitation) | `0` / 2 rows (same composition) | unchanged |
| click | `0` / 9 rows (1 spec, 8 model limitation) | `0` / 9 rows (same composition) | unchanged |
| urllib3 | `0` / 4 rows (4 model limitation) | `0` / 5 rows (4 model limitation, 1 coverage) | one explicit TYPE_CHECKING coverage row added; no exit-code change in this controlled pair |
| dateutil | `0` / 7 rows (5 code, 2 spec) | `0` / 7 rows (same composition) | unchanged |

Verification-status distributions were unchanged for requests, click, urllib3 and dateutil. Packaging changed from 6 `verified` / 15 `unverifiable` / 1 `refuted` to 6 `verified` / 16 `unverifiable` / 0 `refuted`; that file-level change corresponds to the `parse_wheel_filename` defect row no longer being emitted. This is a row-classification observation, not a proof that the function is correct.

## Target-row outcomes and feedback mapping

| Target row | Controlled before | Controlled after | Feedback reading |
|---|---|---|---|
| packaging `_lookup_environment` | `code` / `error` / `verified_defect_evidence` / basis `z3`, fingerprint `3a009c7786e053675882cc095859ecf74b6e9f4b206d563970da10e4ae716fae` | no active defect row with that fingerprint; new `coverage` / `info` / `unsupported_extraction` / basis `finite-static-observation`, line 348, fingerprint `ec879b6c827de8106da1364e87219023cc86ad7a7f6670d94a9576efa083699f` | #1640 had the intended machine effect for narrow `try/except KeyError`: the row remains visible as handled-pattern coverage evidence rather than disappearing silently. The pre-existing encoding-gap and `spec precondition assumed` rows remain unchanged. |
| packaging `parse_wheel_filename` | `code` / `error` / `verified_defect_evidence` / basis `deterministic-static-analysis`, fingerprint `102afd6e8527d37166cccdc9e80e9eb3073495cbd72edab5bf662c617138bf0d` | no replacement finding row | #1641 had the intended machine effect for the pinned `dashes not in (4, 5)` + `split("-", dashes - 2)` shape. The absence is a positive arithmetic exclusion of those indexed accesses inside the implemented model, not a coverage limitation row and not a correctness verdict. |
| dateutil `name_from_string` | `code` / `error` / `verified_defect_evidence` / basis `deterministic-static-analysis`, fingerprint `8ecc056d230e62bfcd05d79268a02bac0b178c40f1b0d3d49251648500fb2889` | same category, severity, tier, basis and fingerprint | none of the three fixes affected this row. The source uses a bare `except`, not the narrow `KeyError`/`IndexError`/`AttributeError` handler vocabulary modeled by #1640. This is the clearest residual EAFP adoption-noise target. |
| urllib3 `_base_connection.py` | no row for the file; file status `verified`; process exit `0` | `coverage` / `info` / `unsupported_extraction` / basis `finite-static-observation`, line 31, fingerprint `01a18c8312b1d1fed7351400931b69dd3b728eaac9b989a6a74efd8efc2d15da`; process exit `0` | #1642 made the coverage gap explicit. The historically documented `No Mumei atoms generated` extraction error and exit `2` belong to the older `9611ed96` evidence pin; by the immediate pre-fix commit the file was already silently `verified` with zero rows, so the controlled machine effect is silent-empty coverage -> explicit coverage limitation, while exit remains `0`. This does not increase runtime coverage. |

## Residual rows relevant to the next noise-target selection

These are machine-visible rows after the controlled after run. Ordering below is a triage suggestion, not a severity or correctness claim.

1. **Bare/wide-exception EAFP split indexing** — dateutil `tz/win.py::name_from_string` remains a deterministic static-analysis defect row because the catch-all handler is outside the narrow EAFP vocabulary. Modeling this needs care: a bare `except` can hide substantially more than lookup failure, so broadening the reclassification rule without an explicit handled-pattern boundary would risk laundering real defects.
2. **Boolean equality lowering gaps** — click and urllib3 emit repeated `encoding-gap` rows for shapes such as `result == true`, `result == false`, `result == has_ipv6`, `result == exit_result` and `result == rv`. These are already `unsupported_extraction`, but they reduce extraction coverage and can displace more useful evidence.
3. **Mapping/dictionary integer-index encoding gaps** — packaging and requests emit `Expected int` lowering failures for generated guards such as `key >= 0 && key < len_environment` or `len___dict__`. The EAFP row is now visibly classified, but the underlying host-key/type mismatch remains an extraction-modeling target.
4. **Python sequence negative-index and API-intent noise** — dateutil still emits code rows for `rrule.__getitem__`, `_find_trans`, `_ymd2ord`, and `name_from_string`; the prior manual adoption review classified several sequence-index rows as host-language false positives. Any future modeling must distinguish valid negative indexes and deliberate `IndexError` API behavior from unhandled violations.
5. **Sentinel-returning search robustness row** — dateutil `get_abbr` remains a code row for use of a `-1`-capable search result as an index. The prior adoption evidence called this a potential malformed-input robustness gap requiring human confirmation; it should not be grouped with pure detector noise without human adjudication.
6. **Runtime-empty module status semantics** — urllib3 `_base_connection.py` is `verified` in file status even in the after lane while carrying an explicit coverage limitation. The coverage row is honest, but the file-level status vocabulary can still be misread as runtime verification coverage. A separate status/aggregation distinction may be needed; this inventory does not implement one.
7. **Specification-information rows** — `spec precondition assumed` rows are already `spec_quality` and report-only. They remain review-noise candidates only if consumers treat all rows as defects; that is a consumer-education/policy issue rather than a defect-detector suppression target.

## Hybrid audit evidence-tier inventory

Roadmap Phase 2 item 4 is partially present in the current audit output. This section is an inventory only; no implementation change is included here.

| Tier | Current output/infrastructure state |
|---|---|
| `verified_defect_evidence` | Emitted on finding rows for deterministic static analysis, native replay, and solver-backed violations from deterministic extraction. Included in fingerprints only through the underlying category/basis/message, not as a mutable fingerprint input. Default CI failure policy may fail on this tier. |
| `llm_hypothesis` | Emitted for solver-backed violation rows when `spec_extraction_llm` is true. Native replay and direct static analysis remain verified defect evidence because they do not depend on model fidelity. |
| `spec_quality` | Emitted for spec-health/cross-validation/trusted-atom rows. These rows are report-only under the default tier-aware failure policy. |
| `unsupported_extraction` | Emitted for encoding gaps and adoption coverage-limitation rows. Coverage rows use basis `finite-static-observation`; encoding gaps use `mumei-encoding`. |
| `environment` | Emitted for operational rows and malformed extraction rows. Operational errors still lead to process exit `2` independently of `--fail-on never`. |
| `spec_refinement_candidate` | Present in the pinned vocabulary and validation matrix, but currently reserved: no production emitter was found in this inventory. |

Machine-readable separation already present:

- every projected finding row has `evidence_tier`, `verification_basis`, `triage_bucket` and `fingerprint` fields under schema `mumei.audit-findings/v1`;
- `finding_summary.by_tier` emits all six tiers, including zero-count tiers, plus `not_established_files` and a `tier_policy` block;
- SARIF rows carry the per-result `mumei:evidence_tier` property and the report carries tier counts;
- `agent/audit_tier_validation.py` defines a fail-closed tier/basis compatibility matrix and a pinned default policy in which only `verified_defect_evidence` fails CI by default;
- `audit_exit_code` implements that tier-aware default, with `--fail-on legacy` retained as an explicitly named compatibility mode.

Inventory gaps / integration boundaries:

- `audit_tier_validation.validate_report` is currently exercised as a library/test boundary; this inventory did not find a production CLI consumer path that validates an emitted audit report through it;
- `spec_refinement_candidate` has no emitter yet, so downstream behavior is preparatory rather than evidence of refinement workflow integration;
- tier separation does not itself solve host-language modeling noise: the dateutil bare-`except` row remains `verified_defect_evidence` because deterministic static analysis emitted it, even though adoption review treats it as residual EAFP noise;
- tier labels classify evidence machinery, not truth, severity, adequacy, or human acceptance.

## Evidence boundary

This re-measurement supports narrow machine statements about row presence, row classification, fingerprints, file-status counts and process exits at the listed pins. It does not establish that the audited upstream code is correct, that the detector is correct in general, that suppressed/absent rows were false positives, or that remaining rows are true positives. Manual TP/FP adjudication remains the separate human review step documented in the adoption evidence.

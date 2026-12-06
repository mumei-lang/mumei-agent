# Post-batch-4 controlled adoption re-measurement (2026-12-06)

This note records a deterministic no-LLM comparison of the real-source adoption
rows before and after the fourth noise-target batch. It records only emitted
row presence, row classification, fingerprints, file-status counts and process
exits. It is not manual TP/FP adjudication, not proof of correctness for the
audited projects, and not an adequacy claim for the detector.

## Measurement boundary

The target repositories remained at the same pinned revisions used in the
earlier controlled measurement:

| Repository | Pinned revision | Audit target |
|---|---|---|
| `pypa/packaging` | `19a13d0652ab358ac6be3f069a7fb2f1b304ac73` (`26.4`) | `src/packaging` |
| `psf/requests` | `6e83187b8feb273ed4c6cdab5efd8d54901dfab3` (`v2.34.2`) | `src/requests` |
| `pallets/click` | `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` (`8.5.1`) | `src/click` |
| `urllib3/urllib3` | `b1d30ab61fe0db8f11092805e8c5ac43e091064a` (`2.8.0`) | `src/urllib3` |
| `dateutil/dateutil` | `a78cbd81d5d03b5f126eb36edb92bca78972c804` (`4.0.0`) | `src/dateutil` |

Controlled mumei-agent pins:

- before: `b72215956f7969993f6fbb4cd81c52c582194aa2` — the immediate pre-batch-4
  develop state after #1649
- after: `886be8b0e88366f9c98940b6cf454ab85e4a1862` — the merge commit of #1652
- first-parent delta: exactly #1650 (negative-index modeling), #1651
  (underspecified inventory; documentation only) and #1652 (narrow Mapping key
  absence modeling)
- verifier binary: `mumei 0.7.1`, sha256
  `61c61d097d0bd516a661468ce709c1f0c7934477ff3aa3b0bf69ba3d72a46dfc`
- Python: `3.12.16`
- no LLM/API lane: `LLM_API_KEY` and `OPENAI_API_KEY` were set to empty values
- finding policy: `--fail-on never`; migration execution was not enabled;
  planted specimens were not used or modified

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

Because the before pin is intentionally the immediate pre-batch-4 state, row
counts here are not numerically comparable with the older batch-3 document.
The intervening batches changed unrelated modeling and reporting surfaces.
Only the before/after pair below is controlled for #1650/#1652.

## Aggregate machine comparison

Row counts below are active machine-readable finding rows in `file_results`.
A fingerprint is considered changed only when the exact fingerprint string
appears in one lane and not the other.

| Repository | Before exit / rows | After exit / rows | Fingerprint delta | File-status distribution delta |
|---|---:|---:|---|---|
| packaging | `0` / 2 | `0` / 2 | none | none |
| requests | `0` / 0 | `0` / 0 | none | none |
| click | `0` / 2 | `0` / 2 | none | none |
| urllib3 | `0` / 1 | `0` / 1 | none | none |
| dateutil | `0` / 9 | `0` / 9 | none | none |

Composition was also unchanged:

- packaging: one `coverage`/`unsupported_extraction` row and one
  `model_limitation`/`unsupported_extraction` row;
- click: one `spec`/`spec_quality` row and one
  `model_limitation`/`unsupported_extraction` row;
- urllib3: one `coverage`/`unsupported_extraction` row;
- dateutil: five `code`/`verified_defect_evidence` rows, two
  `spec`/`spec_refinement_candidate` rows and two `spec`/`spec_quality` rows;
- requests: no active rows in either lane.

## Target-row outcomes

| Target area | Controlled observation | Interpretation boundary |
|---|---|---|
| dateutil `rrule.py::__getitem__` | same code finding and fingerprint `b0245fb996...`; counterexample remains `item=-1, len_self._cache=0` | #1650 preserves this review shape because length zero makes every negative or non-negative index invalid. No recall-loss suppression occurred. |
| dateutil `tz/_tzfile.py::_find_trans` | same code finding and fingerprint `76637424bd...`; counterexample remains `idx=-1, len_self._ttinfos=0` | same empty-container boundary as above. |
| dateutil `tz/_tzfile.py::_ymd2ord` | same code finding and fingerprint `9d57db7654...`; counterexample remains `month=-1, len_cls._DAYS_BEFORE_MONTH=0` | same empty-container boundary as above; this row is not evidence that the real container is empty at runtime. |
| dateutil `tz/win.py::name_from_string` | same code finding and fingerprint `8ecc056d23...` | unchanged; this target is bare/wide-exception EAFP and outside the batch-4 modeling slice. |
| Mapping `.get` key absence | no active row presence or fingerprint delta in any of the five repositories | the pinned sources did not expose a machine-visible row transition for the narrow lexical `.get(key, default)` shape. This is a non-demonstration, not evidence that the modeling is unused in general. |
| sequence-protocol additive context rows | no active audit-finding rows with pattern `python_sequence_protocol_index_error_intent` in either lane | the scan helper can emit these rows, and unit coverage exercises the helper, but this controlled production audit surface did not emit them; see the wiring observation below. |

## Production wiring observation

`scan_python_source` emits cataloged coverage-limitation rows in the direct
cross-validation path, and #1650 added unit-covered sequence-protocol context
rows there. In the directory-audit production lane measured here,
`ForeignCodeVerifier.verify` currently forwards only handled-pattern EAFP rows
through `coverage_limitations`; it does not forward the full generic
`scan_source` result. Consequently the additive sequence-protocol context rows
are not machine-visible in these production audit artifacts even when the
scanned source contains `__getitem__` or explicit `IndexError` control flow.

This is a production-output wiring gap in the measured surface, not a silent
suppression of defect rows: the underlying defect findings remained present
with unchanged fingerprints. It is also not evidence about direct library or
cross-validation consumers.

## Honest reading

The batch-4 controlled comparison produced **no emitted finding-row presence,
fingerprint, composition, exit-code or file-status delta** on these five pinned
repositories. The negative-index implementation intentionally preserves the
observed empty-container counterexamples, and the pinned repositories did not
exercise a row-removing valid-negative-index shape. The Mapping `.get` slice
likewise had no machine-visible row transition on these sources.

This result does not refute the modeling changes, because row-level production
output is a coarse projection of contract extraction. It also does not validate
them as correct or adequate. It establishes only that, for this controlled
artifact set, adoption-noise rows were unchanged.

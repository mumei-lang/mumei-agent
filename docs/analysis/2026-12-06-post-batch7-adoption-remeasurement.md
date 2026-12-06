# Post-batch-7 controlled adoption re-measurement (2026-12-06)

This note records a deterministic no-LLM comparison of real-source adoption
rows before and after the seventh batch. It records emitted row presence,
fingerprints, classifications, extraction-reporting metadata, file statuses and
process exits only. It is not manual TP/FP adjudication, not proof of
correctness for the audited projects, and not an adequacy claim for the
detector.

## Measurement boundary

The target repositories remained at the pinned revisions used in the earlier
controlled measurements:

| Repository | Pinned revision | Audit target |
|---|---|---|
| `pypa/packaging` | `19a13d0652ab358ac6be3f069a7fb2f1b304ac73` (`26.4`) | `src/packaging` |
| `psf/requests` | `6e83187b8feb273ed4c6cdab5efd8d54901dfab3` (`v2.34.2`) | `src/requests` |
| `pallets/click` | `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` (`8.5.1`) | `src/click` |
| `urllib3/urllib3` | `b1d30ab61fe0db8f11092805e8c5ac43e091064a` (`2.8.0`) | `src/urllib3` |
| `dateutil/dateutil` | `a78cbd81d5d03b5f126eb36edb92bca78972c804` (`4.0.0`) | `src/dateutil` |

Controlled mumei-agent pins:

- before: `0babab40d8b23b7944191b6cc9ba8aba90ab2569` — the immediate pre-batch-7
  develop state after #1658
- after: `4f59d7b100f92730b3a9cb9c75b5b0079226d6f6` — the merge commit of #1662
- first-parent delta: exactly #1659 (Mapping receiver-state design), #1661
  (residual boolean extraction shapes), #1660 (garbled-operator partial
  extraction), and #1662 (multi-file extraction reporting), in merge order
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

## Aggregate machine comparison

Rows below are machine-readable finding rows in `file_results`; additive
coverage rows are included because batch 6 made them production-visible. A
fingerprint delta means exact fingerprint presence in one lane and absence in
the other.

| Repository | Before exit / rows | After exit / rows | Fingerprint delta | Before file statuses | After file statuses | After extraction summary |
|---|---:|---:|---|---|---|---|
| packaging | `0` / 772 | `0` / 772 | none | 4 verified / 16 unverifiable / 2 no_runtime_atoms | 5 verified / 15 unverifiable / 2 no_runtime_atoms | `full_success`, 22/22 full |
| requests | `0` / 381 | `0` / 381 | none | 8 verified / 8 unverifiable / 3 no_runtime_atoms | 13 verified / 3 unverifiable / 3 no_runtime_atoms | `full_success`, 19/19 full |
| click | `0` / 735 | `0` / 734 | 1 removed / 0 added | 7 verified / 10 unverifiable | 8 verified / 9 unverifiable | `full_success`, 17/17 full |
| urllib3 | `0` / 415 | `0` / 415 | none | 13 verified / 19 unverifiable / 3 no_runtime_atoms | 23 verified / 9 unverifiable / 3 no_runtime_atoms | `full_success`, 35/35 full |
| dateutil | `0` / 337 | `0` / 337 | none | 4 verified / 13 unverifiable / 2 refuted / 1 no_runtime_atoms | 8 verified / 9 unverifiable / 2 refuted / 1 no_runtime_atoms | `full_success`, 20/20 full |

The click removed fingerprint was `690c363295...` on `core.py`: a
`model_limitation`/`unsupported_extraction` encoding-gap row for `parse_args`
whose message reported failure to lower `ensures 'result == args'`. No exact
fingerprint was added anywhere in the five repositories.

## Extraction robustness and partial-result reporting observations

- Every after-lane file had `extraction_status="full"`; every directory had
  `extraction_summary.status="full_success"` with zero partial and zero failed
  files.
- Every after-lane file had zero `spec_extraction_gaps`.
- Consequently the deterministic no-LLM lane did not exercise the garbled
  `==>` partial-extraction path. The lane establishes machine-readable
  presence/absence of the new metadata on these inputs only; it does not
  validate Rust/Solidity LLM extraction behavior.
- Exit classification remained unchanged (`0` in all ten runs). No all-files
  contract relaxation was introduced or observed.

## File-status transitions

The following file-level `verification_status` transitions were observed. They
are mechanical artifact transitions, not proof that the corresponding project
code is correct.

| Repository | Transition |
|---|---|
| packaging | `_tokenizer.py`: unverifiable -> verified |
| requests | `adapters.py`, `auth.py`, `compat.py`, `hooks.py`, `models.py`: unverifiable -> verified |
| click | `_textwrap.py`: unverifiable -> verified |
| urllib3 | `__init__.py`, `_collections.py`, `connection.py`, `response.py`, `socks.py`, `fields.py`, `request.py`, `retry.py`, `ssl_.py`, `ssltransport.py`: unverifiable -> verified |
| dateutil | `_tzdata_impl.py`, `easter.py`, `_factories.py`, `win.py`: unverifiable -> verified |

These transitions are consistent with the batch-7 boolean/local-return
extraction boundary changing which extracted atoms are emitted for local or
rebound boolean returns. They must not be read as a reduction in defect counts:
finding-row fingerprints were unchanged except for the single click encoding
gap. They also do not establish that the resulting contracts are strong;
vacuous or boundary clauses remain subject to the existing spec-quality and
refinement-candidate lanes.

## Honest reading

Batch 7 produced almost no emitted finding-row delta on these deterministic
no-LLM inputs. The material machine-readable change is reporting visibility:
per-file extraction completeness and directory aggregate extraction summaries
are now explicit. The garbled-operator path was not exercised because these
pinned no-LLM audits did not produce garbled operator clauses. The single
removed click row is consistent with avoiding an invalid boolean/local-result
lowering, but this comparison alone does not prove the modeling correct or
adequate.

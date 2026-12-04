# Adoption coverage limitations in tiered audit evidence (mumei-agent#1604)

## Integration semantics

#1601 emits `mumei-agent.adoption-coverage-limitation/v0` rows on audit results; this slice projects
them additively into audit findings as `category="coverage"` rows with `evidence_tier="unsupported_extraction"`,
`verification_basis="finite-static-observation"`, severity `info`, triage bucket `informational`.

- **Report-only under every fail_on mode**: the tier is in the non-failing vocabulary and the category
  keeps rows out of every code-finding lane — including `legacy`, which reproduces pre-tier behavior
  only for code findings. Verified defect evidence still fails CI in the presence of coverage rows.
- **No defect suppression**: rows are additive; defect rows' count, messages and fingerprints are
  untouched. A coverage-limited region means defects there are not established as absent — never that
  defects are present, and never that present defects elsewhere are weakened.
- **Validation boundary fail-closed**: rows whose shape diverges (wrong schema, missing/extra keys,
  unknown classification, wrong evidence class, non-object rows) surface as loud malformed-row findings
  marked low-confidence — they never silently vanish, never pass as valid coverage, and still never
  become defects or CI failures.

## Consumer guidance

Unmodeled regions named in these rows carry `not_established` semantics: the audit learned nothing
about exception-path, key-dependent, count-dependent, annotation-only or wraparound-index behavior.
Consumers should treat the row as a map of where evidence ends, never as noise to subtract and never
as acceptance. No approval/correctness/adequacy score exists anywhere in this surface.

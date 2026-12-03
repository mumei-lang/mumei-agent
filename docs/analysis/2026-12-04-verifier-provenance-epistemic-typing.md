# Verifier provenance epistemic typing (#1598)

## Decision

Binary facts (presence, sha256 digest, resolved path) are *established*: the bytes
were read and hashed in this process. The source commit was previously written into
the same flat dictionary even though it is only *inferred*: it is derived by walking
the filesystem three levels up from the binary and running `git rev-parse HEAD` there.
A binary copied into a repository-shaped directory produces exactly the same shape, so
that commit value is never evidence that the binary was built from it.

The epistemic split is made structural so consumers cannot over-read it:

```
verifier_provenance: {
  epistemic_typing: "mumei-agent.verifier-provenance/v2",
  established: { mumei_bin_present, mumei_bin_sha256, mumei_bin_resolved_path },
  inferred:    { mumei_source_commit, mumei_source_commit_basis, inference_ceiling }
}
```

## Trust-boundary judgments

1. **Nested structure, not a parallel label field.** A label like
   `"strength": "inferred"` beside a flat `mumei_source_commit` can be stripped or
   dropped without structural failure. Putting the inference in its own block means a
   consumer reading `established` can never accidentally pick up the commit.
2. **Basis label required for any concrete commit.** A 40-hex commit in the inferred
   block without `mumei_source_commit_basis == "inferred_from_binary_path_layout"` is
   rejected — the commit-without-basis shape reads as a verified trust root.
3. **The inference ceiling text is pinned exactly.** `inference_ceiling` must be the
   pinned sentence. A weakened or missing ceiling is structural failure, not a warning.
4. **Upgraded label tokens are rejected structurally.** `verified`, `trust_root`,
   `trusted`, `attested` and similar in the basis label or any extra keys fail
   validation — stronger provenance may never be claimed than what path-layout
   inference establishes.
5. **Honest absence preserved.** Missing/unreadable binary yields `mumei_bin_present:
   false` plus `not_established` strings — never zero, never a fabricated digest,
   never a crash.
6. **Shared resolver for escape and witness.** Both evidence types previously carried
   near-identical copies. Both now delegate to `agent/verifier_provenance.py`, so the
   semantics cannot diverge.
7. **No stronger source fabricated.** The mumei binary does not currently expose an
   embedded build commit we could read as a stronger provenance source, so none is
   claimed. If one is exposed later it belongs in the established tier only if it is
   read from the binary bytes themselves.

## What consumers may and may not infer

| fact | may infer | may not infer |
|---|---|---|
| established.mumei_bin_sha256 | the exact bytes that were hashed | anything about how the bytes were produced |
| established.mumei_bin_resolved_path | where the binary was found at measurement time | that the path is canonical or current now |
| established.mumei_bin_present | a binary was readable | anything else |
| inferred.mumei_source_commit | a reproduction convenience: a repository at that layout had this HEAD | that the binary was built from this commit; that the commit is a trust root; any correctness, approval or adoption claim |

## Non-goals

Row outcomes are unchanged. Escape and witness evidence remain additive/report-only.
No witness synthesis. No network access. The mumei-demo vendored artifacts in
downstream consumers are pinned byte-identical evidence — this v2 typing applies to
newly generated artifacts; the schema bump from v1 is itself the machine-visible
signal.

## Negative tests (tests/test_verifier_provenance.py)

- repo-shaped copied binary: commit stays in inferred tier with exact basis label,
  never in established (test fabricates a git repo three levels above a copied binary
  and asserts the full split)
- missing git metadata: `not_established`, basis `not_established`, still valid
- unreadable/missing binary: honest absence, valid, no crash
- upgraded basis label (`"verified"`) on a concrete commit: rejected
- concrete commit with basis `not_established`: rejected as trust-root-shaped
- correct basis with concrete commit: accepted (non-vacuous positive control)
- stripped/wrong epistemic_typing (including downgraded `v1`): rejected
- flat legacy v1 shape: rejected
- weakened inference ceiling text: rejected
- missing inferred/established blocks or keys: rejected
- non-bool presence, non-hex sha256: rejected
- upgraded tokens in extra inferred keys: rejected

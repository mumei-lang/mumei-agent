# Vocabulary audit negation hardening — mumei-agent#1610

## Problem reproduced in review

`classify_guarded` fell back to `negated_or_ceiling` on any substring match
of negation markers anywhere in the line. Positive-looking verdict claims
passed the audit by appending a comment containing `never`, or through
unrelated words like `nevertheless`. This contradicted the documented
exact/reviewed boundary.

## Hardening (no audit weakening — strictly narrower)

1. **Comment stripping before fallback evaluation**: the negation fallback
   only inspects the code part of a line; trailing comments can no longer
   neutralize a positive code occurrence. Pure comment lines are evaluated
   on their own text — prose negation stays legitimate there.
2. **Word-boundary marker matching**: `nevertheless` and other substring
   collisions never count as negation.
3. **Key-position exclusion**: a guarded token in dict-key position
   (`"token": ...`) is a claim surface — the fallback never applies there
   because a negation elsewhere in the line cannot scope over the produced
   value. Exact reviewed classification is required instead.

## Consequence

One previously passing line (`"valid": not problems,` in intent
traceability) no longer rode the fallback — it is a key-position boolean
well-formedness flag, reviewed individually into the exact allowlist as
`structural_validity_flag`. All other reviewed classifications unchanged;
the audit passes fail-closed post-hardening (262 modules, 111 artifacts).

Attack strings from the review (never-comment, nevertheless, caps variants,
key-position-with-negation) are regression-tested as ambiguous/fail.


## Follow-up hardening (review round 2 — value-producing positions)

Even after comment stripping, incidental negation inside a code line passed
claim-shaped literals: `outcome = "correctness" if not broken else "unknown"`
classified as negated because `not` appeared anywhere in the line, though the
negation never scopes over the produced value. Fixed by position analysis:
a quoted-token occurrence is a **value-producing occurrence** when it directly
follows `=` (assignment, excluding comparison operators), `return`, `yield` or
a dict-value colon. Any value-producing occurrence makes the line ineligible
for the negation fallback — exact reviewed classification is required.

Reading positions (membership tests `x not in {...}`, lookups `.get("token")`,
comparisons) are unaffected: enumeration vocabulary tuples and ceiling
machinery keep passing. Regression evidence: the five attack strings from the
review all classify `ambiguous`; the repo audit still passes with zero new
exact-review entries needed (262 modules, 111 artifacts) — no legitimate line
was producing claim-shaped literals through the fallback.

Known pre-existing blind spots (unchanged by this work, separate candidates):
keyword-argument positions, string concatenation building verdict text, and
unquoted prose occurrences are outside the quoted-token scan entirely.


## Final form (review round 3 — code-line fallback abolished)

Positional analysis cannot enumerate value-producing positions on a
line-based scanner: nested conditionals (`outcome = ("correct" if ...)`),
containers (`return ["correct" if ...]`), emission (`print("correct")`),
and call arguments (`str("correct")`) all produce claim-shaped values that
incidental negation never scopes over. Rather than playing regex whack-a-mole
against Python syntax, the code-line negation fallback is **abolished**:
every code-line occurrence of a guarded token now requires an exact reviewed
allowlist entry, or it is ambiguous and fails the audit.

Verified zero fallout: the repo audit passes unchanged (262 modules, 111
artifacts) because every live occurrence was already exactly reviewed or sits
in negated comment prose — confirming the fallback was audit slack, not a
load-bearing classification. Pure comment lines keep the word-boundary
negated-prose classification: comments are documentation context, not claim
surfaces.

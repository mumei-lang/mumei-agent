# `underspecified_intent` noise pool inventory (2026-12-06)

## Scope and evidence boundary

Wave-1 measurement recorded `underspecified_intent` as the dominant spec-noise
pool: 2,782 subjects across packaging, requests, click, urllib3 and dateutil,
with display-level compression but no semantic reduction. This inventory uses
the recorded Wave-1 volume for scope and the deterministic no-LLM controlled
artifacts under `/home/ubuntu/adoption-remeasure-controlled/after` for shape
classification. The controlled artifacts contain 3,003 subject rows; they are
not numerically identical to Wave-1 because the audit pipeline and extraction
changed after the original measurement. This is a shape inventory only — no
manual TP/FP adjudication, no implementation claim, no correctness or adequacy
claim.

## Mechanical shape distribution in the controlled artifacts

Rows are `function.requires` / `function.ensures` subjects. A row is counted
as `docstring` when the same-named function in the audited file has a docstring;
this is a mechanical proxy for available prose, not proof that the prose caused
the row.

| shape | rows | share of 3,003 |
| --- | ---: | ---: |
| public API, docstring present | 990 | 33.0% |
| public API, no docstring | 586 | 19.5% |
| private helper, docstring present | 420 | 14.0% |
| private helper, no docstring | 432 | 14.4% |
| dunder/protocol, docstring present | 77 | 2.6% |
| dunder/protocol, no docstring | 498 | 16.6% |

By clause side: 1,580 `requires` rows and 1,423 `ensures` rows. By prose proxy:
1,487 docstring rows and 1,516 no-docstring rows. By visibility: 1,576 public,
852 private and 575 dunder rows.

The strongest structural regularity is pairing. There are 1,630 unique
`(file, function)` subject groups; 1,373 of them (84.2%) have both trivial
`requires` and trivial `ensures` rows. Collapsing exact pairs mechanically would
reduce 3,003 row-level subjects to 1,630 groups, but that is grouping only: it
does not establish any additional requirement semantics.

Per-repo row counts in the controlled artifacts:

| repo | rows | unique groups | both-clause groups |
| --- | ---: | ---: | ---: |
| packaging | 791 | 426 | 365 |
| urllib3 | 699 | 374 | 325 |
| click | 679 | 362 | 317 |
| dateutil | 441 | 254 | 187 |
| requests | 393 | 214 | 179 |

## Dominant concrete shapes

### 1. Paired trivial contract rows for one function

The dominant shape is not one missing clause; it is a function whose extracted
contract stayed trivial on both sides even though the function is mentioned in
prose or source-derived text. Examples include public utility methods,
private parser helpers and constructors.

Semantic reduction possibility: **high for compression, low for elimination**.
Pairing rows into one review unit is mechanical and honest. Eliminating them
would require proving either that no contract was intended or extracting a
real precondition/postcondition; neither follows from the row itself.

### 2. Dunder/protocol methods with implicit Python semantics

Frequent names include `__init__` (122 rows), `__repr__` (58), `__eq__` (32),
`__str__` (31), `__getattr__` (23), `__iter__` (23), context-manager methods
(`__enter__`/`__exit__`, 37 combined), pickle/state methods
(`__getstate__`/`__setstate__`, 40 combined), and collection protocol methods
such as `__len__`/`__contains__` (22 combined). Most are no-docstring rows.

Semantic reduction possibility: **medium**. Python protocol vocabulary can
mechanically separate protocol-shaped subjects from free-form business logic.
However protocol membership alone does not supply exact postconditions.
`__repr__` returning a string is type information, not evidence of the intended
representation. This can reduce triage noise by grouping or deprioritization,
but automatic clause completion would fabricate intent.

### 3. Public API prose that is descriptive but not contractual

The largest single bucket is public functions with docstrings (990 rows).
Representative shapes are descriptive prose such as “return the config folder”,
“move file pointer back”, or “wait for writing to be available”. The prose
mentions behavior, but does not pin machine-checkable boundary conditions,
error behavior, mutation, or result equality.

Semantic reduction possibility: **medium to high for targeted clause families**.
Some recurring families may be modelable:

- resource lifecycle verbs (`close`, `flush`, `read`, `write`, `send`) —
  state-transition/effect contracts rather than numeric contracts;
- simple accessors/properties — result equality to a backing attribute when
  the body is mechanically transparent;
- predicates (`is_*`, `has_*`) — boolean result shape plus explicit boundary
  conditions;
- delegating wrappers — equality to the delegated call when the delegation is
  direct.

These are not universally safe. Side effects, mutation, I/O, exceptions and
API-intent boundaries remain outside simple equality templates.

### 4. No-docstring public API rows

586 rows are public API functions without a docstring in the mechanical proxy.
The mention may come from signatures, comments, or surrounding source-derived
text rather than API documentation. These rows are high-volume but low evidence
density.

Semantic reduction possibility: **low for semantic extraction, medium for
triage separation**. They can be honestly separated into a lower-priority
insufficient-provenance bucket, but suppressing them would hide genuine public
API under-specification.

### 5. Private implementation helpers

852 rows are private helpers. Examples include parser, encoding, compatibility
and internal state helpers. Some have detailed docstrings, but many are internal
implementation details whose exact contract is intentionally implicit.

Semantic reduction possibility: **medium for prioritization, low for automatic
elimination**. Private helpers can be deprioritized behind public API review,
and call-site-driven contract inference may eventually derive some bounds.
Visibility alone never proves lack of intent.

## Honest reduction candidates, ranked

1. **Group exact requires/ensures pairs** — mechanical, high confidence,
   3,003 rows → 1,630 groups in the controlled artifacts. This is compression,
   not semantic elimination.
2. **Protocol-aware triage lane** — separate dunder/protocol subjects using a
   fixed mechanical name vocabulary. Do not auto-complete clauses.
3. **Provenance-density separation** — distinguish docstring-backed subjects
   from no-docstring/source-mention subjects for review ordering. Do not treat
   no-docstring as absence of intent.
4. **Targeted transparent-body extraction** — only for direct accessors,
   direct delegation and simple predicates where the body mechanically proves
   the clause shape. Requires separate implementation and negative controls.
5. **Resource lifecycle effect modeling** — potentially valuable for close /
   flush / read / write patterns, but requires an effect-state model; not a
   string-template task.
6. **Call-site constraint propagation for private helpers** — possible future
   semantic reduction, but needs interprocedural evidence and must not become
   speculative completion.

## Non-candidates / rejection boundaries

- Do not suppress rows merely because they are numerous.
- Do not treat dunder membership as proof of a contract.
- Do not treat absence of a docstring as absence of intent.
- Do not convert descriptive prose into postconditions with templates unless
  the implementation body mechanically matches the template.
- Do not manually adjudicate these rows as TP/FP in this inventory.

## Conclusion

The dominant noise is structural and semantic, not just display volume: most
subjects are paired trivial clauses for functions whose intent is only loosely
stated. The safest near-term reduction is grouping plus provenance/protocol-aware
triage. Real semantic reduction is possible only for narrow transparent-body
families or after explicit lifecycle/interprocedural modeling; broad suppression
would be recall-loss noise hiding.

# Mapping receiver-state implementation boundary (2026-12-06)

## Scope

This note records the first invalidation-first implementation of the design in
`2026-12-06-mapping-receiver-state-semantics-design.md`. It covers only
single-function, simple-name, concrete-dict receiver key-presence facts. It does
not claim general Mapping correctness, value correctness, recall preservation,
or audit adequacy.

## Implemented shape

A lookup such as `return cache[key]` is reclassified from an active defect row
into visible handled-pattern coverage evidence (`python_mapping_receiver_state`)
only when all conditions hold:

1. `cache` is a simple-name receiver known from either a concrete `dict` /
   `typing.Dict` parameter annotation or assignment of a fresh `{}` literal;
2. a straight-line dominating write `cache[key] = ...` or
   `cache.setdefault(key, ...)` uses the same simple key name;
3. no modeled invalidating operation occurs between that write and the return:
   key rebinding, receiver rebinding, deletion, `pop`, `popitem`, `clear`,
   escaping alias use, or opaque interprocedural use. Lossy mutation through
   an unmodeled object is also invalidating because that object may alias a
   non-fresh receiver. A fresh dict literal is distinct evidence: mutation of
   other receivers cannot remove its keys unless the fresh object escapes or
   may have been aliased;
4. control-flow statements invalidate earlier facts rather than joining them,
   while a later write in the same straight-line suffix can establish a fresh
   dominating fact only when the intervening control-flow body has no lexical
   receiver capture or deferred receiver use. Exact single-write if/else and
   try/except joins are admitted only when every branch or handler consists of
   the same simple receiver/key write and no ``else``/``finally`` effects.

A simple local alias such as `alias = cache` can participate in the same
lattice when every later use in that straight-line window is a direct
subscript access, a modeled mutation method, rebinding/deletion of the alias
binding, or returning the alias. Writes and modeled mutations through the
alias are applied to the canonical receiver. Passing only a lookup value (for
example `print(cache[key])`) does not expose the receiver itself.

The emitted row is report-only coverage evidence. The defect row is not silently
deleted: the coverage detail cites the dominating write line and the return line
forming the invalidation window. `ForeignCodeVerifier` forwards it through the
existing additive coverage-row production path.

## Negative controls preserved

Unit tests keep the following visible as active findings rather than coverage
rows:

- unannotated or abstract/custom Mapping receiver annotations;
- attribute receivers such as `self.cache`;
- mismatched receiver or key;
- key or receiver rebinding, including tuple destructuring;
- aliases captured by containers, transitive aliases, tuple-destructured
  aliases, aliases passed to opaque calls, and aliases mutated through modeled
  lossy methods;
- deletion or lossy mutation after the write;
- receiver self-capture, same-line alias escape, lambda/generator capture, and
  nested-function receiver capture;
- branch-created aliases or control-flow boundaries after the write;
- partial or named exception handlers, mismatched exception writes, or `else`/`finally` effects.

## Honest boundaries

- This is intraprocedural, single-threaded, concrete-dict evidence only.
- Custom `Mapping` implementations are outside scope even when annotated with
  abstract mapping types, because implementation-specific mutation behavior is
  not established by the interface annotation.
- Aliasing detection is deliberately lexical and conservative; it is not a
  whole-program alias proof. Fresh-receiver distinctness is narrower still:
  assignment of a dict literal proves only object-creation distinctness, not
  immunity after exposure, rebinding, control-flow capture, chained assignment,
  walrus rebinding, or unmodeled aliasing. In-place `|=` update is not a fresh
  rebinding; it preserves existing key presence but adds no distinctness
  evidence. Lossy method calls and subscript deletion on otherwise unknown
  objects remain invalidating for non-fresh receivers because parameters may
  be runtime aliases. A simple `alias = receiver` binding is admitted
  only when later uses in the same straight-line window are direct subscript
  accesses, modeled mutation methods, rebinding/deletion of the local alias
  binding, or returning the alias. Container capture, transitive aliasing,
  tuple destructuring, opaque calls, deferred lambda/comprehension captures,
  nested-function captures, and control-flow boundaries remain unknown and
  invalidate or suppress the evidence. The lattice is deliberately narrow: it
  does not track aliases created inside opaque branches or stored inside other
  objects, so those shapes remain visible instead of becoming receiver-state
  evidence.
- Exceptions inside writer operations mean the later lookup is not reached on
  that path, so they do not invalidate the normal-completion fact. The narrow
  try/except join applies only when the try body and every unnamed handler are
  exactly the same simple write; generalized exception control flow and handler
  binding deletion remain outside the broader contract model.
- The row never proves value correctness, absence of other mutation defects,
  thread safety, adequacy, or correctness of the audited project.

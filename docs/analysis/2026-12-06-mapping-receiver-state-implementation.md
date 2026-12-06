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
   aliasing exposure, or opaque interprocedural use;
4. control-flow statements invalidate earlier facts rather than joining them,
   while a later write in the same straight-line suffix can establish a fresh
   dominating fact.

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
- direct aliasing and opaque calls exposing the receiver;
- deletion or lossy mutation after the write;
- control-flow boundaries after the write.

## Honest boundaries

- This is intraprocedural, single-threaded, concrete-dict evidence only.
- Custom `Mapping` implementations are outside scope even when annotated with
  abstract mapping types, because implementation-specific mutation behavior is
  not established by the interface annotation.
- Aliasing detection is deliberately lexical and conservative; it is not a
  whole-program alias proof.
- Exceptions inside writer operations mean the later lookup is not reached on
  that path, so they do not invalidate the normal-completion fact. Exception
  control flow itself remains outside the broader contract model.
- The row never proves value correctness, absence of other mutation defects,
  thread safety, adequacy, or correctness of the audited project.

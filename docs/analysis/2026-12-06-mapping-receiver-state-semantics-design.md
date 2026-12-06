# Mapping receiver-state semantics design (2026-12-06)

## Purpose

Assess whether mutation/rebinding-aware key presence tracking can extend the
narrow Mapping key-absence model without becoming coverage-only suppression.
This is a design record only; no semantic relaxation is implemented here.

## Current boundary

The implemented model recognizes only narrow lexical key-presence evidence:
membership guards, exact negative-exit guards, one populate-on-miss shape, and
one immediate `.get(key, default)` sentinel shape. It invalidates evidence on
conservative lexical mutation/rebinding windows and deliberately keeps
attribute-path containers such as `self.cache` visible when invalidation is
not precise.

## Candidate semantic model

A future model could track a per-receiver abstract key-presence fact lattice:

- `present(key)` / `absent(key)` / `unknown(key)`;
- operations: subscript store creates `present`, `setdefault` may create
  `present`, `pop`/`del`/clear can invalidate or create `absent`, rebinding the
  receiver resets all facts to `unknown`;
- control-flow join is pointwise conservative (`present ∧ unknown = unknown`,
  conflicting present/absent without a dominating update becomes `unknown`);
- guard domination may use facts only when no invalidating operation can occur
  between fact creation and lookup.

Loop handling requires a widening rule: facts entering a loop are invalidated
unless every operation in the loop is statically proven not to affect that
receiver/key pair. No fixed-point inference should be claimed without an
implementation-level soundness argument.

## Suppression-risk assessment

The main risk is not the lattice itself but evidence laundering: an imprecise
`present` fact could hide a real `KeyError` defect and would be recall-loss
suppression. High-risk shapes include aliasing (`other is mapping`), mutation
through another reference, attribute receiver paths, concurrency, custom
`Mapping` implementations, monkeypatching, exceptions between guard and lookup,
and loop-carried state.

Therefore implementation should be admitted only under these controls:

1. facts are invalidation-first: any uncertain write makes the key `unknown`;
2. simple-name receiver identity only in the first implementation;
3. no concurrency, aliasing, monkeypatching, or custom-mapping claim;
4. every suppressed lookup must cite the dominating fact-producing operation
   and invalidation window in additive evidence;
5. unproven cases remain visible defect/coverage rows exactly as today;
6. no coverage-only suppression: a row may disappear only when a concrete
   dominating key-presence fact is emitted or mechanically checkable.

## Recommended implementation order

1. single-function, simple-name receiver, straight-line mutation/rebinding;
2. branch join with conservative merge;
3. loops only after invalidation-first widening tests exist;
4. attribute receiver paths only if object aliasing/rebinding remains outside
   scope and is explicitly documented.

## Honest boundary

Even a correct key-presence fact establishes only that a specific lookup is
key-present under the modeled intraprocedural assumptions. It never proves
Mapping correctness, value correctness, absence of mutation defects, thread
safety, or audit adequacy.

# Paste-back baseline fixtures

From this repository's root, run:

```sh
LD_LIBRARY_PATH=/opt/z3-4.14.1/lib PYTHONPATH="$PWD" .venv/bin/python scripts/measure_paste_back.py \
  --mumei-bin /absolute/path/to/mumei --lean-bin /absolute/path/to/lean
```

Use only trusted executables and fixtures: the probes compile source built from
the corpus. Neither backend is auto-discovered. Omitting a backend or passing
an unavailable one leaves its expressions in the denominator as `not_run`;
the corresponding unmeasured rate is `null`. The command exits 1 for an
expectation mismatch and 2 for an invalid corpus or relative tool path. The
report emits slot IDs and outcomes, not expressions, model values, or tool logs.

## Captures

- `counterexample_clause` and `counterexample_prose` are excerpts from
  `mumei verify --json` on this source (linked solver: 4.14.1.0):

  ```text
  atom paste_probe(x: i64, flag: bool) -> i64
  requires: true;
  ensures: (x >= 0);
  body: { 0 }
  ```

  The clause shown with the counterexample is eligible; the model's assignment
  map is data, not an expression, and the diagnostic message is prose.
- `inferred_loop_candidates` comes from the same command on
  `tests/positive/infer_invariant_bound.mm` in the compiler repository. The
  loop has source bindings `i` and `n`; the generated snapshot name in the
  second candidate is deliberately not introduced into the probe.
- `lean_unsolved_goal` was captured with Lean 4.15.0 on the source below; only
  the local path was trimmed. Both binders are carried over unchanged.

  ```lean
  import Lean
  example (x : Int) (h : x > 0) : x * x > 0 := by
    skip
  ```

- `bad_*` and `missing_*` are hand-built controls.

## Measurement boundary

Each case explicitly selects a display surface from the provided payload and
labels each extracted slot in display order. Expression slots with nonblank
text form the denominator; missing slots and free text are counted separately.
The measured rates use that same denominator for both stages. A parse
failure excludes type checking, but only incomplete evidence leaves a rate
unknown. Rows distinguish the intended positive and negative cases from
missing/prose controls.

Verifier probes check boolean clause lowering with source-visible names and
types; whether the clause is provable is immaterial. Loop locals are lifted
as parameters, so this does not prove an invariant at its original program
point. Lean probes parse a term with core notation and check that it denotes
a goal type with the supplied binders, not that a tactic closes the goal.
The baseline does not reconstruct imports, module-level helpers, or custom
notations, or test arbitrary compiler types. Unsupported checks are unmeasured.

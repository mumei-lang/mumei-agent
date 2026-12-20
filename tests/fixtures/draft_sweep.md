# Fixed draft sweep

The real-verifier CI lane runs this comparison on pull requests that touch the
sweep and on its existing weekly schedule. To run it locally from the agent
checkout, use trusted source and a trusted verifier built from that checkout's
matching compiler revision:

```sh
LD_LIBRARY_PATH=/opt/z3-4.14.1/lib PYTHONPATH="$PWD" .venv/bin/python scripts/measure_draft_sweep.py \
  /absolute/path/to/compiler-checkout /absolute/path/to/verifier
```

The first baseline used compiler commit `644f7b867cce844afdcd11c76e13035fe18e66c2`
and linked Z3 4.14.1.0. The sweep reads two fixed atoms, never changes their
source files, and verifies each original, omission and restoration separately.
The omissions remove the divisor precondition, a lower-bound postcondition
clause, or a lower-bound branch. Update the baseline only after reviewing any
intentional change to those sources or to the observations.

The JSON report distinguishes changes from the original from regressions
against the checked-in baseline. It compares verdicts, fingerprints of
structured diagnostic labels (not prose), assertion counts in the ensures
phase, and the ordered outcomes of pasting displayed clauses into the existing
parse/type-check probes. A rejection before the ensures phase has no cost or
clauses to replay; it is not recorded as zero assertions. For convergence the
sweep puts back the exact removed source, then independently verifies that the
same passing result and observations recur. This measures one controlled replay,
not candidate generation, proof of an arbitrary edit, or repair approval.

Exit status 1 means drift or incomplete evidence; 2 means invalid invocation or
baseline. Solver timeouts, resource limits and subprocess timeouts are reported
separately from refutations. The sweep covers verifier clauses from these
examples, not external-model output, proof-assistant goals or every standard
library atom. The existing fixed paste-back corpus is unchanged.

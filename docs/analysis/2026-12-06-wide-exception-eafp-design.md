# Wide/bare-exception EAFP modeling design (2026-12-06)

This is a design note only. It proposes how audit output should treat index/lookup expressions protected by broad exception handlers, using dateutil `tz/win.py::name_from_string` as the motivating shape. It does not implement or approve that modeling, and it does not claim the audited upstream code is correct or incorrect.

## Motivating shape

The pinned dateutil source has the following shape:

```python
name_splt = tzname_str.split(',-')
try:
    offset = int(name_splt[1])
except:
    raise ValueError("Malformed timezone string.")
```

The narrow EAFP modeling merged in #1640 covers handlers naming `KeyError`, `IndexError` or `AttributeError`. This shape is outside that vocabulary because the bare `except` catches every `BaseException` subclass raised in the `try` body, not only the lookup failure. The deterministic split-index row therefore remains an active defect finding after #1640.

## Design constraint: do not trade away recall

A bare or wide handler is not evidence that the indexed operation was deliberately used as control flow. It can also hide defects accidentally:

```python
try:
    value = items[index]
    use(value)
except:
    fallback()
```

Here the handler can catch an unintended `IndexError`, but it can also catch unrelated `TypeError`, `AttributeError`, arithmetic errors, or interruptions depending on the handler form. Reclassifying the index row as non-defect merely because any broad handler exists would suppress real defect evidence in exactly the direction adoption noise reduction must not take.

Narrow EAFP and wide/bare EAFP therefore need different output semantics:

| Handler shape | What static syntax establishes | Appropriate defect-row treatment |
|---|---|---|
| `except KeyError` / `except IndexError` / `except AttributeError` | the source author named the exact lookup/index failure class handled by the surrounding control flow | defect row may be moved to report-only handled-pattern coverage evidence, as in #1640 |
| `except Exception` / bare `except` | only that many possible failures are collapsed into one handler; it does not isolate the lookup failure or prove intentional handling | defect row must remain active by default |
| no handler | no handling evidence | defect row remains active |

## Recommended design: annotate, do not reclassify

For indexing/lookup inside a wide or bare exception region, the conservative design is:

1. keep the active defect finding in the code-review lane;
2. add a separate report-only coverage/context row describing the wide-handler region;
3. never let the coverage/context row suppress, downweight, rewrite, or fingerprint-shift the defect finding;
4. use a distinct pattern name such as `python_wide_exception_region` or `python_bare_except_control_flow`, separate from the narrow `python_eafp_exception_flow` row.

A coverage row could carry detail like:

```text
indexing occurs inside a bare/wide exception region; the handler does not establish which exception classes were intentional control flow, so exception-path behavior remains not established
```

This gives consumers the same visibility they need for triage without converting an unproven handling hypothesis into non-defect evidence. The defect fingerprint should remain stable: adding contextual evidence must not silently reopen or close baseline policy.

## Rejected alternative: coverage-only reclassification

Moving wide/bare-protected indexing out of the defect lane would be acceptance-rate-favorable but evidence-weak. It would create a simple suppression recipe:

```python
try:
    dangerous_lookup()
except:
    pass
```

Under coverage-only reclassification, this obviously defect-shaped pattern would no longer produce active defect evidence. That is a recall loss and violates the honest-evidence boundary established for the narrow EAFP lane.

## Possible future precision expansion

A future implementation may weaken the defect row only when it can establish more than the presence of a broad handler. Examples of evidence that could justify a separate design review:

- the handler is broad in syntax but constrained in practice because the `try` body contains only operations whose failure classes are statically enumerable;
- every plausible failure in the protected expression is deliberately collapsed into the same domain error, and the analyzer can model that conversion without inferring intent beyond syntax;
- the handler uses an explicit tuple including the exact index/lookup exception, making it narrow EAFP rather than wide/bare EAFP;
- the index expression itself is proved safe by dominating count/length/membership arithmetic, independent of exception handling.

Even then, bare `except` catches `BaseException` subclasses including interruption-related classes. A design that treats it as ordinary domain control flow should explicitly decide whether non-`Exception` behavior is in scope, rather than silently ignoring it.

## Decision

Until such precision exists, wide/bare-protected indexing should remain a defect finding, optionally accompanied by an additive coverage/context row. This preserves recall, keeps the noise visible for triage, and avoids the false binary of either hiding the row or treating every broad handler as proof of intentional EAFP.

Implementation is intentionally deferred until this design is reviewed.

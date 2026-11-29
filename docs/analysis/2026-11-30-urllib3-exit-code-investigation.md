# urllib3 audit exit-code investigation: protocol-stub false operational error

2026-11-30. Investigation of the anomaly where a urllib3 directory audit produced a complete artifact (51 files, zero directory-level errors) yet exited with rc=2.

## Mechanism trace

`audit_exit_code` returns 2 when any file result carries errors, per the documented contract in `docs/AUDIT_CONTRACT.md` ("extraction/operational errors occurred, or malformed extraction meant the code was never checked"). The urllib3 artifact's top-level `errors` was empty, but `src/urllib3/_base_connection.py` carried the file-level error "No Mumei atoms were generated from the extracted forge task spec" — so rc=2 was **correctly triggered per the documented contract, not an exit-code bug**.

## Root cause: the error itself was spurious

`_base_connection.py` declares its connection API as `typing.Protocol` classes under `if typing.TYPE_CHECKING:` — every method body is `...`. There is genuinely nothing to extract or verify. The extraction layer already anticipates this: `code_to_spec.py` skips LLM extraction with success when the deterministic converter finds no inferable functions, mirroring the Go compiler-testdata exclusion. But the audit layer re-introduced the operational error because `_source_has_function_declarations` counted every AST `FunctionDef` — including bodyless protocol stubs — as a verifiable declaration.

## Fix

`_source_has_function_declarations` for python now mirrors the existing rust trait-signature exclusion: a function counts only when its body contains at least one statement beyond `...`, `pass` or a docstring. Reproduction at current develop, before/after:

| | before | after |
|---|---|---|
| `_base_connection.py` audit rc | 2 | 0 |
| file errors | spurious zero-atom error | none |
| files with real implementations | unchanged | unchanged |

The conservative contract is preserved: a file with even one real implementation still counts declarations, so extraction failures on verifiable code keep exiting 2.

## Honest residual notes

- The directory-audit granularity tension is a documented deliberate design: one unchecked file poisons the run. That is contract-changing to alter and out of scope here.
- `verification_status: verified` for a zero-atom file is vacuous but pre-existing and untouched.

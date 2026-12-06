# SQL-injection construction evidence (2026-12-06)

## Scope

Adds narrow Python AST evidence for SQL strings visibly constructed with interpolation, concatenation, percent formatting, or `str.format` and then passed to a database-style `execute`/`executemany`/`executescript` method. A simple same-function string assignment alias is followed forward from the most recent assignment before the execute call.

Rows are cataloged `sql_injection_construction_sink` coverage limitations, not verification violations. In audit JSON they are coverage/info rows with finite-static-observation basis and unsupported-extraction evidence tier. They record a construction shape only; caller-controlled reachability, database API identity, validation elsewhere, exploitability, correctness, and adequacy are not established.

## Boundaries and negative controls

Regression tests cover direct and aliased dynamic SQL, parameterized SQL, static SQL, non-SQL dynamic strings, reassignment to a static query before execution, assignments after execution, and nested function attribution. Cases intentionally not inferred include cross-function dataflow, ORM query builders, `sqlalchemy.text` wrapping, SQL keywordless dialects, identifier allowlists, and validation or quoting outside the direct expression. The alias model is a best-effort same-function approximation rather than a full Python control-flow graph: exception propagation through calls, zero-trip versus iterating loop paths, nested `finally` path multiplication, and exact post-`finally` exceptional continuations are outside its supported shape. Unsupported or imprecise cases fail closed by omission or remain conservative coverage rows rather than speculative defect evidence.

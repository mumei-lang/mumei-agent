# Weak cryptographic hash evidence (2026-12-06)

## Scope

Adds narrow TypeScript and Go evidence for direct weak-hash API usage:

- TypeScript: named `createHash` imported from `crypto`/`node:crypto` and called with the exact string `md5` or `sha1`.
- Go: `crypto/md5` or `crypto/sha1` imported and `md5.New`/`md5.Sum` or `sha1.New`/`sha1.Sum` called.

Rows are cataloged `weak_cryptographic_hash_evidence` coverage limitations, not verification violations. They record exact algorithm/API usage only. Whether the digest protects a security property, whether compatibility requires the algorithm, caller impact, exploitability, correctness, and adequacy are not established.

## Boundaries and negative controls

Regression tests cover MD5/SHA-1 positives, SHA-256 negatives, missing imports, commented imports, commented call sites, TypeScript function attribution, Go function attribution, and coverage-lane projection. Cases intentionally not inferred include namespace imports (`crypto.createHash`), algorithm selection through variables, calls nested inside template-literal interpolation, non-security checksums, key stretching constructions, TLS/protocol cipher use, hash exposure through field names, and Python/Rust hash APIs. Obvious local shadowing of imported package/function names is excluded, but full type resolution remains outside the lexical model. Unsupported cases fail closed by omission rather than speculative defect evidence.

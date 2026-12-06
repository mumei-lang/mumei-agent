# Shell command-injection evidence shapes (2026-12-06)

## Scope

Adds narrow, statement-level static evidence for dynamically constructed shell commands in Python, Go, TypeScript, and Rust. The finding text is hypothesis evidence about a command-injection sink shape; it is not proof that attacker-controlled input reaches the sink, not proof of exploitability, and not a correctness or adequacy judgment.

Recognized shapes:

- Python: `subprocess` `run`/`call`/`check_call`/`check_output`/`Popen` with `shell=True` and a directly interpolated, concatenated, or percent-formatted command string. Direct list/tuple commands and commands whose interpolated values are all direct `shlex.quote(...)` calls are excluded.
- Go: `os/exec` `exec.Command("sh"|"bash", "-c", ...)` where the shell command argument is visibly concatenated with `+`.
- TypeScript: `exec`/`execSync` imported from `child_process`/`node:child_process` with a template interpolation or string concatenation as the command expression.
- Rust: `std::process::Command::new("sh"|"bash")` with `.arg("-c")` followed by a direct dynamic `format!(...)` command or a local variable initialized from a dynamic `format!(...)`.

Comments are ignored before the Go/TypeScript/Rust lexical scan. String contents are preserved so shell literals remain visible.

## Negative controls and unreachable cases

The regression tests cover constant commands, non-shell subprocess invocation, direct argv lists, quoted Python interpolation, missing security-relevant imports, non-shell command execution shapes, comment-only shapes, and nested Python function attribution. Cases intentionally not inferred include indirect Python command aliases, shell escaping through wrappers other than direct `shlex.quote`, Rust dynamic command construction outside `format!`, Go/TypeScript aliased command variables, and cross-file taint provenance. Those cases fail closed by omission rather than by speculative positive evidence.

## Boundary

These rows are exact lexical evidence about visible sink construction. They do not establish caller control, exploitability, defect presence in context, correctness, adequacy, precision, recall, or false-alarm-zero behavior.

## Evidence lane

Shell-construction rows are emitted as cataloged `shell_command_injection_sink` coverage limitations, not verification violations. In audit JSON they are `category=coverage`, `severity=info`, `verification_basis=finite-static-observation`, and `evidence_tier=unsupported_extraction`. This separation is deliberate: the exact sink shape is visible, but caller-controlled reachability is not established and the row never launders into verified defect evidence.

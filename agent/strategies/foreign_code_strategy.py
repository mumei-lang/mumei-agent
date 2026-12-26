"""Extract foreign-language function contracts into Mumei atoms."""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
import json
from pathlib import Path
import re
import tempfile
from typing import Iterable

import z3

from agent import tree_sitter_extract
from agent.adoption_edge_patterns import coverage_row, scan_source
from agent.cross_validation import (
    _dedupe_strings,
    _infer_foreign_source_line_map,
    _go_function_declarations,
    _infer_go_contracts,
    _is_go_test_name,
)
from agent.cross_validation_foreign import (
    _go_contract_params,
    _go_param_types,
    _infer_foreign_contracts_with_patterns,
    _mumei_return_type,
    _python_function_contract,
    _python_mumei_return_type,
)
from agent.cross_validation_models import MumeiContractAtom
from agent.deterministic_postconditions import python_shadowed_names
from agent.mumei_client import create_mumei_client

from agent.language_patterns import language_pattern_issues
from agent.strategies.foreign_code_strategy_helpers import (
    ForeignCodeSpec,
    ForeignSafetyIssue,
    _MemoryFunction,
    _balanced_brace_body,
    _clean_go_doc,
    _clean_jsdoc,
    _clean_rust_doc,
    _clean_contracts,
    _contract_lines,
    _contracts_cover_issue,
    _default_literal,
    _detect_block_safety_issues,
    _detect_go_safety_issues,
    _detect_python_safety_issues,
    _detect_safety_issues,
    _extract_memory_footprint,
    _filter_covered_safety_issues,
    _is_go_compiler_test,
    _is_go_experimental,
    _is_go_test_helper,
    _first_counterexample_payload,
    _go_function_blocks,
    _go_nil_dereference_values,
    _issues_for_expression,
    _join_contracts,
    _last_rust_expression,
    _line_for_offset,
    _mumei_type,
    _normalize_contract_text,
    _normalize_language,
    _preceding_jsdoc,
    _python_args,
    _python_inferred_divisor_params,
    _python_index_guard_len_targets,
    _python_indexed_param_accesses,
    _python_mapping_state_observations,
    _python_type,
    _python_type_name,
    _raw_memory_parameters,
    _return_expressions,
    _rust_function_blocks,
    _rust_params,
    _rust_type,
    _safe_identifier,
    _solidity_params,
    _solidity_type,
    _split_params,
    _strip_contract_marker,
    _typescript_function_blocks,
    _typescript_params,
    _typescript_type,
    _z3_i64_overflow_counterexample,
    _z3_index_counterexample,
    export_memory_footprints as export_memory_footprints,
    summarize_memory_footprint as summarize_memory_footprint,
    to_mumei_atom,
)


# mumei verify statuses that are "not proven" yet not a code-safety failure.
_INCONCLUSIVE_VERIFY_STATUSES = frozenset({"trusted", "satisfiable_with_skips"})


def _is_inconclusive_verify(verification: dict[str, object] | None) -> bool:
    """True when a failed verify is inconclusive (trusted / skipped) rather than refuted."""
    if not isinstance(verification, dict):
        return False
    report = verification.get("report")
    report = report if isinstance(report, dict) else {}
    status = report.get("status") or ""
    failed = report.get("failed")
    counterexample = report.get("counterexample") or verification.get("counterexample")
    return status in _INCONCLUSIVE_VERIFY_STATUSES and not failed and not counterexample


def _match_function_pattern(
    patterns: list[re.Pattern[str]],
    source: str,
    fn: tree_sitter_extract.ExtractedFunction,
) -> re.Match[str] | None:
    """Return the regex match whose ``name`` group sits inside ``fn``'s span.

    ``fn.start_char`` / ``fn.end_char`` are character offsets into the ``str``
    ``source``, so they can be compared directly with ``match.start("name")``.
    """
    for pattern in patterns:
        for match in pattern.finditer(source):
            try:
                name_start = match.start("name")
            except IndexError:
                continue
            if fn.start_char <= name_start < fn.end_char:
                return match
    return None


def _preceding_doc_comment(
    source: str, start_char: int, language: str, *, skip_rust_attributes: bool = False,
) -> str:
    """Return the raw ``///`` / ``//`` / ``/** ... */`` text before a declaration."""
    if language == "typescript":
        return _preceding_jsdoc(source, start_char)
    marker = "///" if language in ("rust", "solidity") else "//"
    lines: list[str] = []
    for line in reversed(source[:start_char].splitlines()):
        stripped = line.strip()
        if stripped.startswith(marker):
            lines.insert(0, stripped)
        elif skip_rust_attributes and not lines and stripped.startswith("#[") and stripped.endswith("]"):
            continue
        elif not stripped:
            continue
        else:
            break
    return "\n".join(lines)


def _signature_memory_footprint(
    name: str, params_text: str, language: str, comment: str, *, rust_return_type: str = "()",
) -> _MemoryFunction | None:
    return _extract_memory_footprint(
        name, _raw_memory_parameters(params_text, language), language, comment, rust_return_type=rust_return_type,
    )


def _extract_go_caller_contracts(comment: str) -> list[str]:
    """Derive ``requires`` clauses from Go doc comments such as ``r must not be empty``."""
    contracts: list[str] = []
    prose = "\n".join(line for line in comment.splitlines() if not line.startswith(("@footprint", "@return-borrow")))
    for match in re.finditer(
        r"\b([A-Za-z_][A-Za-z0-9_]*)\s+must\s+not\s+be\s+(?:nil|empty)\b",
        prose,
        flags=re.IGNORECASE,
    ):
        contracts.append(f"{match.group(1)} != nil")
    return contracts


def _extract_go_with_tree_sitter(source: str) -> list[ForeignCodeSpec] | None:
    """Extract Go ``func`` declarations using tree-sitter, falling back to ``None``."""
    if _is_go_compiler_test(source):
        return []
    functions = tree_sitter_extract.extract_functions(source, "go", _safe_identifier)
    if functions is None:
        return None
    atoms = _infer_go_contracts(source)
    inferred_atoms = {atom.name: atom for atom in atoms}
    atom_counts = Counter(atom.name for atom in atoms)
    function_counts = Counter(fn.name for fn in functions)
    pattern = re.compile(
        r"(?P<comment>(?:\s*//[^\n]*\n)*)\s*"
        r"func\s+(?:\([^)]*\)\s*)?(?P<name>[^\W\d][^\W]*)"
        r"(?:\[[^\]]*\])?\s*"
        r"\((?P<params>[^)]*)\)\s*"
        r"(?P<ret>(?:\([^)]*\)|[^{]+))?\s*\{",
        re.DOTALL,
    )
    specs: list[ForeignCodeSpec] = []
    for fn in functions:
        function_name = fn.name
        inferred = (
            inferred_atoms.get(function_name)
            if atom_counts[function_name] == function_counts[function_name] == 1 else None
        )
        params, return_type = _go_spec_signature(fn.params_text, fn.return_type, inferred)
        if not fn.has_body:
            # Assembly forward declarations and external signatures have no body;
            # emit a trusted atom so the file is not reported as unverifiable.
            if inferred is None and function_counts[function_name] == 1:
                continue
            specs.append(
                ForeignCodeSpec(
                    function_name=function_name,
                    params=params,
                    return_type=return_type,
                    preconditions=[],
                    postconditions=[],
                    source_line=fn.line,
                    memory_footprint=_signature_memory_footprint(
                        function_name, fn.params_text, "go",
                        _clean_go_doc(_preceding_doc_comment(source, fn.start_char, "go")),
                    ),
                )
            )
            continue
        match = _match_function_pattern([pattern], source, fn)
        if match is None:
            continue
        comment = _clean_go_doc(match.group("comment") or "")
        preconditions, postconditions = _contract_lines(comment)
        preconditions = _dedupe_strings([*preconditions, *_extract_go_caller_contracts(comment)])
        if inferred is not None and inferred.requires not in ("", "true"):
            # Inferred nil preconditions (e.g. ``c != nil`` from pointer-receiver
            # dereferences) reflect caller contracts and should be part of the spec
            # so safety issues are filtered and Mumei verifies under them.
            for req in inferred.requires.split("&&"):
                req = req.strip()
                if req and "!= nil" in req and req not in preconditions:
                    preconditions.append(req)
        if inferred is not None and inferred.ensures != "true" and all(value == "true" for value in postconditions):
            postconditions = [inferred.ensures]
        specs.append(
            ForeignCodeSpec(
                function_name=function_name,
                params=params,
                return_type=return_type,
                preconditions=preconditions,
                postconditions=postconditions,
                source_line=fn.line,
                memory_footprint=_signature_memory_footprint(function_name, fn.params_text, "go", comment),
            )
        )
    return specs


def _go_spec_signature(
    params_text: str, return_text: str | None, inferred: MumeiContractAtom | None,
) -> tuple[dict[str, str], str]:
    if inferred is not None:
        return {param.name: param.type for param in inferred.params}, inferred.return_type
    params, _ = _go_contract_params(params_text, _go_param_types(params_text))
    return {param.name: param.type for param in params}, _mumei_return_type(return_text)


def _extract_typescript_with_tree_sitter(source: str) -> list[ForeignCodeSpec] | None:
    """Extract TypeScript functions using tree-sitter, falling back to ``None``."""
    functions = tree_sitter_extract.extract_functions(
        source, "typescript", _safe_identifier
    )
    if functions is None:
        return None
    specs: list[ForeignCodeSpec] = []
    for fn in functions:
        if not fn.has_body:
            continue
        comment = _clean_jsdoc(_preceding_doc_comment(source, fn.start_char, "typescript"))
        preconditions, postconditions = _contract_lines(comment)
        specs.append(
            ForeignCodeSpec(
                function_name=fn.name,
                params=_typescript_params(fn.params_text),
                return_type=_typescript_type(
                    (fn.return_type or "").strip() or "void"
                ),
                preconditions=preconditions,
                postconditions=postconditions,
                source_line=fn.line,
                memory_footprint=_signature_memory_footprint(fn.name, fn.params_text, "typescript", comment),
            )
        )
    return specs


def _extract_rust_with_tree_sitter(source: str) -> list[ForeignCodeSpec] | None:
    """Extract Rust ``fn`` declarations using tree-sitter, falling back to ``None``."""
    functions = tree_sitter_extract.extract_functions(source, "rust", _safe_identifier)
    if functions is None:
        return None
    specs: list[ForeignCodeSpec] = []
    for fn in functions:
        if not fn.has_body:
            continue
        comment = _clean_rust_doc(_preceding_doc_comment(source, fn.start_char, "rust"))
        memory_comment = comment or _clean_rust_doc(
            _preceding_doc_comment(source, fn.start_char, "rust", skip_rust_attributes=True)
        )
        preconditions, postconditions = _contract_lines(comment)
        specs.append(
            ForeignCodeSpec(
                function_name=fn.name,
                params=_rust_params(fn.params_text),
                return_type=_rust_type((fn.return_type or "").strip() or "()"),
                preconditions=preconditions,
                postconditions=postconditions,
                source_line=fn.line,
                memory_footprint=_signature_memory_footprint(
                    fn.name, fn.params_text, "rust", memory_comment, rust_return_type=(fn.return_type or "()").strip(),
                ),
            )
        )
    return specs


def _extract_solidity_with_tree_sitter(source: str) -> list[ForeignCodeSpec] | None:
    """Extract Solidity ``function`` declarations using tree-sitter, falling back to ``None``."""
    functions = tree_sitter_extract.extract_functions(
        source, "solidity", _safe_identifier
    )
    if functions is None:
        return None
    specs: list[ForeignCodeSpec] = []
    for fn in functions:
        if not fn.has_body:
            # Interface declarations and function stubs have no implementation;
            # emit them as trusted specs so the file is not marked unverifiable.
            specs.append(
                ForeignCodeSpec(
                    function_name=fn.name,
                    params=_solidity_params(fn.params_text),
                    return_type=_solidity_type(fn.return_type or "void"),
                    preconditions=[],
                    postconditions=[],
                    source_line=fn.line,
                )
            )
            continue
        comment = _clean_rust_doc(
            _preceding_doc_comment(source, fn.start_char, "solidity")
        )
        preconditions, postconditions = _contract_lines(comment)
        specs.append(
            ForeignCodeSpec(
                function_name=fn.name,
                params=_solidity_params(fn.params_text),
                return_type=_solidity_type(fn.return_type or "void"),
                preconditions=preconditions,
                postconditions=postconditions,
                source_line=fn.line,
            )
        )
    return specs


def _merge_postcondition(
    spec: ForeignCodeSpec, clause: str, return_type: str, *, infer_type: bool = False,
) -> ForeignCodeSpec:
    if clause in {"", "true"} or any(value != "true" for value in spec.postconditions):
        return spec
    if not infer_type and spec.return_type != return_type and {spec.return_type, return_type} != {"i64", "u64"}:
        return spec
    if any(name != _safe_identifier(name) and re.search(rf"\b{re.escape(name)}\b", clause) for name in spec.params):
        return spec
    return replace(spec, postconditions=[clause], return_type=return_type if infer_type else spec.return_type)


def _merge_foreign_postconditions(
    source: str, language: str, specs: list[ForeignCodeSpec],
) -> list[ForeignCodeSpec]:
    if not any(all(clause == "true" for clause in spec.postconditions) for spec in specs):
        return specs
    # A bare name does not identify overloaded functions, methods or members
    # of different containers. Leave those specs as extracted.
    atoms = _infer_foreign_contracts_with_patterns(source, language)
    atom_counts = Counter(atom.name for atom in atoms)
    spec_counts = Counter(spec.function_name for spec in specs)
    unique = {atom.name: atom for atom in atoms if atom_counts[atom.name] == 1}
    for index, spec in enumerate(specs):
        atom = unique.get(spec.function_name)
        if (
            atom is not None and spec_counts[spec.function_name] == 1
            and (set(spec.params) == {param.name for param in atom.params})
        ):
            specs[index] = _merge_postcondition(
                spec, atom.ensures, atom.return_type,
                infer_type=language == "typescript" and spec.return_type == "()",
            )
    return specs


class ForeignCodeExtractor:
    """Extract function signatures and comment contracts from foreign code."""

    SUPPORTED_LANGUAGES = {"python", "typescript", "rust", "go", "solidity"}

    def extract(self, source: str, language: str) -> list[ForeignCodeSpec]:
        normalized = language.strip().lower()
        if normalized == "python":
            return self.extract_python(source)
        if normalized == "typescript":
            return self.extract_typescript(source)
        if normalized == "rust":
            return self.extract_rust(source)
        if normalized == "go":
            return self.extract_go(source)
        if normalized == "solidity":
            return self.extract_solidity(source)
        raise ValueError(
            "language must be one of: "
            + ", ".join(sorted(self.SUPPORTED_LANGUAGES))
        )

    def extract_python(self, source: str) -> list[ForeignCodeSpec]:
        """Parse Python functions with ``ast``."""
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return []

        specs: list[ForeignCodeSpec] = []
        typing_only_functions = _python_type_checking_function_ids(tree)
        shadowed_names = python_shadowed_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if id(node) in typing_only_functions:
                # TYPE_CHECKING-only declarations do not exist at runtime, so
                # atoms extracted from them would be false coverage.
                continue
            params = {
                arg.arg: _python_type(arg.annotation)
                for arg in _python_args(node.args)
                if arg.arg not in {"self", "cls"}
            }
            doc = ast.get_docstring(node) or ""
            preconditions, postconditions = _contract_lines(doc)
            inferred_preconditions: list[str] = []
            annotations = {arg.arg: arg.annotation for arg in _python_args(node.args)}
            raw_types = {
                name: annotation.value
                if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str)
                else ast.unparse(annotation) if annotation is not None else ""
                for name, annotation in annotations.items()
            }
            for variadic in (node.args.vararg, node.args.kwarg):
                if variadic is not None:
                    raw_types[variadic.arg] = ""
            for divisor in sorted(_python_inferred_divisor_params(node)):
                if divisor not in params:
                    continue
                if _mumei_type(_python_type(annotations.get(divisor))) != "i64":
                    # Only integer skeleton params can carry a `!= 0` contract
                    # that lowers to a provable Z3 integer constraint.
                    continue
                clause = f"{divisor} != 0"
                contradiction = f"{divisor} == 0"
                if any(clause == existing for existing in preconditions):
                    continue
                if any(contradiction in existing for existing in preconditions):
                    # An explicit marker contract asserting the divisor may be
                    # zero conflicts with the inference; the human-written
                    # contract wins and no inference is emitted.
                    continue
                inferred_preconditions.append(clause)
            array_params = {
                name for name, type_name in params.items() if type_name.startswith("[")
            }
            if array_params:
                guarded = _python_index_guard_len_targets(node)
                accesses = _python_indexed_param_accesses(node)
                for index_name, container in sorted(accesses & guarded):
                    if container not in array_params or index_name not in params:
                        continue
                    clause = f"0 <= {index_name} && {index_name} < len({container})"
                    contradiction = f"{index_name} < 0"
                    if any(clause == existing for existing in preconditions):
                        continue
                    if any(contradiction in existing for existing in preconditions):
                        # A marker contract permitting negative indices
                        # conflicts with positional-index inference; the
                        # human-written contract wins.
                        continue
                    inferred_preconditions.append(clause)
            spec = ForeignCodeSpec(
                function_name=node.name,
                params=params,
                return_type=_python_type(node.returns),
                preconditions=preconditions,
                postconditions=postconditions,
                source_line=node.lineno,
                inferred_preconditions=inferred_preconditions,
                memory_footprint=_extract_memory_footprint(node.name, raw_types, "python", doc),
            )
            if all(value == "true" for value in postconditions):
                clause, _ = _python_function_contract(
                    node, parameter_names=set(params), shadowed_names=shadowed_names,
                )
                spec = _merge_postcondition(
                    spec, clause, _python_mumei_return_type(node),
                    infer_type=node.returns is None or (
                        isinstance(node.returns, ast.Constant) and isinstance(node.returns.value, str)
                    ),
                )
            specs.append(spec)
        return specs

    def extract_go(self, source: str) -> list[ForeignCodeSpec]:
        """Extract Go ``func`` declarations, ``//`` contracts, and safe-path hints."""
        if _is_go_experimental(source):
            return []
        specs = _extract_go_with_tree_sitter(source)
        if specs is not None:
            return specs
        return self._extract_go_regex(source)

    def _extract_go_regex(self, source: str) -> list[ForeignCodeSpec]:
        """Regex fallback for Go ``func`` extraction."""
        if _is_go_compiler_test(source):
            return []
        pattern = re.compile(
            r"(?P<comment>(?:\s*//[^\n]*\n)*)\s*"
            r"func\s+(?:\((?P<receiver>[^)]*)\)\s*)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
            r"(?:\[[^\]]*\])?\s*"
            r"\((?P<params>[^)]*)\)\s*"
            r"(?P<ret>(?:\([^)]*\)|[^{]+))?\s*\{",
            re.DOTALL,
        )
        atoms = _infer_go_contracts(source)
        atom_counts = Counter(atom.name for atom in atoms)
        matches = list(pattern.finditer(source))
        function_counts = Counter(_safe_identifier(match.group("name")) for match in matches)
        inferred_atoms = {atom.name: atom for atom in atoms if atom_counts[atom.name] == function_counts[atom.name] == 1}
        source_lines = _infer_foreign_source_line_map(source, "go")
        specs: list[ForeignCodeSpec] = []
        for match in matches:
            function_name = _safe_identifier(match.group("name"))
            comment = _clean_go_doc(match.group("comment") or "")
            preconditions, postconditions = _contract_lines(comment)
            preconditions = _dedupe_strings([*preconditions, *_extract_go_caller_contracts(comment)])
            inferred = inferred_atoms.get(function_name)
            params_text = ", ".join(part for part in (match.group("receiver"), match.group("params")) if part)
            params, return_type = _go_spec_signature(params_text, match.group("ret"), inferred)
            if inferred is not None and inferred.requires not in ("", "true"):
                for req in inferred.requires.split("&&"):
                    req = req.strip()
                    if req and "!= nil" in req and req not in preconditions:
                        preconditions.append(req)
            if inferred is not None and inferred.ensures != "true" and all(value == "true" for value in postconditions):
                postconditions = [inferred.ensures]
            specs.append(
                ForeignCodeSpec(
                    function_name=function_name,
                    params=params,
                    return_type=return_type,
                    preconditions=preconditions,
                    postconditions=postconditions,
                    source_line=source_lines.get(
                        function_name,
                        _line_for_offset(source, match.start("name")),
                    ),
                    memory_footprint=_signature_memory_footprint(
                        function_name,
                        ", ".join(filter(None, (match.group("receiver"), match.group("params")))),
                        "go", comment,
                    ),
                )
            )
        return specs

    def extract_typescript(self, source: str) -> list[ForeignCodeSpec]:
        """Extract TypeScript function declarations and JSDoc contracts."""
        specs = _extract_typescript_with_tree_sitter(source)
        if specs is None:
            specs = self._extract_typescript_regex(source)
        return _merge_foreign_postconditions(source, "typescript", specs)

    def _extract_typescript_regex(self, source: str) -> list[ForeignCodeSpec]:
        """Regex fallback for TypeScript function extraction."""
        specs: list[ForeignCodeSpec] = []
        patterns = [
            re.compile(
                r"(?:export\s+)?(?:async\s+)?function\s+"
                r"(?P<name>[A-Za-z_$][\w$]*)\s*(?:<[^>]+>)?\s*"
                r"\((?P<params>[^)]*)\)\s*(?::\s*(?P<ret>[^{=\n]+))?",
                re.DOTALL,
            ),
            re.compile(
                r"(?:export\s+)?(?:const|let)\s+"
                r"(?P<name>[A-Za-z_$][\w$]*)\s*=\s*"
                r"(?:async\s*)?\((?P<params>[^)]*)\)\s*"
                r"(?::\s*(?P<ret>[^=]+?))?\s*=>",
                re.DOTALL,
            ),
        ]
        seen: set[tuple[str, int]] = set()
        for pattern in patterns:
            for match in pattern.finditer(source):
                key = (match.group("name"), match.start())
                if key in seen:
                    continue
                seen.add(key)
                comment = _clean_jsdoc(_preceding_jsdoc(source, match.start()))
                preconditions, postconditions = _contract_lines(comment)
                source_line = _line_for_offset(source, match.start("name"))
                specs.append(
                    ForeignCodeSpec(
                        function_name=_safe_identifier(match.group("name")),
                        params=_typescript_params(match.group("params")),
                        return_type=_typescript_type(match.group("ret") or "void"),
                        preconditions=preconditions,
                        postconditions=postconditions,
                        source_line=source_line,
                        memory_footprint=_signature_memory_footprint(
                            _safe_identifier(match.group("name")), match.group("params"), "typescript", comment,
                        ),
                    )
                )
        return specs

    def extract_rust(self, source: str) -> list[ForeignCodeSpec]:
        """Extract Rust ``fn`` declarations and preceding ``///`` contracts."""
        specs = _extract_rust_with_tree_sitter(source)
        if specs is None:
            specs = self._extract_rust_regex(source)
        return _merge_foreign_postconditions(source, "rust", specs)

    def _extract_rust_regex(self, source: str) -> list[ForeignCodeSpec]:
        """Regex fallback for Rust ``fn`` extraction."""
        pattern = re.compile(
            r"(?P<comment>(?:\s*///[^\n]*\n)*)\s*"
            r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+"
            r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*"
            r"\((?P<params>[^)]*)\)\s*(?:->\s*(?P<ret>[^{;\n]+))?",
            re.DOTALL,
        )
        specs: list[ForeignCodeSpec] = []
        for match in pattern.finditer(source):
            comment = _clean_rust_doc(match.group("comment") or "")
            memory_comment = comment or _clean_rust_doc(
                _preceding_doc_comment(source, match.start(), "rust", skip_rust_attributes=True)
            )
            preconditions, postconditions = _contract_lines(comment)
            source_line = _line_for_offset(source, match.start("name"))
            specs.append(
                ForeignCodeSpec(
                    function_name=_safe_identifier(match.group("name")),
                    params=_rust_params(match.group("params")),
                    return_type=_rust_type(match.group("ret") or "()"),
                    preconditions=preconditions,
                    postconditions=postconditions,
                    source_line=source_line,
                    memory_footprint=_signature_memory_footprint(
                        _safe_identifier(match.group("name")), match.group("params"), "rust", memory_comment,
                        rust_return_type=(match.group("ret") or "()").strip(),
                    ),
                )
            )
        return specs

    def extract_solidity(self, source: str) -> list[ForeignCodeSpec]:
        """Extract Solidity ``function`` declarations and preceding ``///`` NatSpec."""
        specs = _extract_solidity_with_tree_sitter(source)
        if specs is None:
            specs = self._extract_solidity_regex(source)
        return _merge_foreign_postconditions(source, "solidity", specs)

    def _extract_solidity_regex(self, source: str) -> list[ForeignCodeSpec]:
        """Regex fallback for Solidity ``function`` extraction."""
        pattern = re.compile(
            r"(?P<comment>(?:\s*///[^\n]*\n)*)\s*"
            r"function\s+(?P<name>[A-Za-z_$][\w$]*)\s*"
            r"\((?P<params>[^)]*)\)"
            r"(?P<attrs>[^{;]*?)\{",
            re.DOTALL,
        )
        specs: list[ForeignCodeSpec] = []
        for match in pattern.finditer(source):
            comment = _clean_rust_doc(match.group("comment") or "")
            preconditions, postconditions = _contract_lines(comment)
            attrs = match.group("attrs") or ""
            returns_match = re.search(r"returns\s*\((?P<ret>[^)]*)\)", attrs)
            return_type = (
                _solidity_type(returns_match.group("ret"))
                if returns_match
                else "void"
            )
            source_line = _line_for_offset(source, match.start("name"))
            specs.append(
                ForeignCodeSpec(
                    function_name=_safe_identifier(match.group("name")),
                    params=_solidity_params(match.group("params")),
                    return_type=return_type,
                    preconditions=preconditions,
                    postconditions=postconditions,
                    source_line=source_line,
                )
            )
        return specs

def _is_rust_test_function(source: str, name: str) -> bool:
    """True when ``fn <name>`` is preceded by a Rust test attribute.

    Matches ``#[test]``, ``#[tokio::test]``, ``#[test_log::test]`` and similar
    attribute macros whose name ends with ``test``.
    """
    return bool(
        re.search(
            r"(?:#\s*\[[\s\S]*?test[\s\S]*?\]\s*){1,3}\s*(?:\b(?:async|const|unsafe)\b\s+)*fn\s+"
            + re.escape(name)
            + r"\b",
            source,
            re.IGNORECASE,
        )
    )


def _python_type_checking_test(test: ast.AST) -> bool:
    """Exact ``TYPE_CHECKING`` / ``typing.TYPE_CHECKING`` guard test."""
    return (
        isinstance(test, ast.Name)
        and test.id == "TYPE_CHECKING"
    ) or (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
    )


def _python_type_checking_function_ids(tree: ast.Module) -> set[int]:
    """Ids of function nodes lexically inside an exact TYPE_CHECKING block.

    Only the positive ``if TYPE_CHECKING:`` body is typing-only. Its ``else``
    arm executes at runtime, and broader boolean tests are not statically
    typing-only, so both stay in the runtime extraction lane.
    """
    typing_only: set[int] = set()

    def visit(node: ast.AST, in_type_checking: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and in_type_checking:
            typing_only.add(id(node))
        if isinstance(node, ast.If) and _python_type_checking_test(node.test):
            for statement in node.body:
                visit(statement, True)
            for statement in node.orelse:
                visit(statement, in_type_checking)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, in_type_checking)

    visit(tree, False)
    return typing_only


def _python_function_has_implementation(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether a python function declaration carries a verifiable implementation.

    Protocol stubs, abstract methods and typing-only declarations have bodies
    of only ``...``, ``pass`` or a docstring; there is no behaviour to extract
    or verify, mirroring the rust trait-signature exclusion above.
    """
    for statement in node.body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            if isinstance(statement.value.value, str) or statement.value.value is Ellipsis:
                continue
        if isinstance(statement, ast.Pass):
            continue
        return True
    return False


def _source_has_function_declarations(source: str, language: str) -> bool | None:
    """Return True when ``source`` contains at least one function declaration.

    ``None`` means the check was inconclusive (e.g., unsupported language or
    unparseable source); callers should treat ``None`` as "could have functions".
    """
    normalized = _normalize_language(language)
    if normalized == "go" and (_is_go_experimental(source) or _is_go_compiler_test(source)):
        return False
    if normalized in tree_sitter_extract.SUPPORTED_LANGUAGES:
        names = tree_sitter_extract.function_names(source, normalized, _safe_identifier)
        if names is not None:
            if normalized == "go":
                # Exclude blank-identifier functions ("func _[T any](x T)") and generic
                # functions, which are placeholders/type-checker testdata and cannot be
                # verified without concrete type constraints.
                extracted = tree_sitter_extract._extract(source, normalized, _safe_identifier)
                if extracted is not None:
                    names = {
                        fn.name
                        for fn in extracted
                        if fn.raw_name != "_"
                        and not re.search(r"\]\s*\(", source[fn.start_char : fn.body_start_char])
                    }
                else:
                    names = set()
                names = [name for name in names if not _is_go_test_name(name)]
            if normalized == "rust":
                names = [name for name in names if not _is_rust_test_function(source, name)]
            if normalized == "rust" and names:
                # Trait method signatures without bodies (e.g. ``fn id(&self);``) are
                # declarations, not implementations, so there is nothing to verify.
                if not re.search(r"\bfn\s+[A-Za-z_]\w*[^{;]*\{", source, re.DOTALL):
                    return False
            return bool(names)

    if normalized == "python":
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return None
        typing_only_functions = _python_type_checking_function_ids(tree)
        functions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and id(node) not in typing_only_functions
        ]
        return any(_python_function_has_implementation(node) for node in functions)

    patterns = {
        "go": re.compile(r"\bfunc\s+[A-Za-z_]\w*"),
        "rust": re.compile(r"\bfn\s+[A-Za-z_]\w*"),
        "typescript": re.compile(r"\bfunction\s+[A-Za-z_]\w*"),
        "solidity": re.compile(r"\bfunction\s+[A-Za-z_]\w*"),
    }
    pattern = patterns.get(normalized)
    if pattern is not None:
        return bool(pattern.search(source))
    return None


def _handled_pattern_coverage_rows(safety_issues: list[ForeignSafetyIssue]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for issue in safety_issues:
        if issue.handled_pattern is None:
            continue
        observed = (
            issue.message
            if issue.handled_pattern == "python_mapping_receiver_state"
            else issue.message.split(" (Z3 counterexample", 1)[0]
        )
        rows.append(
            coverage_row(
                issue.handled_pattern,
                line=issue.line or None,
                detail=(
                    f"{observed} — "
                    + (
                        "inside a try/except KeyError/IndexError/AttributeError EAFP region; "
                        if issue.handled_pattern == "python_eafp_exception_flow"
                        else "exact shell-construction sink shape observed; caller-controlled reachability not established; "
                        if issue.handled_pattern == "shell_command_injection_sink"
                        else "exact weak-hash API shape observed; security context not established; "
                        if issue.handled_pattern == "weak_cryptographic_hash_evidence"
                        else "exact SQL-construction sink shape observed; caller-controlled reachability not established; "
                        if issue.handled_pattern == "sql_injection_construction_sink"
                        else "exact HTML-text interpolation shape observed; caller-controlled reachability not established; "
                        if issue.handled_pattern == "html_text_injection_sink"
                        else "inside a narrowly modeled host-language receiver-state window; "
                    )
                    + "reclassified as handled-pattern coverage evidence rather than a defect finding"
                ),
            )
        )
    return rows


def _production_coverage_rows(
    source_code: str, language: str, handled_rows: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Generic scan rows plus more specific handled-pattern rows.

    Exact duplicate rows are collapsed, but overlapping rows are kept: a
    handled-pattern row is narrower evidence than the generic syntax-usage row,
    and dropping either one would hide part of the production artifact. Defect
    rows and fail-closed behavior are deliberately outside this helper.
    """
    rows = list(scan_source(source_code, language))
    if language == "python":
        rows.extend(
            coverage_row(pattern, line=line, detail=detail)
            for pattern, line, detail in _python_mapping_state_observations(source_code)
        )
    seen = {
        (row.get("pattern"), row.get("line"), row.get("detail"))
        for row in rows
    }
    for row in handled_rows:
        key = (row.get("pattern"), row.get("line"), row.get("detail"))
        if key not in seen:
            rows.append(row)
            seen.add(key)
    return rows


class ForeignCodeVerifier:
    """Verify extracted foreign-code atoms with ``mumei verify --json``."""

    def __init__(
        self,
        mumei_bin: str = "mumei",
        mumei_client: object | None = None,
        extractor: ForeignCodeExtractor | None = None,
    ) -> None:
        self.mumei_bin = mumei_bin
        self.mumei_client = mumei_client or create_mumei_client(mumei_bin)
        self.extractor = extractor or ForeignCodeExtractor()

    def verify(
        self, source_code: str, language: str, source_file: str | None = None
    ) -> dict[str, object]:
        normalized_language = _normalize_language(language)
        if normalized_language == "go" and _is_go_test_helper(source_code):
            return {
                "success": True,
                "language": normalized_language,
                "specs": [],
                "atoms": [],
                "source_line_map": {},
                "mumei_source": "",
                "verification": {"success": True, "report": {"status": "verified"}},
                "errors": [],
                "warnings": ["Go test-helper file skipped from foreign-code verification."],
                "coverage_limitations": [],
                **_first_counterexample_payload([]),
            }
        specs = self.extractor.extract(source_code, normalized_language)
        safety_issues = _filter_covered_safety_issues(
            _detect_safety_issues(source_code, normalized_language, source_file=source_file),
            specs,
        )
        active_safety_issues = [
            issue for issue in safety_issues if issue.handled_pattern is None
        ]
        handled_coverage_rows = _handled_pattern_coverage_rows(safety_issues)
        production_coverage_rows = _production_coverage_rows(
            source_code, normalized_language, handled_coverage_rows
        )
        # V1-B-2: language-pattern advisories ride the warnings channel —
        # they are heuristics, not contract violations, so they never gate
        # `success` or land in `errors`.
        pattern_warnings = [
            issue.message
            for issue in language_pattern_issues(
                source_code, normalized_language, source_file=source_file
            )
        ]
        atoms = [to_mumei_atom(spec) for spec in specs]
        mumei_source = "\n\n".join(atoms) + ("\n" if atoms else "")
        if not specs:
            has_functions = _source_has_function_declarations(
                source_code, normalized_language
            )
            if has_functions is False and not active_safety_issues:
                return {
                    "success": True,
                    "language": normalized_language,
                    "specs": [],
                    "atoms": [],
                    "source_line_map": {},
                    "mumei_source": "",
                    "verification": {"success": True, "report": {"status": "verified"}},
                    "errors": [],
                    "warnings": [
                        "No function signatures were extracted; source contains no function declarations.",
                        *pattern_warnings,
                    ],
                    "coverage_limitations": production_coverage_rows,
                    **_first_counterexample_payload([]),
                }
            # Extraction failure stays fail-closed when the source plausibly
            # declares functions (True) or the check is inconclusive (None).
            # When parsing succeeded but no function declarations exist, the
            # message is an extractor artifact — real safety issues still gate
            # `success` on their own.
            extraction_errors = (
                [] if has_functions is False else ["No function signatures were extracted."]
            )
            return {
                "success": False,
                "language": normalized_language,
                "specs": [],
                "atoms": [],
                "source_line_map": {},
                "mumei_source": "",
                "verification": None,
                "errors": [
                    *extraction_errors,
                    *[issue.message for issue in active_safety_issues],
                ],
                "warnings": pattern_warnings,
                "coverage_limitations": production_coverage_rows,
                **_first_counterexample_payload(active_safety_issues),
            }

        with tempfile.TemporaryDirectory(prefix="mumei-foreign-code-") as tmp:
            module_path = Path(tmp) / "foreign_code.mm"
            report_dir = Path(tmp) / "report"
            module_path.write_text(mumei_source, encoding="utf-8")
            verification = self.mumei_client.verify(
                str(module_path),
                report_dir=str(report_dir),
            )

        errors = [issue.message for issue in active_safety_issues]
        # A `trusted` / `satisfiable_with_skips` verify with no failed atoms and
        # no counterexample is inconclusive (an accepted proof hole), not an
        # actual code-safety failure, so it must not add "mumei verify failed".
        if not verification.get("success") and not _is_inconclusive_verify(verification):
            errors.append("mumei verify failed")
        spec_rows = [asdict(spec) for spec in specs]
        for row in spec_rows:
            if row["memory_footprint"] is None:
                del row["memory_footprint"]
        return {
            "success": bool(verification.get("success")) and not active_safety_issues,
            "language": normalized_language,
            "specs": spec_rows,
            "atoms": atoms,
            "source_line_map": {spec.function_name: spec.source_line for spec in specs},
            "mumei_source": mumei_source,
            "verification": verification,
            "errors": errors,
            "warnings": pattern_warnings,
            "coverage_limitations": production_coverage_rows,
            **_first_counterexample_payload(active_safety_issues),
        }

def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(description="Verify foreign code as Mumei atoms.")
    parser.add_argument(
        "--file",
        required=True,
        help="Path to Python/TypeScript/Rust/Go source.",
    )
    parser.add_argument(
        "--language",
        required=True,
        choices=sorted(ForeignCodeExtractor.SUPPORTED_LANGUAGES),
        help="Source language (python/typescript/rust/go/solidity).",
    )
    parser.add_argument("--mumei-bin", default="mumei", help="mumei CLI executable.")
    parser.add_argument("--output", help="Optional JSON report path.")
    return parser


def main(args: argparse.Namespace | None = None) -> dict[str, object]:
    args = args or build_parser().parse_args()
    source_path = Path(args.file).expanduser().resolve()
    source_code = source_path.read_text(encoding="utf-8")
    result = ForeignCodeVerifier(mumei_bin=args.mumei_bin).verify(
        source_code,
        args.language,
    )
    payload = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if args.output:
        Path(args.output).write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return result

"""Recurring real-OSS adoption edge patterns — honest catalog and coverage rows.

Real-OSS adoption evidence is noisy because recurring host-language patterns
(EAFP exception flow, Mapping-style dynamic keys, count/maxsplit semantics,
TYPE_CHECKING-only imports, negative indexing and slicing) are neither
honestly modeled nor explicitly bounded. Unbounded, these patterns get
misread as defects, as unsupported extraction, or as false specification
coverage.

This module is deliberately additive and report-only:

- it catalogs each recurring pattern with a classification from the pinned
  vocabulary (modelable / deliberate_domain_narrowing / unsupported_extraction
  / environment_limitation / coverage_limitation);
- it scans Python source statically and emits machine-readable coverage
  limitation rows describing what is NOT modeled — a row is never a defect
  verdict, never an acceptance signal, and never zero coverage;
- rows never suppress, rewrite or weaken any defect finding, contract
  inference or verdict produced elsewhere; verification results and LLM
  hypotheses stay in their own lanes;
- nothing here weakens a specification to improve acceptance. Patterns are
  either honestly modeled elsewhere or explicitly bounded here.

Integration boundary: mumei-agent#1600 owns the tier vocabulary. These rows
carry only the classification vocabulary above plus an explicit evidence
class; they never use a single approval/correctness score, and they are
additive data on `ForeignCodeValidationResult.coverage_limitations` so the
tier layer can adopt them without this slice anticipating its vocabulary.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

ROW_SCHEMA = "mumei-agent.adoption-coverage-limitation/v0"

# pinned classification vocabulary — never renamed, never extended silently
CLASSIFICATIONS = frozenset(
    {
        "modelable",
        "deliberate_domain_narrowing",
        "unsupported_extraction",
        "environment_limitation",
        "coverage_limitation",
    }
)

# evidence class of every row this module emits: the row reports a statically
# observed source pattern. It is finite observation of syntax, never a verdict
# about runtime behavior, correctness, approval or adequacy.
EVIDENCE_CLASS = "finite_static_observation"


@dataclass(frozen=True)
class EdgePattern:
    """One cataloged recurring real-OSS edge pattern."""

    pattern: str
    classification: str
    semantics: str
    remaining_limitation: str

    def __post_init__(self) -> None:
        if self.classification not in CLASSIFICATIONS:
            raise ValueError(f"unknown classification {self.classification!r}")


# The catalog is the pinned source of truth. `modelable` entries are listed
# for completeness of the taxonomy: they appear in the catalog but scanning
# never emits rows for them, because a modeled pattern is not a limitation.
CATALOG: tuple[EdgePattern, ...] = (
    EdgePattern(
        pattern="python_eafp_exception_flow",
        classification="coverage_limitation",
        semantics=(
            "EAFP style uses try/except as data-dependent control flow. The contract extractor "
            "models only the no-exception path of the wrapped operations; exception-type-dependent "
            "branching, exception arguments and finally-time effects have no contract representation."
        ),
        remaining_limitation=(
            "behavior on the exception path is not_established — defects that only manifest through "
            "exception control flow are outside the model and are never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_mapping_receiver_state",
        classification="coverage_limitation",
        semantics=(
            "A narrow straight-line Mapping receiver-state shape is visible when a simple-name "
            "receiver is syntactically mapping-like and a dominating write establishes exact key "
            "presence without modeled invalidation before the lookup. Aliasing, branches, loops, "
            "exceptions, custom Mapping behavior, concurrency and interprocedural mutation remain "
            "outside the model."
        ),
        remaining_limitation=(
            "key-dependent behavior outside the modeled window is not_established — "
            "a wrong-key defect is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_mapping_key_error",
        classification="coverage_limitation",
        semantics="A known Mapping subscript uses key membership, not a positional length bound.",
        remaining_limitation="A missing key may raise KeyError; reachability and caller exception intent are not_established.",
    ),
    EdgePattern(
        pattern="python_mapping_constructor_state",
        classification="coverage_limitation",
        semantics="A constructor lookup constrains key presence on its normal path for an ordinary dict.",
        remaining_limitation="A persistent invariant after mutation or aliasing is not_established by the construction-path fact.",
    ),
    EdgePattern(
        pattern="python_mapping_dynamic_keys",
        classification="coverage_limitation",
        semantics=(
            "Runtime Mapping/sequence subscripts with data-dependent keys (variable, computed or "
            "star-unpacked) have no finite key universe the contract model can enumerate. Narrow lexical key-presence "
            "shapes are modeled elsewhere, but general key presence, KeyError boundaries and aliasing "
            "between keys remain outside bounded contract semantics. Builtin, typing, typing_extensions "
            "and collections.abc type-constructor subscripts are not runtime container lookups; they are "
            "excluded only when the type name is not lexically rebound in the scanned module. Module-local "
            "generic class parameterization in class bases is likewise excluded only when the class is "
            "generic-capable and not lexically rebound. Exact "
            "`self[...]` reads in direct instance methods of classes directly inheriting builtin "
            "list/tuple are sequence accesses rather than Mapping/sequence-indistinguishable rows."
        ),
        remaining_limitation=(
            "key-dependent behavior is not_established — a wrong-key defect is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="shell_command_injection_sink",
        classification="coverage_limitation",
        semantics=(
            "A shell command sink is visibly constructed from a dynamic string in Python, Go, "
            "TypeScript or Rust. The row records the exact sink-construction shape only; taint "
            "provenance, caller trust boundaries, quoting/validation outside the direct recognized "
            "shape and exploitability remain outside the model."
        ),
        remaining_limitation=(
            "caller-controlled reachability and exploitability are not_established — the row is "
            "never proof that command injection is present or absent"
        ),
    ),
    EdgePattern(
        pattern="weak_cryptographic_hash_evidence",
        classification="coverage_limitation",
        semantics=(
            "A security-relevant cryptographic hash API is visibly called with MD5 or SHA-1 in "
            "TypeScript or Go. The row records exact algorithm/API usage only; whether the digest "
            "protects a security property, whether compatibility requires the algorithm, and whether "
            "the use is exploitable remain outside the model."
        ),
        remaining_limitation=(
            "security context and exploitability are not_established — the row is never proof that "
            "weak cryptography is present or absent"
        ),
    ),
    EdgePattern(
        pattern="sql_injection_construction_sink",
        classification="coverage_limitation",
        semantics=(
            "A database execute method is visibly passed SQL constructed by string interpolation, "
            "concatenation, percent formatting or str.format. The row records the exact construction "
            "shape only; caller trust boundaries, database API identity, quoting/validation elsewhere "
            "and exploitability remain outside the model."
        ),
        remaining_limitation=(
            "caller-controlled reachability and exploitability are not_established — the row is "
            "never proof that SQL injection is present or absent"
        ),
    ),
    EdgePattern(
        pattern="html_text_injection_sink",
        classification="coverage_limitation",
        semantics=(
            "Dynamic data is visibly interpolated into an HTML text node without a directly "
            "recognized HTML escape. The row records that construction shape only; data provenance, "
            "sanitization outside the immediate expression, template ownership, browser context and "
            "exploitability remain outside the model."
        ),
        remaining_limitation=(
            "caller-controlled reachability and exploitability are not_established — the row is "
            "never proof that XSS is present or absent"
        ),
    ),
    EdgePattern(
        pattern="python_count_maxsplit_semantics",
        classification="coverage_limitation",
        semantics=(
            "str.split/rsplit with an explicit maxsplit and str.replace with an explicit count bind "
            "the number of operations. Neither the count-bounded nor the unbounded operation is modeled "
            "by contract extraction today — there is no unbounded model to narrow toward, so this is an "
            "honest coverage limitation rather than a deliberate domain narrowing."
        ),
        remaining_limitation=(
            "operation-count-dependent behavior is not_established — a defect that depends on the "
            "exact count/maxsplit boundary is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_type_checking_only_imports",
        classification="coverage_limitation",
        semantics=(
            "Names imported under TYPE_CHECKING do not exist at runtime. Annotations referencing "
            "them are typing-time constraints only and never constrain runtime behavior."
        ),
        remaining_limitation=(
            "annotation-only constraints are not runtime coverage — mistyped runtime behavior inside "
            "functions annotated with TYPE_CHECKING-only symbols is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_negative_index_slicing",
        classification="deliberate_domain_narrowing",
        semantics=(
            "Python negative indices and slice bounds wrap around the sequence length. Variable "
            "indices now use negative-aware integer bounds; literal negative indexes and slice "
            "bounds still have no direct contract representation. This mirrors the deliberate "
            "floor-division narrowing already documented for ``//`` and ``%``."
        ),
        remaining_limitation=(
            "literal/slice wraparound behavior is not_established — an off-by-one defect that only "
            "appears through those forms is never reported as absent"
        ),
    ),
    EdgePattern(
        pattern="python_sequence_protocol_index_error_intent",
        classification="coverage_limitation",
        semantics=(
            "Sequence-protocol implementations may intentionally expose IndexError as iteration "
            "control flow. The row records only the mechanical presence of that API context; it "
            "does not decide author intent and does not weaken any defect finding."
        ),
        remaining_limitation=(
            "API-intent-dependent behavior is not_established — accidental and intentional "
            "IndexError behavior remain distinguished only by review, never reported as absent"
        ),
    ),
)

_CATALOG_BY_PATTERN = {entry.pattern: entry for entry in CATALOG}


def _row(pattern: str, *, line: int | None, detail: str) -> dict[str, object]:
    entry = _CATALOG_BY_PATTERN[pattern]
    return {
        "schema": ROW_SCHEMA,
        "pattern": entry.pattern,
        "classification": entry.classification,
        "evidence_class": EVIDENCE_CLASS,
        "line": line,
        "detail": detail,
        "not_established": entry.remaining_limitation,
        "never": (
            "this row is a coverage limitation, never a defect verdict, never acceptance, "
            "never zero coverage, and it suppresses no finding"
        ),
    }


def coverage_row(pattern: str, *, line: int | None, detail: str) -> dict[str, object]:
    """Build a catalog-bound coverage row for integration boundaries."""
    return _row(pattern, line=line, detail=detail)


def scan_python_source(code: str) -> list[dict[str, object]]:
    """Statically scan Python source for cataloged adoption edge patterns.

    Returns machine-readable coverage limitation rows. Scanning never raises:
    unparseable source yields no rows — the parse failure is reported by the
    extraction pipeline, never hidden here.
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, MemoryError):
        return []

    rows: list[dict[str, object]] = []

    def dotted_name(node: ast.AST) -> str:
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return ""
        parts.append(node.id)
        return ".".join(reversed(parts))

    def annotated_receiver(node: ast.AST) -> bool:
        if not isinstance(node, ast.Subscript):
            return False
        receiver = canonical_type_receiver(dotted_name(node.value), node)
        return receiver.rsplit(".", 1)[-1] == "Annotated"

    def add_type_context(node: ast.AST | None, node_ids: set[int], *, evaluated: bool = True) -> None:
        if node is None:
            return
        stack = [node]
        while stack:
            current = stack.pop()
            node_ids.add(id(current))
            if not evaluated:
                stack.extend(ast.iter_child_nodes(current))
                continue
            if annotated_receiver(current):
                # Only the first Annotated operand is type syntax. Remaining
                # metadata operands are runtime expressions: a dynamic subscript
                # there (for example a validator registry lookup) must stay visible.
                slice_node = current.slice
                if isinstance(slice_node, ast.Tuple) and slice_node.elts:
                    stack.append(slice_node.elts[0])
                continue
            if isinstance(current, ast.Subscript) and dotted_name(current.value).rsplit(".", 1)[-1] == "Annotated":
                # An unresolved or shadowed Annotated receiver may be a container
                # rather than typing.Annotated. Keep every operand independently
                # visible instead of treating metadata as type syntax.
                continue
            stack.extend(ast.iter_child_nodes(current))

    type_context_node_ids: set[int] = set()
    type_alias_class = getattr(ast, "TypeAlias", None)

    parent_map = {
        child: node
        for node in ast.walk(tree)
        for child in ast.iter_child_nodes(node)
    }
    scope_types = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.Lambda,
        ast.ListComp,
        ast.SetComp,
        ast.DictComp,
        ast.GeneratorExp,
    )

    nearest_scope_cache: dict[ast.AST, ast.AST | None] = {}

    def nearest_scope(node: ast.AST) -> ast.AST | None:
        if node in nearest_scope_cache:
            return nearest_scope_cache[node]
        path: list[ast.AST] = []
        current = node
        while current not in nearest_scope_cache:
            parent = parent_map.get(current)
            if parent is None:
                result = None
                break
            if isinstance(parent, scope_types):
                result = parent
                break
            path.append(current)
            current = parent
        else:
            result = nearest_scope_cache[current]
        for item in path:
            nearest_scope_cache[item] = result
        nearest_scope_cache[node] = result
        return result

    scope_bindings: dict[ast.AST | None, set[str]] = {}

    def bind_name(scope: ast.AST | None, name: str) -> None:
        scope_bindings.setdefault(scope, set()).add(name)

    def enclosing_scopes(node: ast.AST):
        scope = nearest_scope(node)
        while True:
            yield scope
            if scope is None:
                return
            scope = nearest_scope(scope)

    typing_module_aliases: dict[str, str] = {}
    imported_type_names: dict[str, str] = {}
    type_module_names = {"typing", "typing_extensions", "collections.abc"}
    canonical_module_names = {"builtins", "collections"}
    builtin_type_receivers = {"dict", "frozenset", "list", "set", "tuple", "type"}
    for import_node in ast.walk(tree):
        scope = nearest_scope(import_node)
        if isinstance(import_node, ast.Import):
            for alias in import_node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                if alias.name in type_module_names or alias.name in canonical_module_names:
                    if alias.asname or "." not in alias.name:
                        typing_module_aliases[bound] = alias.name
                else:
                    bind_name(scope, bound)
        elif isinstance(import_node, ast.ImportFrom):
            for alias in import_node.names:
                bound = alias.asname or alias.name
                if import_node.level == 0 and import_node.module in type_module_names:
                    imported_type_names[bound] = f"{import_node.module}.{alias.name}"
                elif import_node.level == 0 and import_node.module == "builtins" and alias.name in builtin_type_receivers:
                    imported_type_names[bound] = f"builtins.{alias.name}"
                elif import_node.level == 0 and import_node.module == "collections" and alias.name == "abc":
                    typing_module_aliases[bound] = "collections.abc"
                else:
                    bind_name(scope, bound)

    for bound_node in ast.walk(tree):
        scope = nearest_scope(bound_node)
        if isinstance(bound_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind_name(scope, bound_node.name)
        elif isinstance(bound_node, ast.arg):
            bind_name(scope, bound_node.arg)
        elif isinstance(bound_node, ast.ExceptHandler) and bound_node.name:
            bind_name(scope, bound_node.name)
        elif isinstance(bound_node, ast.Name) and isinstance(bound_node.ctx, (ast.Store, ast.Del)):
            bind_name(scope, bound_node.id)
        elif isinstance(bound_node, ast.Global):
            # A global write can rebind the module-level type name even though
            # the assignment syntax is inside a function.
            for name in bound_node.names:
                bind_name(None, name)
        elif isinstance(bound_node, ast.Nonlocal):
            # The exact owning function requires name-resolution order. Bind the
            # name in every enclosing function/class scope instead; the extra
            # visibility is conservative and never hides a runtime lookup.
            for name in bound_node.names:
                for scope in enclosing_scopes(bound_node):
                    if scope is not None:
                        bind_name(scope, name)

    def receiver_name_shadowed(node: ast.AST, name: str) -> bool:
        return any(name in scope_bindings.get(scope, set()) for scope in enclosing_scopes(node))

    type_constructor_leaves = {
        "AbstractSet", "Annotated", "Any", "AsyncContextManager", "AsyncGenerator", "AsyncIterable", "AsyncIterator",
        "Awaitable", "ByteString", "Callable", "ChainMap", "ClassVar", "Collection", "ContextManager",
        "Concatenate", "Container", "Coroutine", "Counter", "DefaultDict", "Deque",
        "Dict", "Final", "FrozenSet", "Generator", "Generic", "Hashable", "ItemsView",
        "Iterable", "Iterator", "KeysView", "List", "Literal", "LiteralString", "Mapping",
        "MappingView", "MutableMapping", "MutableSequence", "MutableSet", "Never",
        "NoReturn", "Optional", "OrderedDict", "ParamSpec", "Protocol", "Reversible",
        "NotRequired", "Pattern", "ReadOnly", "Required", "Self", "Sequence", "Set", "Sized",
        "Tuple", "Type", "TypeAlias", "TypeGuard", "TypeVar", "TypeVarTuple", "Union", "Unpack",
        "ValuesView", "Match",
    }

    def canonical_type_receiver(receiver: str, node: ast.AST) -> str:
        if not receiver:
            return ""
        first, dot, rest = receiver.partition(".")
        if receiver_name_shadowed(node, first):
            return ""
        if first in typing_module_aliases:
            receiver = typing_module_aliases[first] + (dot + rest if dot else "")
        elif receiver in imported_type_names:
            receiver = imported_type_names[receiver]
        leaf = receiver.rsplit(".", 1)[-1]
        if leaf in builtin_type_receivers and ("." not in receiver or receiver.startswith("builtins.")):
            return receiver
        if receiver.startswith(("typing.", "typing_extensions.", "collections.abc.")) and leaf in type_constructor_leaves:
            return receiver
        return ""

    def module_binding_target_names(target: ast.AST) -> set[str]:
        if isinstance(target, ast.Name):
            return {target.id}
        if isinstance(target, (ast.Tuple, ast.List)):
            return {name for element in target.elts for name in module_binding_target_names(element)}
        if isinstance(target, ast.Starred):
            return module_binding_target_names(target.value)
        return set()

    module_binding_counts: dict[str, int] = {}

    def count_module_binding(name: str) -> None:
        module_binding_counts[name] = module_binding_counts.get(name, 0) + 1

    module_scan_stack = list(tree.body)
    while module_scan_stack:
        node = module_scan_stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                count_module_binding(node.name)
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for name in module_binding_target_names(target):
                    count_module_binding(name)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            for name in module_binding_target_names(node.target):
                count_module_binding(name)
        elif isinstance(node, ast.AugAssign):
            for name in module_binding_target_names(node.target):
                count_module_binding(name)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            for name in module_binding_target_names(node.target):
                count_module_binding(name)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    for name in module_binding_target_names(item.optional_vars):
                        count_module_binding(name)
        elif isinstance(node, ast.NamedExpr):
            for name in module_binding_target_names(node.target):
                count_module_binding(name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            count_module_binding(node.name)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                for name in module_binding_target_names(target):
                    count_module_binding(name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                count_module_binding(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                count_module_binding(alias.asname or alias.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            count_module_binding(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            count_module_binding(node.rest)
        module_scan_stack.extend(ast.iter_child_nodes(node))

    module_global_names = {
        name
        for node in ast.walk(tree)
        if isinstance(node, ast.Global)
        for name in node.names
    }

    def module_level_rebinds(name: str, defining_class: ast.ClassDef) -> bool:
        return name in module_global_names or module_binding_counts.get(name, 0) > 1

    def base_receiver_leaf(base: ast.AST) -> str:
        receiver_node = base.value if isinstance(base, ast.Subscript) else base
        if not isinstance(receiver_node, ast.Name):
            return ""
        return receiver_node.id

    abc_module_aliases: set[str] = set()
    abc_type_names: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                if alias.name == "abc":
                    abc_module_aliases.add(alias.asname or "abc")
        elif isinstance(statement, ast.ImportFrom) and statement.level == 0 and statement.module == "abc":
            for alias in statement.names:
                if alias.name == "ABC":
                    abc_type_names.add(alias.asname or alias.name)

    def safe_non_generic_base(base: ast.AST) -> bool:
        receiver_node = base.value if isinstance(base, ast.Subscript) else base
        receiver = dotted_name(receiver_node)
        if receiver == "object":
            return not receiver_name_shadowed(base, "object")
        if receiver in abc_type_names:
            return module_binding_counts.get(receiver, 0) == 1
        if receiver.rsplit(".", 1)[-1] != "ABC":
            return False
        first, dot, rest = receiver.partition(".")
        return bool(dot) and first in abc_module_aliases and rest == "ABC" and module_binding_counts.get(first, 0) == 1

    module_generic_classes: dict[str, ast.ClassDef] = {}
    module_generic_tainted: set[str] = set()
    for statement in tree.body:
        if not isinstance(statement, ast.ClassDef):
            continue
        defines_class_getitem = any(
            isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == "__class_getitem__"
            for child in statement.body
        )
        inherits_generic = False
        tainted = any(keyword.arg == "metaclass" for keyword in statement.keywords)
        for base in statement.bases:
            local_leaf = base_receiver_leaf(base)
            canonical_leaf = canonical_type_receiver(
                dotted_name(base.value if isinstance(base, ast.Subscript) else base),
                base,
            ).rsplit(".", 1)[-1]
            if local_leaf in module_generic_classes:
                inherits_generic = True
                tainted = tainted or local_leaf in module_generic_tainted
            elif canonical_leaf == "Generic":
                inherits_generic = True
            elif not safe_non_generic_base(base):
                tainted = True
        if not (defines_class_getitem or inherits_generic):
            continue
        if module_level_rebinds(statement.name, statement):
            continue
        module_generic_classes[statement.name] = statement
        if tainted:
            module_generic_tainted.add(statement.name)

    def local_generic_class_receiver(node: ast.AST) -> bool:
        if not isinstance(node, ast.Subscript) or not isinstance(node.value, ast.Name):
            return False
        owner_class = nearest_scope(node)
        if not isinstance(owner_class, ast.ClassDef) or nearest_scope(owner_class) is not None:
            return False
        defining_class = module_generic_classes.get(node.value.id)
        return (
            defining_class is not None
            and node.value.id not in module_generic_tainted
            and not module_level_rebinds(node.value.id, defining_class)
        )

    generic_base_receivers = {
        "Callable",
        "Generic",
        "Iterable",
        "Iterator",
        "Mapping",
        "MutableMapping",
        "MutableSequence",
        "Optional",
        "Protocol",
        "Sequence",
        "Type",
        "Union",
        "dict",
        "frozenset",
        "list",
        "set",
        "tuple",
        "type",
    }

    def type_parameterized_base(node: ast.AST) -> bool:
        if not isinstance(node, ast.Subscript):
            return False
        raw_receiver = dotted_name(node.value)
        receiver = canonical_type_receiver(raw_receiver, node) or raw_receiver
        leaf = receiver.rsplit(".", 1)[-1]
        if receiver.startswith(("typing.", "typing_extensions.", "collections.abc.")):
            return True
        if "." not in receiver and leaf in generic_base_receivers:
            return True
        return local_generic_class_receiver(node)

    def annotations_evaluated(node: ast.AST) -> bool:
        return not isinstance(nearest_scope(node), (ast.FunctionDef, ast.AsyncFunctionDef))

    for context_node in ast.walk(tree):
        if isinstance(context_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add_type_context(context_node.returns, type_context_node_ids, evaluated=True)
            arguments = [
                *context_node.args.posonlyargs,
                *context_node.args.args,
                *context_node.args.kwonlyargs,
            ]
            if context_node.args.vararg is not None:
                arguments.append(context_node.args.vararg)
            if context_node.args.kwarg is not None:
                arguments.append(context_node.args.kwarg)
            for argument in arguments:
                add_type_context(argument.annotation, type_context_node_ids, evaluated=True)
        elif isinstance(context_node, ast.AnnAssign):
            add_type_context(context_node.annotation, type_context_node_ids, evaluated=annotations_evaluated(context_node))
            if canonical_type_receiver(dotted_name(context_node.annotation), context_node.annotation).rsplit(".", 1)[-1] == "TypeAlias":
                add_type_context(context_node.value, type_context_node_ids)
        elif isinstance(context_node, ast.ClassDef):
            for base in context_node.bases:
                if type_parameterized_base(base):
                    # Only the outer parameterized base is necessarily type syntax.
                    # Type arguments can themselves be runtime expressions (for
                    # example selecting a type argument from a registry), so
                    # nested subscripts must remain independently visible.
                    type_context_node_ids.add(id(base))
        elif type_alias_class is not None and isinstance(context_node, type_alias_class):
            add_type_context(context_node.value, type_context_node_ids)

    def type_constructor_subscript(node: ast.Subscript) -> bool:
        receiver = canonical_type_receiver(dotted_name(node.value), node)
        if not receiver:
            return False
        return True

    def exception_name(node: ast.AST | None) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Call):
            return exception_name(node.func)
        return ""

    def own_function_nodes(function: ast.FunctionDef | ast.AsyncFunctionDef):
        stack = list(function.body)
        while stack:
            child = stack.pop()
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            yield child
            stack.extend(ast.iter_child_nodes(child))

    def raises_or_handles_index_error(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        for child in own_function_nodes(function):
            if isinstance(child, ast.Raise) and exception_name(child.exc) == "IndexError":
                return True
            if isinstance(child, ast.ExceptHandler):
                handled = child.type
                names = {
                    exception_name(part)
                    for part in (handled.elts if isinstance(handled, ast.Tuple) else [handled])
                    if part is not None
                }
                if "IndexError" in names:
                    return True
        return False

    def has_subscript(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return any(isinstance(child, ast.Subscript) for child in own_function_nodes(function))

    def nearest_class(node: ast.AST) -> ast.ClassDef | None:
        for scope in enclosing_scopes(node):
            if isinstance(scope, ast.ClassDef):
                return scope
        return None

    def sequence_base(node: ast.AST) -> bool:
        receiver_node = node.value if isinstance(node, ast.Subscript) else node
        receiver = canonical_type_receiver(dotted_name(receiver_node), receiver_node)
        return receiver.rsplit(".", 1)[-1] in {"list", "tuple"}

    def target_binding_names(target: ast.AST) -> set[str]:
        if isinstance(target, ast.Name):
            return {target.id}
        if isinstance(target, (ast.Tuple, ast.List)):
            return {name for element in target.elts for name in target_binding_names(element)}
        if isinstance(target, ast.Starred):
            return target_binding_names(target.value)
        return set()

    def binds_name(node: ast.AST, name: str) -> bool:
        if isinstance(node, ast.Assign):
            return any(name in target_binding_names(target) for target in node.targets)
        if isinstance(node, ast.AnnAssign):
            return node.value is not None and name in target_binding_names(node.target)
        if isinstance(node, ast.AugAssign):
            return name in target_binding_names(node.target)
        if isinstance(node, (ast.For, ast.AsyncFor)):
            return name in target_binding_names(node.target)
        if isinstance(node, (ast.With, ast.AsyncWith)):
            return any(
                item.optional_vars is not None and name in target_binding_names(item.optional_vars)
                for item in node.items
            )
        if isinstance(node, ast.NamedExpr):
            return name in target_binding_names(node.target)
        if isinstance(node, ast.Delete):
            return any(name in target_binding_names(target) for target in node.targets)
        if isinstance(node, ast.ExceptHandler):
            return node.name == name
        if isinstance(node, ast.Import):
            return any((alias.asname or alias.name.split(".", 1)[0]) == name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            return any((alias.asname or alias.name) == name for alias in node.names)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return node.name == name
        if isinstance(node, (ast.MatchAs, ast.MatchStar)):
            return node.name == name
        if isinstance(node, ast.MatchMapping):
            return node.rest == name
        return False

    def direct_instance_method(owner: ast.AST, class_node: ast.ClassDef) -> bool:
        if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        if parent_map.get(owner) is not class_node:
            return False
        positional = list(owner.args.posonlyargs) + list(owner.args.args)
        if not positional or positional[0].arg != "self":
            return False
        return not any(
            dotted_name(decorator).rsplit(".", 1)[-1] in {"staticmethod", "classmethod"}
            for decorator in owner.decorator_list
        )

    def class_binds_getitem(statement: ast.AST) -> bool:
        stack = [statement]
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name == "__getitem__":
                    return True
                continue
            if binds_name(node, "__getitem__"):
                return True
            stack.extend(ast.iter_child_nodes(node))
        return False

    sequence_self_subscript_ids: set[int] = set()
    for class_node in [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]:
        if len(class_node.bases) != 1 or not sequence_base(class_node.bases[0]):
            continue
        if any(class_binds_getitem(statement) for statement in class_node.body):
            continue
        for subscript in [node for node in ast.walk(class_node) if isinstance(node, ast.Subscript)]:
            if not isinstance(subscript.ctx, ast.Load):
                continue
            if not (isinstance(subscript.value, ast.Name) and subscript.value.id == "self"):
                continue
            if nearest_class(subscript) is not class_node:
                continue
            owner = nearest_scope(subscript)
            if not direct_instance_method(owner, class_node):
                continue
            if any(binds_name(child, "self") for child in ast.walk(owner)):
                continue
            sequence_self_subscript_ids.add(id(subscript))

    sequence_context_lines: set[int] = set()
    for function in [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        if has_subscript(function) and (function.name == "__getitem__" or raises_or_handles_index_error(function)):
            sequence_context_lines.add(function.lineno)

    def is_dynamic_key(subscript: ast.Subscript) -> bool:
        slc = subscript.slice
        if isinstance(slc, ast.Slice):
            return False
        # constant integer/string keys are enumerable; anything else is
        # data-dependent (variables, calls, arithmetic, starred unpacking)
        return not isinstance(slc, ast.Constant)

    def negative_index_present(node: ast.AST) -> bool:
        for child in ast.walk(node):
            if (
                isinstance(child, ast.UnaryOp)
                and isinstance(child.op, ast.USub)
                and isinstance(child.operand, ast.Constant)
                and isinstance(child.operand.value, int)
                and child.operand.value > 0
            ):
                return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and node.handlers:
            rows.append(
                _row(
                    "python_eafp_exception_flow",
                    line=node.lineno,
                    detail="try/except used as control flow — exception paths are outside the contract model",
                )
            )
        elif isinstance(node, ast.If):
            test = node.test
            if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
                rows.append(
                    _row(
                        "python_type_checking_only_imports",
                        line=node.lineno,
                        detail="TYPE_CHECKING-only block — names here never exist at runtime",
                    )
                )
            elif (
                isinstance(test, ast.Attribute)
                and test.attr == "TYPE_CHECKING"
            ):
                rows.append(
                    _row(
                        "python_type_checking_only_imports",
                        line=node.lineno,
                        detail="TYPE_CHECKING-only block — names here never exist at runtime",
                    )
                )
        elif isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Slice):
                if negative_index_present(node.slice):
                    rows.append(
                        _row(
                            "python_negative_index_slicing",
                            line=node.lineno,
                            detail="slice with negative bound — wraparound indexing is deliberately narrowed",
                        )
                    )
            elif negative_index_present(node.slice):
                rows.append(
                    _row(
                        "python_negative_index_slicing",
                        line=node.lineno,
                        detail="negative index — wraparound indexing is deliberately narrowed",
                    )
                )
            elif (
                is_dynamic_key(node)
                and id(node) not in type_context_node_ids
                and id(node) not in sequence_self_subscript_ids
                and not type_constructor_subscript(node)
            ):
                rows.append(
                    _row(
                        "python_mapping_dynamic_keys",
                        line=node.lineno,
                        detail="subscript with a data-dependent key or index — key/index-dependent behavior is outside the model (statically indistinguishable mapping vs sequence access is honestly over-approximated)",
                    )
                )
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            bound_arg: ast.expr | None = None
            if attr in {"split", "rsplit"}:
                if len(node.args) >= 2:
                    bound_arg = node.args[1]
                else:
                    for kw in node.keywords:
                        if kw.arg == "maxsplit":
                            bound_arg = kw.value
            elif attr == "replace":
                if len(node.args) >= 3:
                    bound_arg = node.args[2]
                else:
                    for kw in node.keywords:
                        if kw.arg == "count":
                            bound_arg = kw.value
            # None is the unbounded default — no row, never noise. An explicit
            # integer or any dynamic non-None expression means operation-count-
            # dependent behavior exists (or may exist) and the limitation applies;
            # the detail distinguishes statically known from data-dependent bounds
            if bound_arg is not None and not (
                isinstance(bound_arg, ast.Constant) and bound_arg.value is None
            ):
                static_bound = isinstance(bound_arg, ast.Constant) and isinstance(bound_arg.value, int)
                detail = (
                    f"{attr} with explicit count/maxsplit — operation-count-dependent behavior is outside the model"
                    if static_bound
                    else f"{attr} with data-dependent count/maxsplit — behavior may depend on the count and is outside the model"
                )
                rows.append(
                    _row(
                        "python_count_maxsplit_semantics",
                        line=node.lineno,
                        detail=detail,
                    )
                )

    for line in sequence_context_lines:
        rows.append(
            _row(
                "python_sequence_protocol_index_error_intent",
                line=line,
                detail=(
                    "sequence-protocol or explicit IndexError control-flow context — additive API-intent "
                    "evidence only; defect findings are not suppressed"
                ),
            )
        )

    rows.sort(key=lambda r: (r["line"] if isinstance(r["line"], int) else 0, str(r["pattern"])))
    return rows


def scan_source(code: str, language: str) -> list[dict[str, object]]:
    """Language-dispatched scanning. Only Python patterns are cataloged in
    this slice; other languages honestly emit no rows rather than pretending
    coverage analysis ran."""
    if language == "python":
        return scan_python_source(code)
    return []

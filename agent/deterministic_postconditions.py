"""Syntactic postconditions for small, complete normal-return fragments."""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass

from agent import tree_sitter_extract


@dataclass(frozen=True)
class _Return:
    value: str


@dataclass(frozen=True)
class _Branch:
    test: str
    yes: tuple[_Return | _Branch, ...]
    no: tuple[_Return | _Branch, ...]


_Block = tuple[_Return | _Branch, ...]
_IDENT = r"[A-Za-z_][A-Za-z_0-9]*"
_INT = r"-?\s*(?:0|[1-9][0-9]{0,19})"
_COMPARISON = re.compile(rf"({_IDENT})\s*(<=|>=|<|>)\s*({_IDENT}|{_INT})")
_NONNEGATIVE = "result >= 0"
_MAX_LITERAL = 2**63 - 1
_MAX_JS_SAFE_INTEGER = 2**53 - 1
_NUMBER_TOKEN = re.compile(r"(?<![\w.])(?:\d[\d_]*)(?:\.\d[\d_]*)?(?:[eE][+-]?\d[\d_]*)?(?![\w.])")


def _literal(value: str) -> int | None:
    if not re.fullmatch(_INT, value):
        return None
    number = int("".join(value.split()))
    # Mumei parses the magnitude before the unary minus.
    return number if abs(number) <= _MAX_LITERAL else None


def contract_integer_literals_fit(clause: str, *, javascript: bool = False) -> bool:
    limit = str(_MAX_JS_SAFE_INTEGER if javascript else _MAX_LITERAL)
    for token in _NUMBER_TOKEN.findall(clause):
        digits = token.replace("_", "").lstrip("0")
        if digits.isdecimal() and (len(digits), digits) > (len(limit), limit):
            return False
    return True


def exact_foreign_arithmetic_supported(expression: str, language: str) -> bool:
    # Exact arithmetic over unbounded Z3 integers does not model JS rounding,
    # floating-point exceptional values, or wrapping foreign integer operators.
    try:
        node = ast.parse(f"({expression})", mode="eval")
    except SyntaxError:
        return language != "rust"
    if language == "typescript" and any(
        isinstance(child, ast.Constant) and isinstance(child.value, float) for child in ast.walk(node)
    ):
        return False
    return not any(
        isinstance(child, ast.BinOp) or (
            isinstance(child, ast.UnaryOp) and isinstance(child.op, ast.USub)
            and not isinstance(child.operand, ast.Constant)
        )
        for child in ast.walk(node)
    )


def _return_exits(block: _Block) -> tuple[list[str], bool]:
    """Collect explicit exits and whether control can continue past the block."""
    values: list[str] = []
    for stmt in block:
        if isinstance(stmt, _Return):
            values.append(stmt.value)
            return values, False
        yes, yes_falls_through = _return_exits(stmt.yes)
        no, no_falls_through = _return_exits(stmt.no)
        values.extend(yes)
        values.extend(no)
        if not yes_falls_through and not no_falls_through:
            return values, False
    return values, True


def _return_values(block: _Block | None) -> list[str]:
    values, falls_through = _return_exits(block or ())
    return [] if falls_through else values


def _literal_range(values: list[str]) -> str | None:
    numbers = [_literal(value) for value in values]
    if not numbers or any(number is None for number in numbers):
        return None
    bounds = [number for number in numbers if number is not None]
    lo, hi = min(bounds), max(bounds)
    if lo == hi:
        return f"result == {lo}"
    return f"{lo} <= result && result <= {hi}"


def _extremum(left: str, right: str, op: str) -> str:
    return f"result {op} {left} && result {op} {right} && (result == {left} || result == {right})"


def _guarded(block: _Block, integer_params: set[str], *, signed_abs: bool) -> str | None:
    guards: list[tuple[str, str, str, str]] = []
    while block and isinstance(stmt := block[0], _Branch):
        test = _COMPARISON.fullmatch(stmt.test)
        if (
            test is None or test[1] not in integer_params
            or len(stmt.yes) != 1 or not isinstance(stmt.yes[0], _Return)
            or (stmt.no and len(block) != 1)
        ):
            return None
        left, op, right = test.groups()
        guards.append((left, op, right, stmt.yes[0].value))
        block = stmt.no or block[1:]
    if len(block) != 1 or not isinstance(block[0], _Return):
        return None
    tail = block[0].value
    if len(guards) == 1:
        left, op, right, early = guards[0]
        if right in integer_params:
            bound = "<=" if op.startswith("<") else ">="
            if early == right and tail == left:
                bound = ">=" if bound == "<=" else "<="
            elif early != left or tail != right:
                return None
            return _extremum(left, right, bound)
        if signed_abs and _literal(right) == 0:
            if op in {"<", "<="} and re.fullmatch(rf"-\s*{left}", early) and tail == left:
                return f"{_NONNEGATIVE} && (result == {left} || result == -{left})"
            if op in {">", ">="} and early == left and re.fullmatch(rf"-\s*{left}", tail):
                return f"{_NONNEGATIVE} && (result == {left} || result == -{left})"
    if not 1 <= len(guards) <= 2:
        return None
    lower = upper = None
    for name, op, right, early in guards:
        bound = _literal(right)
        if name != tail or bound is None or _literal(early) != bound:
            return None
        if op.startswith("<") and lower is None:
            lower = bound
        elif op.startswith(">") and upper is None:
            upper = bound
        else:
            return None
    if lower is None:
        return f"result <= {upper}"
    if upper is None:
        return f"result >= {lower}"
    if lower <= upper:
        return f"{lower} <= result && result <= {upper}"
    return None


PYTHON_RETURN_BUILTINS = frozenset({"abs", "len", "min", "max"})
_PYTHON_RELEVANT_BINDINGS = PYTHON_RETURN_BUILTINS | {"int", "bool"}


def python_binding_names(tree: ast.AST, *, include_comprehension_targets: bool = True) -> set[str]:
    names: set[str] = set()
    excluded = {
        id(child)
        for node in ast.walk(tree) if isinstance(node, ast.comprehension)
        for child in ast.walk(node.target)
    } if not include_comprehension_targets else set()
    for node in ast.walk(tree):
        if id(node) in excluded:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
        elif isinstance(node, ast.alias):
            names.add(node.asname or node.name.split(".")[0])
    return names


def python_shadowed_names(tree: ast.AST) -> set[str]:
    """Collect possible bindings without treating a builtin spelling as proof."""
    names = python_binding_names(tree)
    if "*" in names:
        return set(_PYTHON_RELEVANT_BINDINGS)
    return names & _PYTHON_RELEVANT_BINDINGS


def _python_block(body: list[ast.stmt]) -> _Block | None:
    statements: list[_Return | _Branch] = []
    for stmt in body:
        if isinstance(stmt, ast.Return) and stmt.value is not None:
            value = stmt.value
            if isinstance(value, ast.IfExp):
                statements.append(_Branch(
                    ast.unparse(value.test),
                    (_Return(ast.unparse(value.body)),),
                    (_Return(ast.unparse(value.orelse)),),
                ))
            else:
                statements.append(_Return(ast.unparse(value)))
        elif isinstance(stmt, ast.If):
            yes, no = _python_block(stmt.body), _python_block(stmt.orelse)
            if yes is None or no is None:
                return None
            statements.append(_Branch(ast.unparse(stmt.test), yes, no))
        else:
            return None
    return tuple(statements)


def python_is_generator(function_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    stack: list[ast.AST] = list(function_node.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return True
        for field, value in ast.iter_fields(node):
            if field == "body" and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(value, ast.AST):
                stack.append(value)
            elif isinstance(value, list):
                stack.extend(child for child in value if isinstance(child, ast.AST))
    return False


def _python_call(expr: ast.AST, builtins: set[str]) -> tuple[str, list[ast.expr]]:
    if (
        isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
        and expr.func.id in builtins and not expr.keywords
        and not any(isinstance(arg, ast.Starred) for arg in expr.args)
    ):
        return expr.func.id, expr.args
    return "", []


def _python_nonnegative(expr: ast.AST, params: set[str], builtins: set[str]) -> bool:
    if isinstance(expr, ast.Constant):
        return type(expr.value) is int and expr.value >= 0
    if isinstance(expr, ast.BinOp) and isinstance(expr.left, ast.Name) and expr.left.id in params:
        if isinstance(expr.op, ast.Mult):
            return isinstance(expr.right, ast.Name) and expr.right.id == expr.left.id
        if isinstance(expr.op, ast.Pow):
            return isinstance(expr.right, ast.Constant) and type(expr.right.value) is int and expr.right.value == 2
    name, args = _python_call(expr, builtins)
    if len(args) != 1:
        return False
    arg = args[0]
    if name == "len":
        return True
    return name == "abs" and (
        (isinstance(arg, ast.Name) and arg.id in params)
        or _literal(ast.unparse(arg)) is not None
        or _python_nonnegative(arg, params, builtins)
    )


def _python_plain_tests(block: _Block, integer_params: set[str], boolean_params: set[str]) -> bool:
    plain_names = integer_params | boolean_params | {"True", "False"}
    for stmt in block:
        if isinstance(stmt, _Return):
            continue
        test = stmt.test
        if test not in plain_names:
            compare = _COMPARISON.fullmatch(test)
            if compare is None or compare[1] not in integer_params:
                return False
            if compare[3] not in integer_params and _literal(compare[3]) is None:
                return False
        if not _python_plain_tests(stmt.yes, integer_params, boolean_params):
            return False
        if not _python_plain_tests(stmt.no, integer_params, boolean_params):
            return False
    return True


def infer_python_postcondition(
    function_node: ast.FunctionDef | ast.AsyncFunctionDef,
    return_type: str,
    *,
    parameter_names: set[str],
    shadowed_names: set[str] | None = None,
) -> str | None:
    if return_type not in {"i64", "u64"} or function_node.decorator_list:
        return None
    body = function_node.body[1:] if ast.get_docstring(function_node) is not None else function_node.body
    # A generator returns a stream, and assignment expressions in guards can
    # invalidate a relation to the entry parameter values.
    if any(isinstance(node, (ast.Yield, ast.YieldFrom, ast.NamedExpr)) for stmt in body for node in ast.walk(stmt)):
        return None
    args = function_node.args
    names = {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    names.update(arg.arg for arg in (args.vararg, args.kwarg) if arg is not None)
    if "result" in names:
        return None
    shadowed = python_shadowed_names(function_node) if shadowed_names is None else shadowed_names
    builtins = set(PYTHON_RETURN_BUILTINS) - shadowed - names
    integer_params = {
        arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        if arg.arg in parameter_names and isinstance(arg.annotation, ast.Name) and arg.annotation.id == "int"
        and "int" not in shadowed and arg.arg not in {"self", "cls", "this", "result"}
        and re.fullmatch(_IDENT, arg.arg)
    }
    block = _python_block(body)
    values = _return_values(block)
    if block is None or not values:
        return None
    clause = _literal_range(values) or _guarded(block, integer_params, signed_abs=True)
    if clause:
        return clause
    if len(body) == 1 and isinstance(body[0], ast.Return) and body[0].value is not None:
        name, operands = _python_call(body[0].value, builtins)
        if all(isinstance(arg, ast.Name) and arg.id in integer_params for arg in operands):
            if name in {"min", "max"} and len(operands) == 2:
                return _extremum(ast.unparse(operands[0]), ast.unparse(operands[1]), "<=" if name == "min" else ">=")
            if name == "abs" and len(operands) == 1:
                param = ast.unparse(operands[0])
                return f"{_NONNEGATIVE} && (result == {param} || result == -{param})"
    boolean_params = {
        arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        if arg.arg in parameter_names and isinstance(arg.annotation, ast.Name)
        and arg.annotation.id == "bool" and "bool" not in shadowed
    }
    if _python_plain_tests(block, integer_params, boolean_params) and all(
        _python_nonnegative(ast.parse(value, mode="eval").body, integer_params, builtins)
        for value in values
    ):
        return _NONNEGATIVE
    return None


_FOREIGN_WRAPPERS = {
    "go": ("package p\nfunc f() ", ""),
    "rust": ("fn f() ", ""),
    "typescript": ("function f() ", ""),
    "solidity": ("contract C { function f() ", "}"),
}
_BLOCK_TYPES = {"block", "statement_block", "function_body", "block_statement", "statement_list"}
_RETURN_TYPES = {"return_statement", "return_expression"}
_IF_TYPES = {"if_statement", "if_expression"}


def _children(node):
    return [child for child in node.named_children if child.type not in {"comment", "line_comment", "block_comment"}]


def _unwrap(node, kinds: set[str]):
    while node.type in kinds and len(children := _children(node)) == 1:
        node = children[0]
    return node


def _text(node) -> str:
    return node.text.decode("utf-8").strip()


def _foreign_block(node, language: str, *, tail: bool = True) -> _Block | None:
    node = _unwrap(node, {"statement", "else_clause"})
    children = _children(node) if node.type in _BLOCK_TYPES else [node]
    if len(children) == 1 and children[0].type == "statement_list":
        children = _children(children[0])
    statements: list[_Return | _Branch] = []
    for index, child in enumerate(children):
        child = _unwrap(child, {"statement"})
        is_tail = tail and index == len(children) - 1
        semicolon = child.type == "expression_statement" and any(c.type == ";" for c in child.children)
        child = _unwrap(child, {"expression_statement"})
        if child.type in _RETURN_TYPES:
            operands = _children(child)
            if len(operands) != 1:
                return None
            value = _unwrap(operands[0], {"expression_list", "expression", "parenthesized_expression"})
            statements.append(_Return(_text(value)))
        elif child.type in _IF_TYPES:
            test = child.child_by_field_name("condition")
            if test is None or child.child_by_field_name("initializer") is not None:
                return None
            test = _unwrap(test, {"expression", "parenthesized_expression"})
            test_text = _text(test)
            # Restrict guards to expressions that cannot mutate, jump or
            # return from the function while evaluating a purported test.
            if not (re.fullmatch(_IDENT, test_text) or _COMPARISON.fullmatch(test_text)):
                return None
            if language == "solidity":
                branches = child.children_by_field_name("body")
            else:
                branches = [
                    branch for field in ("consequence", "alternative")
                    if (branch := child.child_by_field_name(field)) is not None
                ]
            if not 1 <= len(branches) <= 2:
                return None
            expression_tail = is_tail and not semicolon and len(branches) == 2
            yes = _foreign_block(branches[0], language, tail=expression_tail)
            no = _foreign_block(branches[1], language, tail=expression_tail) if len(branches) == 2 else ()
            if yes is None or no is None:
                return None
            statements.append(_Branch(test_text, yes, no))
        elif language == "rust" and is_tail and not semicolon:
            statements.append(_Return(_text(_unwrap(child, {"parenthesized_expression"}))))
        else:
            return None
    return tuple(statements)


_GO_INT = r"(?:u?int(?:8|16|32|64)?|uintptr|byte|rune)"
_RUST_INT = r"(?:[iu](?:8|16|32|64|128|size))"
_SOLIDITY_INT = r"(?:u?int(?:[0-9]{1,3})?)"
_INTEGER_TYPE = {"go": _GO_INT, "rust": _RUST_INT, "solidity": _SOLIDITY_INT, "typescript": "number"}
_UNSIGNED_TYPE = {"go": r"(?:uint(?:8|16|32|64)?|uintptr|byte)", "rust": r"u(?:8|16|32|64|128|size)", "solidity": r"uint(?:[0-9]{1,3})?"}


def foreign_shadowed_primitives(source: str, language: str) -> set[str]:
    tree, _ = tree_sitter_extract.parse(source, language)
    if tree is None:
        return set()
    names: set[str] = set()
    for node in tree_sitter_extract._syntax_nodes(tree.root_node):
        if node.type in {"type_alias", "type_spec", "type_parameter_declaration", "type_item", "type_parameter", "struct_item", "enum_item", "trait_item"}:
            names.update(_text(child) for child in node.children_by_field_name("name"))
        elif node.type == "use_as_clause" and (alias := node.child_by_field_name("alias")) is not None:
            names.add(_text(alias))
        elif node.type == "use_declaration" and (operand := node.child_by_field_name("argument")) is not None:
            names.update(re.findall(_IDENT, _text(operand)))
            if "*" in _text(operand):
                return set(re.findall(_IDENT, source))
    return names


def plain_solidity_function(attrs: str) -> bool:
    attrs = re.sub(r"\b(?:returns|override)\s*\([^()]*\)", "", attrs)
    return not set(attrs.split()) - {
        "public", "external", "internal", "private", "view", "pure", "payable", "virtual", "override",
    }


def _scalar_return_type(raw: str, language: str) -> str:
    raw = raw.strip()
    if language == "go" and raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1].strip()
        match = re.fullmatch(rf"(?:{_IDENT}\s+)?({_GO_INT})", raw)
        return match[1] if match else ""
    if language == "solidity":
        match = re.fullmatch(rf"({_SOLIDITY_INT})(?:\s+{_IDENT})?", raw)
        return match[1] if match else ""
    return raw


def _foreign_length(
    value: str, language: str, param_types: dict[str, str], *, go_len_unshadowed: bool,
) -> bool:
    if language == "go" and go_len_unshadowed:
        match = re.fullmatch(rf"len\s*\(\s*({_IDENT})\s*\)", value)
        return bool(match and re.match(r"^(?:string$|\*?\[|map\[|(?:<-)?chan\b)", param_types.get(match[1], "")))
    if language == "typescript":
        match = re.fullmatch(rf"({_IDENT})\s*\.\s*length", value)
        return bool(match and param_types.get(match[1]) == "string")
    return False


def parse_foreign_body(body: str, language: str, *, is_expression_body: bool = False):
    parser = tree_sitter_extract._get_parser(language)
    if parser is None:
        return None
    prefix, suffix = _FOREIGN_WRAPPERS[language]
    if is_expression_body:
        prefix, suffix = "const f = () => ", ";"
    else:
        prefix, suffix = prefix + "{\n", "\n}" + suffix
    source = (prefix + body + suffix).encode("utf-8")
    root = parser.parse(source).root_node
    if root.has_error:
        return None
    wrapper = next(tree_sitter_extract._iter_function_nodes(root, language, source), None)
    if wrapper is None:
        return None
    _, body_node, _ = wrapper
    body_end = len(source) - (1 if is_expression_body or language == "solidity" else 0)
    if body_node is None or body_node.end_byte != body_end:
        return None
    return body_node


_ASSIGNMENTS = {
    "assignment_statement", "assignment_expression", "augmented_assignment_expression",
    "compound_assignment_expr", "short_var_declaration", "update_expression",
    "inc_statement", "dec_statement", "var_spec", "const_spec", "let_declaration",
    "variable_declarator", "variable_declaration_statement", "for_in_statement",
}
_NESTED_FUNCTIONS = {
    "function_declaration", "function_expression", "generator_function", "generator_function_declaration",
    "func_literal", "method_definition", "closure_expression", "function_item", "arrow_function",
}


def safe_foreign_exact(body_node, language: str, return_expr: str, param_names: set[str]) -> bool:
    """Reject exact candidates based on only one exit or on mutable inputs."""
    if body_node is None or "result" in param_names:
        return False
    identifiers = set(re.findall(_IDENT, return_expr))
    in_expr = {
        param for param in param_names
        if param in identifiers or f"len_{param}" in identifiers
        or any(name.startswith(f"{param}_") for name in identifiers)
    }
    outer_statements = _children(body_node)
    tail = _unwrap(outer_statements[-1], {"statement", "expression_statement"}) if outer_statements else None
    if language in {"typescript", "solidity"} and body_node.type in _BLOCK_TYPES:
        if tail is None or tail.type not in _RETURN_TYPES:
            return False
    stack = [(body_node, True)]
    while stack:
        node, outer_scope = stack.pop()
        outer_scope = outer_scope and (node is body_node or node.type not in _NESTED_FUNCTIONS)
        if outer_scope and node.type in {"defer_statement", "assembly_statement", "macro_invocation"}:
            # A deferred recovery can bypass the return, and either
            # construct can change the value returned by the function.
            return False
        if outer_scope and language == "rust" and node.type in _RETURN_TYPES and node != tail:
            return False
        if in_expr and node.type in _ASSIGNMENTS:
            target = node.child_by_field_name("left") or node.child_by_field_name("argument")
            if target is None:
                target = node
            if in_expr & set(re.findall(_IDENT, _text(target))):
                return False
        go_operand = node.child_by_field_name("operand") if language == "go" and node.type == "unary_expression" else None
        mutable_reference = (
            go_operand is not None and go_operand.type != "composite_literal" and _text(node).startswith("&")
            or language == "rust" and node.type == "reference_expression"
            and any(child.type == "mutable_specifier" for child in _children(node))
        )
        if mutable_reference and in_expr & set(re.findall(_IDENT, _text(node))):
            return False
        stack.extend((child, outer_scope) for child in _children(node))
    return True


def rust_tail_value(body_node) -> str:
    if body_node is None or not (children := _children(body_node)):
        return ""
    end = children[-1]
    tail = _unwrap(end, {"expression_statement"})
    if tail.type == "return_expression":
        return _text(values[0]) if len(values := _children(tail)) == 1 else ""
    if end.type in {"empty_statement", "let_declaration", "macro_invocation"} or tail.type in {
        "if_expression", "match_expression", "block", "loop_expression", "while_expression", "for_expression",
        "unsafe_block", "async_block", "const_block",
    } or end.type == "expression_statement" and any(child.type == ";" for child in end.children):
        return ""
    return _text(tail)


def foreign_return_type_shadowed(raw_return_type: str, language: str, names: set[str]) -> bool:
    return _scalar_return_type(raw_return_type, language) in names


def infer_foreign_postcondition(
    body_node,
    language: str,
    return_type: str,
    param_names: set[str],
    local_names: set[str],
    param_types: dict[str, str],
    *,
    raw_return_type: str,
    is_expression_body: bool = False,
    go_len_unshadowed: bool = False,
    shadowed_types: set[str] | None = None,
) -> str | None:
    if return_type not in {"i64", "u64"} or body_node is None or "result" in param_names:
        return None
    raw = _scalar_return_type(raw_return_type, language)
    if not re.fullmatch(_INTEGER_TYPE[language], raw) or (shadowed_types and raw in shadowed_types):
        return None
    if language == "solidity" and any(
        node.type == "assembly_statement" for node in tree_sitter_extract._syntax_nodes(body_node)
    ):
        return None
    block = (_Return(_text(body_node)),) if is_expression_body else _foreign_block(body_node, language)
    values = _return_values(block)
    if block is not None and values:
        clause = _literal_range(values)
        if clause and contract_integer_literals_fit(clause, javascript=language == "typescript"):
            return clause
        # JavaScript numbers can be NaN; comparison branches do not imply
        # either order relation without a separate integer-domain proof.
        if language != "typescript":
            integer_params = {
                name for name in param_names - local_names - {"result"}
                if param_types.get(name) == raw
            }
            # Go signed negation wraps at the minimum value; Rust may wrap
            # too, depending on the overflow profile. Solidity before 0.8
            # also wraps, so a version-neutral branch cannot infer this.
            clause = _guarded(block, integer_params, signed_abs=False)
            if clause:
                return clause
        if len(values) == 1 and _foreign_length(values[0], language, param_types, go_len_unshadowed=go_len_unshadowed):
            return _NONNEGATIVE
    if re.fullmatch(_UNSIGNED_TYPE.get(language, r"(?!)"), raw):
        return _NONNEGATIVE
    return None

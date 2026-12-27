"""Function-local dataflow / path-sensitive facts (Layer B stage 3).

This module is the third input to the foreign-code safety heuristics, next to
:func:`agent.tree_sitter_extract.analyze_expression` (syntactic facts about a
single expression) and :mod:`agent.semantic_safety` (type predicates and the
declared-constant model). It walks the statement tree produced by
:func:`agent.tree_sitter_extract.extract_statements` and computes, for every
``return`` statement, the set of facts that *must* hold on every path reaching
it:

* constant folding of ``const`` declarations and arithmetic initialisers
  (:func:`evaluate_constant_expression`, :func:`fold_constants`);
* guard propagation from ``if`` / early ``return`` / loop conditions /
  ``switch`` cases (``x != 0``, ``x != nil``, ``0 <= i < len(xs)``, ...);
* reaching definitions for divisors and indices (``n := len(xs) - 1``,
  ``i := x % len(xs)``, ``x := 3``);
* local aliases of slices / pointers (``ys := xs`` or ``ys := make([]T, len(xs))``
  share their length with ``xs``; ``p := &v`` is non-nil).

Facts are "must" facts: branches are merged by intersection and every
assignment kills the facts mentioning the assigned name, so a missing fact only
ever makes the consumer *more* conservative (a false positive), never less.
Everything here is deterministic, needs no LLM and no external compiler, and
returns ``None`` whenever tree-sitter cannot parse the body so callers keep
their regex fallbacks.

The same walk also derives the resource / initialisation facts behind the
new bug categories (nil-map assignment, lock held at return / double lock,
resource opened but never released, use of uninitialised nil-able values,
and guard-state call ordering: use after ``Close``, sends on / re-close of a
closed channel, ``close`` of a nil channel, ``Unlock`` of an unlocked mutex,
and contract-referenced outputs — named results / ``*T`` params named by a
doc-comment ``ensures`` — that a ``return`` path leaves unassigned).
Unlike the safety facts these are
*may*-path findings: a single path on which the map is still nil / the lock
is still held / the handle is still open at the exit is reported, because a
handle that is definitely held on that path is a bug on that path. Merges
therefore *union* the held sets (a resource released on only one branch of an
``if`` is still reported after the join), and ``break`` exits carry their held
sets out of the loop. Nested blocks are lexical scopes: value facts about
names declared inside a block are restored to the enclosing scope's facts on
exit, while held resources survive the block.

Forward ``goto`` is analysed: a ``goto L`` records the current environment
against the label and leaves the path dead, so the surviving paths continue
uninterrupted and the recorded environments merge in when the labelled
statement is reached. Backward jumps are analysed in a single walk: at the
label, facts for names assigned between it and the last backward jump are
havoced; overlapping same-list regions are extended to a fixpoint, and a
backward-target label the walk skips leaves the function unanalysed
(``None``). Held resource sets are not joined from back edges, so this can miss
resource findings but cannot add false ones. A ``goto`` with an undeclared
label or a target outside its own statement list's ancestors stays unanalysed
(``None``).
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from fractions import Fraction

from agent import control_flow, tree_sitter_extract

_MAX_I64 = 9_223_372_036_854_775_807
_MIN_I64 = -9_223_372_036_854_775_808

_NUMERIC_CASTS = {
    "int", "int8", "int16", "int32", "int64",
    "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
    "float32", "float64", "byte", "rune",
}

_GO_INT_TYPES = _NUMERIC_CASTS - {"float32", "float64"}
GO_UNSIGNED_TYPES = frozenset(
    {"uint", "uint8", "uint16", "uint32", "uint64", "uintptr", "byte"}
)
_GO_INTEGER_TYPE_ALIASES = {"byte": "uint8", "rune": "int32"}
_GO_INTEGER_TYPE_BITS = {
    "int": 64,
    "int8": 8,
    "int16": 16,
    "int32": 32,
    "int64": 64,
    "uint": 64,
    "uint8": 8,
    "uint16": 16,
    "uint32": 32,
    "uint64": 64,
    "uintptr": 64,
}
_GO_SIGNED_INTEGER_TYPES = frozenset(
    {"int", "int8", "int16", "int32", "int64"}
)

_LOCK_METHODS = {"Lock", "RLock"}
# Calls whose integer result is documented to be non-negative.
_NONNIL_ERROR_CALLS = re.compile(r"^(?:errors\.New|fmt\.Errorf)\(")
_NONNEG_CALLS = re.compile(
    r"^(?:len|cap|copy|sort\.Search\w*|sortSearch|bits\.(?:Len|OnesCount|TrailingZeros|LeadingZeros)\w*|"
    r"strings\.Count|bytes\.Count|utf8\.RuneCount\w*)\("
)
# Calls that read from / write to a handle without taking ownership of it.
_BORROWING_CALLS = re.compile(
    r"\b(?:io\.(?:ReadAll|Copy|CopyN|ReadFull|ReadAtLeast|WriteString)|"
    r"fmt\.F(?:print|printf|println|scan|scanf|scanln)|"
    r"bufio\.New(?:Scanner|Reader|Writer|ReaderSize|WriterSize)|"
    r"json\.New(?:Decoder|Encoder)|csv\.New(?:Reader|Writer)|"
    r"ioutil\.ReadAll)\s*\("
)
# ``var``-declared names whose zero value is nil and whose improper use is a
# guaranteed panic: dereference / field / index on a nil pointer, indexing a
# nil slice, calling a nil ``func`` value, or a method call / type assertion
# on a nil interface. They ride in ``_Env.held`` like the other resource
# entries; assignment, ``!= nil`` guards and aliasing adjust them.
_UNINIT_HELD_KINDS = frozenset(
    {"uninit_ptr", "uninit_slice", "uninit_func", "uninit_iface", "uninit_mutex"}
)
# Held entries cleared by a proven-``nonnil`` guard or propagated to aliases.
# ``uninit_chan`` is nil-able (a ``chan`` var stays nil until ``make``) but is
# never reported by the uninitialised-use patterns — nil-channel sends block
# rather than panic, and nil channels are an idiom for disabling ``select``
# cases. Only ``close(ch)`` on it is a guaranteed panic.
_NILABLE_HELD = _UNINIT_HELD_KINDS | {"nilmap", "uninit_chan"}
# ``x.M(...)`` on a handle already ``Close()``-d on this path is a guaranteed
# failure for the common ``io.Closer`` types (``*os.File`` returns
# ``os.ErrClosed`` / ``ErrInvalid``, ``net.Conn`` errors, ...). Methods that
# stay meaningful post-close (``Name``, ``LocalAddr``, ...) are excluded.
_CLOSED_FILE_METHODS = frozenset(
    {
        "Read", "ReadAt", "ReadFrom", "Readdir", "Readdirnames",
        "Write", "WriteAt", "WriteString", "WriteTo",
        "Seek", "Stat", "Sync", "Truncate", "Chmod", "Chown", "Fd", "Close",
        "SetDeadline", "SetReadDeadline", "SetWriteDeadline",
    }
)
# Values that create a provably-unlocked mutex (``mutex_unlocked`` held kind).
_MUTEX_VALUE = re.compile(r"^&?sync\.(?:RW)?Mutex\s*\{\s*\}$|^new\(sync\.(?:RW)?Mutex\)$")
_MUTEX_TYPES = frozenset({"sync.Mutex", "sync.RWMutex"})
# Held kinds that transfer to an alias (``x2 := x``): nil-able zero values,
# terminal close states, and provably-unlocked mutexes. ``("lock", …)`` and
# ``("file", …)`` deliberately do not — a copied locked mutex is a *locked
# copy* (its ``Unlock`` is legal) and an aliased open handle is tracked via
# the ``("file", …)`` owner entry already.
_ALIAS_PROPAGATED_HELD = _NILABLE_HELD | {"closed_file", "closed_chan", "mutex_unlocked"}
# Keywords that may appear immediately before ``*p`` in an expression. A
# preceding identifier / ``)`` / ``]`` means the ``*`` is multiplication.
_DEREF_PREFIX_KEYWORDS = frozenset(
    {"return", "case", "if", "for", "switch", "go", "defer", "range", "var", "const", "else"}
)


def _nilable_kind(type_text: str) -> str | None:
    """Held kind for a ``var``-declared nil-able ``type_text``, or ``None``.

    ``chan`` yields ``uninit_chan``: sends/receives on a nil channel block
    rather than panic and nil channels disable ``select`` cases, so only
    ``close(ch)`` is ever flagged for it."""
    if type_text.startswith("map["):
        return "nilmap"
    if type_text in {"*sync.Mutex", "*sync.RWMutex"}:
        # ``sync.Mutex`` methods dereference the receiver — a nil *Mutex has
        # no nil-safe method call, so ``mu.Unlock()`` panics too.
        return "uninit_mutex"
    if type_text.startswith("*"):
        return "uninit_ptr"
    if type_text.startswith("[]"):
        return "uninit_slice"
    if type_text.startswith("func"):
        return "uninit_func"
    if type_text.startswith("chan") or type_text.startswith("<-chan"):
        return "uninit_chan"
    if type_text in {"error", "any"} or type_text.startswith("interface"):
        return "uninit_iface"
    return None


_OPEN_CALLS = re.compile(
    r"^(?:os\.(?:Open|OpenFile|Create|CreateTemp)|net\.(?:Dial|DialTimeout|Listen)|"
    r"os\.Pipe)\s*\("
)


# ---------------------------------------------------------------------------
# Constant folding
# ---------------------------------------------------------------------------


def evaluate_constant_expression(
    expr: str, values: dict[str, Fraction]
) -> Fraction | None:
    """Safely evaluate a constant arithmetic expression.

    Supports Go operator precedence for ``+``, ``-``, ``*``, ``/``, ``%``,
    ``<<``, ``>>``, ``|``, ``&``, ``^`` and ``&^``, parentheses, numeric
    and rune literals, numeric casts and references to already-known
    constants.  Unlike Python, Go orders bitwise ``&`` with the
    multiplicative operators and bitwise ``|``/``^`` with the additive
    operators, so this deliberately does not delegate parsing to ``ast``.
    The result is a ``Fraction`` so floating-point intermediates stay exact
    until a final integer conversion is requested.
    """
    expr = expr.strip()
    if not expr:
        return None

    tokens: list[str] = []
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "()":
            tokens.append(ch)
            i += 1
            continue
        matched = False
        for operator in ("<<", ">>", "&^"):
            if expr.startswith(operator, i):
                tokens.append(operator)
                i += len(operator)
                matched = True
                break
        if matched:
            continue
        if ch in "+-*/%&|^,":
            tokens.append(ch)
            i += 1
            continue
        if ch in "\"'`":
            quote = ch
            j = i + 1
            if quote == "`":
                close = expr.find("`", j)
                j = len(expr) if close == -1 else close + 1
            else:
                while j < len(expr):
                    if expr[j] == "\\":
                        j += 2
                        continue
                    if expr[j] == quote:
                        j += 1
                        break
                    j += 1
            tokens.append(expr[i:j])
            i = j
            continue
        if ch.isdigit() or (ch == "." and i + 1 < len(expr) and expr[i + 1].isdigit()):
            number = re.match(
                r"(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|"
                r"\d[\d_]*(?:\.[\d_]*)?(?:[eE][+-]?\d[\d_]*)?|"
                r"\.\d[\d_]*(?:[eE][+-]?\d[\d_]*)?)",
                expr[i:],
            )
            if not number:
                return None
            tokens.append(number.group(0))
            i += len(number.group(0))
            continue
        if ch.isalpha() or ch == "_":
            name = re.match(r"\w+(?:\.\w+)*", expr[i:])
            if not name:
                return None
            tokens.append(name.group(0))
            i += len(name.group(0))
            continue
        return None

    class _Unknown(Exception):
        pass

    position = 0

    def peek() -> str | None:
        return tokens[position] if position < len(tokens) else None

    def take(expected: str | None = None) -> str:
        nonlocal position
        if position >= len(tokens):
            raise _Unknown
        token = tokens[position]
        if expected is not None and token != expected:
            raise _Unknown
        position += 1
        return token

    def literal_value(token: str) -> Fraction:
        if token.startswith(("\"", "`")):
            raise _Unknown
        if token.startswith("'"):
            rune_value = _go_rune_value(token)
            if rune_value is None:
                raise _Unknown
            return Fraction(rune_value)
        integer = _parse_int(token)
        if integer is not None:
            return Fraction(integer)
        try:
            return Fraction(token.replace("_", ""))
        except (ValueError, ZeroDivisionError):
            raise _Unknown from None

    def integer_pair(left: Fraction, right: Fraction) -> tuple[int, int]:
        if left.denominator != 1 or right.denominator != 1:
            raise _Unknown
        return int(left), int(right)

    def apply(operator: str, left: Fraction, right: Fraction) -> Fraction:
        if operator == "+":
            return left + right
        if operator == "-":
            return left - right
        if operator == "*":
            return left * right
        if operator == "/":
            if right == 0:
                raise _Unknown
            if left.denominator == 1 and right.denominator == 1:
                # Go integer division truncates toward zero.
                return Fraction(int(left / right))
            return left / right
        if operator == "%":
            left_int, right_int = integer_pair(left, right)
            if right_int == 0:
                raise _Unknown
            quotient = int(left / right)
            return Fraction(left_int - right_int * quotient)
        left_int, right_int = integer_pair(left, right)
        if operator == "<<":
            if right_int < 0 or right_int > 128:
                raise _Unknown
            return Fraction(left_int << right_int)
        if operator == ">>":
            if right_int < 0 or right_int > 128:
                raise _Unknown
            return Fraction(left_int >> right_int)
        if operator == "&":
            return Fraction(left_int & right_int)
        if operator == "&^":
            return Fraction(left_int & ~right_int)
        if operator == "|":
            return Fraction(left_int | right_int)
        if operator == "^":
            return Fraction(left_int ^ right_int)
        raise _Unknown

    def parse_primary() -> Fraction:
        token = take()
        if token == "(":
            value = parse_expression(1)
            take(")")
            return value
        if re.fullmatch(r"\w+(?:\.\w+)*", token) and (
            token[0].isalpha() or token[0] == "_"
        ):
            if peek() == "(":
                take("(")
                argument = parse_expression(1)
                if peek() == ",":
                    take(",")
                take(")")
                if token not in _NUMERIC_CASTS:
                    raise _Unknown
                return argument
            if token not in values:
                raise _Unknown
            return values[token]
        return literal_value(token)

    def parse_unary() -> Fraction:
        token = peek()
        if token in {"+", "-", "^"}:
            take()
            operand = parse_unary()
            if token == "+":
                return operand
            if token == "-":
                return -operand
            if operand.denominator != 1:
                raise _Unknown
            return Fraction(~int(operand))
        return parse_primary()

    precedence = {
        "*": 5, "/": 5, "%": 5, "<<": 5, ">>": 5, "&": 5, "&^": 5,
        "+": 4, "-": 4, "|": 4, "^": 4,
    }

    def parse_expression(min_precedence: int) -> Fraction:
        left = parse_unary()
        while True:
            operator = peek()
            if operator not in precedence or precedence[operator] < min_precedence:
                return left
            take()
            right = parse_expression(precedence[operator] + 1)
            left = apply(operator, left, right)

    try:
        result = parse_expression(1)
        if position != len(tokens):
            return None
        return result
    except (_Unknown, IndexError, OverflowError, RecursionError):
        return None


def fold_constants(
    declarations: list[tuple[str, str]], base: dict[str, int] | None = None
) -> dict[str, int]:
    """Resolve ``(name, initializer)`` pairs to integer values, iterating to a fixpoint.

    ``base`` supplies constants that are already known (e.g. package-level
    declarations). Initialisers that reference other declared constants are
    resolved in dependency order regardless of their textual order. Values
    outside the ``int64`` range and non-integral results are skipped so the
    caller keeps treating those names as unknown (conservative).
    """
    values: dict[str, Fraction] = {
        name: Fraction(value) for name, value in (base or {}).items()
    }
    resolved: dict[str, int] = dict(base or {})
    pending = [(name, init) for name, init in declarations if init.strip()]
    changed = True
    while changed and pending:
        changed = False
        remaining: list[tuple[str, str]] = []
        for name, init in pending:
            evaluated = evaluate_constant_expression(init, values)
            if evaluated is not None and evaluated.denominator == 1:
                int_value = int(evaluated)
                if _MIN_I64 <= int_value <= _MAX_I64:
                    values[name] = evaluated
                    resolved[name] = int_value
                    changed = True
                    continue
            remaining.append((name, init))
        pending = remaining
    return resolved


# ---------------------------------------------------------------------------
# Fact environment
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _root_name(target: str) -> str:
    """Root variable of an assignment target: ``*out`` / ``(*out).f`` /
    ``m[k]`` all yield their base name (``out`` / ``out`` / ``m``)."""
    root = target.split("[")[0].split(".")[0]
    return root.strip("()").lstrip("*").strip("()")


def _parse_int(text: str) -> int | None:
    text = _norm(text).replace("_", "")
    if not text:
        return None
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    try:
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", text):
            value = int(text, 16)
        elif re.fullmatch(r"0[bB][01]+", text):
            value = int(text, 2)
        elif re.fullmatch(r"0[oO][0-7]+", text):
            value = int(text[2:], 8)
        elif re.fullmatch(r"0[0-7]+", text):
            value = int(text, 8)
        elif re.fullmatch(r"\d+", text):
            value = int(text)
        else:
            return None
    except ValueError:
        return None
    return -value if negative else value


_IDENT = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_LEN_EXPR = re.compile(rf"^len\(({_IDENT})\)$")
_LEN_ARITH = re.compile(rf"^len\(({_IDENT})\)([+-])(\w+)$")
_LEN_DIV = re.compile(rf"^len\(({_IDENT})\)(?:/|>>)(\w+)$")
_PAREN_LEN_ARITH = re.compile(rf"^\(len\(({_IDENT})\)([+-])(\w+)\)(?:/|>>)(\w+)$")
_MOD_LEN = re.compile(rf"^({_IDENT})%(?:{'|'.join(sorted(_GO_INT_TYPES))})?\(?len\(({_IDENT})\)\)?$")
_MOD_CONST = re.compile(rf"^({_IDENT})%(\w+)$")
_BIT_AND = re.compile(rf"^({_IDENT})&(\w+)$")
_SIMPLE_ARITH = re.compile(rf"^({_IDENT})([+\-*/])(\w+)$")
_MAKE_LEN = re.compile(rf"^make\(\[\][^,]+,\s*len\(({_IDENT})\)(?:,[^)]*)?\)$")
_MAKE_SIZE = re.compile(r"^make\(\[\][^,]+,\s*(\w+)(?:,[^)]*)?\)$")
_MAKE_GROW = re.compile(rf"^make\(\[\][^,]+,\s*({_IDENT})\+(\w+)(?:,[^)]*)?\)$")
_COMPOSITE = re.compile(r"^(?:&?\[\][^{]+|&?map\[[^\]]+\][^{]+|&?[A-Za-z_][\w.]*)\{")
_SLICE_EXPR = re.compile(rf"^{_IDENT}\[[^\]]*:[^\]]*\]$")
def _go_rune_value(literal: str) -> int | None:
    """Decode a Go rune literal, or ``None`` when its value is unsupported."""
    if len(literal) < 2 or not literal.startswith("'") or not literal.endswith("'"):
        return None
    body = literal[1:-1]
    if not body:
        return None
    if not body.startswith("\\"):
        return ord(body) if len(body) == 1 else None
    escapes = {
        "a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11,
        "\\": 92, "'": 39, '"': 34,
    }
    if len(body) == 2 and body[1] in escapes:
        return escapes[body[1]]
    try:
        if re.fullmatch(r"\\x[0-9a-fA-F]{2}", body):
            return int(body[2:], 16)
        if re.fullmatch(r"\\u[0-9a-fA-F]{4}", body):
            return int(body[2:], 16)
        if re.fullmatch(r"\\U[0-9a-fA-F]{8}", body):
            return int(body[2:], 16)
        if re.fullmatch(r"\\[0-7]{3}", body):
            return int(body[1:], 8)
    except ValueError:
        return None
    return None


def _strip_go_literals(text: str) -> str:
    """Remove Go literals and comments in one lexical pass.

    Whichever token opens first wins — a ``"`` inside a backtick raw
    string is raw text, not the start of a quoted literal, and a quote in
    a comment is prose rather than a rune literal. Comments are replaced
    by whitespace so neighboring identifiers cannot accidentally join.
    """
    out: list[str] = []
    i = 0
    end = len(text)
    while i < end:
        ch = text[i]
        if text.startswith("//", i):
            close = text.find("\n", i + 2)
            if close == -1:
                i = end
            else:
                out.append("\n")
                i = close + 1
        elif text.startswith("/*", i):
            close = text.find("*/", i + 2)
            out.append(" ")
            i = end if close == -1 else close + 2
        elif ch == "`":
            close = text.find("`", i + 1)
            i = end if close == -1 else close + 1
        elif ch in "\"'":
            j = i + 1
            while j < end:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == ch:
                    break
                j += 1
            close = j + 1 if j < end else end
            if ch == "'":
                rune_value = _go_rune_value(text[i:close])
                # A rune is an integer constant. Keep unknown forms opaque
                # rather than deleting them into a changed arithmetic value.
                out.append(
                    str(rune_value)
                    if rune_value is not None
                    else "_mumei_unknown_rune"
                )
            i = close
        else:
            out.append(ch)
            i += 1
    return "".join(out)
_SLICE_LITERAL = re.compile(r"^\[\][^{]+\{(.*)\}$", re.DOTALL)
_CAST = re.compile(rf"^(?:{'|'.join(sorted(_GO_INT_TYPES))})\((.+)\)$")
_GO_INT_CAST = re.compile(rf"\b(?:{'|'.join(sorted(_GO_INT_TYPES))}|uintptr|byte|rune)\(")


def _strip_int_casts(text: str) -> str:
    """Replace every ``T(expr)`` integer-cast subterm with ``(expr)``."""
    out: list[str] = []
    i = 0
    while i < len(text):
        match = _GO_INT_CAST.match(text, i)
        if not match:
            out.append(text[i])
            i += 1
            continue
        depth = 1
        j = match.end()
        while j < len(text) and depth:
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
            j += 1
        out.append("(" + _strip_int_casts(text[match.end() : j - 1]) + ")")
        i = j
    return "".join(out)


@dataclass
class _Env:
    nonzero: set[str] = field(default_factory=set)
    nonneg: set[str] = field(default_factory=set)
    nonnil: set[str] = field(default_factory=set)
    # (index, container): 0 <= index < len(container) is *not* implied; only
    # ``index < len(container)``. Non-negativity is tracked separately.
    lt_len: set[tuple[str, str]] = field(default_factory=set)
    # container -> minimum known length (>= 1).
    len_ge: dict[str, int] = field(default_factory=dict)
    consts: dict[str, int] = field(default_factory=dict)
    # name -> (container, delta): name == len(container) + delta.
    len_values: dict[str, tuple[str, int]] = field(default_factory=dict)
    # alias -> root container whose length it shares.
    aliases: dict[str, str] = field(default_factory=dict)
    # Resources that are definitely held/uninitialised on the current path.
    # Entries: ("lock", name), ("file", name, err_name), ("nilmap", name).
    held: set[tuple[str, ...]] = field(default_factory=set)
    # Names known to be slices / arrays / strings (``range`` yields 0-based
    # indices for these, but map *keys* for maps).
    slices: set[str] = field(default_factory=set)
    # name -> held kind for ``var``-declared nil-able names. Unlike the held
    # entry itself this is a *type* fact: it survives ``p = &x`` so that a
    # later ``p = nil`` can re-mark the name uninitialised.
    nilable: dict[str, str] = field(default_factory=dict)
    # Names definitely assigned on the current path (a *must* fact —
    # intersected at merges). Used to check that contract-referenced results
    # / output params are established before a ``return``.
    defined: set[str] = field(default_factory=set)

    def copy(self) -> "_Env":
        return _Env(
            nonzero=set(self.nonzero),
            nonneg=set(self.nonneg),
            nonnil=set(self.nonnil),
            lt_len=set(self.lt_len),
            len_ge=dict(self.len_ge),
            consts=dict(self.consts),
            len_values=dict(self.len_values),
            aliases=dict(self.aliases),
            held=set(self.held),
            slices=set(self.slices),
            nilable=dict(self.nilable),
            defined=set(self.defined),
        )

    def merge(self, other: "_Env") -> "_Env":
        return _Env(
            nonzero=self.nonzero & other.nonzero,
            nonneg=self.nonneg & other.nonneg,
            nonnil=self.nonnil & other.nonnil,
            lt_len=self.lt_len & other.lt_len,
            len_ge={
                k: min(v, other.len_ge[k]) for k, v in self.len_ge.items() if k in other.len_ge
            },
            consts={k: v for k, v in self.consts.items() if other.consts.get(k) == v},
            len_values={
                k: v for k, v in self.len_values.items() if other.len_values.get(k) == v
            },
            aliases={k: v for k, v in self.aliases.items() if other.aliases.get(k) == v},
            # Resource state is a *may* fact: still held on either incoming path.
            held=self.held | other.held,
            slices=self.slices & other.slices,
            nilable={
                k: v for k, v in self.nilable.items() if other.nilable.get(k) == v
            },
            defined=self.defined & other.defined,
        )

    def kill(self, name: str) -> None:
        """Forget every fact that mentions ``name`` (whole-word match)."""
        name = _norm(name)
        if not name:
            return
        pattern = re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])")

        def mentions(text: str) -> bool:
            return bool(pattern.search(text)) or text == name or text.startswith(name + ".")

        # Snapshot before the filters below drop ``name`` from ``nonnil`` —
        # a site variable that was already provably non-nil proves the open
        # failed, so rewriting it discharges the held entry entirely.
        pre_nonnil = self.nonnil
        self.nonzero = {t for t in self.nonzero if not mentions(t)}
        self.nonneg = {t for t in self.nonneg if not mentions(t)}
        self.nonnil = {t for t in self.nonnil if not mentions(t)}
        self.lt_len = {p for p in self.lt_len if not (mentions(p[0]) or mentions(p[1]))}
        self.len_ge = {k: v for k, v in self.len_ge.items() if not mentions(k)}
        self.consts = {k: v for k, v in self.consts.items() if not mentions(k)}
        self.len_values = {
            k: v for k, v in self.len_values.items() if not (mentions(k) or mentions(v[0]))
        }
        self.aliases = {
            k: v for k, v in self.aliases.items() if not (mentions(k) or mentions(v))
        }
        new_held = set()
        for h in self.held:
            if mentions(h[1]):
                continue
            if len(h) == 3 and mentions(h[2]):
                if h[2] in pre_nonnil:
                    # The site variable was provably non-nil before this
                    # write — the open already failed, so there is no
                    # handle to leak: drop the entry, don't blank it.
                    continue
                # A redefined error variable no longer tells us whether
                # the handle is nil, so the entry keeps only the handle.
                h = (h[0], h[1], "")
            new_held.add(h)
        self.held = new_held
        self.slices = {t for t in self.slices if not mentions(t)}

    # -- helpers ---------------------------------------------------------

    def root(self, container: str) -> str:
        seen = set()
        while container in self.aliases and container not in seen:
            seen.add(container)
            container = self.aliases[container]
        return container

    def containers_equal_len(self, container: str) -> set[str]:
        root = self.root(container)
        return {root} | {alias for alias in self.aliases if self.root(alias) == root} | {container}

    def add_lt_len(self, index: str, container: str) -> None:
        for name in self.containers_equal_len(container):
            self.lt_len.add((index, name))

    def is_lt_len(self, index: str, container: str) -> bool:
        return (index, container) in self.lt_len or (index, self.root(container)) in self.lt_len

    def min_len(self, container: str) -> int:
        best = 0
        for name in self.containers_equal_len(container):
            best = max(best, self.len_ge.get(name, 0))
        literal = self.consts.get(f"len({container})")
        if literal is not None:
            best = max(best, literal)
        return best

    def set_len_ge(self, container: str, minimum: int) -> None:
        if minimum < 1:
            return
        for name in self.containers_equal_len(container):
            self.len_ge[name] = max(self.len_ge.get(name, 0), minimum)
            self.nonzero.add(f"len({name})")
            self.nonneg.add(f"len({name})")

    def is_sequence(self, container: str) -> bool:
        return any(name in self.slices for name in self.containers_equal_len(container))

    def set_const(self, name: str, value: int) -> None:
        self.consts[name] = value
        if value != 0:
            self.nonzero.add(name)
        if value >= 0:
            self.nonneg.add(name)

    def value_of(self, text: str, constants: dict[str, int]) -> int | None:
        text = _norm(text)
        literal = _parse_int(text)
        if literal is not None:
            return literal
        if text in self.consts:
            return self.consts[text]
        if text in constants:
            return constants[text]
        merged: dict[str, Fraction] = {k: Fraction(v) for k, v in constants.items()}
        merged.update({k: Fraction(v) for k, v in self.consts.items()})
        evaluated = evaluate_constant_expression(text, merged)
        if evaluated is not None and evaluated.denominator == 1:
            return int(evaluated)
        return None

    def copy_facts(self, source: str, target: str) -> None:
        """Copy the facts known about ``source`` to ``target`` (``target := source``)."""
        if source in self.nonzero:
            self.nonzero.add(target)
        if source in self.nonneg:
            self.nonneg.add(target)
        if source in self.nonnil:
            self.nonnil.add(target)
        for index, container in list(self.lt_len):
            if index == source:
                self.lt_len.add((target, container))
        if source in self.consts:
            self.consts[target] = self.consts[source]
        if source in self.len_values:
            self.len_values[target] = self.len_values[source]
        if source in self.len_ge:
            self.len_ge[target] = self.len_ge[source]
        # ``x := p`` aliases the nil-able zero value and the terminal-state
        # markers, so uninitialised / nil-map / closed / unlocked facts
        # propagate to the alias. ``("lock", …)`` deliberately does not
        # propagate: copying a locked mutex yields a *locked copy* whose
        # ``Unlock`` is legal.
        for held in tuple(self.held):
            if held[0] in _ALIAS_PROPAGATED_HELD and held[1] == source:
                self.held.add((held[0], target))
                if held[0] in _NILABLE_HELD:
                    self.nilable[target] = held[0]


def _copy_name_facts(
    dst: _Env,
    src: _Env,
    name: str,
    changed: frozenset[str] = frozenset(),
) -> None:
    """Copy every fact mentioning ``name`` from ``src`` into ``dst``.

    Used to restore an outer binding that a switch initializer's ``:=``
    shadowed for the switch's duration — the outer name regains exactly
    its pre-switch state (the inner binding cannot have written it).
    Callers are expected to ``kill`` the name on ``dst`` first.

    ``changed`` is the set of names the switch may have written. A fact
    that mentions one of them — ``i < len(s)`` after a case shrunk
    ``s``, an alias whose target was reassigned — no longer describes
    the post-switch state, so it is not restored.
    """
    name = _norm(name)
    if not name:
        return
    pattern = re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])")
    changed_pattern = (
        re.compile(
            r"(?<![\w.])(?:"
            + "|".join(re.escape(c) for c in sorted(changed))
            + r")(?![\w])"
        )
        if changed
        else None
    )

    def mentions(text: str) -> bool:
        return bool(pattern.search(text)) or text == name or text.startswith(name + ".")

    def stable(text: str) -> bool:
        return changed_pattern is None or not changed_pattern.search(text)

    dst.nonzero |= {t for t in src.nonzero if mentions(t) and stable(t)}
    dst.nonneg |= {t for t in src.nonneg if mentions(t) and stable(t)}
    dst.nonnil |= {t for t in src.nonnil if mentions(t) and stable(t)}
    dst.lt_len |= {
        p
        for p in src.lt_len
        if (mentions(p[0]) or mentions(p[1])) and stable(p[0]) and stable(p[1])
    }
    for key, value in src.len_ge.items():
        if mentions(key) and stable(key):
            dst.len_ge[key] = max(dst.len_ge.get(key, 0), value)
    for key, value in src.consts.items():
        if mentions(key) and stable(key):
            dst.consts.setdefault(key, value)
    for key, value in src.len_values.items():
        if (mentions(key) or mentions(value[0])) and stable(key) and stable(value[0]):
            dst.len_values.setdefault(key, value)
    for key, value in src.aliases.items():
        if (mentions(key) or mentions(value)) and stable(key) and stable(value):
            dst.aliases.setdefault(key, value)
    # The site operand (``h[2]``, e.g. the paired ``err`` name) is
    # provenance, not state — writing it does not invalidate the handle.
    dst.held |= {
        h
        for h in src.held
        if (mentions(h[1]) or (len(h) == 3 and mentions(h[2])))
        and stable(h[1])
    }
    dst.slices |= {t for t in src.slices if mentions(t) and stable(t)}
    for key, value in src.nilable.items():
        if mentions(key) and stable(key):
            dst.nilable.setdefault(key, value)
    if name in src.defined:
        dst.defined.add(name)
    else:
        # ``kill`` leaves ``defined`` untouched — a shadowed name with
        # no prior binding is still unassigned after the scope ends.
        dst.defined.discard(name)


# ---------------------------------------------------------------------------
# Condition parsing
# ---------------------------------------------------------------------------

_CMP_OPS = ("==", "!=", "<=", ">=", "<", ">")
_NEGATE_OP = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
_FLIP_OP = {"==": "==", "!=": "!=", "<": ">", ">": "<", "<=": ">=", ">=": "<="}


def _split_top_level(text: str, operator: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and text.startswith(operator, i):
            parts.append(text[start:i])
            i += len(operator)
            start = i
            continue
        i += 1
    parts.append(text[start:])
    return parts


def _strip_parens(text: str) -> str:
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        balanced = True
        for i, ch in enumerate(text):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i != len(text) - 1:
                    balanced = False
                    break
        if not balanced:
            break
        text = text[1:-1].strip()
    return text


def _split_comparison(text: str) -> tuple[str, str, str] | None:
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0:
            for op in _CMP_OPS:
                if text.startswith(op, i):
                    # Avoid matching ``<<`` / ``>>`` / ``<-`` (channel receive).
                    if op in {"<", ">"} and i + 1 < len(text) and text[i + 1] in "<>-=":
                        break
                    if op in {"<", ">"} and i > 0 and text[i - 1] in "<>":
                        break
                    return text[:i].strip(), op, text[i + len(op):].strip()
        i += 1
    return None


class _Facts:
    """Collects facts implied by a boolean condition being true or false."""

    def __init__(
        self,
        env: _Env,
        constants: dict[str, int],
        named_integer_types: dict[str, str] | None = None,
        index_types: dict[str, str] | None = None,
    ):
        self.env = env
        self.constants = constants
        self.named_integer_types = dict(named_integer_types or {})
        self.index_types = dict(index_types or {})

    def _is_integer_conversion(self, name: str) -> bool:
        nontruncating_types = {"int", "int64", "uint", "uint64", "uintptr"}
        return (
            name in nontruncating_types
            or self.named_integer_types.get(name) in nontruncating_types
        )

    def _unwrap_index_conversion(self, text: str) -> str:
        text = _strip_parens(text)
        match = re.fullmatch(r"([A-Za-z_]\w*)\s*\((.*)\)", text)
        if match is None:
            return text
        conversion_type = match.group(1)
        inner_text = _strip_parens(match.group(2))
        if conversion_type in {"int", "uint", "uint64", "uintptr"}:
            inner = self._unwrap_index_conversion(inner_text)
            return inner if re.fullmatch(r"[A-Za-z_]\w*", inner) else text
        inner_name = re.fullmatch(r"[A-Za-z_]\w*", inner_text)
        target_type = self.named_integer_types.get(conversion_type)
        if target_type is None and conversion_type not in _GO_INTEGER_TYPE_ALIASES:
            target_type = conversion_type
        source_type = self.index_types.get(inner_name.group()) if inner_name else None
        source_type = self.named_integer_types.get(
            source_type,
            _GO_INTEGER_TYPE_ALIASES.get(source_type, source_type),
        )
        target_bits = _GO_INTEGER_TYPE_BITS.get(target_type)
        source_bits = _GO_INTEGER_TYPE_BITS.get(source_type)
        target_signed = target_type in _GO_SIGNED_INTEGER_TYPES
        source_signed = source_type in _GO_SIGNED_INTEGER_TYPES
        value_preserving = (
            target_bits is not None
            and source_bits is not None
            and (
                target_bits >= source_bits
                if target_signed and source_signed
                else target_bits > source_bits
                if target_signed
                else target_bits >= source_bits and not source_signed
            )
        )
        if inner_name and value_preserving:
            return inner_name.group()
        return text

    def from_condition(self, text: str, truth: bool) -> _Env:
        """Return a fresh env containing only the facts implied by ``text`` == ``truth``."""
        result = _Env()
        self._collect(text, truth, result)
        return result

    def _collect(self, text: str, truth: bool, out: _Env) -> None:
        text = _strip_parens(text)
        if not text:
            return
        or_parts = _split_top_level(text, "||")
        if len(or_parts) > 1:
            if truth:
                # ``a || b`` true: only facts common to both branches hold.
                envs = [self.from_condition(part, True) for part in or_parts]
                merged = envs[0]
                for env in envs[1:]:
                    merged = merged.merge(env)
                _absorb(out, merged)
            else:
                for part in or_parts:
                    self._collect(part, False, out)
            return
        and_parts = _split_top_level(text, "&&")
        if len(and_parts) > 1:
            if truth:
                for part in and_parts:
                    self._collect(part, True, out)
            else:
                envs = [self.from_condition(part, False) for part in and_parts]
                merged = envs[0]
                for env in envs[1:]:
                    merged = merged.merge(env)
                _absorb(out, merged)
            return
        if text.startswith("!") and not text.startswith("!="):
            self._collect(text[1:], not truth, out)
            return
        comparison = _split_comparison(text)
        if comparison is None:
            return
        left, op, right = comparison
        if not truth:
            op = _NEGATE_OP[op]
        self._comparison(_norm(left), op, _norm(right), out)

    def _comparison(self, left: str, op: str, right: str, out: _Env) -> None:
        left = _norm(left)
        right = _norm(right)
        left_length, left_truncated = self._comparison_length_of(left)
        right_length, right_truncated = self._comparison_length_of(right)
        if (
            op in {"<", "<=", ">", ">="}
            and left_length is not None
            and right_length is None
            and self.env.value_of(right, self.constants) is None
        ):
            left, right, op = right, left, _FLIP_OP[op]
        left_length, left_truncated = self._comparison_length_of(left)
        right_length, right_truncated = self._comparison_length_of(right)
        left_literal = re.fullmatch(r"-?\d+", _strip_parens(left)) is not None
        right_literal = re.fullmatch(r"-?\d+", _strip_parens(right)) is not None
        if right_length is not None:
            converted_unsigned_index = re.fullmatch(
                r"(?:uint|uint64|uintptr)\((\w+)\)", left
            )
            if converted_unsigned_index and op in {"<", "<="}:
                out.nonneg.add(converted_unsigned_index.group(1))
            left = self._unwrap_index_conversion(left)
        left_value = self.env.value_of(left, self.constants)
        right_value = self.env.value_of(right, self.constants)
        if left_truncated and right_value is not None:
            if (
                right_literal
                and self._comparison_implies_nonzero(op, right_value)
                and left_length
            ):
                out.set_len_ge(left_length[0], 1)
            return
        if right_truncated and left_value is not None:
            if (
                left_literal
                and self._comparison_implies_nonzero(_FLIP_OP[op], left_value)
                and right_length
            ):
                out.set_len_ge(right_length[0], 1)
            return
        if left_value is not None and right_value is None:
            # ``0 < hi`` where ``hi`` is ``len(c)`` still bounds the constant
            # left side — record ``lt_len(left, c)`` before flipping to
            # ``hi > 0`` (the flipped form only yields ``nonneg``).
            length, truncated_length = self._comparison_length_of(right)
            if length is not None:
                if truncated_length:
                    return
                container, delta = length
                if op == "<" and delta <= 0:
                    out.add_lt_len(left, container)
                    self._mirror_alias_bounds(out, left, container)
                elif op == "<=" and delta <= -1:
                    out.add_lt_len(left, container)
                    self._mirror_alias_bounds(out, left, container)
            left, right, op, left_value, right_value = right, left, _FLIP_OP[op], right_value, left_value
        if right == "nil":
            if op == "!=":
                out.nonnil.add(left)
            return
        if right_value is not None:
            self._against_constant(left, op, right_value, out)
            return
        # ``x < len(a)`` and friends.
        length, truncated_length = self._comparison_length_of(right)
        if length is not None:
            container, delta = length
            if truncated_length:
                if op == "<" and delta <= 0:
                    out.add_lt_len(left, container)
                    self._mirror_alias_bounds(out, left, container)
                return
            if op == "<" and delta <= 0:
                out.add_lt_len(left, container)
                self._mirror_alias_bounds(out, left, container)
            elif op == "<=" and delta <= -1:
                out.add_lt_len(left, container)
                self._mirror_alias_bounds(out, left, container)
            if op in {">", ">="} and delta >= 0:
                out.nonneg.add(left)
                if op == ">" or delta >= 1:
                    out.nonzero.add(left)
            return
        # Relations between two variables: reuse facts known about the right side.
        if op in {"<", "<="}:
            for index, container in self.env.lt_len:
                if index == right:
                    out.add_lt_len(left, container)
            if right in self.env.len_values:
                container, delta = self.env.len_values[right]
                if (op == "<" and delta <= 0) or (op == "<=" and delta <= -1):
                    out.add_lt_len(left, container)
        if op in {">", ">="}:
            if right in self.env.nonneg:
                out.nonneg.add(left)
                if op == ">":
                    out.nonzero.add(left)
            if right in self.env.nonzero and right in self.env.nonneg and op == ">=":
                out.nonzero.add(left)
            if right in self.env.len_values:
                container, delta = self.env.len_values[right]
                if delta >= 0:
                    out.nonneg.add(left)
                    if op == ">" or delta >= 1:
                        out.nonzero.add(left)
        if op == "!=":
            if self.env.consts.get(right) == 0:
                out.nonzero.add(left)
        if op == "==":
            self.env_copy_relation(left, right, out)

    @staticmethod
    def _comparison_implies_nonzero(op: str, value: int) -> bool:
        return (
            (op == "==" and value != 0)
            or (op == "!=" and value == 0)
            or (op == "<" and value <= 0)
            or (op == "<=" and value < 0)
            or (op == ">" and value >= 0)
            or (op == ">=" and value > 0)
        )

    def env_copy_relation(self, left: str, right: str, out: _Env) -> None:
        for name in (right,):
            if name in self.env.nonzero:
                out.nonzero.add(left)
            if name in self.env.nonneg:
                out.nonneg.add(left)
            if name in self.env.nonnil:
                out.nonnil.add(left)
            for index, container in self.env.lt_len:
                if index == name:
                    out.add_lt_len(left, container)

    def _mirror_alias_bounds(self, out: _Env, index: str, container: str) -> None:
        for name in self.env.containers_equal_len(container):
            out.lt_len.add((index, name))

    def _length_of(self, text: str) -> tuple[str, int] | None:
        """Return ``(container, delta)`` when ``text`` == ``len(container) + delta``."""
        text = _strip_parens(text)
        conversion = re.fullmatch(r"([A-Za-z_]\w*)\s*\((.*)\)", text)
        conversion_type = conversion.group(1) if conversion else None
        converted_inner = _strip_parens(conversion.group(2)) if conversion else None
        converted_underlying = (
            self.named_integer_types.get(
                conversion_type,
                _GO_INTEGER_TYPE_ALIASES.get(conversion_type, conversion_type),
            )
            if conversion_type
            else None
        )
        converted_exact_len = bool(
            converted_inner and _LEN_EXPR.fullmatch(converted_inner)
        )
        converted_signed_len_arithmetic = (
            converted_underlying in {"int", "int64"}
            and converted_inner is not None
            and _LEN_ARITH.fullmatch(converted_inner) is not None
        )
        if (
            conversion
            and self._is_integer_conversion(conversion.group(1))
            and (converted_exact_len or converted_signed_len_arithmetic)
        ):
            return self._length_of(conversion.group(2))
        match = _LEN_EXPR.match(text)
        if match:
            return match.group(1), 0
        match = _LEN_ARITH.match(text)
        if match:
            value = self.env.value_of(match.group(3), self.constants)
            if value is not None:
                return match.group(1), value if match.group(2) == "+" else -value
        if text in self.env.len_values:
            return self.env.len_values[text]
        return None

    def _comparison_length_of(
        self, text: str
    ) -> tuple[tuple[str, int] | None, bool]:
        """Recognize truncating casts of exact lengths for upper bounds only."""
        length = self._length_of(text)
        if length is not None:
            return length, False
        conversion = re.fullmatch(r"([A-Za-z_]\w*)\s*\((.*)\)", _strip_parens(text))
        if conversion is None:
            return None, False
        conversion_type = conversion.group(1)
        builtin_integer_type = conversion_type in _GO_INT_TYPES
        if conversion_type in _GO_INTEGER_TYPE_ALIASES:
            builtin_integer_type = conversion_type in self.named_integer_types
        if not builtin_integer_type and conversion_type not in self.named_integer_types:
            return None, False
        inner = _strip_parens(conversion.group(2))
        length_match = _LEN_EXPR.fullmatch(inner)
        if length_match is None:
            return None, False
        return (length_match.group(1), 0), True

    def _against_constant(self, left: str, op: str, value: int, out: _Env) -> None:
        length = self._length_of(left)
        if op == "==":
            out.consts[left] = value
            if value != 0:
                out.nonzero.add(left)
            if value >= 0:
                out.nonneg.add(left)
            if length is not None and value - length[1] >= 1:
                out.set_len_ge(length[0], value - length[1])
        elif op == "!=":
            if value == 0:
                out.nonzero.add(left)
                if length is not None and length[1] <= 0:
                    out.set_len_ge(length[0], 1 - length[1])
        elif op == ">":
            if value >= 0:
                out.nonzero.add(left)
                out.nonneg.add(left)
            elif value == -1:
                out.nonneg.add(left)
            if length is not None and value + 1 - length[1] >= 1:
                out.set_len_ge(length[0], value + 1 - length[1])
        elif op == ">=":
            if value >= 1:
                out.nonzero.add(left)
                out.nonneg.add(left)
            elif value == 0:
                out.nonneg.add(left)
            if length is not None and value - length[1] >= 1:
                out.set_len_ge(length[0], value - length[1])
        elif op == "<":
            if value <= 0:
                out.nonzero.add(left)
        elif op == "<=":
            if value <= -1:
                out.nonzero.add(left)


def _is_whole_call(text: str) -> bool:
    """True when ``text`` is a single call whose argument list spans to the end."""
    start = text.find("(")
    if start < 0 or not text.endswith(")"):
        return False
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i == len(text) - 1
    return False


def _strip_borrowing_calls(value: str) -> str:
    """Blank plain handle arguments of read/write helpers that do not take ownership."""
    result = value
    for match in list(_BORROWING_CALLS.finditer(value))[::-1]:
        start = match.end()
        depth = 1
        i = start
        while i < len(value) and depth > 0:
            if value[i] in "([{":
                depth += 1
            elif value[i] in ")]}":
                depth -= 1
            i += 1
        args = value[start : i - 1]
        kept = [
            "" if re.fullmatch(r"\s*&?[A-Za-z_]\w*\s*", arg) else arg
            for arg in _split_top_level(args, ",")
        ]
        result = result[:start] + ",".join(kept) + result[i - 1 :]
    return result


def _join_termination(*kinds: str) -> str:
    """Termination kind of a join where every branch left the block."""
    for kind in kinds:
        # A ``goto:<label>`` exit must keep its label so the owning frame can
        # absorb the dead path and keep walking toward the labelled
        # statement; the label's recorded environments merge there.
        if kind.startswith("goto:"):
            return kind
    for kind in ("fallthrough", "continue", "break"):
        if kind in kinds:
            return kind
    return kinds[0] if kinds else "return"


def _contains_kind(statements: tuple[tree_sitter_extract.Statement, ...], kind: str) -> bool:
    for statement in statements:
        if statement.kind == kind:
            return True
        for group in (statement.init, statement.body, statement.orelse, statement.post):
            if _contains_kind(group, kind):
                return True
    return False


def _forward_goto_plan(
    statements: tuple[tree_sitter_extract.Statement, ...],
) -> tuple[
    dict[str, tuple[tree_sitter_extract.Statement, ...]], frozenset[int]
] | None:
    """Return backward-goto regions and jump offsets, or ``None`` if invalid.

    Every jump must name one unique, declared label in its own statement
    list or an enclosing one. Forward targets are carried to their labels;
    backward targets record the label-to-last-jump region for havoc and
    their offsets distinguish them from forward jumps to the same label.
    """
    labels: dict[str, tuple[tuple[int, int], int, int]] = {}
    label_frames: dict[str, int] = {}
    groups: dict[int, tuple[tree_sitter_extract.Statement, ...]] = {}
    gotos: list[
        tuple[tuple[int, int], str, frozenset[int], dict[int, int], int]
    ] = []
    counter = [0]
    ok = [True]

    def visit(
        group: tuple[tree_sitter_extract.Statement, ...],
        ancestors: tuple[int, ...],
        parent_indices: dict[int, int],
        transparent_label_site: tuple[int, int] | None = None,
    ) -> None:
        group_id = id(group)
        groups[group_id] = group
        for local_index, statement in enumerate(group):
            counter[0] += 1
            index = counter[0]
            indices = dict(parent_indices)
            indices[group_id] = local_index
            if statement.labeled and statement.label:
                if statement.label in labels:
                    ok[0] = False
                    return
                label_group, label_index = transparent_label_site or (group_id, local_index)
                labels[statement.label] = ((index, 0), label_group, label_index)
                label_frames[statement.label] = label_group
            if statement.kind == "goto":
                label = control_flow._jump_label(statement.text)
                gotos.append(
                    (
                        (index, 1),
                        label or "",
                        frozenset(ancestors + (group_id,)),
                        indices,
                        statement.start,
                    )
                )
            for sub in (
                statement.init,
                statement.body,
                statement.orelse,
                statement.post,
            ):
                transparent_child = None
                if (
                    statement.kind == "block"
                    and statement.stacked_label
                    and sub is statement.body
                ):
                    # Stacked labels introduce neither a scope nor a label
                    # frame: ``L1: L2: stmt`` labels the same statement-list
                    # position as ``L1``.
                    transparent_child = transparent_label_site or (group_id, local_index)
                visit(sub, ancestors + (group_id,), indices, transparent_child)
                if not ok[0]:
                    return

    visit(statements, (), {})
    if not ok[0]:
        return None
    backward_ends: dict[str, int] = {}
    backward_gotos: set[int] = set()
    for order, label, frames, indices, goto_start in gotos:
        if not label or label not in labels:
            return None
        if label_frames[label] not in frames:
            return None
        label_order, frame, label_start = labels[label]
        if label_order < order:
            end = indices.get(frame)
            if end is None:
                return None
            backward_ends[label] = max(
                backward_ends.get(label, label_start), end
            )
            backward_gotos.add(goto_start)
    changed = True
    while changed:
        changed = False
        for label, end in tuple(backward_ends.items()):
            frame = label_frames[label]
            start = labels[label][2]
            extended = end
            for nested_label, nested_end in tuple(backward_ends.items()):
                nested_start = labels[nested_label][2]
                if (
                    label_frames[nested_label] == frame
                    and start < nested_start <= end
                ):
                    extended = max(extended, nested_end)
            if extended > end:
                backward_ends[label] = extended
                changed = True
    return (
        {
            label: groups[label_frames[label]][labels[label][2] : end + 1]
            for label, end in backward_ends.items()
        },
        frozenset(backward_gotos),
    )


def _absorb(target: _Env, source: _Env) -> None:
    target.nonzero |= source.nonzero
    target.nonneg |= source.nonneg
    target.nonnil |= source.nonnil
    target.lt_len |= source.lt_len
    for k, v in source.len_ge.items():
        target.len_ge[k] = max(target.len_ge.get(k, 0), v)
    target.consts.update(source.consts)
    target.len_values.update(source.len_values)
    target.aliases.update(source.aliases)
    target.held |= source.held


# ---------------------------------------------------------------------------
# Public result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PathFacts:
    """Facts that hold on every path reaching a particular expression."""

    nonzero: frozenset[str] = frozenset()
    nonneg: frozenset[str] = frozenset()
    nonnil: frozenset[str] = frozenset()
    # ``(index, container)`` pairs with ``index < len(container)``.
    lt_len: frozenset[tuple[str, str]] = frozenset()
    # container -> minimum length.
    len_ge: dict[str, int] = field(default_factory=dict)
    consts: dict[str, int] = field(default_factory=dict)

    def bounded_indices(self, index_accesses: tuple[tuple[str, str], ...]) -> set[str]:
        """Return index names proven within ``[0, len(container))`` for *every* access.

        ``index_accesses`` is ``ExpressionSafety.index_accesses`` (``(container,
        index)`` pairs). An index is only reported when each container it is
        used with is covered, so a shared index variable never suppresses an
        unguarded access.
        """
        by_index: dict[str, set[str]] = {}
        for container, index in index_accesses:
            by_index.setdefault(index, set()).add(container)
        guarded: set[str] = set()
        for index, containers in by_index.items():
            if index not in self.nonneg and index not in self.consts:
                continue
            if index in self.consts and self.consts[index] < 0:
                continue
            if all(self._index_in_range(index, container) for container in containers):
                guarded.add(index)
        return guarded

    def _index_in_range(self, index: str, container: str) -> bool:
        if (index, container) in self.lt_len:
            return True
        value = self.consts.get(index)
        if value is not None and 0 <= value < self.len_ge.get(container, 0):
            return True
        return False

    def merge(self, other: "PathFacts") -> "PathFacts":
        return PathFacts(
            nonzero=self.nonzero & other.nonzero,
            nonneg=self.nonneg & other.nonneg,
            nonnil=self.nonnil & other.nonnil,
            lt_len=self.lt_len & other.lt_len,
            len_ge={k: min(v, other.len_ge[k]) for k, v in self.len_ge.items() if k in other.len_ge},
            consts={k: v for k, v in self.consts.items() if other.consts.get(k) == v},
        )


def _freeze(env: _Env) -> PathFacts:
    nonzero = set(env.nonzero)
    nonneg = set(env.nonneg)
    for name, value in env.consts.items():
        if value != 0:
            nonzero.add(name)
        if value >= 0:
            nonneg.add(name)
    for name, minimum in env.len_ge.items():
        if minimum >= 1:
            nonzero.add(f"len({name})")
    for name, (container, delta) in env.len_values.items():
        if env.min_len(container) + delta >= 1:
            nonzero.add(name)
            nonneg.add(name)
        elif delta >= 0:
            nonneg.add(name)
    lt_len = set(env.lt_len)
    for index, container in list(env.lt_len):
        for name in env.containers_equal_len(container):
            lt_len.add((index, name))
    return PathFacts(
        nonzero=frozenset(nonzero),
        nonneg=frozenset(nonneg),
        nonnil=frozenset(env.nonnil),
        lt_len=frozenset(lt_len),
        len_ge=dict(env.len_ge),
        consts=dict(env.consts),
    )


@dataclass(frozen=True)
class DataflowIssue:
    """A bug found by the dataflow layer alone (new categories)."""

    category: str  # e.g. "nil_map_write" | "lock_held_at_return" | "resource_leak" | "uninitialized_use" | "send_on_closed_channel" | "close_nil_channel" | "use_after_close" | "unlock_of_unlocked" | "contract_output_unassigned"
    # | "uninitialized_use" | "send_on_closed_channel" | "close_nil_channel"
    # | "use_after_close" | "unlock_of_unlocked"
    subject: str
    statement: str
    offset: int


@dataclass(frozen=True)
class FunctionDataflow:
    """Dataflow facts for one function body."""

    # Folded local ``const`` values (and package constants passed in).
    constants: dict[str, int]
    # Normalised return-expression text -> facts holding at every such return.
    return_facts: dict[str, PathFacts]
    # Normalised assignment/definition RHS text -> facts holding before it is evaluated.
    expression_facts: dict[tuple[int, int, str], PathFacts] = field(default_factory=dict)
    # Facts holding at the fall-through end of the body (no explicit return).
    issues: tuple[DataflowIssue, ...] = ()
    cfg: control_flow.ControlFlowGraph | None = None
    cfg_gaps: tuple[control_flow.CFGGap, ...] = ()
    return_site_facts: dict[int, PathFacts] = field(default_factory=dict)

    def facts_for_assignment_expression(
        self, expression: str, position: tuple[int, int]
    ) -> PathFacts | None:
        """Return must-facts immediately before an assignment RHS is evaluated."""
        return self.expression_facts.get((*position, _norm(expression)))

    def facts_for_return(self, node_id: int) -> PathFacts | None:
        """Existing walker facts at one CFG return site, not a CFG-solver result."""
        if self.cfg is None or not 0 <= node_id < len(self.cfg.nodes):
            return None
        if node_id not in self.cfg.reachable():
            return None
        node = self.cfg.nodes[node_id]
        if node.kind != "return" or node.span is None:
            return None
        return self.return_site_facts.get(node.span.start)

    def facts_for_expression(self, expression: str) -> PathFacts | None:
        """Return the facts at the return(s) of ``expression`` or ``None`` when unknown."""
        key = _norm(expression)
        if key in self.return_facts:
            return self.return_facts[key]
        if not key:
            return None
        # Sub-expression lookup: the key must appear as a whole operand of the
        # return expression, not as a substring of a longer identifier.
        pattern = re.compile(rf"(?<![\w.]){re.escape(key)}(?![\w(])")
        candidates = [
            facts for text, facts in self.return_facts.items() if pattern.search(text)
        ]
        if not candidates:
            return None
        merged = candidates[0]
        for facts in candidates[1:]:
            merged = merged.merge(facts)
        return merged


# ---------------------------------------------------------------------------
# Walker
# ---------------------------------------------------------------------------



def _reslice_inner(inner: str) -> bool:
    """True when ``inner`` slices: a ``:`` at bracket depth 0 only.

    ``s[:bounds[0]]`` keeps its colon at depth 0 even though the bound is
    an index expression; ``slots[:1][0]`` drives depth negative at the
    ``][`` join, ``m[string(key[:])]`` buries its colon inside a call and
    ``m[Point{X: v}]`` buries it inside a composite literal.
    """
    depth = 0
    sliced = False
    for ch in inner:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return False
        elif ch == ":" and depth == 0:
            sliced = True
    return sliced and depth == 0

class _Walker:
    def __init__(
        self,
        tree: tree_sitter_extract.StatementTree,
        constants: dict[str, int],
        param_names: set[str],
        body: str,
        contract_results: set[str] | None = None,
        contract_outputs: set[str] | None = None,
        named_integer_types: dict[str, str] | None = None,
        index_types: dict[str, str] | None = None,
        backward_regions: dict[
            str, tuple[tree_sitter_extract.Statement, ...]
        ] | None = None,
        backward_gotos: frozenset[int] = frozenset(),
    ) -> None:
        self.tree = tree
        self.constants = dict(constants)
        self.param_names = param_names
        self.body = body
        self.named_integer_types = dict(named_integer_types or {})
        self.index_types = dict(index_types or {})
        self.unreliable = set(tree.closure_assigned) | set(tree.address_taken)
        self.return_facts: dict[str, list[_Env]] = {}
        self.return_site_facts: dict[int, list[_Env]] = {}
        self.expression_facts: dict[tuple[int, int, str], list[_Env]] = {}
        self.issues: list[DataflowIssue] = []
        # Contract-referenced outputs: named results and ``*T`` params named
        # by the function's ``ensures`` doc-comment contract.
        self.contract_results = set(contract_results or ())
        self.contract_outputs = set(contract_outputs or ())
        # Environments carried by ``break`` to the innermost enclosing switch /
        # loop (one list per open construct).
        self.break_targets: list[list[_Env]] = []
        # Environments recorded by ``goto`` at its site, consumed when the
        # labelled statement is reached on any surviving path.
        self.goto_carried: dict[str, list[_Env]] = {}
        # Label name -> the statement list that owns the labelled statement,
        # so a ``goto:`` termination propagates up to that frame only.
        self._label_frames: dict[str, int] = {}
        self._collect_label_frames(tree.statements)
        self._backward_regions = dict(backward_regions or {})
        self._backward_havoc = {
            label: self._assigned_names(region)
            for label, region in self._backward_regions.items()
        }
        self._backward_gotos = backward_gotos
        self._skipped_backward_target = False
        # (statement-list id, names it declares) for every open frame —
        # a ``goto`` strips the names of the scopes it exits.
        self._scope_stack: list[
            tuple[int, tuple[tree_sitter_extract.Statement, ...]]
        ] = []
        # ``_descent_indices[k]`` is the index inside
        # ``_scope_stack[k]``'s statement list of the child statement the
        # walk is currently inside — a ``goto`` only exits names declared
        # BEFORE that point; a later sibling's declaration never ran.
        self._descent_indices: list[int] = []

    def _collect_label_frames(
        self,
        statements: tuple[tree_sitter_extract.Statement, ...],
        transparent_frame: int | None = None,
    ) -> None:
        for statement in statements:
            if statement.labeled and statement.label:
                self._label_frames.setdefault(
                    statement.label, transparent_frame or id(statements)
                )
            for group in (
                statement.init,
                statement.body,
                statement.orelse,
                statement.post,
            ):
                child_transparent = None
                if (
                    statement.kind == "block"
                    and statement.stacked_label
                    and group is statement.body
                ):
                    child_transparent = transparent_frame or id(statements)
                self._collect_label_frames(group, child_transparent)

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def _length_bounded(name: str, env: _Env) -> bool:
        """``name`` is at most a sequence length, so small arithmetic cannot overflow."""
        return name in env.len_values or any(index == name for index, _ in env.lt_len)

    def _reliable(self, name: str) -> bool:
        root = name.split(".")[0].lstrip("&*")
        return root not in self.unreliable

    def _facts(self, env: _Env) -> _Facts:
        return _Facts(
            env, self.constants, self.named_integer_types, self.index_types
        )

    def _apply_condition(self, env: _Env, condition: str, truth: bool) -> _Env:
        result = env.copy()
        derived = self._facts(env).from_condition(condition, truth)
        self._filter_unreliable(derived)
        _absorb(result, derived)
        # ``m != nil`` on this path rules out a nil-map write, and likewise
        # ``p != nil`` rules out an uninitialised-value panic.
        result.held = {
            h for h in result.held if not (h[0] in _NILABLE_HELD and h[1] in derived.nonnil)
        }
        return result

    def _filter_unreliable(self, env: _Env) -> None:
        env.nonzero = {t for t in env.nonzero if self._reliable(t)}
        env.nonneg = {t for t in env.nonneg if self._reliable(t)}
        env.nonnil = {t for t in env.nonnil if self._reliable(t)}
        env.lt_len = {p for p in env.lt_len if self._reliable(p[0]) and self._reliable(p[1])}
        env.len_ge = {k: v for k, v in env.len_ge.items() if self._reliable(k)}
        env.consts = {k: v for k, v in env.consts.items() if self._reliable(k)}
        env.len_values = {
            k: v for k, v in env.len_values.items() if self._reliable(k) and self._reliable(v[0])
        }
        env.aliases = {k: v for k, v in env.aliases.items() if self._reliable(k) and self._reliable(v)}

    @staticmethod
    def _assigned_names(statements: tuple[tree_sitter_extract.Statement, ...]) -> set[str]:
        names: set[str] = set()
        for statement in statements:
            if statement.kind in {
                "define",
                "assign",
                "inc",
                "dec",
                "var",
                "const",
                "case",
            }:
                for target in statement.targets:
                    names.add(_norm(target))
                    names.add(_norm(target).split("[")[0].split(".")[0].lstrip("*"))
            if statement.kind == "range":
                for target in statement.targets:
                    names.add(_norm(target))
            if statement.kind == "closure":
                names.update(statement.targets)
            for group in (statement.init, statement.body, statement.orelse, statement.post):
                names |= _Walker._assigned_names(group)
        names.discard("_")
        return names

    @staticmethod
    def _keep_nil_maps(loop_env: _Env, outer: _Env, statements: tuple[tree_sitter_extract.Statement, ...]) -> None:
        """Re-establish ``("nilmap", m)`` in ``loop_env`` when the loop body only
        writes ``m[k] = v`` (which never initialises ``m``) and never assigns
        ``m`` itself."""
        whole: set[str] = set()

        def collect(group: tuple[tree_sitter_extract.Statement, ...]) -> None:
            for statement in group:
                if statement.kind in {
                    "define",
                    "assign",
                    "var",
                    "range",
                    "closure",
                    "case",
                }:
                    for target in statement.targets:
                        normalized = _norm(target).lstrip("*")
                        if re.fullmatch(_IDENT, normalized):
                            whole.add(normalized)
                for nested in (statement.init, statement.body, statement.orelse, statement.post):
                    collect(nested)

        collect(statements)
        loop_env.held |= {h for h in outer.held if h[0] == "nilmap" and h[1] not in whole}

    # -- statement walk --------------------------------------------------

    def walk(
        self, statements: tuple[tree_sitter_extract.Statement, ...], env: _Env
    ) -> tuple[_Env, str]:
        """Walk ``statements`` from ``env``; return ``(env_after, terminated)``.

        ``terminated`` is ``""`` when control falls off the end, otherwise the
        kind of statement that left the block (``"return"``, ``"terminate"``,
        ``"break"``, ``"continue"``, ``"fallthrough"``, ``"goto:<label>"``,
        or a non-fallthrough ``"loop"``).

        A conditionless ``for`` with no ``break`` anywhere in its body is
        non-fallthrough (reported as ``"loop"`` when no stronger termination
        applies), so a path that only leaves it by a backward jump or return
        is not checked as an implicit return.
        """
        self._scope_stack.append((id(statements), statements))
        self._descent_indices.append(0)
        try:
            index = 0
            while index < len(statements):
                statement = statements[index]
                self._descent_indices[-1] = index
                env, terminated = self.statement(statement, env)
                index += 1
                if not terminated:
                    continue
                # The path is dead — return/break/continue, or a ``goto``
                # absorbed by this frame or bound for an outer one. The
                # dead path does NOT keep walking — statements after it
                # never ran (a skipped ``defer`` must not register) — but
                # a recorded ``goto`` can still land on a labelled sibling
                # of THIS list, so resume there with the recorded envs as
                # the only live state; an inner label is analysed even
                # when an outer jump ends the block.
                for ahead in range(index, len(statements)):
                    later = statements[ahead]
                    if self._has_carried_label(later):
                        if self._contains_backward_target_label(
                            statements[index:ahead]
                        ):
                            self._skipped_backward_target = True
                        env = None
                        index = ahead
                        break
                else:
                    if self._contains_backward_target_label(statements[index:]):
                        self._skipped_backward_target = True
                    return env, terminated
            return env, ""
        finally:
            self._scope_stack.pop()
            self._descent_indices.pop()

    @staticmethod
    def _stacked_position_labels(statement: tree_sitter_extract.Statement) -> tuple[str, ...]:
        labels = []
        current = statement
        while current.labeled and current.label:
            labels.append(current.label)
            if not (current.kind == "block" and current.stacked_label and current.body):
                break
            current = current.body[0]
        return tuple(labels)

    def statement(self, statement: tree_sitter_extract.Statement, env: _Env) -> tuple[_Env, str]:
        position_labels = self._stacked_position_labels(statement)
        if position_labels:
            # Every label in ``L1: L2: stmt`` names the same position. Consume
            # their carried paths together; otherwise a jump to the inner
            # label would either be dropped or be merged with an empty state
            # before the inner label is reached.
            pending = []
            for label in position_labels:
                pending.extend(self.goto_carried.pop(label, ()))
            if env is None and pending:
                env = pending[0]
                pending = pending[1:]
            for carried in pending:
                env = env.merge(carried)
        if env is None and not (
            statement.kind == "block" and statement.stacked_label
        ):
            env = _Env()
        for label in position_labels:
            if label not in self._backward_havoc:
                continue
            before = env.copy()
            env = env.copy()
            for name in self._backward_havoc[label]:
                env.kill(name)
            self._keep_nil_maps(
                env, before, self._backward_regions[label]
            )
        kind = statement.kind
        if kind in {"define", "assign", "var"}:
            for value_index, value in enumerate(statement.values):
                scan_value = value
                if (
                    kind == "assign"
                    and statement.operator in {"/=", "%="}
                    and value_index < len(statement.targets)
                ):
                    scan_value = f"{statement.targets[value_index]} {statement.operator[0]} {value}"
                has_index_access = False
                if "[" in scan_value:
                    findings = tree_sitter_extract.analyze_expression(scan_value, "go")
                    has_index_access = (
                        findings is not None and bool(findings.index_accesses)
                    )
                if scan_value and (
                    "/" in scan_value or "%" in scan_value or has_index_access
                ):
                    key = (statement.start, value_index, _norm(scan_value))
                    self.expression_facts.setdefault(key, []).append(env.copy())
        if kind in {
            "define", "assign", "inc", "dec", "expr",
            "return", "defer", "terminate", "go", "case",
        }:
            for text in (*statement.targets, *statement.values):
                self._check_uninit_text(text, statement.start, env)
                self._check_transition_text(text, statement.start, env)
                # ``go f(out)`` may not run before the caller reads ``out`` —
                # only direct and deferred calls establish the pointee.
                if kind != "go":
                    self._note_output_args(text, env)
        elif kind in {"var", "range"}:
            for value in statement.values:
                self._check_uninit_text(value, statement.start, env)
                self._check_transition_text(value, statement.start, env)
                self._note_output_args(value, env)
        elif kind in {"if", "for"} and statement.condition:
            # ``switch`` defers its condition check into ``_switch`` so
            # the initializer's writes are visible first.
            self._check_uninit_text(statement.condition, statement.start, env)
            self._check_transition_text(statement.condition, statement.start, env)
            self._note_output_args(statement.condition, env)
        if kind == "other":
            # Send statements surface as ``other`` with no values.
            send = re.match(r"\s*([\w.]+)\s*<-", statement.text)
            if send and ("closed_chan", send.group(1)) in env.held:
                self.issues.append(
                    DataflowIssue(
                        "send_on_closed_channel",
                        send.group(1),
                        statement.text.strip(),
                        statement.start,
                    )
                )
        if kind == "return":
            self._on_return(statement, env)
            return env, kind
        if kind == "terminate":
            return env, kind
        if kind == "break":
            if self.break_targets:
                self.break_targets[-1].append(env.copy())
            return env, kind
        if kind == "goto":
            label = control_flow._jump_label(statement.text)
            if not label:
                # The goto plan already rejects malformed operands.
                return env, "terminate"
            if statement.start in self._backward_gotos:
                return env, f"goto:{label}"
            carried = env.copy()
            # The label lives in this frame or an enclosing one, so every
            # scope the jump exits dies with it — facts about names
            # declared in those scopes must not land at the label (an
            # inner ``d := 1`` that shadows a parameter would otherwise
            # carry its nonzero fact into the outer ``d``).
            label_frame = self._label_frames[label]
            for depth, (frame_id, _) in enumerate(self._scope_stack):
                if frame_id == label_frame:
                    deeper = range(depth + 1, len(self._scope_stack))
                    break
            else:
                deeper = range(len(self._scope_stack))
            # Only names declared BEFORE the descent point in each exited
            # scope die at the jump — a sibling declaration after it
            # never ran on this path, so the outer binding's facts must
            # survive to the label.
            strip = frozenset().union(
                *(
                    frozenset(
                        self._declared_names(
                            frame_statements[: self._descent_indices[j]]
                        )
                    )
                    for j in deeper
                    for _, frame_statements in (self._scope_stack[j],)
                )
            )
            if strip:
                self._strip_scoped_names(carried, strip)
            self.goto_carried.setdefault(label, []).append(carried)
            return env, f"goto:{label}"
        if kind in {"continue", "fallthrough"}:
            return env, kind
        if kind == "if":
            return self._if(statement, env)
        if kind == "for":
            return self._for(statement, env)
        if kind == "range":
            return self._range(statement, env), ""
        if kind == "switch":
            return self._switch(statement, env)
        if kind == "block":
            if statement.stacked_label:
                # ``L1: L2: stmt`` — a stacked label introduces no Go
                # scope, so walk its contents in this scope. Split grouped
                # declarations can put more than one spec statement here.
                return self.walk(statement.body, env)
            inner, terminated = self._scoped_walk(statement.body, env.copy(), env)
            return inner, terminated
        if kind in {"define", "assign"}:
            self._assign(statement, env)
            return env, ""
        if kind in {"inc", "dec"}:
            for target in statement.targets:
                name = _norm(target)
                keep_nonneg = kind == "inc" and name in env.nonneg and self._length_bounded(name, env)
                env.kill(name)
                if keep_nonneg:
                    env.nonneg.add(name)
                env.defined.add(_root_name(name))
            return env, ""
        if kind == "const":
            declarations = [
                (name, value) for name, value in zip(statement.targets, statement.values)
            ]
            # Local constants are lexically scoped: they live in the path
            # environment only, so a same-named parameter used after the
            # enclosing block is not mistaken for the constant.
            base = dict(self.constants)
            base.update(env.consts)
            folded = fold_constants(declarations, base)
            for name, _value in declarations:
                env.kill(name)
                if name in folded:
                    env.set_const(name, folded[name])
            return env, ""
        if kind == "var":
            self._var(statement, env)
            return env, ""
        if kind in {"defer", "go"}:
            # ``go f()`` defers evaluation to a goroutine like ``defer`` — a
            # ``Unlock`` on an unlocked mutex or ``close`` on a nil/closed
            # channel still panics when the goroutine runs. Unlike ``defer``
            # it does NOT run at return, so it must not mark the call deferred
            # or release the tracked state.
            for value in statement.values:
                self._release(
                    value,
                    env,
                    deferred=True,
                    offset=statement.start,
                    at_return=kind == "defer",
                )
            return env, ""
        if kind == "closure":
            # ``defer func(){…}()`` runs at return — a release inside it may be
            # treated like ``defer x.M()``. ``go func(){…}()`` may never run
            # before return, so it can only *flag* guaranteed panics; it must
            # not discard tracked state.
            runs_at_return = statement.text.lstrip().startswith("defer")
            preserved = _NILABLE_HELD | {
                "closed_file", "closed_chan", "mutex_unlocked"
            }
            for value in statement.values:
                if re.search(r"\.(Unlock|RUnlock|Close)\s*\(", value):
                    for match in re.finditer(r"(&?[A-Za-z_][\w.]*)\.(Unlock|RUnlock|Close)\s*\(", value):
                        subject = match.group(1).lstrip("&")
                        if (
                            match.group(2) in {"Unlock", "RUnlock"}
                            and ("mutex_unlocked", subject) in env.held
                        ):
                            # A deferred / goroutine ``Unlock`` on an unlocked
                            # mutex still panics when the literal runs.
                            self.issues.append(
                                DataflowIssue(
                                    "unlock_of_unlocked",
                                    subject,
                                    match.group(0),
                                    statement.start,
                                )
                            )
                        if runs_at_return:
                            env.held = {
                                h
                                for h in env.held
                                if h[1] != subject or h[0] in preserved
                            }
                for match in re.finditer(r"\bclose\s*\(\s*([\w.]+)\s*\)", value):
                    subject = match.group(1)
                    if ("uninit_chan", subject) in env.held:
                        self.issues.append(
                            DataflowIssue(
                                "close_nil_channel", subject, match.group(0), statement.start
                            )
                        )
                    elif ("closed_chan", subject) in env.held:
                        self.issues.append(
                            DataflowIssue(
                                "send_on_closed_channel", subject, match.group(0), statement.start
                            )
                        )
                for match in re.finditer(r"(?<![\w<-])\b([\w.]+)\s*<-", value):
                    subject = match.group(1)
                    if ("closed_chan", subject) in env.held:
                        self.issues.append(
                            DataflowIssue(
                                "send_on_closed_channel", subject, match.group(0), statement.start
                            )
                        )
            for name in statement.targets:
                env.kill(name)
            return env, ""
        if kind == "expr":
            for value in statement.values:
                self._expression(value, env, statement.start)
            return env, ""
        return env, ""

    # -- uninitialised nil-able values --------------------------------------

    def _check_uninit_text(self, text: str, offset: int, env: _Env) -> None:
        """Flag uses of ``var``-declared nil-able values still marked
        uninitialised on this path — ``*p`` / ``p.field`` / ``p[i]`` on a nil
        pointer, ``s[i]`` on a nil slice, calling a nil ``func`` value, or a
        method call / type assertion on a nil interface. Each name is reported
        at most once per statement; execution panics at the first use anyway."""
        if not text or not ({"*", ".", "[", "("} & set(text)):
            return
        if re.search(r"\bfunc\b", text):
            # A ``func`` literal's body is not evaluated at this point in the
            # path, so uses inside it must not count here.
            return
        reported: set[str] = set()
        for held in sorted(env.held):
            if held[0] not in _UNINIT_HELD_KINDS or held[1] in reported:
                continue
            if self._uninit_use_hit(held[0], held[1], text):
                reported.add(held[1])
                self.issues.append(
                    DataflowIssue("uninitialized_use", held[1], text.strip(), offset)
                )

    @staticmethod
    def _uninit_use_hit(kind: str, name: str, text: str) -> bool:
        n = re.escape(name)
        word = rf"(?<![\w.]){n}(?![\w])"
        if kind in {"uninit_ptr", "uninit_mutex"}:
            if kind == "uninit_mutex" and re.search(
                rf"{word}\s*\.\s*(?:Lock|RLock|Unlock|RUnlock)\s*\(", text
            ):
                # ``*sync.Mutex`` / ``*sync.RWMutex`` methods dereference the
                # receiver, so a nil-receiver call panics.
                return True
            if re.search(rf"{word}\s*\.\s*\w+\b(?!\s*\()", text) or re.search(
                rf"{word}\s*\[", text
            ):
                # ``p.field`` / ``p[i]`` dereference the pointer and panic when
                # it is nil. ``p.m(`` is a method call that may be
                # nil-receiver-safe, so a trailing ``(`` suppresses the flag
                # (a method *value* ``f := p.m`` is still flagged — the pointer
                # is the only receiver a nil-able ``var`` can have).
                return True
            # ``*p``: only a dereference when the ``*`` is not a binary
            # multiply — i.e. the token before it is not an operand.
            for match in re.finditer(rf"\*\s*{n}(?![\w])", text):
                before = text[: match.start()].rstrip()
                last = re.search(r"\w+$|\W$", before)
                prev = last.group(0) if last else ""
                if not prev or prev in _DEREF_PREFIX_KEYWORDS or (
                    not prev[0].isalnum() and prev not in ")]"
                ):
                    return True
            return False
        if kind == "uninit_slice":
            # ``s[i]`` panics on a nil slice. Reslices ``s[a:b]`` may stay
            # legal (``s[:0]``), so only single-expression indexes count.
            return any(
                ":" not in match.group(1)
                for match in re.finditer(rf"{word}\s*\[([^\[\]]*)\]", text)
            )
        if kind == "uninit_func":
            return bool(re.search(rf"{word}\s*\(", text))
        if kind == "uninit_iface":
            # ``i.m(...)`` / ``i.(T)`` on a nil interface always panics.
            return bool(re.search(rf"{word}\s*\.\s*(?:\w+\s*\(|\()", text))
        if kind == "uninit_chan":
            # Sends / receives on a nil channel block but do not panic; nil
            # channels legitimately disable ``select`` cases. Only ``close``
            # (a guaranteed panic) is flagged — handled in ``_expression``.
            return False

    def _check_transition_text(self, text: str, offset: int, env: _Env) -> None:
        """Flag call-ordering violations against provable state transitions:
        a method call on a handle already ``Close()``-d on this path
        (``use_after_close``) and sends on a closed channel
        (``send_on_closed_channel``). Each name is reported at most once per
        statement."""
        if not text or re.search(r"\bfunc\b", text):
            # A ``func`` literal's body is not evaluated here.
            return
        reported: set[str] = set()
        for held in sorted(env.held):
            name = held[1]
            if name in reported:
                continue
            if held[0] == "closed_file":
                call = re.search(rf"(?<![\w.]){re.escape(name)}\s*\.\s*(\w+)\s*\(", text)
                if call and call.group(1) in _CLOSED_FILE_METHODS:
                    reported.add(name)
                    self.issues.append(
                        DataflowIssue("use_after_close", name, text.strip(), offset)
                    )
            elif held[0] == "closed_chan":
                # ``close(ch)`` re-close is handled by ``_expression`` (it is
                # also the call that installs the closed marker), so only
                # sends are checked here.
                if re.search(rf"(?<![\w.]){re.escape(name)}\s*<-", text):
                    reported.add(name)
                    self.issues.append(
                        DataflowIssue(
                            "send_on_closed_channel", name, text.strip(), offset
                        )
                    )

    def _on_return(self, statement: tree_sitter_extract.Statement, env: _Env) -> None:
        self.return_site_facts.setdefault(statement.start, []).append(env.copy())
        keys = set()
        joined = _norm(", ".join(statement.values))
        if joined:
            keys.add(joined)
        for value in statement.values:
            keys.add(_norm(value))
        for key in keys:
            self.return_facts.setdefault(key, []).append(env.copy())
        # A ``return <exprs>`` assigns every named result positionally, so
        # only ``*T`` output params can stay unestablished on that path.
        self._check_contract_outputs(
            env,
            statement.start,
            statement.text.strip() or "return",
            results_satisfied=bool(statement.values),
        )
        self._check_resources_at_exit(statement, env, statement.values)

    def _note_output_args(self, text: str, env: _Env) -> None:
        """A contract-referenced ``*T`` parameter passed to a call as
        ``f(out)`` lets the callee write the pointee, so it counts as
        established. ``f(&out)`` passes a ``**T`` and only rewrites the
        parameter variable itself — not the pointee — so it does not."""
        for name in self.contract_outputs:
            if re.search(rf"[(,]\s*{re.escape(name)}\s*[,)]", text):
                env.defined.add(name)

    def _check_contract_outputs(
        self,
        env: _Env,
        offset: int,
        text: str,
        *,
        results_satisfied: bool = False,
    ) -> None:
        """On a ``return`` path, a contract-referenced named result or output
        parameter that was never assigned leaves the ``ensures`` contract
        unestablished (it returns the zero value / untouched memory)."""
        names = set(self.contract_outputs)
        if not results_satisfied:
            names |= self.contract_results
        for name in sorted(names):
            if name not in env.defined:
                self.issues.append(
                    DataflowIssue(
                        "contract_output_unassigned",
                        name,
                        text,
                        offset,
                    )
                )

    def _check_resources_at_exit(
        self, statement: tree_sitter_extract.Statement, env: _Env, values: tuple[str, ...]
    ) -> None:
        returned = " ".join(values)
        deferred = {h[1] for h in env.held if h[0] == "deferred"}
        for held in sorted(env.held):
            if held[1] in deferred:
                continue
            if held[0] == "lock":
                self.issues.append(
                    DataflowIssue("lock_held_at_return", held[1], statement.text, statement.start)
                )
            elif held[0] == "file":
                name, err_name = held[1], held[2]
                if err_name and err_name in env.nonnil:
                    # ``if err != nil { return err }`` right after the open call:
                    # the handle is nil on this path.
                    continue
                if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", returned):
                    continue
                self.issues.append(
                    DataflowIssue("resource_leak", name, statement.text, statement.start)
                )

    def _if(self, statement: tree_sitter_extract.Statement, env: _Env) -> tuple[_Env, str]:
        base = env.copy()
        if statement.init:
            base, _ = self.walk(statement.init, base)
        then_env = self._apply_condition(base, statement.condition, True)
        then_env, then_terminated = self._scoped_walk(statement.body, then_env, base)
        else_env = self._apply_condition(base, statement.condition, False)
        else_terminated = ""
        if statement.orelse:
            else_env, else_terminated = self._scoped_walk(statement.orelse, else_env, base)
        if then_terminated and else_terminated:
            return then_env.merge(else_env), _join_termination(then_terminated, else_terminated)
        if then_terminated:
            result = else_env
        elif else_terminated:
            result = then_env
        else:
            result = then_env.merge(else_env)
        if statement.init:
            # ``if v, ok := ...; ok {`` scopes ``v``/``ok`` to the statement.
            self._leave_scope(result, env, self._declared_names(statement.init))
        return result, ""

    @staticmethod
    def _declared_names(statements: tuple[tree_sitter_extract.Statement, ...]) -> set[str]:
        """Names introduced by ``:=`` / ``var`` / ``const`` directly in ``statements``."""
        names: set[str] = set()
        for statement in statements:
            if statement.kind in {"define", "var", "const"}:
                for target in statement.targets:
                    normalized = _norm(target)
                    if re.fullmatch(r"[A-Za-z_]\w*", normalized):
                        names.add(normalized)
        names.discard("_")
        return names

    def _scoped_walk(
        self,
        statements: tuple[tree_sitter_extract.Statement, ...],
        env: _Env,
        outer: _Env,
    ) -> tuple[_Env, str]:
        """Walk a lexical block; names declared inside it shadow, so on exit the
        outer facts about those names are restored."""
        inner, terminated = self.walk(statements, env)
        if not terminated:
            self._leave_scope(inner, outer, self._declared_names(statements))
        return inner, terminated

    @staticmethod
    def _leave_scope(inner: _Env, outer: _Env, names: set[str]) -> None:
        """Drop block-local value facts for ``names`` and re-establish what the
        enclosing scope knew about the same names. Resource state is kept:
        a block-local handle that is still open when the block ends is a leak."""
        if not names:
            return
        held = set(inner.held)
        discharged = {name for name in names if name in inner.nonnil}
        for name in names:
            inner.nilable.pop(name, None)
            inner.kill(name)
            pattern = re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])")

            def mentions(text: str) -> bool:
                return bool(pattern.search(text)) or text.startswith(name + ".")

            inner.nonzero |= {t for t in outer.nonzero if mentions(t)}
            inner.nonneg |= {t for t in outer.nonneg if mentions(t)}
            inner.nonnil |= {t for t in outer.nonnil if mentions(t)}
            inner.lt_len |= {p for p in outer.lt_len if mentions(p[0]) or mentions(p[1])}
            inner.len_ge.update({k: v for k, v in outer.len_ge.items() if mentions(k)})
            inner.consts.update({k: v for k, v in outer.consts.items() if mentions(k)})
            inner.len_values.update(
                {k: v for k, v in outer.len_values.items() if mentions(k) or mentions(v[0])}
            )
            inner.aliases.update(
                {k: v for k, v in outer.aliases.items() if mentions(k) or mentions(v)}
            )
            inner.slices |= {t for t in outer.slices if mentions(t)}
            inner.nilable.update({k: v for k, v in outer.nilable.items() if k == name})
        inner.held = {
            # A site name whose inner variable was provably non-nil at
            # scope exit belonged to a failed open — drop the entry
            # rather than blanking it into an unconditional report.
            h for h in held
            if not (len(h) == 3 and h[2] in discharged)
        }
        # A site name declared inside the block refers to the outer
        # binding again — the pairing is gone, so keep only the handle.
        inner.held = {
            (h[0], h[1], "") if len(h) == 3 and h[2] in names else h
            for h in inner.held
        }

    @staticmethod
    def _strip_scoped_names(env: _Env, names: frozenset[str]) -> None:
        """Drop every fact bound to ``names`` — the environment of a
        ``goto`` that exits those names' scopes cannot mention them at the
        label: a shadowed outer name would otherwise inherit the dead
        inner binding's facts. Unlike ``_leave_scope`` nothing is
        re-established: what the outer scope knows is recovered from the
        surviving paths' envs at the merge, not fabricated here."""
        for name in names:
            pattern = re.compile(rf"(?<![\w.]){re.escape(name)}(?![\w])")

            def mentions(text: str) -> bool:
                return bool(pattern.search(text)) or text.startswith(name + ".")

            env.nonzero = {t for t in env.nonzero if not mentions(t)}
            env.nonneg = {t for t in env.nonneg if not mentions(t)}
            env.nonnil = {t for t in env.nonnil if not mentions(t)}
            env.lt_len = {
                p for p in env.lt_len
                if not mentions(p[0]) and not mentions(p[1])
            }
            env.len_ge = {
                k: v for k, v in env.len_ge.items() if not mentions(k)
            }
            env.consts = {
                k: v for k, v in env.consts.items() if not mentions(k)
            }
            env.len_values = {
                k: v for k, v in env.len_values.items()
                if not mentions(k) and not mentions(v[0])
            }
            env.aliases = {
                k: v for k, v in env.aliases.items()
                if not mentions(k) and not mentions(v)
            }
            env.slices = {t for t in env.slices if not mentions(t)}
            env.nilable = {
                k: v for k, v in env.nilable.items() if k != name
            }
            # Name-state markers (``nilmap``, ``uninit_*``,
            # ``mutex_unlocked``, ``closed_*``) describe the dead
            # binding's static state and leave with it; a live resource —
            # a held lock, an open file, a pending deferred call — still
            # exists past the jump, so its entry survives like
            # ``_leave_scope`` keeps it, minus the site pairing.
            env.held = {
                h for h in env.held
                if h[0] in {"lock", "file", "deferred"}
                or not mentions(h[1])
            }
            env.held = {
                (h[0], h[1], "") if len(h) == 3 and h[2] in names else h
                for h in env.held
            }
            env.defined = {d for d in env.defined if d != name}

    def _for(
        self, statement: tree_sitter_extract.Statement, env: _Env
    ) -> tuple[_Env, str]:
        outer = env.copy()
        if statement.init:
            outer, _ = self.walk(statement.init, outer)
        body_assigned = self._assigned_names(statement.body)
        post_assigned = self._assigned_names(statement.post)
        assigned = body_assigned | post_assigned
        loop_env = outer.copy()
        # A counter that only moves monotonically in the update clause keeps
        # the one-sided bound established by its initializer: ``i--`` keeps
        # ``i < len(a)`` from ``i := len(a) - 1``; ``i++`` keeps ``i >= 0``.
        # In the same integer model, a counter initialized positive and only
        # increased by a positive constant also stays non-zero inside the loop.
        decreasing = {
            _norm(t)
            for post in statement.post
            if post.kind == "dec" or (post.kind == "assign" and post.operator == "-=")
            for t in post.targets
        } - body_assigned
        increasing = {
            _norm(t)
            for post in statement.post
            if post.kind == "inc" or (post.kind == "assign" and post.operator == "+=")
            for t in post.targets
        } - body_assigned
        positive_increasing = {
            _norm(t)
            for post in statement.post
            if post.kind == "inc"
            or (
                post.kind == "assign"
                and post.operator == "+="
                and len(post.values) == 1
                and (step := outer.value_of(post.values[0], self.constants)) is not None
                and step > 0
            )
            for t in post.targets
        } - body_assigned
        kept_lt_len = {p for p in outer.lt_len if p[0] in decreasing and p[1] not in assigned}
        kept_nonneg = {n for n in outer.nonneg if n in increasing}
        kept_nonzero = {
            n for n in outer.nonzero
            if n in positive_increasing and n in outer.nonneg
        }
        for name in assigned:
            loop_env.kill(name)
        loop_env.lt_len |= kept_lt_len
        loop_env.nonneg |= kept_nonneg
        loop_env.nonzero |= kept_nonzero
        self._keep_nil_maps(loop_env, outer, statement.body + statement.post)
        body_env = self._apply_condition(loop_env, statement.condition, True) if statement.condition else loop_env
        self.break_targets.append([])
        body_end, terminated = self.walk(statement.body, body_env)
        breaks = self.break_targets.pop()
        after = self._loop_exit(outer, body_end, terminated, statement, breaks)
        for name in self._assigned_names(statement.init):
            after.kill(name)
        if not statement.condition and not self._contains_break_statement(
            statement.body
        ):
            # A ``continue`` belongs to this loop and must not escape it.
            return after, (
                "loop" if terminated in {"", "continue"} else terminated
            )
        return after, ""

    def _loop_exit(
        self,
        before: _Env,
        body_end: _Env,
        terminated: str,
        statement: tree_sitter_extract.Statement,
        breaks: list[_Env],
    ) -> _Env:
        """State after a loop: zero iterations (``before``) or the end of some
        iteration (``body_end`` after the update clause), merged by intersection.

        A ``break`` (or a body that always terminates) can leave the loop from
        an arbitrary point, so only the conservative "kill everything assigned"
        state is kept for value facts in that case. Resource state (``held``)
        is a may-fact and is carried out of every exit, including ``break``.
        """
        assigned = self._assigned_names(statement.body) | self._assigned_names(statement.post)
        assigned |= {_norm(t) for t in statement.targets}
        exits = [body_end, *breaks]
        if terminated or self._has_break(statement.body):
            after = before.copy()
            for name in assigned:
                after.kill(name)
        else:
            iterated = body_end
            if statement.post:
                iterated, _ = self.walk(statement.post, body_end.copy())
            after = before.merge(iterated)
            if statement.kind == "for" and statement.condition:
                after = self._apply_condition(after, statement.condition, False)
        for env in exits:
            after.held |= {
                (h[0], h[1], "") if len(h) == 3 and h[2] in assigned else h
                for h in env.held
            }
        return after

    def _has_break(self, statements: tuple[tree_sitter_extract.Statement, ...]) -> bool:
        """True when a ``break`` / ``continue`` / ``goto`` appears anywhere in
        ``statements`` (nested constructs included, conservatively)."""
        for statement in statements:
            if statement.kind in {"terminate", "break", "continue", "goto"}:
                return True
            if statement.kind == "closure":
                continue
            if (
                self._has_break(statement.init)
                or self._has_break(statement.body)
                or self._has_break(statement.orelse)
                or self._has_break(statement.post)
            ):
                return True
        return False

    def _contains_break_statement(
        self, statements: tuple[tree_sitter_extract.Statement, ...]
    ) -> bool:
        """True when an actual ``break`` statement appears anywhere inside."""
        for statement in statements:
            if statement.kind == "break":
                return True
            if statement.kind == "closure":
                continue
            if any(
                self._contains_break_statement(nested)
                for nested in (
                    statement.init,
                    statement.body,
                    statement.orelse,
                    statement.post,
                )
            ):
                return True
        return False

    def _has_carried_label(self, statement: tree_sitter_extract.Statement) -> bool:
        if (
            statement.labeled
            and statement.label
            and self.goto_carried.get(statement.label)
        ):
            return True
        if statement.kind == "block" and statement.stacked_label:
            return any(self._has_carried_label(part) for part in statement.body)
        return False

    def _contains_backward_target_label(
        self, statements: tuple[tree_sitter_extract.Statement, ...]
    ) -> bool:
        for statement in statements:
            if statement.labeled and statement.label in self._backward_havoc:
                return True
            if any(
                self._contains_backward_target_label(nested)
                for nested in (
                    statement.init,
                    statement.body,
                    statement.orelse,
                    statement.post,
                )
            ):
                return True
        return False

    def _range(self, statement: tree_sitter_extract.Statement, env: _Env) -> _Env:
        assigned = self._assigned_names(statement.body) | {_norm(t) for t in statement.targets}
        loop_env = env.copy()
        for name in assigned:
            loop_env.kill(name)
        self._keep_nil_maps(loop_env, env, statement.body)
        iterable = _norm(statement.values[0]) if statement.values else ""
        if (
            statement.targets
            and iterable
            and re.fullmatch(_IDENT, iterable)
            and env.is_sequence(iterable)
        ):
            index = _norm(statement.targets[0])
            if index != "_" and self._reliable(index) and self._reliable(iterable):
                loop_env.nonneg.add(index)
                loop_env.add_lt_len(index, iterable)
                if len(statement.targets) >= 2:
                    loop_env.kill(_norm(statement.targets[1]))
        self.break_targets.append([])
        body_end, terminated = self.walk(statement.body, loop_env)
        breaks = self.break_targets.pop()
        return self._loop_exit(env, body_end, terminated, statement, breaks)

    def _switch(self, statement: tree_sitter_extract.Statement, env: _Env) -> tuple[_Env, str]:
        base = env.copy()
        if statement.init:
            base, _ = self.walk(statement.init, base)
        if statement.condition:
            self._check_uninit_text(statement.condition, statement.start, base)
            self._check_transition_text(statement.condition, statement.start, base)
            self._note_output_args(statement.condition, base)
        outgoing: list[_Env] = []
        has_default = False
        previous_conditions: list[str] = []
        tag = _norm(statement.condition)
        case_values: list[str] = []
        carried: _Env | None = None
        exits: list[str] = []
        self.break_targets.append([])
        for case in statement.body:
            for value in case.values:
                self._check_uninit_text(value, case.start, base)
                self._check_transition_text(value, case.start, base)
                self._note_output_args(value, base)
            if not case.values or statement.operator == "select":
                # ``select`` comm clauses (``case <-ch:`` / ``case ch <- v:``)
                # split channel and value into ``values`` — the send's
                # ``name <-`` operator only survives whole in the clause
                # text, so scan it for closed transitions too.
                clause = re.match(r"^\s*case\s+(.+?)\s*:", case.text)
                if clause:
                    self._check_transition_text(clause.group(1), case.start, base)
                    self._note_output_args(clause.group(1), base)
            case_env = base.copy()
            if case.kind == "default":
                has_default = True
                if statement.has_tag and tag:
                    for value in case_values:
                        case_env = self._apply_condition(case_env, f"{tag} != {value}", True)
                elif not statement.has_tag:
                    for condition in previous_conditions:
                        case_env = self._apply_condition(case_env, condition, False)
            elif case.kind == "case":
                if statement.has_tag and tag:
                    if len(case.values) == 1:
                        case_env = self._apply_condition(case_env, f"{tag} == {case.values[0]}", True)
                    elif case.values and all(
                        (v := base.value_of(value, self.constants)) is not None and v != 0
                        for value in case.values
                    ):
                        case_env = self._apply_condition(case_env, f"{tag} != 0", True)
                    case_values.extend(case.values)
                elif not statement.has_tag and case.values:
                    for condition in previous_conditions:
                        case_env = self._apply_condition(case_env, condition, False)
                    condition = " || ".join(case.values)
                    case_env = self._apply_condition(case_env, condition, True)
                    previous_conditions.append(condition)
            if carried is not None:
                # ``fallthrough`` from the previous case enters this body
                # without this case's selector guard.
                case_env = case_env.merge(carried)
                carried = None
            case_env, terminated = self.walk(case.body, case_env)
            if terminated == "fallthrough":
                carried = case_env
            elif not terminated:
                outgoing.append(case_env)
            else:
                exits.append(terminated)
        if carried is not None:
            outgoing.append(carried)
        outgoing.extend(self.break_targets.pop())
        if not has_default:
            outgoing.append(base.copy())
        if not outgoing:
            return base, _join_termination(*exits)
        merged = outgoing[0]
        for other in outgoing[1:]:
            merged = merged.merge(other)
        if statement.init:
            shadowed = {
                _norm(target)
                for init in statement.init
                if init.kind == "define"
                for target in init.targets
            }
            # Names written while a ``:=`` binding was in scope are the
            # inner binding's — only ``=`` init writes and case-body
            # writes to other names can mutate outer state.
            changed = (
                self._assigned_names(
                    tuple(s for s in statement.init if s.kind != "define")
                    + statement.body
                )
                - shadowed
            )
            for init in statement.init:
                if init.kind != "define":
                    # ``=`` writes target the outer binding — they
                    # persist past the switch.
                    continue
                for name in self._assigned_names((init,)):
                    # A ``:=`` init binding is scoped to the switch:
                    # the inner facts die with it and an outer binding
                    # of the same name regains its pre-switch state.
                    merged.kill(name)
                    _copy_name_facts(merged, env, name, changed)
        return merged, ""

    # -- assignments -----------------------------------------------------

    def _var(self, statement: tree_sitter_extract.Statement, env: _Env) -> None:
        if not statement.targets:
            # A grouped ``var (`` block: the extractor reports no targets, so
            # parse the inner specs line-wise (``name T`` / ``name T = v`` /
            # ``name = v`` / ``name, name T``).
            for name, type_text, value in self._grouped_var_specs(statement.text):
                self._var_one(name, type_text, value, env)
            return
        types = statement.operator.split("|") if statement.operator else []
        declarations = [
            (
                name,
                _norm(types[index]) if index < len(types) else "",
                statement.values[index] if index < len(statement.values) else "",
            )
            for index, name in enumerate(statement.targets)
        ]
        if len(declarations) > 1:
            # One VarSpec's initializers are evaluated before any of its new
            # bindings enter scope: ``var d, x = 1, 1/d`` reads the outer
            # ``d``, never the ``d`` declared by the same spec. Evaluate each
            # initializer against the pre-declaration environment and merge
            # only the resulting binding facts afterwards.
            pre_env = env.copy()
            evaluated = []
            exact_copy_provenance = {}
            for name, type_text, value in declarations:
                scratch = pre_env.copy()
                self._var_one(name, type_text, value, scratch)
                evaluated.append((name, scratch))
                value_text = _strip_parens(_norm(_strip_go_literals(value)))
                if re.fullmatch(r"[A-Za-z_]\w*", value_text):
                    # A same-spec name on the right still denotes the outer
                    # object. Keep that pre-declaration identity distinct
                    # from the new binding that happens to reuse its name.
                    exact_copy_provenance[name] = ("pre", pre_env.root(value_text))
            for _name, _type_text, value in declarations:
                # Initializer side effects still happen even though the new
                # bindings do not: a bare handle mention can transfer ownership
                # out of this function. Scratches evaluate against the pure
                # pre-state, so apply that conservative escape once here.
                self._escape(value, env)
            declared_names = frozenset(name for name, _type, _value in declarations)
            for name, scratch in evaluated:
                env.kill(name)
                _copy_name_facts(env, scratch, name)
            for alias, root in list(env.aliases.items()):
                # An alias to a same-named outer slice cannot be represented
                # after the shadowing binding lands. Never link it to the new
                # binding: equal-length facts would otherwise flow backwards
                # from the outer object into the new empty slice.
                if alias in declared_names and root in declared_names:
                    alias_provenance = exact_copy_provenance.get(alias)
                    root_provenance = exact_copy_provenance.get(root)
                    if alias_provenance is None or alias_provenance != root_provenance:
                        del env.aliases[alias]
            return
        for name, type_text, value in declarations:
            self._var_one(name, type_text, value, env)

    @staticmethod
    def _grouped_var_specs(text: str) -> list[tuple[str, str, str]]:
        inner = re.sub(r"^var\s*\(", "", text.strip(), count=1)
        inner = inner.rsplit(")", 1)[0] if ")" in inner else inner
        specs: list[tuple[str, str, str]] = []
        for line in inner.splitlines():
            line = line.strip().rstrip(";")
            spec = re.match(rf"^({_IDENT}(?:\s*,\s*{_IDENT})*)\s+(.+?)(?:\s*=\s*(.+))?$", line)
            if not spec:
                continue
            names = [n.strip() for n in spec.group(1).split(",")]
            type_text, _, value = "", "", spec.group(3) or ""
            tail = spec.group(2).strip()
            if "=" in tail:
                type_text, _, value = tail.partition("=")
            elif tail:
                type_text = tail
            for name in names:
                specs.append((name, type_text.strip(), value.strip()))
        return specs

    def _var_one(self, name: str, type_text: str, value: str, env: _Env) -> None:
        type_text = _norm(type_text)
        value_key = _strip_parens(_norm(_strip_go_literals(value))) if value else ""
        if value and value_key != "nil":
            if _root_name(name) in {
                _root_name(token) for token in re.findall(_IDENT, value)
            }:
                # ``var f = f`` reads the pre-declaration binding —
                # evaluate it before the declaration's own kill.
                scratch = env.copy()
                if value_key != _norm(name):
                    scratch.kill(name)
                    # ``var f = bufio.NewReader(f)`` wraps the resource
                    # but does not close it — keep its held tracking on
                    # the shadowed name so the open file still reports.
                    # Only file-side entries transfer: a channel, map or
                    # mutex write replaces the object itself.
                    scratch.held |= {
                        h for h in env.held
                        if h[1] == name
                        and h[0] in {"file", "closed_file", "deferred"}
                    }
                    reslice_inner = re.match(
                        rf"^{re.escape(_norm(name))}\[(.*)\]$", _norm(value)
                    )
                    reslice_inner_text = (
                        _strip_go_literals(reslice_inner.group(1))
                        if reslice_inner
                        else ""
                    )
                    reslice = (
                        reslice_inner
                        and _reslice_inner(reslice_inner_text)
                    )
                    if reslice:
                        # ``s = s[lo:hi]`` keeps the same backing — its
                        # nil state survives even though bounds facts are
                        # gone.
                        scratch.held |= {
                            h for h in env.held if h[1] == name
                        }
                        if name in env.slices:
                            scratch.slices.add(name)
                # The declaration still replaces the outer binding —
                # drop its facts from ``env`` before the copy-back so
                # stale entries cannot survive ``setdefault``.
                env.kill(name)
                self._define(name, value, scratch)
                _copy_name_facts(env, scratch, name)
                return
            env.kill(name)
            self._define(name, value, env)
            return
        env.kill(name)
        if not self._reliable(name):
            return
        kind = _nilable_kind(type_text)
        if kind is not None:
            env.nilable[name] = kind
            env.held.add((kind, name))
            if kind == "uninit_slice":
                env.slices.add(name)
        elif type_text in _MUTEX_TYPES:
            env.held.add(("mutex_unlocked", name))
        elif type_text in _GO_INT_TYPES:
            env.set_const(name, 0)
        elif type_text.startswith("[") or type_text == "string":
            env.slices.add(name)
            fixed = re.match(r"^\[(\w+)\]", type_text)
            if fixed:
                size = env.value_of(fixed.group(1), self.constants)
                if size is not None and size >= 1:
                    env.set_len_ge(name, size)

    def _assign(self, statement: tree_sitter_extract.Statement, env: _Env) -> None:
        targets = [_norm(t) for t in statement.targets]
        values = list(statement.values)
        if statement.operator not in {"=", ":="}:
            for target in targets:
                env.defined.add(_root_name(target))
                keep_nonneg = (
                    target in env.nonneg
                    and len(values) == 1
                    and (
                        statement.operator in {">>=", "&="}
                        and self._nonneg_value(values[0], env)
                        or statement.operator in {"+=", "*=", "<<=", "|=", "^="}
                        and self._length_bounded(target, env)
                        and env.value_of(values[0], self.constants) is not None
                        and env.value_of(values[0], self.constants) >= 0
                    )
                )
                env.kill(target)
                if keep_nonneg:
                    env.nonneg.add(target)
            return
        for target in targets:
            if target == "_":
                continue
            # ``m[k] = v`` on a nil map panics.
            index_match = re.match(rf"^({_IDENT})\[", target)
            if index_match and ("nilmap", index_match.group(1)) in env.held:
                self.issues.append(
                    DataflowIssue("nil_map_write", index_match.group(1), statement.text, statement.start)
                )
        # Values are evaluated before any target is written.
        pending: list[tuple[str, str]] = []
        if len(targets) == len(values):
            pending = list(zip(targets, values))
        pre_env = env.copy()
        target_roots = {
            _root_name(_norm(target)) for target in targets if target != "_"
        }
        # A fact about a rewritten target text is stale — an element
        # write (``d[i] = v``) kills ``d[i]`` facts — but it does not
        # rewrite the container, so the root name alone is not included.
        all_targets = {_norm(target) for target in targets if target != "_"}
        for target in targets:
            if target != "_":
                env.kill(target)
                if statement.operator == "=":
                    # ``=`` writes the name; ``:=`` on a contract-referenced
                    # named result shadows it instead, so it must not count.
                    # Reassigning an output param itself (``out = &x``) does
                    # not write its pointee, so only ``*out`` / ``out.f`` /
                    # ``out[i]`` targets establish it.
                    root = _root_name(target)
                    if not (target == root and root in self.contract_outputs):
                        env.defined.add(root)
                if not re.fullmatch(_IDENT, target):
                    root = _root_name(target)
                    if target.startswith("*"):
                        env.kill(root)
        if len(targets) >= 2 and len(values) == 1:
            self._open_resource(targets, values[0], env)
        if len(targets) >= 1 and len(values) == 1 and len(targets) != len(values):
            self._escape(values[0], env)
            return
        for target, value in pending:
            if target == "_" or not re.fullmatch(_IDENT, target):
                self._escape(value, env)
                continue
            if target_roots & {
                _root_name(token) for token in re.findall(_IDENT, value)
            }:
                # The value reads a name this assignment also writes
                # (``f = f``, ``a, b = b, a``) — evaluate it against
                # the pre-assignment state the kills already erased.
                scratch = pre_env.copy()
                if _norm(value) != _norm(target):
                    # A pure ``f = f`` is a no-op: ``f``'s own facts are
                    # what the value reads, so they must survive.
                    scratch.kill(target)
                    # A self-wrap (``f = bufio.NewReader(f)``) leaves the
                    # wrapped resource open — keep its held tracking.
                    # Only file-side entries transfer: a channel, map or
                    # mutex write replaces the object itself.
                    scratch.held |= {
                        h for h in pre_env.held
                        if h[1] == target
                        and h[0] in {"file", "closed_file", "deferred"}
                    }
                    reslice_inner = re.match(
                        rf"^{re.escape(_norm(target))}\[(.*)\]$",
                        _norm(value),
                    )
                    reslice_inner_text = (
                        _strip_go_literals(reslice_inner.group(1))
                        if reslice_inner
                        else ""
                    )
                    reslice = (
                        reslice_inner
                        and _reslice_inner(reslice_inner_text)
                    )
                    if reslice:
                        # ``s = s[lo:hi]`` keeps the same backing — its
                        # nil state survives even though bounds facts are
                        # gone.
                        scratch.held |= {
                            h for h in pre_env.held if h[1] == target
                        }
                        if target in pre_env.slices:
                            scratch.slices.add(target)
                self._define(target, value, scratch)
                # Every other pending target is being rewritten — a
                # fact that mentions it (``i < len(s)`` after
                # ``i, s = i, s[:1]``) no longer describes the new state.
                _copy_name_facts(
                    env, scratch, target, all_targets - {_norm(target)}
                )
                self._escape(value, env)
                continue
            self._define(target, value, env)
            if _norm(value) == "nil" and target in env.nilable:
                # ``p = nil`` re-zeroes a nil-able name instead of clearing it.
                env.held.add((env.nilable[target], target))

    def _open_resource(self, targets: list[str], value: str, env: _Env) -> None:
        if not _OPEN_CALLS.match(value.strip()):
            return
        *handles, err = targets
        err = err if re.fullmatch(_IDENT, err) and err != "_" else ""
        for handle in handles:
            if handle == "_" or not re.fullmatch(_IDENT, handle) or not self._reliable(handle):
                continue
            env.held.add(("file", handle, err))
            # Open calls return pointers — a later ``f = nil`` re-marks it.
            env.nilable[handle] = "uninit_ptr"

    def _escape(self, value: str, env: _Env) -> None:
        """Forget open handles that are passed on / stored (ownership transfer).

        A bare mention of the handle that is not a method call on it
        (``process(f)``, ``s.file = f``, ``return f``) means the current
        function may no longer own the resource, so no leak is reported.
        """
        stripped = _strip_borrowing_calls(_strip_go_literals(value))
        for held in list(env.held):
            if held[0] == "file" and re.search(
                rf"(?<![\w.]){re.escape(held[1])}(?![\w])(?!\s*\.)", stripped
            ):
                env.held.discard(held)

    @staticmethod
    def _nonneg_value(value: str, env: _Env) -> bool:
        text = _norm(value)
        literal = _parse_int(text)
        if literal is not None:
            return literal >= 0
        return text in env.nonneg or text in env.consts and env.consts[text] >= 0
    def _define(self, target: str, value: str, env: _Env) -> None:
        # Strip comments before whitespace normalization: otherwise a newline
        # that ends a ``//`` comment disappears first and the comment swallows
        # the rest of the expression (including a slice colon on the next line).
        text = _strip_parens(_norm(_strip_go_literals(value)))
        self._escape(value, env)
        if not self._reliable(target):
            return
        # Record the nil-able *type* of the target so a later ``x = nil``
        # re-marks it even when this assignment produced a non-nil value.
        nilable: str | None = None
        if text.startswith(("make(chan", "make(<-chan")):
            nilable = "uninit_chan"
        elif text.startswith(("make(map[", "map[")):
            nilable = "nilmap"
        elif text.startswith(("make([", "[]")) or _SLICE_EXPR.match(text):
            nilable = "uninit_slice"
        elif text.startswith("&") or text.startswith("new("):
            nilable = "uninit_ptr"
        elif re.fullmatch(_IDENT, text) and text in env.nilable:
            nilable = env.nilable[text]
        if nilable is not None:
            env.nilable[target] = nilable
        slice_source = re.match(rf"^({_IDENT})\[(.*)\]$", text)
        slice_inner = (
            _strip_go_literals(slice_source.group(2))
            if slice_source
            else ""
        )
        if (
            slice_source
            and slice_source.group(1) != target
            and _reslice_inner(slice_inner)
        ):
            # ``x := s[lo:hi]`` re-slices the same backing — the result is
            # nil exactly when the source is, so its nil state carries.
            # ``m["a:b"]`` is a map index, not a reslice.
            source = slice_source.group(1)
            for h in tuple(env.held):
                if h[1] == source and h[0] in _NILABLE_HELD:
                    env.held.add((h[0], target))
            if source in env.slices:
                env.slices.add(target)
            if source in env.nonnil:
                env.nonnil.add(target)
        if text.endswith("(nil)"):
            # ``x := (*T)(nil)`` / ``x = T(nil)`` — an explicit nil cast.
            kind = _nilable_kind(text[: -len("(nil)")].lstrip("(").rstrip(")"))
            if kind is not None:
                env.nilable[target] = kind
                env.held.add((kind, target))
                if kind == "uninit_slice":
                    env.slices.add(target)
                return
            # otherwise an ordinary ``f(nil)`` call — normal handling below
        if _MUTEX_VALUE.match(text):
            env.nonnil.add(target)
            env.held.add(("mutex_unlocked", target))
            if text.startswith(("&", "new(")):
                # ``&sync.Mutex{}`` / ``new(sync.Mutex)`` produce ``*Mutex``.
                env.nilable[target] = "uninit_mutex"
            return
        constant = env.value_of(text, self.constants)
        if constant is not None:
            env.set_const(target, constant)
            return
        # ``x := len(c)`` (or ``len(c) + delta``) makes ``x`` an alias of the
        # container's length — the same fact ``_assign`` records for ``=``.
        length = _Facts(
            env,
            self.constants,
            self.named_integer_types,
            self.index_types,
        )._length_of(text)
        if length is not None and self._reliable(length[0]):
            container, delta = length
            env.len_values[target] = (container, delta)
            if delta >= 0:
                env.nonneg.add(target)
            if delta <= -1:
                env.add_lt_len(target, container)
                if env.min_len(container) + delta >= 0:
                    env.nonneg.add(target)
            return
        # Halving a sum that is bounded by ``2 * len(C)`` — e.g. the
        # binary-search midpoint ``m := int(uint(lo+hi) >> 1)`` where the loop
        # invariant gives ``lo < hi == len(arr)`` — yields an index still in
        # bounds for ``C`` (the strict side keeps the sum below ``2*len``).
        halving = re.match(r"^(.+?)(>>|/)(\w+)$", _strip_parens(_strip_int_casts(text)))
        if halving:
            num_text, op, amount_text = halving.groups()
            amount = env.value_of(amount_text, self.constants)
            divisor_ok = amount is not None and (
                (op == ">>" and amount >= 1) or (op == "/" and amount >= 2)
            )
            terms = [
                _strip_parens(term)
                for term in _split_top_level(_strip_parens(num_text), "+")
            ]
            if divisor_ok and len(terms) == 2:
                # Every term must be bounded by the SAME container and at
                # least one must be strict (``< len``); a term with no bound
                # makes the sum unbounded.
                loose: list[set[str]] = []
                strict: list[set[str]] = []
                ok = True
                for term in terms:
                    if term not in env.nonneg and env.consts.get(term, -1) < 0:
                        ok = False
                        break
                    strict_set = {c for i, c in env.lt_len if i == term}
                    loose_set = set(strict_set)
                    bound = env.len_values.get(term)
                    if bound is not None and bound[1] == 0:
                        loose_set |= {bound[0]}
                    if not loose_set:
                        ok = False
                        break
                    loose.append(loose_set)
                    strict.append(strict_set)
                if ok:
                    common = loose[0] & loose[1]
                    for container in common:
                        if any(container in s for s in strict):
                            env.nonneg.add(target)
                            env.add_lt_len(target, container)
                            return
        if _NONNIL_ERROR_CALLS.match(text) and _is_whole_call(text):
            # ``errors.New`` / ``fmt.Errorf`` never return nil — an
            # ``err`` rewritten with one still proves the open failed.
            env.nonnil.add(target)
            return
        if _NONNEG_CALLS.match(text) and _is_whole_call(text):
            env.nonneg.add(target)
            return
        # ``_norm`` erased the whitespace that separates ``chan`` from
        # its element type (``chan int`` → ``chanint``), so the cast is
        # matched on the raw value where ``channel(ch)`` stays distinct.
        chan_cast = re.match(
            r"^\(?\s*(?:<-)?chan(?:<-\s*|\s+)[^()]*\)?\s*\((.+)\)$",
            value.strip(),
        )
        if chan_cast and re.fullmatch(_IDENT, chan_cast.group(1)):
            # ``chan<- int(ch)`` restricts only the compile-time
            # direction — the runtime value is the same channel, so
            # closed/nil state carries over verbatim.
            env.copy_facts(chan_cast.group(1), target)
            return
        cast = _CAST.match(text)
        if cast:
            inner_value = env.value_of(cast.group(1), self.constants)
            if inner_value is not None:
                env.set_const(target, inner_value)
            elif text.split("(", 1)[0] in GO_UNSIGNED_TYPES:
                env.nonneg.add(target)
            # A conversion of a non-constant may wrap or change sign, so no other
            # fact survives it.
            return
        if re.fullmatch(_IDENT, text) and text != "nil":
            env.copy_facts(text, target)
            env.aliases[target] = env.root(text)
            if env.is_sequence(text):
                env.slices.add(target)
            return
        if text.startswith("[") or _SLICE_EXPR.match(text) or text.startswith("make(["):
            env.slices.add(target)
        if text.startswith("&"):
            env.nonnil.add(target)
            return
        if _COMPOSITE.match(text) or text.startswith(("make(", "new(")):
            env.nonnil.add(target)
            make_len = _MAKE_LEN.match(text)
            if make_len:
                env.aliases[target] = env.root(make_len.group(1))
                return
            make_size = _MAKE_SIZE.match(text)
            if make_size:
                size = env.value_of(make_size.group(1), self.constants)
                if size is not None and size >= 1:
                    env.set_len_ge(target, size)
                elif make_size.group(1) in env.nonzero and make_size.group(1) in env.nonneg:
                    env.set_len_ge(target, 1)
                elif make_size.group(1) in env.len_values:
                    container, delta = env.len_values[make_size.group(1)]
                    if delta == 0:
                        env.aliases[target] = env.root(container)
                return
            grow = _MAKE_GROW.match(text)
            if grow:
                # ``xs = make([]T, n+k)`` with ``n >= 0`` and ``k >= 1``: ``xs[n]`` is valid.
                index, delta = grow.groups()
                delta_value = env.value_of(delta, self.constants)
                if (
                    delta_value is not None
                    and delta_value >= 1
                    and (index in env.nonneg or env.consts.get(index, -1) >= 0)
                ):
                    env.set_len_ge(target, 1)
                    env.add_lt_len(index, target)
                return
            literal = _SLICE_LITERAL.match(value.strip())
            if literal:
                elements = [part for part in _split_top_level(literal.group(1), ",") if part.strip()]
                if elements:
                    env.set_len_ge(target, len(elements))
            return
        length = _Facts(
            env,
            self.constants,
            self.named_integer_types,
            self.index_types,
        )._length_of(text)
        if length is not None:
            container, delta = length
            if self._reliable(container):
                env.len_values[target] = (container, delta)
                if delta >= 0:
                    env.nonneg.add(target)
                if delta <= -1:
                    env.add_lt_len(target, container)
                    if env.min_len(container) + delta >= 0:
                        env.nonneg.add(target)
            return
        div = _LEN_DIV.match(text)
        if div:
            divisor = env.value_of(div.group(2), self.constants)
            if divisor is not None and divisor >= 1:
                env.nonneg.add(target)
                if divisor >= 2 or ">>" in text:
                    if env.min_len(div.group(1)) >= 1:
                        env.add_lt_len(target, div.group(1))
            return
        paren = _PAREN_LEN_ARITH.match(text)
        if paren:
            container, sign, delta_text, divisor_text = paren.groups()
            delta = env.value_of(delta_text, self.constants)
            divisor = env.value_of(divisor_text, self.constants)
            if delta is not None and divisor is not None and divisor >= 1:
                if sign == "-":
                    delta = -delta
                if delta <= -1:
                    env.add_lt_len(target, container)
                    if env.min_len(container) + delta >= 0:
                        env.nonneg.add(target)
                elif delta == 0 and divisor >= 2 and env.min_len(container) >= 1:
                    env.add_lt_len(target, container)
                    env.nonneg.add(target)
                elif delta >= 0:
                    env.nonneg.add(target)
            return
        mod_len = _MOD_LEN.match(text)
        if mod_len:
            dividend, container = mod_len.groups()
            # ``x % len(xs)`` panics when ``xs`` is empty, so the index is only
            # in range once the container is known non-empty on this path.
            if (dividend in env.nonneg or env.consts.get(dividend, -1) >= 0) and (
                env.min_len(container) >= 1 or f"len({container})" in env.nonzero
            ):
                env.nonneg.add(target)
                env.add_lt_len(target, container)
            return
        mod_const = _MOD_CONST.match(text)
        if mod_const:
            dividend, modulus = mod_const.groups()
            modulus_value = env.value_of(modulus, self.constants)
            if (dividend in env.nonneg or env.consts.get(dividend, -1) >= 0) and (
                modulus_value is None or modulus_value > 0
            ):
                env.nonneg.add(target)
            return
        bit_and = _BIT_AND.match(text)
        if bit_and:
            mask = env.value_of(bit_and.group(2), self.constants)
            if mask is not None and mask >= 0:
                env.nonneg.add(target)
            return
        arith = _SIMPLE_ARITH.match(text)
        if arith:
            left, op, right = arith.groups()
            right_value = env.value_of(right, self.constants)
            left_nonneg = left in env.nonneg or env.consts.get(left, -1) >= 0
            # ``+`` / ``*`` keep the sign only when the result provably cannot
            # wrap: the left operand is bounded by a sequence length (or is a
            # constant) and the right operand is a non-negative constant.
            if (
                op in {"+", "*"}
                and left_nonneg
                and right_value is not None
                and right_value >= 0
                and (left in env.consts or self._length_bounded(left, env))
            ):
                env.nonneg.add(target)
                if op == "+" and (
                    left in env.nonzero or (right_value is not None and right_value >= 1) or right in env.nonzero
                ):
                    env.nonzero.add(target)
                if op == "*" and left in env.nonzero and (
                    (right_value is not None and right_value >= 1) or right in env.nonzero
                ):
                    env.nonzero.add(target)
            elif op == "-" and right_value is not None and right_value >= 1 and left_nonneg and left in env.nonzero:
                if left in env.len_values:
                    container, delta = env.len_values[left]
                    env.len_values[target] = (container, delta - right_value)
                    env.add_lt_len(target, container)
                if right_value == 1:
                    env.nonneg.add(target)
                    for index, container in list(env.lt_len):
                        if index == left:
                            env.add_lt_len(target, container)
            elif op == "/" and left_nonneg and right_value is not None and right_value >= 1:
                env.nonneg.add(target)
                if right_value >= 2:
                    for index, container in list(env.lt_len):
                        if index == left:
                            env.add_lt_len(target, container)
            return

    # -- expressions / resources ----------------------------------------

    def _expression(self, value: str, env: _Env, offset: int = 0) -> None:
        match = re.match(r"^(&?[A-Za-z_][\w.]*)\.(Lock|RLock|Unlock|RUnlock|Close)\s*\(\s*\)$", value.strip())
        if match:
            subject, method = match.group(1).lstrip("&"), match.group(2)
            if not self._reliable(subject):
                return
            if method in _LOCK_METHODS:
                if ("lock", subject) in env.held and method == "Lock":
                    self.issues.append(
                        DataflowIssue("double_lock", subject, value.strip(), offset)
                    )
                if ("uninit_mutex", subject) not in env.held:
                    # A nil *Mutex panics inside Lock — it is never held.
                    env.held.add(("lock", subject))
                env.held.discard(("mutex_unlocked", subject))
            else:
                self._release(value, env, deferred=False, offset=offset)
            return
        close_call = re.match(r"^close\s*\(\s*([\w.]+)\s*\)\s*$", value.strip())
        if close_call:
            # ``close(ch)`` panics on a nil channel and on an already-closed
            # channel; afterwards ``ch <- v`` / ``close(ch)`` panic.
            subject = close_call.group(1)
            if ("uninit_chan", subject) in env.held:
                self.issues.append(
                    DataflowIssue("close_nil_channel", subject, value.strip(), offset)
                )
            elif ("closed_chan", subject) in env.held:
                self.issues.append(
                    DataflowIssue(
                        "send_on_closed_channel", subject, value.strip(), offset
                    )
                )
            for alias in self._alias_cluster(subject, env):
                env.held.add(("closed_chan", alias))
                env.held.discard(("uninit_chan", alias))
            return
        self._escape(value, env)

    @staticmethod
    def _alias_cluster(name: str, env: _Env) -> set[str]:
        """All names sharing ``name``'s alias root — a terminal transition
        (``x.Close()`` / ``close(x)``) applies to every alias of the handle."""
        root = env.root(name)
        return {name, root} | {a for a in env.aliases if env.root(a) == root}

    def _release(
        self,
        value: str,
        env: _Env,
        *,
        deferred: bool,
        offset: int = 0,
        at_return: bool = True,
    ) -> None:
        match = re.match(r"^(&?[A-Za-z_][\w.]*)\.(Unlock|RUnlock|Close)\s*\(", value.strip())
        if not match:
            if deferred:
                # ``defer func() { ... }()`` / ``defer cleanup(f)`` — treat any
                # resource mentioned as released to stay conservative (not for
                # ``go``, which may never run before return). A
                # deferred ``close(ch)`` on a nil channel still panics at
                # return, so it is reported even here.
                for held in list(env.held):
                    if (
                        held[0] in {"uninit_chan", "closed_chan"}
                        and re.search(
                            rf"\bclose\s*\(\s*{re.escape(held[1])}\s*\)", value
                        )
                    ):
                        self.issues.append(
                            DataflowIssue(
                                "close_nil_channel" if held[0] == "uninit_chan"
                                else "send_on_closed_channel",
                                held[1],
                                value.strip(),
                                offset,
                            )
                        )
                    elif (
                        at_return
                        and held[0] not in _NILABLE_HELD | {
                            "closed_file", "closed_chan", "mutex_unlocked"
                        }
                        and re.search(
                            rf"(?<![\w.]){re.escape(held[1])}(?![\w])", value
                        )
                    ):
                        # ``closed_*`` states are terminal and ``mutex_unlocked``
                        # is a may-fact — a deferred call cannot make them
                        # provably false, so all three survive the discard.
                        env.held.discard(held)
            else:
                self._escape(value, env)
            return
        subject = match.group(1).lstrip("&")
        if deferred:
            if at_return:
                env.held.add(("deferred", subject))
            if (
                match.group(2) in {"Unlock", "RUnlock"}
                and ("mutex_unlocked", subject) in env.held
            ):
                # ``defer mu.Unlock()`` on an unlocked mutex panics at return
                # (``go`` runs it in a goroutine — the panic is the same).
                self.issues.append(
                    DataflowIssue("unlock_of_unlocked", subject, value.strip(), offset)
                )
            return
        was_unlocked = ("mutex_unlocked", subject) in env.held
        # ``Unlock``/``Close`` end the state but never initialise the variable
        # itself, so nil-able markers (``var f *os.File`` stays nil) survive.
        env.held = {
            h for h in env.held if h[1] != subject or h[0] in _NILABLE_HELD
        }
        if match.group(2) == "Close":
            for alias in self._alias_cluster(subject, env):
                env.held.add(("closed_file", alias))
        else:
            # A successful ``Unlock`` leaves the mutex unlocked no matter what
            # it was before; unlocking a mutex that is provably-unlocked on
            # *some* merged path panics on that path (may-fact reporting).
            env.held.add(("mutex_unlocked", subject))
            if was_unlocked:
                self.issues.append(
                    DataflowIssue(
                        "unlock_of_unlocked", subject, value.strip(), offset
                    )
                )

    # -- entry -----------------------------------------------------------

    def run(self, seed: _Env | None = None) -> FunctionDataflow:
        env = seed.copy() if seed is not None else _Env()
        final_env, terminated = self.walk(self.tree.statements, env)
        if not terminated:
            # Fall-through end of body: with named results this *is* a return,
            # so contract outputs must still be established on this path.
            self._check_contract_outputs(
                final_env, len(self.body), "(end of function)"
            )
            self._check_resources_at_exit(
                tree_sitter_extract.Statement(kind="end", text="", start=len(self.body)),
                final_env,
                (),
            )
        return_facts: dict[str, PathFacts] = {}
        for key, envs in self.return_facts.items():
            merged = envs[0]
            for other in envs[1:]:
                merged = merged.merge(other)
            return_facts[key] = _freeze(merged)
        return_site_facts: dict[int, PathFacts] = {}
        for offset, envs in self.return_site_facts.items():
            merged = envs[0]
            for other in envs[1:]:
                merged = merged.merge(other)
            return_site_facts[offset] = _freeze(merged)
        expression_facts: dict[tuple[int, int, str], PathFacts] = {}
        for key, envs in self.expression_facts.items():
            merged = envs[0]
            for other in envs[1:]:
                merged = merged.merge(other)
            expression_facts[key] = _freeze(merged)
        construction = control_flow._from_tree(self.body, self.tree)
        return FunctionDataflow(
            constants=dict(self.constants),
            return_facts=return_facts,
            expression_facts=expression_facts,
            issues=tuple(self.issues),
            cfg=construction.graph,
            cfg_gaps=construction.gaps,
            return_site_facts=return_site_facts,
        )


def analyze_function(
    body: str,
    language: str,
    *,
    constants: dict[str, int] | None = None,
    param_names: set[str] | None = None,
    nonneg_names: set[str] | None = None,
    nonzero_names: set[str] | None = None,
    sequence_names: set[str] | None = None,
    contract_results: set[str] | None = None,
    contract_outputs: set[str] | None = None,
    named_integer_types: dict[str, str] | None = None,
    index_types: dict[str, str] | None = None,
) -> FunctionDataflow | None:
    """Return function-local dataflow facts for ``body`` or ``None`` to fall back.

    ``constants`` are package-level constants already resolved by
    :mod:`agent.semantic_safety`; local ``const`` declarations are folded on
    top of them. ``nonneg_names`` (unsigned parameters / variables) and
    ``nonzero_names`` (package-level facts such as a non-empty global slice's
    ``len(xs)``) seed the entry state. Only Go bodies are analysed for now.
    """
    tree = tree_sitter_extract.extract_statements(body, language)
    if tree is None:
        return None
    goto_plan = _forward_goto_plan(tree.statements)
    if goto_plan is None:
        return None
    backward_regions, backward_gotos = goto_plan
    walker = _Walker(
        tree,
        constants or {},
        param_names or set(),
        body,
        contract_results=contract_results,
        contract_outputs=contract_outputs,
        named_integer_types=named_integer_types,
        index_types=index_types,
        backward_regions=backward_regions,
        backward_gotos=backward_gotos,
    )
    seed = _Env()
    seed.nonneg |= {_norm(n) for n in nonneg_names or ()}
    seed.nonzero |= {_norm(n) for n in nonzero_names or ()}
    seed.slices |= {_norm(n) for n in sequence_names or ()}
    try:
        result = walker.run(seed)
        if walker._skipped_backward_target:
            return None
        return result
    except RecursionError:
        return None

"""Cross-validate Mumei specifications (.mm) against implementation code.

Detects semantic gaps where the specification is stronger, weaker, or
contradicts the implementation.  Also detects spec drift from proof
certificate content-hash changes and computes coverage of spec atoms
against implementation functions.

Typical usage::

    from agent.strategies.cross_validation_strategy import CrossValidator

    validator = CrossValidator()
    report = validator.validate_spec_vs_impl(
        spec_path="contracts.mm",
        impl_path="src/lib.rs",
        language="rust",
    )
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent.clause_provenance import (
    all_inference_provenance,
    function_clause_provenance,
)
from agent.python_symbols import python_method_aliases
from agent.strategies.cross_validation_strategy_helpers import (
    _ATOM_DEF_RE,
    _ENSURES_RE,
    _GO_FUNC_RE,
    _PYTHON_FUNC_RE,
    _REQUIRES_RE,
    _RUST_FUNC_RE,
    _TS_ARROW_RE,
    _TS_FUNC_RE,
    _canonical_language,
    _canonical_symbol,
    _extract_function_body,
    _extract_functions,
    _extract_spec_atoms,
    _python_body_source,
    _python_scoped_functions,
)


def _is_short_native_or_wrapper_body(body: str) -> bool:
    """Return True when ``body`` is a short call/return wrapper without local logic.

    Constant-time helpers, forwarded calls, and other native wrappers often
    have non-trivial safety ``requires`` (e.g. slice-length bounds) while the
    body itself is just a single statement. Such cases should not be reported
    as "spec stronger than implementation".
    """
    text = body.strip()
    if not text:
        return True
    # Bodies with control flow are doing real validation/processing.
    if re.search(r"\b(if|for|while|switch|range)\b", text, re.IGNORECASE):
        return False
    # A wrapper is usually one or two non-comment lines.
    code_lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("//")]
    if len(code_lines) > 2:
        return False
    return True


# ``return`` is deliberately absent: a trailing ``return balance - amount``
# mentions the precondition's identifiers without guarding anything.
_GUARD_STATEMENT_RE = re.compile(
    r"\b(if|elif|assert|raise|match|guard|require|ensure|throw|panic!|except)\b"
)
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TYPE_CONVERSION_IDENTIFIERS = {
    "int", "int8", "int16", "int32", "int64", "int128", "int256",
    "uint", "uint8", "uint16", "uint32", "uint64", "uint128", "uint256",
    "i8", "i16", "i32", "i64", "i128",
    "u8", "u16", "u32", "u64", "u128",
    "usize", "isize", "byte", "bytes32", "bool", "string",
}


_CLAUSE_KEYWORDS = {
    "and", "or", "not", "in", "is", "forall", "exists", "implies",
    "true", "false", "True", "False", "None", "Some", "Ok", "Err",
}
_TRIVIAL_REQUIRES = {"", "true", "True", "1"}


def _requires_conditions(requires: str) -> list[str]:
    """Split a requires clause into top-level conjuncts."""
    normalized = requires.replace("&&", " and ")
    parts = re.split(r"\band\b", normalized)
    return [
        part.strip(" ();")
        for part in parts
        if part.strip(" ();") and part.strip() not in _TRIVIAL_REQUIRES
    ]


def _condition_identifiers(condition: str) -> set[str]:
    return {
        token
        for token in _IDENTIFIER_RE.findall(condition)
        if token not in _CLAUSE_KEYWORDS and token not in _TYPE_CONVERSION_IDENTIFIERS
    }


_C_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
# Masks string-literal contents before comment stripping so `"/api/*"` or
# `"a # b"` is never misread as a comment opener. The inner alternation is
# disjoint (`\\.` vs a non-backslash char) so it cannot backtrack
# exponentially on unterminated literals like `'\\\\\\\\`.
_STRING_LITERAL_RE = re.compile(
    r'''(?P<pre>[A-Za-z]{0,3})(?P<q>["'`])(?P<inner>(?:\\.|[^\\])*?)(?P=q)'''
)
def _skip_literal(s: str, j: int) -> int:
    """Index just past the string literal starting at ``s[j]`` —
    ``'``/``"``/`` ` `` (and triple quotes) with ``\\`` escapes; the
    whole literal, so braces inside it do not affect depth."""
    q = s[j]
    if s[j : j + 3] == q * 3:
        end = s.find(q * 3, j + 3)
        return len(s) if end < 0 else end + 3
    k = j + 1
    while k < len(s):
        if s[k] == "\\":
            k += 2
            continue
        if s[k] == q:
            return k + 1
        k += 1
    return len(s)


def _field_end(s: str, j: int) -> int:
    """Index of the ``}`` closing a replacement field whose depth-1 scan
    starts at ``s[j]``; ``len(s)`` when unbalanced. Quotes are skipped so
    ``f"{a if '}}' else b}"`` does not terminate early."""
    depth = 1
    while j < len(s) and depth:
        if s[j] in "'\"`":
            nxt = _skip_literal(s, j)
            # An unterminated "literal" is e.g. a quote inside a regex —
            # treat it as a plain char instead of losing the field.
            j = nxt if nxt < len(s) else j + 1
            continue
        if s[j] == "{":
            depth += 1
        elif s[j] == "}":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return len(s)


def _py_interp_exprs(s: str) -> list[str]:
    """Interpolated expressions of a Python f-string body.

    ``{{``/``}}`` are literal-brace escapes outside a replacement field,
    while braces inside one nest normally — ``f"{x:{w}}"`` yields
    ``x:{w}``, ``f"{{name}}"`` yields nothing, ``f"{{{name}}}"`` yields
    ``name``."""
    exprs: list[str] = []
    i, n = 0, len(s)
    while i < n:
        if s[i : i + 2] in ("{{", "}}"):
            i += 2
            continue
        if s[i] == "{":
            j = _field_end(s, i + 1)
            if j < n:
                exprs.append(s[i + 1 : j])
                i = j + 1
                continue
        i += 1
    return exprs


def _ts_interp_exprs(s: str) -> list[str]:
    """``${...}`` expressions of a template literal, braces nesting.
    ``${{ k: v }}`` yields the object literal ``{ k: v }``; a backslash
    escape before ``$`` is literal text, not an interpolation start."""
    exprs: list[str] = []
    i, n = 0, len(s)
    while i + 1 < n:
        if s[i] == "$" and s[i + 1] == "{":
            # `\${` is literal — an odd run of backslashes escapes the `$`.
            run = 0
            while i - run - 1 >= 0 and s[i - run - 1] == "\\":
                run += 1
            if run % 2 == 1:
                i += 1
                continue
            j = _field_end(s, i + 2)
            if j < n:
                exprs.append(s[i + 2 : j])
                i = j + 1
                continue
        i += 1
    return exprs
# Lines that gate execution (as opposed to `raise`/`throw`/`except`, whose
# strings are error messages) keep interpolation expressions visible:
# `if amount > int(f"{limit}")` really does check `limit`.
_CONDITIONAL_LINE_RE = re.compile(
    r"^\s*(?:if|elif|assert|while|match|guard|require|ensure|when)\b"
)
# A ``key:`` inside a TS object literal — a label, not a variable read.
# The lookbehind keeps ternary values (``cond ? allowed : false``) intact:
# a real key only sits right after ``{`` or ``,``.
_TS_BRACED_GROUP_RE = re.compile(r"\{[^{}]*\}")
_TS_OBJECT_KEY_RE = re.compile(r"(?<=[{,])\s*[A-Za-z_]\w*\s*:")


def _literal_close(s: str, start: int, q: str, is_f: bool) -> int:
    """Index just past the closing quote of a literal whose inner text
    starts at ``s[start]``; ``-1`` when unterminated. For f-strings and
    template literals the close only counts at replacement-field depth 0,
    and literals nested inside a field (or a stray ``'`` in a regex) are
    skipped."""
    k, field_depth, ts = start, 0, q == "`"
    n = len(s)
    while k < n:
        c = s[k]
        if c == "\\":
            k += 2
            continue
        if is_f or ts:
            if ts and s[k : k + 2] == "${":
                field_depth += 1
                k += 2
                continue
            if is_f and c == "{":
                if s[k : k + 2] == "{{":
                    k += 2
                    continue
                field_depth += 1
                k += 1
                continue
            if c == "}" and field_depth > 0:
                field_depth -= 1
                k += 1
                continue
            if field_depth > 0 and c in "'\"`":
                nxt = _skip_literal(s, k)
                k = nxt if nxt < n else k + 1
                continue
        if c == q and field_depth == 0:
            return k + 1
        k += 1
    return -1


def _scan_comment_pairs(
    text: str, lang: str, state: str | None, last: str, prev2: str
) -> tuple[str | None, str, str]:
    """Advance ``(state, last, prev2)`` over ``text`` char by char.

    ``state`` is ``"line"`` after a line-comment opener, ``"block"``
    inside an unterminated `/*`, else ``None`` — openers are `#` for
    Python and `//` / `/*` for C-family languages. ``last`` is the
    previous char still available to start a pair; it is cleared when a
    delimiter pair consumes it so `/*/` cannot close its own opener.
    ``prev2`` is the char before ``last`` (for `//`'s `:`/`\\`
    exclusion)."""
    for c in text:
        if state == "line":
            break
        if lang == "python" and c == "#":
            state = "line"
            break
        if not last:
            last = c
            continue
        pair = last + c
        if state == "block":
            if pair == "*/":
                state, last, prev2 = None, "", ""
            else:
                prev2, last = last, c
            continue
        if lang == "python":
            prev2, last = last, c
            continue
        if pair == "//" and prev2 not in ":\\":
            state = "line"
            break
        if pair == "/*":
            state, last, prev2 = "block", "", ""
            continue
        prev2, last = last, c
    return state, last, prev2


def _comment_state(text: str, lang: str) -> str | None:
    """Comment state at the end of already-emitted text (see
    ``_scan_comment_pairs``)."""
    return _scan_comment_pairs(text, lang, None, "", "")[0]


def _strip_ts_comments(line: str) -> tuple[str, bool]:
    """Strip `//` and `/* */` comments from a string-masked line in one
    left-to-right pass; whichever opener comes first wins, so `/*`
    inside a `//` comment and `//` inside a block comment are ignored.
    Returns the stripped line and whether it ends inside a block
    comment."""
    out: list[str] = []
    i, n = 0, len(line)
    while i < n - 1:
        pair = line[i : i + 2]
        if pair == "//":
            break
        if pair == "/*":
            end = line.find("*/", i + 2)
            if end < 0:
                return "".join(out), True
            # A space keeps the comment from joining two tokens.
            out.append(" ")
            i = end + 2
            continue
        out.append(line[i])
        i += 1
    else:
        # The loop only ends early via `break`; the trailing char pair is
        # still unexamined when n - i <= 1.
        out.append(line[i:])
    return "".join(out), False


def _mask_line_strings(
    line: str, keep_interp: bool, lang: str = ""
) -> tuple[str, tuple[str, bool, str] | None]:
    """Mask every string literal in ``line`` to empty quotes.

    Returns the masked text plus ``(quote, is_f, inner_tail)`` when a
    multiline literal (template or triple-quoted) ran unterminated to
    the end of the line — the caller resumes the close-scan on the next
    line and evaluates the accumulated inner text. Unlike a regex
    approach, the literal's own quote inside ``{...}`` fields (PEP 701)
    does not end it early."""
    out: list[str] = []
    i, n = 0, len(line)
    open_lit: tuple[str, bool, str] | None = None
    # Comment state over the emitted text, advanced incrementally so
    # each quote costs O(1) instead of rescanning the line.
    cstate: str | None = None
    last = prev2 = ""

    def emit(chunk: str) -> None:
        nonlocal cstate, last, prev2
        out.append(chunk)
        cstate, last, prev2 = _scan_comment_pairs(
            chunk, lang, cstate, last, prev2
        )

    while i < n:
        if line[i] not in "'\"`":
            emit(line[i])
            i += 1
            continue
        # A quote's prefix letters (r/b/f/u) are part of the literal —
        # drop them so `r"x"` does not leave `r` as an identifier.
        p = i
        while p > 0 and line[p - 1] in "rbufRBUF":
            p -= 1
        if i != p:
            # Drop the prefix letters — by char count, not list items,
            # since emitted chunks can be multi-char.
            joined = "".join(out)[: -(i - p)]
            out = [joined]
            # The deleted letters cannot hold a comment opener, but a
            # deleted char between two `/` could have split `//` —
            # rescan for state, keep it cheap (quotes are rare).
            cstate, last, prev2 = _scan_comment_pairs(
                joined, lang, None, "", ""
            )
        prefix = line[p:i].lower()
        q = line[i]
        if cstate is not None:
            # Inside a line or block comment — any quote is comment
            # text, not a literal start.
            emit(q)
            i += 1
            continue
        # A ' or " immediately after an identifier char is an apostrophe
        # inside text (``don't``, ``it's fine \``), never a literal
        # start — even with a trailing backslash that would otherwise
        # open a line continuation. A backtick after an identifier is a
        # TS tagged template, which still is a literal.
        if q != "`" and p > 0 and (line[p - 1].isalnum() or line[p - 1] == "_"):
            emit(q)
            i += 1
            continue
        is_f = "f" in prefix and q != "`"
        if line[i : i + 3] == q * 3:
            end = line.find(q * 3, i + 3)
            inner = line[i + 3 : n if end < 0 else end]
            i = n if end < 0 else end + 3
            if end < 0:
                # Kept expressions wait for the closing line — the caller
                # evaluates the whole multi-line inner at once.
                emit(q * 6)
                open_lit = (q * 3, is_f, inner)
            else:
                emit(q * 6 + _kept_exprs(inner, q, is_f, keep_interp))
            continue
        end = _literal_close(line, i + 1, q, is_f)
        if end < 0 and (q == "`" or line[i + 1 :].rstrip().endswith("\\")):
            # A template literal can span lines, and a ' or " literal may
            # continue onto the next line via a trailing backslash — the
            # continuation state keeps the inner text for the caller.
            inner = line[i + 1 :]
            i = n
            emit(q * 2)
            open_lit = (q, is_f, inner)
        elif end < 0:
            # An unterminated ' or " is no literal — single-line quotes
            # cannot span lines, so this is an apostrophe inside a
            # comment or other text ("Don't", "can't"). Keep it as text.
            emit(line[i:])
            i = n
        else:
            inner = line[i + 1 : end - 1]
            i = end
            emit(q * 2 + _kept_exprs(inner, q, is_f, keep_interp))
    return "".join(out), open_lit


def _kept_exprs(inner: str, quote: str, is_f: bool, keep_interp: bool) -> str:
    """Kept interpolation expressions for one literal, or ``""``."""
    if not keep_interp:
        return ""
    if quote == "`":
        found = _ts_interp_exprs(inner)
    elif is_f:
        found = _py_interp_exprs(inner)
    else:
        found = []
    kept: list[str] = []
    for expr in found:
        # Nested literals inside the expression (``f"{d['balance']}"``)
        # hold literal text, not references — mask them out too.
        expr = _STRING_LITERAL_RE.sub(_mask_string_literal, expr)
        if quote == "`":
            # A nested template literal inside the expression
            # (``${`if cond`}``) holds text, not code — mask it whole so
            # its contents are not read as guards or variable reads.
            expr = _TS_NESTED_TEMPLATE_RE.sub("``", expr)
            # Comments inside the interpolation (``${/* c */ x}``,
            # ``${x // c}``) hold names that are not reads. Regexes are
            # masked before ``//`` stripping: a pattern ending in
            # ``\//`` (``/a\/\//``) must not lose its closing slash.
            expr = _TS_BLOCK_COMMENT_RE.sub(" ", expr)
            expr = _mask_ts_regexes(_strip_ts_object_keys(expr))
            expr = _TS_LINE_COMMENT_RE.sub(" ", expr)
        else:
            expr = _strip_format_spec(expr)
        # Blank comment-, comma- and depth-significant characters
        # (``#``, ``/``, ``,``, brackets) so the comment stripping,
        # assert-message splitting and logical-line joining after
        # masking are not affected by the expression's syntax.
        expr = re.sub(r"[#/,()\[\]{}]", " ", expr)
        if expr.strip():
            kept.append(expr)
    return " " + " ".join(kept) if kept else ""


def _mask_string_literal(match: re.Match[str]) -> str:
    """Replace a literal with empty quotes.

    Interpolation expressions (``f"{x}"``, ``${x}``) are dropped: on a
    non-conditional line they most often sit inside an error *message*
    such as ``raise ValueError(f"balance {balance} < amount {amount}")``
    and would let a guard pass on identifiers it never checks."""
    return match.group("q") * 2


_TS_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_TS_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_TS_NESTED_TEMPLATE_RE = re.compile(r"`(?:\\.|[^`\\])*`")
_TS_REGEX_START_CHARS = "(,=:!?&|[{~^+*%-<>;"


def _postfix_incdec_before(expr: str, i: int) -> bool:
    """Whether ``expr[i]`` sits right after a postfix ``++``/``--`` —
    the two operator chars are adjacent and follow an operand (spaces
    allowed between operand and operator, and between operator and the
    ``/``), unlike spaced binary+unary ``a + +``."""
    k = i - 1
    while k >= 0 and expr[k].isspace():
        k -= 1
    if k < 2 or expr[k] not in "+-" or expr[k - 1] != expr[k]:
        return False
    k -= 2
    while k >= 0 and expr[k].isspace():
        k -= 1
    return k >= 0 and (expr[k].isalnum() or expr[k] in "_)]}")


def _mask_ts_regexes(expr: str) -> str:
    """Blank ``/.../`` regex-literal contents so pattern text
    (``/balance|amount/``) is not read as variable references. A ``/``
    opens a regex only after an operator-ish char — ``a / b`` division
    is left alone, and so is division after a postfix ``++``/``--``
    (``counter++ / amount``)."""
    out: list[str] = []
    prev = ""  # last non-space char seen
    i, n = 0, len(expr)
    while i < n:
        c = expr[i]
        if c == "/" and expr[i : i + 2] == "//":
            # A line comment, never a regex — the // stripping pass
            # after this removes its body.
            out.append(c)
            prev = c
            i += 1
            continue
        if c == "/" and (
            not prev
            or (prev in _TS_REGEX_START_CHARS and not _postfix_incdec_before(expr, i))
        ):
            j = i + 1
            in_class = False
            while j < n:
                if expr[j] == "\\":
                    j += 2
                    continue
                if expr[j] == "[":
                    in_class = True
                elif expr[j] == "]":
                    in_class = False
                elif expr[j] == "/" and not in_class:
                    break
                j += 1
            if j < n:
                # Spaces (not ``//``): the masked regex must not look
                # like a comment to the ``//`` stripping pass later.
                out.append(" " * (j + 1 - i))
                prev = "/"
                i = j + 1
                continue
        out.append(c)
        if not c.isspace():
            prev = c
        i += 1
    return "".join(out)


def _strip_ts_object_keys(expr: str) -> str:
    """Object-literal keys are labels, not reads — ``${{balance: 1}}``
    mentions ``balance`` without reading it. Strip ``key:`` inside each
    braced group (repeated for nesting), after dropping ``/* */``
    comments (replaced by a space so tokens stay separated) that could
    sit between the ``{`` and the key."""
    prev = None
    while prev != expr:
        prev = expr
        expr = _TS_BRACED_GROUP_RE.sub(
            lambda m: _TS_OBJECT_KEY_RE.sub(
                ":", _TS_BLOCK_COMMENT_RE.sub(" ", m.group(0))
            ),
            expr,
        )
    return expr


def _strip_format_spec(expr: str) -> str:
    """Drop an f-string format specifier — the ``:...`` suffix — so its
    characters (``{y:#x}``'s ``x``) are not counted as variable references.
    Colons inside brackets/braces (slices, dicts) stay.``!r``-style
    conversions end the value but a ``:`` spec may still follow
    (``f"{v!r:{w}}"`` reads ``w``), so the scan keeps going after ``!``.
    A dynamic spec still *reads* variables (``f"{x:{width}}"`` reads
    ``width``), so interpolations nested in the spec are kept — each
    stripped of its own spec recursively (``{width:d}`` yields ``width``)."""
    cut = None
    depth = 0
    for i, ch in enumerate(expr):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == ":" and depth == 0:
            head = expr[: cut if cut is not None else i]
            inner = " ".join(
                _strip_format_spec(e) for e in _py_interp_exprs(expr[i + 1 :])
            )
            return head + (" " + inner if inner.strip() else "")
        elif (
            ch == "!"
            and depth == 0
            and cut is None
            and i + 1 < len(expr)
            and expr[i + 1] in "rsa"
        ):
            cut = i
    return expr[:cut] if cut is not None else expr


def _drop_assert_message(line: str) -> str:
    """Cut an ``assert`` line at the first top-level ``,``.

    The part after the comma is the failure *message*, not the condition:
    ``assert amount > 0, f"{balance} too low"`` only checks ``amount``.
    Runs on the string-masked line, so commas inside literals are gone and
    commas inside kept interpolation expressions sit at brace depth > 0.
    """
    if not re.match(r"^\s*assert\b", line):
        return line
    depth = 0
    for i, ch in enumerate(line):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            return line[:i]
    return line


def _guard_source_lines(body: str, language: str = "") -> list[str]:
    """Return logical body lines with comments and docstrings stripped.

    Lines inside an unclosed parenthesis are joined so a guard written across
    several lines (``if (\n    amount > balance\n):``) is still seen as one
    candidate.
    """
    lang = _canonical_language(language) or language.lower()
    cleaned: list[str] = []
    in_docstring: str | None = None
    in_block_comment = False
    cont_literal: tuple[str, bool, bool, list[str]] | None = None
    for raw in body.splitlines():
        line = raw
        if cont_literal is not None:
            # A multiline literal (template or triple-quoted) is still
            # open — accumulate its inner text, then emit the kept
            # interpolation expressions on the closing line. Comparisons
            # inside ``${...}`` on continuation lines are real code.
            cq, cisf, ckeep, cbuf = cont_literal
            if len(cq) == 1:
                end = _literal_close(line, 0, cq, cisf or cq == "`")
                if end < 0:
                    cbuf.append(line)
                    continue
                cbuf.append(line[: end - 1])
                line = line[end:]
            else:
                end = line.find(cq)
                if end < 0:
                    cbuf.append(line)
                    continue
                cbuf.append(line[:end])
                line = line[end + len(cq) :]
            kept = _kept_exprs("\n".join(cbuf), cq[0], cisf, ckeep)
            line = cq[0] * 2 + kept + line
            cont_literal = None
        if in_block_comment:
            if "*/" in line:
                line = line.split("*/", 1)[1]
                in_block_comment = False
            else:
                continue
        if in_docstring is not None:
            if in_docstring in line:
                line = line.split(in_docstring, 1)[1]
                in_docstring = None
            else:
                continue
        if lang == "python":
            for quote in ('"""', "'''"):
                if quote in line:
                    head, _, tail = line.partition(quote)
                    if quote in tail:
                        line = head + tail.split(quote, 1)[1]
                    else:
                        line = head
                        in_docstring = quote
                    break
        # Mask string-literal contents so a `#`, `//` or `/*` inside a
        # string ("/api/*", "a # b") is never read as a comment opener.
        keep_interp = _CONDITIONAL_LINE_RE.match(line) is not None
        line, open_lit = _mask_line_strings(line, keep_interp, lang)
        if open_lit is not None:
            cq, cisf, cinner = open_lit
            cont_literal = (cq, cisf, keep_interp, [cinner])
        if lang != "python":
            # One pass for both comment kinds: `//` inside `/* */` and
            # `/*` inside `//` are comment text, not openers. `//` is a
            # comment in C-family languages but Python's floor division,
            # so this is skipped for Python bodies.
            line, in_block_comment = _strip_ts_comments(line)
        line = line.split("#", 1)[0]
        if line.strip():
            cleaned.append(line)
    logical: list[str] = []
    depth = 0
    for line in cleaned:
        if logical and depth > 0:
            logical[-1] += " " + line.strip()
        else:
            logical.append(line)
        # Only parens/brackets continue a logical line in brace languages —
        # a `{` opens a block there, and joining `if cond {` with the next
        # line would merge the condition with the block's body. Python has
        # no block braces: `{` is always a dict/set literal, so a multi-line
        # set in `if value not in {\n  a,\n  b\n}:` still joins.
        openers = "([{" if lang == "python" else "(["
        closers = ")]}" if lang == "python" else ")]"
        depth += sum(line.count(c) for c in openers)
        depth -= sum(line.count(c) for c in closers)
    # Drop assert failure messages on the *joined* logical line — doing it
    # per physical line would orphan the continuation of a multi-line
    # assert whose opening `(` sat after the comma.
    return [_drop_assert_message(line) for line in logical]


_FORWARD_RETURN_RE = re.compile(
    r"\breturn\s+[A-Za-z_][\w.]*\s*\((?P<args>[^()]*)\)"
)
# An argument is a plain identifier (``balance``, ``s.balance``). Python
# also has keyword-argument forwards (``balance=balance``); in C-family
# languages ``a = b`` inside a call is an assignment, not a kwarg, so it
# is only accepted when the language is Python.
_FORWARD_ARG_RE = re.compile(r"^[A-Za-z_][\w.]*$")
_FORWARD_KWARG_RE = re.compile(r"^[A-Za-z_][\w.]*\s*=\s*[A-Za-z_][\w.]*$")
_CALL_SITE_RE = re.compile(r"(?P<callee>[A-Za-z_][\w.]*)\s*\(")
_VALIDATION_TOKENS = (
    "check", "valid", "ensure", "verify", "require", "guard",
    "assert", "reject", "enforce", "insufficient", "forbid",
)


def _is_validation_call(callee: str) -> bool:
    lowered = callee.lower()
    return any(token in lowered for token in _VALIDATION_TOKENS)


def _is_pure_call_forward(lines: list[str], language: str = "") -> bool:
    """True when the body is only ``return callee(ident, ident, ...)``.

    A forward that passes raw identifiers may delegate the check to the
    callee; ``return round(balance - amount, 2)`` computes instead and does
    not get the exemption. Python keyword arguments (``x=x``) count as
    forwards; in C-family languages the same text is an assignment and
    must not exempt the body.
    """
    lang = _canonical_language(language) or language.lower()
    text = " ".join(lines)
    match = _FORWARD_RETURN_RE.search(text)
    if not match:
        return False
    args = [a.strip() for a in match.group("args").split(",") if a.strip()]
    return bool(args) and all(
        _FORWARD_ARG_RE.match(a)
        or (lang == "python" and _FORWARD_KWARG_RE.match(a))
        for a in args
    )


_NESTED_DEF_RE = re.compile(r"(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)")


def _include_called_nested_guards(
    lines: list[str],
) -> tuple[list[str], list[str]]:
    """Keep a nested ``def``/``class`` block's guard lines only when the
    enclosing body actually calls it.

    A nested helper that is never called cannot enforce anything, so its
    ``if``/``raise`` lines must not count as the outer function's
    enforcement; a called helper's lines do count.

    Returns ``(outer, merged)``: ``outer`` is the enclosing body's own
    lines, ``merged`` adds the called nested blocks' lines. Callers that
    judge the outer function itself (e.g. the pure call-forward check)
    must use ``outer``; enforcement scanning uses ``merged``.
    """
    main: list[str] = []
    nested: dict[str, list[str]] = {}
    current: str | None = None
    nested_indent = -1
    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        match = _NESTED_DEF_RE.match(stripped)
        if match:
            current = match.group(1)
            nested_indent = indent
            nested.setdefault(current, [])
            # A one-line nested def (``def check(): assert x``) carries its
            # guard on the def line itself — keep the body after the
            # signature's closing ``):``, or after the return annotation's
            # ``-> T:`` (a bare last-``:`` split would clip a body holding
            # a dict or slice).
            _, _, tail = stripped.partition("):")
            if not tail.strip():
                ret = re.search(r"->[^:]*:", stripped)
                tail = stripped[ret.end():] if ret else ""
                if not tail.strip():
                    _, _, tail = stripped.rpartition(":")
            if tail.strip():
                nested[current].append(tail)
            continue
        if current is not None and indent > nested_indent:
            nested[current].append(line)
            continue
        current = None
        main.append(line)
    out = list(main)
    # Re-add a nested block's lines when the body calls it — directly from
    # the outer level or transitively through another included helper.
    # A dotted call (``self.check()``, ``obj.check()``) is a method, not the
    # local function, so it must not pull the nested block in.
    pending = dict(nested)
    while pending:
        progressed = False
        for name, nested_lines in list(pending.items()):
            call_re = rf"(?<![\w.]){re.escape(name)}\s*\("
            if any(re.search(call_re, line) for line in out):
                out.extend(nested_lines)
                del pending[name]
                progressed = True
        if not progressed:
            break
    # The forward-check exemption applies to the audited function's own
    # lines only — a nested helper's ``return f(...)`` must not make the
    # outer body look like a pure call-forward.
    return main, out


def _has_unenforced_precondition(requires: str, body: str, language: str = "") -> bool:
    """True when a spec precondition names identifiers no guard covers.

    The audit's extracted ``requires`` should mirror defensive checks present
    in the source. When the spec assumes a condition (``amount <= balance``)
    that no ``if``/``assert``/``raise``/``throw``/``guard``
    statement in the body mentions together, the precondition was conjured —
    it is assumed, not enforced — so verification is vacuous on that clause.
    """
    if not requires or requires.strip() in _TRIVIAL_REQUIRES:
        return False
    lines = _guard_source_lines(body, language)
    lang = _canonical_language(language) or language.lower()
    outer_lines = lines
    if lang == "python":
        outer_lines, lines = _include_called_nested_guards(lines)
    if _is_pure_call_forward(outer_lines, language):
        return False
    # Guard statements (if/assert/raise/throw/...) plus validation-named call
    # sites that may delegate the check (``self._ensure_balance(amount)``).
    # Calls like ``print(balance, amount)`` touch the identifiers without
    # enforcing anything, so only validation-flavoured callee names count.
    enforcement_lines = [
        line
        for line in lines
        if _GUARD_STATEMENT_RE.search(line)
        or (
            not line.lstrip().startswith("return")
            and any(
                _is_validation_call(m.group("callee"))
                for m in _CALL_SITE_RE.finditer(line)
            )
        )
    ]
    for condition in _requires_conditions(requires):
        identifiers = _condition_identifiers(condition)
        if not identifiers:
            continue
        if not any(
            identifiers <= set(_IDENTIFIER_RE.findall(line))
            for line in enforcement_lines
        ):
            return True
    return False



def _split_go_call_args(text: str) -> list[str]:
    args: list[str] = []
    start = 0
    depth = 0
    quote = ""
    for index, char in enumerate(text):
        if quote:
            if char == quote and (index == 0 or text[index - 1] != "\\"):
                quote = ""
            continue
        if char in {'"', "'", "`"}:
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            args.append(text[start:index].strip())
            start = index + 1
    tail = text[start:].strip()
    if tail:
        args.append(tail)
    return args


def _go_call_args_at(text: str, open_paren: int) -> tuple[list[str], int] | None:
    depth = 1
    index = open_paren + 1
    while index < len(text) and depth:
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
        index += 1
    if depth:
        return None
    return _split_go_call_args(text[open_paren + 1:index - 1]), index



def _go_handler_registration_spans(text: str, handler_name: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    handle_func = re.compile(r"\b([A-Za-z_]\w*)\.HandleFunc\s*\(")
    for match in re.finditer(handle_func, text):
        parsed = _go_call_args_at(text, match.end() - 1)
        if parsed is None:
            continue
        args, end = parsed
        receiver = match.group(1)
        servemux_init = re.compile(
            rf"\b(?:var\s+{re.escape(receiver)}\s*=|{re.escape(receiver)}\s*:=)\s*http\.NewServeMux\s*\("
        )
        handler_elsewhere = any(
            re.search(rf"\b{re.escape(handler_name)}\b", arg)
            for index, arg in enumerate(args)
            if index != 1
        )
        if (
            len(args) >= 2
            and args[1] == handler_name
            and not handler_elsewhere
            and (receiver == "http" or servemux_init.search(text))
        ):
            spans.append((match.start(), end))
    handler_conversion = re.compile(r"\bhttp\.HandlerFunc\s*\(")
    for match in re.finditer(handler_conversion, text):
        parsed = _go_call_args_at(text, match.end() - 1)
        if parsed is None:
            continue
        args, end = parsed
        if len(args) == 1 and args[0] == handler_name:
            spans.append((match.start(), end))
    return spans


def _go_handler_only_framework_invoked(
    files: list[tuple[str, list[object]]], handler_name: str
) -> bool:
    registered = False
    for text, functions in files:
        declaration = next((fn for fn in functions if getattr(fn, "raw_name", "") == handler_name), None)
        registration_spans = _go_handler_registration_spans(text, handler_name)
        registered = registered or bool(registration_spans)
        for match in re.finditer(rf"\b{re.escape(handler_name)}\b", text):
            start = match.start()
            if start > 0 and text[start - 1] == ".":
                continue
            if declaration is not None and declaration.start_char <= start < declaration.body_start_char:
                continue
            if any(span_start <= start < span_end for span_start, span_end in registration_spans):
                continue
            return False
    return registered


def _go_nil_precondition_caller_guaranteed(impl_path: str, function_name: str, param_name: str) -> bool:
    if not function_name or function_name[0].isupper():
        return False
    try:
        paths = sorted(
            path for path in Path(impl_path).parent.glob("*.go") if not path.name.endswith("_test.go")
        )
        raw_files = [(path.read_text(encoding="utf-8"), path) for path in paths]
    except OSError:
        return False

    from agent.cross_validation_foreign import _go_param_types, _strip_go_rust_literals_and_comments
    from agent import tree_sitter_extract

    files: list[tuple[str, list[object]]] = []
    target = None
    for source, _path in raw_files:
        text = _strip_go_rust_literals_and_comments(source)
        functions = tree_sitter_extract.extract_contract_functions(text, "go", lambda name: name)
        if functions is None:
            return False
        files.append((text, list(functions)))
        for fn in functions:
            if getattr(fn, "raw_name", "") == function_name:
                if target is not None:
                    return False
                target = (text, fn)
    if target is None:
        return False
    target_text, target_fn = target
    if re.search(r"(?<![\w])_(?![\w])", target_fn.params_text):
        return False
    target_param_types = _go_param_types(target_fn.params_text)
    param_names = list(target_param_types)
    if param_name not in target_param_types:
        return False
    param_index = param_names.index(param_name)

    callers: set[str] = set()
    saw_call = False
    occurrence_re = re.compile(rf"\b{re.escape(function_name)}\b")
    for text, functions in files:
        for match in occurrence_re.finditer(text):
            start = match.start()
            if start > 0 and text[start - 1] == ".":
                continue
            if text is target_text and target_fn.start_char <= start < target_fn.body_start_char:
                continue
            open_paren = match.end()
            while open_paren < len(text) and text[open_paren].isspace():
                open_paren += 1
            if open_paren >= len(text) or text[open_paren] != "(":
                return False
            line_prefix = text[text.rfind("\n", 0, start) + 1:start]
            if re.search(r"\b(?:go|defer)\s*$", line_prefix):
                return False
            enclosing = next(
                (fn for fn in functions if fn.body_start_char <= start < fn.body_end_char), None
            )
            if enclosing is None or getattr(enclosing, "raw_name", "") == function_name:
                return False
            parsed_call = _go_call_args_at(text, open_paren)
            if parsed_call is None:
                return False
            args, _end = parsed_call
            if len(args) <= param_index:
                return False
            arg = args[param_index]
            if not re.fullmatch(r"[A-Za-z_]\w*", arg):
                return False
            param_types = _go_param_types(enclosing.params_text)
            if param_types.get(arg) != "*http.Request" or "http.ResponseWriter" not in param_types.values():
                return False
            body_prefix = text[enclosing.body_start_char:start]
            assignment_re = re.compile(
                rf"(?:^|[;{{\n]|\bif\s+|\bfor\s+|\bswitch\s+)\s*(?:[\w.]+,\s*)*{re.escape(arg)}(?:\s*,[^=;\n]*)?\s*(?::=|=(?!=))",
                re.MULTILINE,
            )
            if assignment_re.search(body_prefix):
                return False
            callers.add(enclosing.raw_name)
            saw_call = True
    if not saw_call:
        return False
    return all(_go_handler_only_framework_invoked(files, caller) for caller in callers)

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class CrossValidationReport:
    """Result of cross-validating a spec against its implementation."""

    spec_stronger_than_impl: list[str] = field(default_factory=list)
    impl_stronger_than_spec: list[str] = field(default_factory=list)
    uncovered_atoms: list[str] = field(default_factory=list)
    drift_detected: bool = False
    coverage_ratio: float = 0.0
    details: list[str] = field(default_factory=list)
    # Internal exact atom mapping used by audit reporting to avoid emitting both
    # a generic atom gap and its more actionable detail for the same root cause.
    # Kept out of ``to_dict`` because the public report shape is a fixed contract.
    _precondition_gap_atoms: list[str] = field(default_factory=list, repr=False)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("_precondition_gap_atoms", None)
        return data

    def has_precondition_detail(self, atom_name: str) -> bool:
        return atom_name in self._precondition_gap_atoms

    @property
    def is_consistent(self) -> bool:
        return (
            not self.spec_stronger_than_impl
            and not self.impl_stronger_than_spec
            and not self.uncovered_atoms
            and not self.drift_detected
        )


@dataclass
class DriftReport:
    """Report of spec drift between two proof certificates."""

    changed_atoms: list[str] = field(default_factory=list)
    new_atoms: list[str] = field(default_factory=list)
    removed_atoms: list[str] = field(default_factory=list)
    drift_detected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# CrossValidator
# ---------------------------------------------------------------------------


class CrossValidator:
    """Cross-validate Mumei specs against implementation code."""

    def validate_spec_vs_impl(
        self,
        spec_path: str,
        impl_path: str,
        language: str,
        *,
        spec_machine_extracted: bool = False,
    ) -> CrossValidationReport:
        """Compare spec atoms with implementation functions.

        Detects:
        - spec_stronger_than_impl: spec atoms with contracts that reference
          constraints not reflected in the implementation structure.
        - impl_stronger_than_spec: implementation functions with complex
          validation logic not captured in any spec atom.
        - uncovered_atoms: spec atoms with no corresponding implementation
          function.

        Args:
            spec_path: Path to .mm specification file.
            impl_path: Path to implementation source file.
            language: Language of the implementation (python/rust/typescript/go/solidity).

        Returns:
            CrossValidationReport with semantic gap analysis.
        """
        report = CrossValidationReport()

        # Read files
        try:
            spec_source = Path(spec_path).read_text(encoding="utf-8")
        except OSError as exc:
            report.details.append(f"Failed to read spec: {exc}")
            return report

        try:
            impl_source = Path(impl_path).read_text(encoding="utf-8")
        except OSError as exc:
            report.details.append(f"Failed to read implementation: {exc}")
            return report

        # Extract atoms and functions
        spec_atoms = _extract_spec_atoms(spec_source)
        impl_functions = _extract_functions(impl_source, language)

        if not spec_atoms:
            report.details.append("No spec atoms found in spec file.")
            return report

        is_python = _canonical_language(language) == "python"
        symbol_key = (lambda name: name) if is_python else _canonical_symbol
        impl_by_key = {symbol_key(func): func for func in impl_functions}
        module_functions, method_functions = _python_scoped_functions(impl_source) if is_python else ({}, {})
        renamed_methods = {
            atom_name: qualname for qualname, atom_name in python_method_aliases(impl_source).items()
            if qualname.rsplit(".", 1)[1] != atom_name
        } if is_python else {}
        covered: set[tuple[str, str]] = set()
        uncovered: dict[tuple[str, str], str] = {}
        matched_atoms: dict[str, dict[str, Any]] = {}
        matched_methods: dict[str, dict[str, Any]] = {}

        # Semantic gap detection: spec stronger than impl
        # If the spec has complex requires/ensures but the implementation
        # function is trivial (heuristic: short or no validation code)
        for atom in spec_atoms:
            if is_python and atom.get("python_non_module"):
                continue
            source_name = atom.get("python_source_name") if is_python else None
            method_name = atom.get("python_method_name") if is_python else None
            if source_name is None and method_name is None:
                method_name = renamed_methods.get(atom["name"])
            key = symbol_key(source_name or atom["name"])
            if method_name is not None:
                coverage_key = ("method", method_name)
                function = method_functions.get(method_name)
                impl_name = function.name if function is not None else None
            else:
                coverage_key = ("module" if source_name is not None else "", key)
                if source_name is not None:
                    impl_name = source_name if source_name in module_functions else None
                else:
                    impl_name = impl_by_key.get(key)
                function = module_functions.get(impl_name) if impl_name is not None else None
            if impl_name is None:
                uncovered.setdefault(coverage_key, atom["name"])
                continue
            covered.add(coverage_key)
            if method_name is not None:
                matched_methods.setdefault(method_name, atom)
            else:
                matched_atoms.setdefault(key, atom)
            has_complex_contract = bool(atom["requires"]) and len(atom["requires"]) > 20
            has_nontrivial_requires = bool(atom["requires"]) and atom["requires"].strip() not in _TRIVIAL_REQUIRES
            if has_complex_contract or has_nontrivial_requires:
                body = (
                    _python_body_source(impl_source, function)
                    if function is not None else _extract_function_body(impl_source, language, impl_name)
                )
                inference_derived = spec_machine_extracted and all_inference_provenance(
                    function_clause_provenance(
                        impl_source, _canonical_language(language) or "", method_name or impl_name, atom["requires"],
                    )
                )
                if body and not inference_derived and _has_unenforced_precondition(atom["requires"], body, language):
                    nil_match = re.fullmatch(r"\s*(\w+)\s*!=\s*nil\s*;?\s*", atom["requires"])
                    if (
                        _canonical_language(language) == "go"
                        and nil_match
                        and _go_nil_precondition_caller_guaranteed(impl_path, impl_name, nil_match.group(1))
                    ):
                        continue
                    report.spec_stronger_than_impl.append(atom["name"])
                    report._precondition_gap_atoms.append(atom["name"])
                    # The requires literal itself is not echoed: spec text may
                    # contain sensitive values and diagnostics are forwarded to
                    # MCP clients.
                    precondition_kind = (
                        "non-zero "
                        if re.fullmatch(r"\s*\w+\s*!=\s*0\s*;?\s*", atom["requires"])
                        else ""
                    )
                    report.details.append(
                        f"spec {precondition_kind}precondition assumed, not enforced, by `{method_name or impl_name}`"
                    )
                    continue
                if body and has_complex_contract and len(body.strip()) < len(atom["requires"]):
                    if _is_short_native_or_wrapper_body(body):
                        continue
                    report.spec_stronger_than_impl.append(atom["name"])

        report.uncovered_atoms = sorted(uncovered.values())
        eligible_count = len(covered) + len(uncovered)
        report.coverage_ratio = len(covered) / eligible_count if eligible_count else 0.0

        # Semantic gap detection: impl stronger than spec
        # Functions with complex validation that have no spec or trivial spec
        for func_name in impl_functions:
            matching_atom = matched_atoms.get(symbol_key(func_name))
            if matching_atom is None:
                continue
            if not matching_atom["requires"] and not matching_atom["ensures"]:
                # Impl exists but spec is trivial
                report.impl_stronger_than_spec.append(func_name)
        report.impl_stronger_than_spec.extend(
            name for name, atom in matched_methods.items() if not atom["requires"] and not atom["ensures"]
        )

        return report

    def detect_spec_drift(
        self,
        old_cert: dict[str, Any],
        new_cert: dict[str, Any],
    ) -> DriftReport:
        """Detect spec drift by comparing proof certificate content hashes.

        Compares the ``content_hash`` fields of atoms in old and new
        certificates to determine which atoms have been added, removed, or
        modified.

        Args:
            old_cert: Previous proof certificate (parsed JSON).
            new_cert: Current proof certificate (parsed JSON).

        Returns:
            DriftReport with changed/new/removed atoms.
        """
        old_atoms = {
            a["name"]: a.get("content_hash", "")
            for a in old_cert.get("atoms", [])
        }
        new_atoms = {
            a["name"]: a.get("content_hash", "")
            for a in new_cert.get("atoms", [])
        }

        old_names = set(old_atoms.keys())
        new_names = set(new_atoms.keys())

        changed = sorted(
            name
            for name in old_names & new_names
            if old_atoms[name] != new_atoms[name]
        )
        new = sorted(new_names - old_names)
        removed = sorted(old_names - new_names)

        return DriftReport(
            changed_atoms=changed,
            new_atoms=new,
            removed_atoms=removed,
            drift_detected=bool(changed or new or removed),
        )

    def check_impl_coverage(
        self,
        spec_atoms: list[str],
        impl_functions: list[str],
    ) -> dict[str, Any]:
        """Compute coverage ratio of spec atoms against implementation functions.

        Args:
            spec_atoms: List of spec atom names.
            impl_functions: List of implementation function names.

        Returns:
            Dict with ``covered``, ``uncovered``, ``extra``, and ``ratio``.
        """
        spec_by_canon: dict[str, str] = {}
        for name in spec_atoms:
            spec_by_canon.setdefault(_canonical_symbol(name), name)
        impl_by_canon: dict[str, str] = {}
        for name in impl_functions:
            impl_by_canon.setdefault(_canonical_symbol(name), name)

        covered_canon = set(spec_by_canon) & set(impl_by_canon)
        covered = sorted(spec_by_canon[c] for c in covered_canon)
        uncovered = sorted(
            original for canon, original in spec_by_canon.items() if canon not in impl_by_canon
        )
        extra = sorted(
            original for canon, original in impl_by_canon.items() if canon not in spec_by_canon
        )
        ratio = len(covered_canon) / len(spec_by_canon) if spec_by_canon else 0.0

        return {
            "covered": covered,
            "uncovered": uncovered,
            "extra_in_impl": extra,
            "ratio": ratio,
        }

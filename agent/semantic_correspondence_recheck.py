"""Independent structural semantic-correspondence validator.

`python -m agent semantic-correspondence-recheck` reads a bundle written by
`mumei evidence export-smt-correspondence`, re-parses `source.mm` with its own
bounded parser, re-encodes the counterexample obligation and requires the
parsed `solver-input.smt2` to be exactly that AST. It never calls the Core
parser or encoder and never runs a solver. The report is this validator's
self-report: it is not claim truth, proof-artifact validity, Evidence
acceptance, producer authenticity, freshness, proof grade or Core authority.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import stat as stat_module
import sys
import time
import tracemalloc
from pathlib import Path

PROFILE = "mumei.pure-i64-comparison-bitvector/v1"
MANIFEST_SCHEMA = "mumei.semantic-correspondence-manifest/v1"
CONTRACT_SCHEMA = "mumei.external-correspondence-contract/v1"
REPORT_SCHEMA = "mumei.semantic-correspondence-report/v1"
VALIDATION_METHOD = "independent-structural-reencoding/v1"
CANONICALIZATION = "smtlib2-structural-ast/v1"
VALIDATOR_ID = "mumei-agent.semantic-correspondence-recheck"
VALIDATOR_VERSION = "1"
SPECIFICATION_PROFILE = "mumei.pure-i64-comparison/v1"
# P2 adds body arithmetic with definedness obligations and boolean `requires`.
ARITHMETIC_PROFILE = "mumei.pure-i64-arithmetic-bitvector/v1"
ARITHMETIC_SPECIFICATION_PROFILE = "mumei.pure-i64-arithmetic/v1"
PROFILES = (PROFILE, ARITHMETIC_PROFILE)

MANIFEST_MEMBER = "correspondence-manifest.json"
SOURCE_MEMBER = "source.mm"
CONTRACT_MEMBER = "semantic-contract.json"
SOLVER_INPUT_MEMBER = "solver-input.smt2"
MEMBER_BOUNDS = {
    MANIFEST_MEMBER: 65_536,
    SOURCE_MEMBER: 65_536,
    CONTRACT_MEMBER: 1_048_576,
    SOLVER_INPUT_MEMBER: 65_536,
}


def _exporter_fingerprint(profile: str) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "canonicalization": CANONICALIZATION,
                "profile": profile,
                "solver_logic": "QF_BV",
                "validation_method": VALIDATION_METHOD,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


EXPORTER_FINGERPRINT = _exporter_fingerprint(PROFILE)
CONTRACT_ASSUMPTIONS = [
    "inputs_range_over_all_signed_bitvector_64_values",
    "validator_implementation_and_runtime_remain_host_trusted_computing_base",
]
ARITHMETIC_CONTRACT_ASSUMPTIONS = [
    *CONTRACT_ASSUMPTIONS,
    "requires_clause_is_a_trusted_caller_precondition",
]
CONTRACT_EXCLUSIONS = [
    "exporter_does_not_validate_semantic_correspondence",
    "no_solver_or_proof_artifact_executed_by_exporter",
    "no_evidence_acceptance_or_proof_authority",
    "no_full_mumei_language_semantics",
    "no_llvm_ir_object_machine_or_abi_correspondence",
    "no_producer_authenticity_or_freshness",
]

MAX_SOURCE_TOKENS = 512
MAX_LEXICAL_NESTING = 48
MAX_PREFIX_RUN = 48
MAX_ENCODE_DEPTH = 48
MAX_PARSE_DEPTH = 150
MAX_EMITTED_NODES = 4_096
MAX_PARAMETERS = 16
MAX_SMT_TOKENS = 32_768
MAX_SMT_DEPTH = 256
DEFAULT_TIMEOUT_MS = 5_000
MAX_TIMEOUT_MS = 300_000
DEFAULT_MEMORY_MB = 256
MAX_MEMORY_MB = 4_096
I64_MAX = 2**63 - 1
I64_MIN_BITVECTOR = "#x8000000000000000"

CHECKS = (
    "bundle_members_valid",
    "bundle_digests_valid",
    "semantic_contract_binding_valid",
    "source_profile_valid",
    "solver_input_contract_valid",
    "solver_input_structural_normalization_valid",
    "reencoding_exact_match_valid",
)

FAILURE_REASONS = (
    "invalid_bundle_member",
    "bundle_digest_mismatch",
    "invalid_manifest_json",
    "invalid_semantic_contract_json",
    "semantic_contract_binding_mismatch",
    "unsupported_source_construct",
    "source_profile_violation",
    "solver_input_contract_violation",
    "solver_input_logic_mismatch",
    "solver_input_declaration_mismatch",
    "solver_input_unbound_symbol",
    "solver_input_reencoding_mismatch",
    "vacuity_control_unsupported",
    "validator_resource_failure",
)

CHECKS_NOT_PERFORMED = (
    "claim_truth",
    "proof_artifact_validity",
    "evidence_acceptance",
    "producer_authenticity",
    "freshness",
    "proof_grade",
    "core_acceptance_authority",
    "compiler_encoder_correctness_proof",
    "validator_implementation_correctness",
    "validator_runtime_library_pinning",
    "organizational_validator_independence",
    "full_mumei_language_semantics",
    "llvm_ir_object_machine_semantics",
)


class _Rejected(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ResourceLimitExceeded(Exception):
    pass


def _validate_resource_limits(timeout_ms: int, memory_mb: int) -> None:
    if (
        isinstance(timeout_ms, bool)
        or not isinstance(timeout_ms, int)
        or not 1 <= timeout_ms <= MAX_TIMEOUT_MS
    ):
        raise ValueError(
            f"timeout_ms must be an integer between 1 and {MAX_TIMEOUT_MS}"
        )
    if (
        isinstance(memory_mb, bool)
        or not isinstance(memory_mb, int)
        or not 1 <= memory_mb <= MAX_MEMORY_MB
    ):
        raise ValueError(
            f"memory_mb must be an integer between 1 and {MAX_MEMORY_MB}"
        )


def _current_rss_bytes() -> int:
    try:
        statm = Path("/proc/self/statm").read_text(encoding="ascii").split()
        if len(statm) >= 2:
            return int(statm[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError):
        pass
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == "darwin" else rss * 1024


class _ResourceGuard:
    """Explicit wall-clock time and peak/RSS memory budget for validation."""

    def __init__(self, timeout_ms: int, memory_mb: int) -> None:
        self.deadline = time.monotonic() + timeout_ms / 1000.0
        self.memory_limit_bytes = memory_mb * 1024 * 1024
        self.baseline_rss = _current_rss_bytes()
        self._started_tracemalloc = False
        self._baseline_traced = 0
        self._ticks = 0

    def __enter__(self) -> _ResourceGuard:
        if not tracemalloc.is_tracing():
            tracemalloc.start()
            self._started_tracemalloc = True
        else:
            self._baseline_traced = tracemalloc.get_traced_memory()[0]
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        if self._started_tracemalloc:
            tracemalloc.stop()
            self._started_tracemalloc = False

    def check(self, *, force: bool = False) -> None:
        self._ticks += 1
        if not force and (self._ticks & 0x3F) != 0:
            return
        if time.monotonic() >= self.deadline:
            raise _ResourceLimitExceeded("validator_timeout")
        rss = _current_rss_bytes()
        if rss - self.baseline_rss > self.memory_limit_bytes:
            raise _ResourceLimitExceeded("validator_memory_limit")
        if tracemalloc.is_tracing():
            current, peak = tracemalloc.get_traced_memory()
            used = peak if self._started_tracemalloc else current - self._baseline_traced
            if used > self.memory_limit_bytes:
                raise _ResourceLimitExceeded("validator_memory_limit")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Bundle members


def _read_member(directory_fd: int, name: str) -> bytes | None:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(name, flags, dir_fd=directory_fd)
    except OSError:
        return None
    try:
        if not stat_module.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(MEMBER_BOUNDS[name] + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return data if len(data) <= MEMBER_BOUNDS[name] else None


def load_bundle_members(bundle: Path) -> tuple[dict[str, bytes | None], bool]:
    members: dict[str, bytes | None] = dict.fromkeys(MEMBER_BOUNDS)
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        directory_fd = os.open(bundle, flags)
    except OSError:
        return members, False
    try:
        names = set()
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                names.add(entry.name)
                if len(names) > len(MEMBER_BOUNDS):
                    break
        for name in MEMBER_BOUNDS:
            members[name] = _read_member(directory_fd, name)
    except OSError:
        return members, False
    finally:
        os.close(directory_fd)
    valid = names == set(MEMBER_BOUNDS) and None not in members.values()
    return members, valid


# Closed JSON shapes


def _duplicate_free_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _reject_json_constant(_value: str):
    raise ValueError("non-finite JSON constant")


def _is_text(value) -> bool:
    if type(value) is not str or not value:
        return False
    return not any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def _is_digest(value) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _closed(shape: dict):
    def check(value) -> bool:
        return (
            type(value) is dict
            and set(value) == set(shape)
            and all(shape[key](value[key]) for key in shape)
        )

    return check


def _const(expected):
    return lambda value: type(value) is type(expected) and value == expected


def _list_of(item, minimum: int, maximum: int):
    def check(value) -> bool:
        return (
            type(value) is list
            and minimum <= len(value) <= maximum
            and all(item(entry) for entry in value)
            and all(entry not in value[:index] for index, entry in enumerate(value))
        )

    return check


def _sized_member(maximum: int):
    return _closed(
        {
            "sha256": _is_digest,
            "size_bytes": lambda value: type(value) is int and 1 <= value <= maximum,
        }
    )


def _manifest_shape(profile: str):
    return _closed(
        {
            "schema_version": _const(MANIFEST_SCHEMA),
            "source_profile": _const(profile),
            "validation_method": _const(VALIDATION_METHOD),
            "atom": _is_text,
            "obligation_id": _is_text,
            "source": _sized_member(MEMBER_BOUNDS[SOURCE_MEMBER]),
            "semantic_contract": _sized_member(MEMBER_BOUNDS[CONTRACT_MEMBER]),
            "solver_input": _sized_member(MEMBER_BOUNDS[SOLVER_INPUT_MEMBER]),
            "integer_model": _const("wrapping_i64"),
            "solver_logic": _const("QF_BV"),
            "canonicalization": _const(CANONICALIZATION),
            "exporter": _closed(
                {
                    "tool": _const("mumei"),
                    "version": _is_text,
                    "configuration_fingerprint": _const(_exporter_fingerprint(profile)),
                }
            ),
        }
    )


def _contract_shape(profile: str):
    arithmetic = profile == ARITHMETIC_PROFILE
    return _closed(
        {
            "schema_version": _const(CONTRACT_SCHEMA),
            "profile": _const(profile),
            "atom": _is_text,
            "source_sha256": _is_digest,
            "specification_sha256": _is_digest,
            "implementation_sha256": _is_digest,
            "obligation_id": _is_text,
            "specification": _closed(
                {
                    "binders": _list_of(
                        _closed({"name": _is_text, "type": _const("i64")}),
                        0,
                        MAX_PARAMETERS,
                    ),
                    "return_type": _const("i64"),
                    "requires": _is_text if arithmetic else _const("true"),
                    "ensures": _is_text,
                }
            ),
            "numeric_semantics": _closed(
                {
                    "source_integer": _const("signed_i64"),
                    "solver_integer": _const("bitvector_64"),
                    "comparisons": _const("signed_bitvector_64"),
                    "arithmetic": _const(
                        "wrapping_bitvector_64" if arithmetic else "not_in_profile"
                    ),
                    "division": _const(
                        "signed_truncating_bitvector_64_definedness_obligation"
                        if arithmetic
                        else "not_in_profile"
                    ),
                    "shifts": _const("not_in_profile"),
                    "bitwise": _const("not_in_profile"),
                    "conversions": _const("not_in_profile"),
                }
            ),
            "transformation": _closed(
                {
                    "from": _const("specification"),
                    "to": _const("canonical_smt_counterexample_input"),
                    "relation": _const(
                        "requires_and_negated_definedness_and_postcondition_after_result_substitution"
                        if arithmetic
                        else "literal_true_requires_and_negated_postcondition_after_result_substitution"
                    ),
                    "output_identity": _is_digest,
                    "validation": _const("not_executed_by_exporter"),
                }
            ),
            "digest_algorithms": _closed(
                {
                    "canonical_json": _const("json-utf8-compact-sorted-object-keys/v1"),
                    "specification_identity": _const(
                        "mumei.pure-i64-arithmetic-specification-identity-json-sha256/v1"
                        if arithmetic
                        else "mumei.pure-i64-specification-identity-json-sha256/v1"
                    ),
                    "implementation_identity": _const(
                        "mumei.body-expression-utf8-sha256/v1"
                    ),
                }
            ),
            "assumptions": _const(
                ARITHMETIC_CONTRACT_ASSUMPTIONS if arithmetic else CONTRACT_ASSUMPTIONS
            ),
            "exclusions": _const(CONTRACT_EXCLUSIONS),
        }
    )


_MANIFEST_SHAPES = {profile: _manifest_shape(profile) for profile in PROFILES}
_CONTRACT_SHAPES = {profile: _contract_shape(profile) for profile in PROFILES}


def _is_manifest(value) -> bool:
    return any(shape(value) for shape in _MANIFEST_SHAPES.values())


def _load_document(
    raw: bytes, shape, reason: str, *, guard: _ResourceGuard | None = None
) -> dict:
    if guard is not None:
        def _object_hook(pairs):
            guard.check(force=True)
            return _duplicate_free_object(pairs)

        def _parse_int(text: str) -> int:
            guard.check()
            return int(text)

        def _parse_float(text: str) -> float:
            guard.check()
            return float(text)
    else:
        _object_hook = _duplicate_free_object
        _parse_int = int
        _parse_float = float

    try:
        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_object_hook,
            parse_int=_parse_int,
            parse_float=_parse_float,
            parse_constant=_reject_json_constant,
        )
        if guard is not None:
            guard.check(force=True)
        if not shape(document):
            raise ValueError("unexpected JSON shape")
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _Rejected(reason) from exc
    return document


# `.mm` fragment lexer

# Unicode White_Space; `str.isspace` also admits U+001C..U+001F.
_MM_SPACE = frozenset(
    "\t\n\x0b\x0c\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000"
    + "".join(chr(code) for code in range(0x2000, 0x200B))
)
_PUNCTUATION = (
    "==",
    "!=",
    ">=",
    "<=",
    "&&",
    "||",
    "=>",
    "->",
    "-",
    "!",
    ">",
    "<",
    ",",
    ":",
    ";",
    "(",
    ")",
    "{",
    "}",
)
# Longer lexemes outside the fragment that must not be split into admitted ones.
_FOREIGN_LEXEMES = ("<<", ">>", "::", "|>", "..", "**")
_KEYWORDS = frozenset(
    "atom_ref atom task_group task max_unroll str_bound semantics let if else while "
    "match fn struct enum trait impl import type where requires ensures body true "
    "false trusted unverified async await acquire resource effect extern consume "
    "invariant decreases effects resources for forall exists ref mut call perform "
    "law priority mode exclusive shared includes parent as contract chan send recv "
    "cancel".split()
)
_ARITHMETIC_PUNCTUATION = ("+", "*", "/", "%")
_ARITHMETIC_SYMBOLS = {
    "+": "bvadd",
    "-": "bvsub",
    "*": "bvmul",
    "/": "bvsdiv",
    "%": "bvsrem",
}
_DIVISION = frozenset({"/", "%"})
_FRAGMENT_KEYWORDS = frozenset("atom requires ensures body if else true false".split())


def _tokenize_source(
    text: str, *, arithmetic: bool = False, guard: _ResourceGuard | None = None
) -> list[tuple[str, str, int]]:
    """Return `(kind, text, position)` tokens; kind is punct, int, word or ident."""
    tokens: list[tuple[str, str, int]] = []
    index = 0
    length = len(text)
    punctuation = _PUNCTUATION + (_ARITHMETIC_PUNCTUATION if arithmetic else ())
    while index < length:
        if guard is not None:
            guard.check()
        char = text[index]
        if char in _MM_SPACE:
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index)
            index = length if newline == -1 else newline
            continue
        start = index
        if "0" <= char <= "9":
            while index < length and "0" <= text[index] <= "9":
                index += 1
            rest = text[index : index + 3]
            if len(rest) > 1 and (
                (rest[0] == "." and "0" <= rest[1] <= "9")
                or (
                    rest[0] in "eE"
                    and ("0" <= rest[1:].lstrip("+-")[:1] <= "9")
                    and rest[1:3] not in ("++", "--", "+-", "-+")
                )
            ):
                raise _Rejected("unsupported_source_construct")
            digits = text[start:index].lstrip("0") or "0"
            if len(digits) > 19 or int(digits) > I64_MAX:
                raise _Rejected("unsupported_source_construct")
            tokens.append(("int", digits, start))
        elif char.isalpha() or char == "_":
            while index < length and (text[index].isalnum() or text[index] == "_"):
                index += 1
            word = text[start:index]
            if word not in _KEYWORDS:
                tokens.append(("ident", word, start))
            elif word in _FRAGMENT_KEYWORDS:
                tokens.append(("word", word, start))
            else:
                raise _Rejected("unsupported_source_construct")
        else:
            if text.startswith(_FOREIGN_LEXEMES, index):
                raise _Rejected("unsupported_source_construct")
            for lexeme in punctuation:
                if text.startswith(lexeme, index):
                    break
            else:
                raise _Rejected("unsupported_source_construct")
            index += len(lexeme)
            tokens.append(("punct", lexeme, start))
        if len(tokens) >= MAX_SOURCE_TOKENS:
            raise _Rejected("source_profile_violation")
    return tokens


def _check_lexical_bounds(tokens, *, arithmetic: bool = False) -> None:
    depth = prefix_run = 0
    for index, (_kind, text, position) in enumerate(tokens):
        if text in ("(", "{"):
            depth += 1
        elif text in (")", "}"):
            depth = max(depth - 1, 0)
        prefix_run = prefix_run + 1 if text in ("!", "-") else 0
        if depth > MAX_LEXICAL_NESTING or prefix_run > MAX_PREFIX_RUN:
            raise _Rejected("source_profile_violation")
        # With binary `-` in the profile, the parser checks prefix `-` itself.
        if not arithmetic and text == "-" and index + 1 < len(tokens):
            kind, _digits, following = tokens[index + 1]
            if kind == "int" and following != position + 1:
                raise _Rejected("unsupported_source_construct")


# `.mm` canonical clause text


def _append_token(text: str, token: str) -> str:
    if text and token not in (")", ",", ";", ":", "}", "(") and not text.endswith("("):
        text += " "
    return text + token


def _clause_text(tokens) -> str:
    text = ""
    for token in tokens:
        text = _append_token(text, token[1])
    return text


def _body_text(tokens) -> str:
    if tokens[0][1] != "{":
        return _clause_text(tokens)
    text = "{"
    for token in tokens[1:]:
        if token[1] in ("{", "}"):
            text += " " + token[1]
        else:
            text = _append_token(text, token[1])
    return text


# `.mm` expression parser
#
# Nodes: ("num", value), ("var", name), ("bin", op, left, right),
# ("group", node) and ("if", condition, then, else) where each branch is
# (braced, node). "group" is kept only around a parenthesized comparison in
# `ensures`, where it stops comparison-chain flattening.

_EQUALITY = frozenset({"==", "!="})
_ORDERING = frozenset({"<", "<=", ">", ">="})
_BINDING_POWER = {
    "=>": (3, 4),
    "||": (5, 6),
    "&&": (7, 8),
    "==": (9, 10),
    "!=": (9, 10),
    "<": (11, 12),
    "<=": (11, 12),
    ">": (11, 12),
    ">=": (11, 12),
}
_ARITHMETIC_BINDING_POWER = {
    **_BINDING_POWER,
    "+": (21, 22),
    "-": (21, 22),
    "*": (23, 24),
    "/": (23, 24),
    "%": (23, 24),
}
_PREFIX_BINDING_POWER = 27


class _Parser:
    def __init__(self, tokens, *, keep_groups: bool, arithmetic: bool = False) -> None:
        self.tokens = tokens
        self.keep_groups = keep_groups
        self.arithmetic = arithmetic
        self.binding_power = (
            _ARITHMETIC_BINDING_POWER if arithmetic else _BINDING_POWER
        )
        self.index = 0
        self.depth = 0

    def peek(self) -> str | None:
        return self.tokens[self.index][1] if self.index < len(self.tokens) else None

    def take(self, expected: str | None = None) -> tuple[str, str, int]:
        if self.index >= len(self.tokens):
            raise _Rejected("unsupported_source_construct")
        token = self.tokens[self.index]
        if expected is not None and token[1] != expected:
            raise _Rejected("unsupported_source_construct")
        self.index += 1
        return token

    def expression(self, minimum: int = 0):
        left = self.prefix()
        while True:
            operator = self.peek()
            power = self.binding_power.get(operator)
            if power is None or power[0] < minimum:
                return left
            self.index += 1
            left = ("bin", operator, left, self.expression(power[1]))

    def prefix(self):
        self.depth += 1
        if self.depth > MAX_PARSE_DEPTH:
            raise _Rejected("source_profile_violation")
        node = self._prefix()
        self.depth -= 1
        return node

    def _prefix(self):
        kind, text, _position = self.take()
        if kind == "int":
            return ("num", int(text))
        if text in ("true", "false"):
            return ("var", text)
        if kind == "ident":
            # Core reads `name(`, `Name {` and `name<T>(` as calls or literals.
            if (
                self.peek() == "("
                or (text[0].isupper() and self.peek() == "{")
                or self._opens_type_arguments()
            ):
                raise _Rejected("unsupported_source_construct")
            return ("var", text)
        if text == "-":
            kind, digits, following = self.take()
            if kind != "int" or (self.arithmetic and following != _position + 1):
                raise _Rejected("unsupported_source_construct")
            return ("num", -int(digits))
        if text == "(":
            inner = self.expression()
            self.take(")")
            if (
                self.keep_groups
                and inner[0] == "bin"
                and inner[1] in _EQUALITY | _ORDERING
            ):
                return ("group", inner)
            return inner
        if text == "!":
            operand = self.expression(_PREFIX_BINDING_POWER)
            return ("if", operand, (True, ("var", "false")), (True, ("var", "true")))
        if text == "if":
            condition = self.expression()
            then_branch = self.branch()
            self.take("else")
            return ("if", condition, then_branch, self.branch())
        raise _Rejected("unsupported_source_construct")

    def _opens_type_arguments(self) -> bool:
        """Whether Core commits `<` to an explicit type-argument list here."""
        if self.peek() != "<":
            return False
        index = self.index + 1

        def at(position: int) -> str | None:
            return self.tokens[position][1] if position < len(self.tokens) else None

        while index < len(self.tokens):
            start = index
            if self.tokens[index][0] in ("ident", "word"):
                index += 1
            closer = {"(": ")", "<": ">"}.get(at(index))
            if closer:
                opener, depth = at(index), 1
                index += 1
                while depth and index < len(self.tokens):
                    depth += (at(index) == opener) - (at(index) == closer)
                    index += 1
            if index == start:
                return False
            if at(index) != ",":
                return at(index) == ">" and at(index + 1) in ("(", "{")
            index += 1
        return False

    def branch(self):
        """One expression, either bare or alone in a block with optional `;`."""
        if self.peek() != "{":
            return (False, self.expression())
        self.take("{")
        node = self.expression()
        if self.peek() == ";":
            self.take(";")
        self.take("}")
        return (True, node)

    def finish(self) -> None:
        if self.index != len(self.tokens):
            raise _Rejected("unsupported_source_construct")


def _flatten_chains(node):
    """Rewrite `a < b <= c` into `(a < b) && (b <= c)` as `ensures` does."""
    if node[0] == "group":
        return _flatten_chains(node[1])
    if node[0] == "if":
        branches = [(braced, _flatten_chains(body)) for braced, body in node[2:]]
        return ("if", _flatten_chains(node[1]), *branches)
    if node[0] != "bin":
        return node
    operator = node[1]
    family = next((f for f in (_EQUALITY, _ORDERING) if operator in f), None)
    if family is None:
        return ("bin", operator, _flatten_chains(node[2]), _flatten_chains(node[3]))
    links = []
    while node[0] == "bin" and node[1] in family:
        links.append((node[1], node[3]))
        node = node[2]
    operands = [_flatten_chains(node)]
    operands.extend(_flatten_chains(right) for _operator, right in reversed(links))
    result = None
    for index, (link, _right) in enumerate(reversed(links)):
        comparison = ("bin", link, operands[index], operands[index + 1])
        result = comparison if result is None else ("bin", "&&", result, comparison)
    return result


# `.mm` module shape and re-encoding


def _split_clause(tokens, index: int) -> tuple[list, int]:
    """Split at the first `;` outside parentheses and braces."""
    parens = braces = 0
    for end in range(index, len(tokens)):
        text = tokens[end][1]
        if text == "(":
            parens += 1
        elif text == ")":
            parens -= 1
        elif text == "{":
            braces += 1
        elif text == "}":
            braces -= 1
        elif text == ";" and braces == 0:
            if parens or end == index:
                break
            return tokens[index:end], end + 1
    raise _Rejected("source_profile_violation")


def _parse_source(
    data: bytes, *, profile: str = PROFILE, guard: _ResourceGuard | None = None
) -> dict:
    arithmetic = profile == ARITHMETIC_PROFILE
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Rejected("unsupported_source_construct") from exc
    tokens = _tokenize_source(text, arithmetic=arithmetic, guard=guard)
    _check_lexical_bounds(tokens, arithmetic=arithmetic)
    header = _Parser(tokens, keep_groups=False)

    def expect(expected: str) -> None:
        if header.peek() != expected:
            raise _Rejected("source_profile_violation")
        header.index += 1

    def identifier() -> str:
        if header.index >= len(tokens) or tokens[header.index][0] != "ident":
            raise _Rejected("source_profile_violation")
        return header.take()[1]

    expect("atom")
    atom = identifier()
    expect("(")
    params: list[str] = []
    while header.peek() != ")":
        name = identifier()
        expect(":")
        expect("i64")
        if name == "result" or name in params or len(params) >= MAX_PARAMETERS:
            raise _Rejected("source_profile_violation")
        params.append(name)
        if header.peek() != ",":
            break
        header.index += 1
    expect(")")
    expect("->")
    expect("i64")

    clauses: dict[str, list] = {}
    for _ in range(2):
        keyword = header.peek()
        if keyword not in ("requires", "ensures") or keyword in clauses:
            raise _Rejected("source_profile_violation")
        header.index += 1
        expect(":")
        clauses[keyword], header.index = _split_clause(tokens, header.index)
    expect("body")
    expect(":")
    body_tokens, header.index = _split_clause(tokens, header.index)
    if header.index != len(tokens):
        raise _Rejected("source_profile_violation")

    if not arithmetic and [token[1] for token in clauses["requires"]] != ["true"]:
        raise _Rejected("vacuity_control_unsupported")

    def contract_clause(clause_tokens):
        forbidden = (",", ":", "if", "else", "{", "}")
        if any(token[1] in forbidden for token in clause_tokens):
            raise _Rejected("unsupported_source_construct")
        parser = _Parser(clause_tokens, keep_groups=True, arithmetic=arithmetic)
        node = parser.expression()
        parser.finish()
        return _flatten_chains(node)

    requires = contract_clause(clauses["requires"])
    if requires == ("var", "false"):
        raise _Rejected("vacuity_control_unsupported")
    ensures = contract_clause(clauses["ensures"])
    body_parser = _Parser(body_tokens, keep_groups=False, arithmetic=arithmetic)
    braced, body = body_parser.branch()
    body_parser.finish()
    if body_tokens[0][1] == "{" and not braced:
        raise _Rejected("unsupported_source_construct")

    return {
        "atom": atom,
        "params": params,
        "requires_text": _clause_text(clauses["requires"]),
        "ensures_text": _clause_text(clauses["ensures"]),
        "body_text": _body_text(body_tokens),
        "profile": profile,
        "requires": requires,
        "ensures": ensures,
        "body": body,
    }


def _bitvector(value: int) -> str:
    return f"#x{value % 2**64:016x}"


class _Encoder:
    """Re-encode the obligation as nested lists of SMT-LIB symbols."""

    def __init__(self, params: list[str], body, *, arithmetic: bool = False) -> None:
        self.symbols = {name: f"input_{index}" for index, name in enumerate(params)}
        self.body = body
        self.emitted = 0
        self.arithmetic = arithmetic
        self.path: list = []
        # Definedness obligations in post-order of the encoded expressions.
        self.definedness: list = []

    def enter(self, depth: int) -> None:
        self.emitted += 1
        if depth > MAX_ENCODE_DEPTH or self.emitted > MAX_EMITTED_NODES:
            raise _Rejected("source_profile_violation")

    def leaf(self, node) -> str:
        if node[0] == "num":
            return _bitvector(node[1])
        if node[0] == "var" and node[1] in self.symbols:
            return self.symbols[node[1]]
        raise _Rejected("unsupported_source_construct")

    def integer(self, node, depth: int, *, in_condition: bool = False):
        self.enter(depth)
        if node[0] == "bin" and self.arithmetic and node[1] in _ARITHMETIC_SYMBOLS:
            _tag, operator, left, right = node
            if in_condition and operator in _DIVISION:
                raise _Rejected("unsupported_source_construct")
            first = self.integer(left, depth + 1, in_condition=in_condition)
            second = self.integer(right, depth + 1, in_condition=in_condition)
            if operator in _DIVISION:
                self.require_defined(first, second)
            return [_ARITHMETIC_SYMBOLS[operator], first, second]
        if node[0] != "if":
            return self.leaf(node)
        _tag, condition, (then_braced, then_node), (else_braced, else_node) = node
        encoded = self.boolean(condition, depth + 1, in_body=True)
        if not (then_braced and else_braced):
            raise _Rejected("unsupported_source_construct")
        branches = []
        for guard, branch in ((encoded, then_node), (["not", encoded], else_node)):
            self.path.append(guard)
            branches.append(
                self.integer(branch, depth + 1, in_condition=in_condition)
            )
            self.path.pop()
        return ["ite", encoded, *branches]

    def require_defined(self, dividend, divisor) -> None:
        defined = [
            "and",
            ["not", ["=", divisor, _bitvector(0)]],
            [
                "not",
                [
                    "and",
                    ["=", dividend, I64_MIN_BITVECTOR],
                    ["=", divisor, _bitvector(-1)],
                ],
            ],
        ]
        if self.path:
            guard = self.path[0] if len(self.path) == 1 else ["and", *self.path]
            defined = ["=>", guard, defined]
        self.definedness.append(defined)

    def operand(self, node, depth: int, *, in_body: bool, substitute: bool):
        if not in_body and substitute and node == ("var", "result"):
            return self.integer(self.body, depth)
        if in_body:
            return self.integer(node, depth, in_condition=True)
        self.enter(depth)
        return self.leaf(node)

    def boolean(self, node, depth: int, *, in_body: bool, substitute: bool = True):
        self.enter(depth)
        if node[0] == "var" and node[1] in ("true", "false"):
            return node[1]
        flags = {"in_body": in_body, "substitute": substitute}
        if node[0] == "bin":
            _tag, operator, left, right = node
            if operator in _EQUALITY | _ORDERING:
                first = self.operand(left, depth + 1, **flags)
                second = self.operand(right, depth + 1, **flags)
                if operator == "==":
                    return ["=", first, second]
                if operator == "!=":
                    return ["not", ["=", first, second]]
                symbol = {"<": "bvslt", "<=": "bvsle", ">": "bvsgt", ">=": "bvsge"}
                return [symbol[operator], first, second]
            connective = {"&&": "and", "||": "or", "=>": "=>"}.get(operator)
            if connective is None:
                raise _Rejected("unsupported_source_construct")
            first = self.boolean(left, depth + 1, **flags)
            second = self.boolean(right, depth + 1, **flags)
            return [connective, first, second]
        if (
            node[0] == "if"
            and node[2][1] == ("var", "false")
            and node[3][1] == ("var", "true")
        ):
            return ["not", self.boolean(node[1], depth + 1, **flags)]
        raise _Rejected("unsupported_source_construct")


def _expected_obligation(source: dict) -> list:
    # The body must be a well-formed integer expression even if `result` is unused.
    arguments = (source["params"], source["body"])
    arithmetic = source["profile"] == ARITHMETIC_PROFILE
    body = _Encoder(*arguments, arithmetic=arithmetic)
    body.integer(source["body"], 0)
    requires = _Encoder(*arguments, arithmetic=arithmetic).boolean(
        source["requires"], 0, in_body=False, substitute=False
    )
    encoder = _Encoder(*arguments, arithmetic=arithmetic)
    ensures = encoder.boolean(source["ensures"], 0, in_body=False)
    conclusion = ["and", *body.definedness, ensures] if body.definedness else ensures
    declarations = [
        ["declare-fun", f"input_{index}", [], ["_", "BitVec", "64"]]
        for index in range(len(source["params"]))
    ]
    return [
        ["set-logic", "QF_BV"],
        *declarations,
        ["assert", ["and", requires, ["not", conclusion]]],
        ["check-sat"],
    ]


# SMT-LIB parser


def _parse_solver_input(
    data: bytes, *, guard: _ResourceGuard | None = None
) -> list:
    # Printable ASCII and SMT-LIB whitespace only, so no solver can see a line
    # break or token boundary that this parser does not.
    if any(not (32 <= byte <= 126 or byte in b"\t\r\n") for byte in data):
        raise _Rejected("solver_input_contract_violation")
    text = data.decode("ascii")
    forms: list = []
    stack: list[list] = []
    index = count = 0
    while index < len(text):
        if guard is not None:
            guard.check()
        char = text[index]
        if char in " \t\r\n":
            index += 1
            continue
        if char == ";":
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue
        count += 1
        if count > MAX_SMT_TOKENS:
            raise _Rejected("validator_resource_failure")
        if char in '"|\\':
            raise _Rejected("solver_input_contract_violation")
        if char == "(":
            if len(stack) >= MAX_SMT_DEPTH:
                raise _Rejected("validator_resource_failure")
            stack.append([])
            index += 1
            continue
        if char == ")":
            if not stack:
                raise _Rejected("solver_input_contract_violation")
            node = stack.pop()
            index += 1
        else:
            start = index
            while index < len(text) and text[index] not in ' \t\r\n();"|\\':
                index += 1
            node = text[start:index]
        (stack[-1] if stack else forms).append(node)
    if stack:
        raise _Rejected("solver_input_contract_violation")
    return forms


def _render(node) -> str:
    return node if type(node) is str else f"({' '.join(map(_render, node))})"


def _head(form) -> str | None:
    if type(form) is list and form and type(form[0]) is str:
        return form[0]
    return None


def _check_solver_envelope(forms: list) -> tuple[list, list]:
    """Return `(declarations, assertion)` of a single-query QF_BV script."""
    if not forms or _head(forms[0]) != "set-logic" or forms[0][1:] != ["QF_BV"]:
        raise _Rejected("solver_input_logic_mismatch")
    if (
        len(forms) < 3
        or forms[-1] != ["check-sat"]
        or _head(forms[-2]) != "assert"
        or len(forms[-2]) != 2
        or any(_head(form) != "declare-fun" for form in forms[1:-2])
    ):
        raise _Rejected("solver_input_contract_violation")
    return forms[1:-2], forms[-2][1]


def _unbound_symbol(
    assertion, declared: set[str], *, guard: _ResourceGuard | None = None
) -> bool:
    pending = [assertion]
    while pending:
        if guard is not None:
            guard.check()
        node = pending.pop()
        if type(node) is list:
            # `_` introduces an indexed identifier; its arguments are not symbols.
            if _head(node) != "_":
                pending.extend(node[1:] if _head(node) is not None else node)
        elif not (
            node in declared or node in ("true", "false") or node.startswith("#")
        ):
            return True
    return False


# Evaluation


def _validator_identity() -> dict:
    try:
        digest = _sha256(Path(__file__).read_bytes())
    except OSError:
        digest = None
    return {
        "id": VALIDATOR_ID,
        "version": VALIDATOR_VERSION,
        "implementation_sha256": digest,
        "runtime_pinning": "not_established",
    }


def _check_contract_binding(contract, manifest, source, members) -> bool:
    identity = json.dumps(
        {
            "ensures": source["ensures_text"],
            "params": [{"name": name, "type": "i64"} for name in source["params"]],
            "profile": ARITHMETIC_SPECIFICATION_PROFILE
            if source["profile"] == ARITHMETIC_PROFILE
            else SPECIFICATION_PROFILE,
            "requires": source["requires_text"],
            "return_type": "i64",
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    specification_sha256 = _sha256(identity.encode("utf-8"))
    obligation_id = f"{source['atom']}:postcondition:{specification_sha256}"
    specification = contract["specification"]
    return (
        contract["atom"] == manifest["atom"] == source["atom"]
        and contract["obligation_id"] == manifest["obligation_id"] == obligation_id
        and contract["source_sha256"] == _sha256(members[SOURCE_MEMBER])
        and contract["specification_sha256"] == specification_sha256
        and contract["implementation_sha256"]
        == _sha256(source["body_text"].encode("utf-8"))
        and [binder["name"] for binder in specification["binders"]] == source["params"]
        and specification["requires"] == source["requires_text"]
        and specification["ensures"] == source["ensures_text"]
        and contract["transformation"]["output_identity"]
        == _sha256(members[SOLVER_INPUT_MEMBER])
    )


def evaluate_bundle(
    bundle: Path,
    *,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    memory_mb: int = DEFAULT_MEMORY_MB,
) -> dict:
    """Return the deterministic validation report for one bundle directory."""
    _validate_resource_limits(timeout_ms, memory_mb)
    return evaluate_members(
        *load_bundle_members(bundle),
        timeout_ms=timeout_ms,
        memory_mb=memory_mb,
    )


def evaluate_members(
    members: dict[str, bytes | None],
    members_valid: bool,
    *,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    memory_mb: int = DEFAULT_MEMORY_MB,
) -> dict:
    """Validate bundle bytes the caller already holds and will go on to use."""
    _validate_resource_limits(timeout_ms, memory_mb)
    with _ResourceGuard(timeout_ms=timeout_ms, memory_mb=memory_mb) as guard:
        return _evaluate_members_guarded(members, members_valid, guard)


def _evaluate_members_guarded(
    members: dict[str, bytes | None],
    members_valid: bool,
    guard: _ResourceGuard,
) -> dict:
    resource_exhausted = False
    checks = dict.fromkeys(CHECKS, False)
    failures: set[str] = set()
    report = {
        "schema_version": REPORT_SCHEMA,
        "outcome": "not_validated",
        "source_profile": PROFILE,
        "validation_method": VALIDATION_METHOD,
        "source_sha256": None,
        "semantic_contract_sha256": None,
        "solver_input_sha256": None,
        "canonical_solver_input_sha256": None,
        "obligation_id": None,
        "checks": checks,
        "failure_reasons": [],
        "validator": _validator_identity(),
        "checks_not_performed": list(CHECKS_NOT_PERFORMED),
    }

    def attempt(step, *args, **kwargs):
        nonlocal resource_exhausted
        if resource_exhausted:
            return None
        try:
            guard.check(force=True)
            result = step(*args, **kwargs)
            guard.check(force=True)
            return result
        except _Rejected as exc:
            failures.add(exc.reason)
        except (_ResourceLimitExceeded, MemoryError, RecursionError):
            resource_exhausted = True
            failures.add("validator_resource_failure")
        return None

    checks["bundle_members_valid"] = members_valid
    if not checks["bundle_members_valid"]:
        failures.add("invalid_bundle_member")
    for name, field in (
        (SOURCE_MEMBER, "source_sha256"),
        (CONTRACT_MEMBER, "semantic_contract_sha256"),
        (SOLVER_INPUT_MEMBER, "solver_input_sha256"),
    ):
        if members[name] is not None:
            report[field] = _sha256(members[name])

    manifest = contract = source = expected = None
    profile = PROFILE
    if members[MANIFEST_MEMBER] is not None:
        manifest = attempt(
            _load_document,
            members[MANIFEST_MEMBER],
            _is_manifest,
            "invalid_manifest_json",
            guard=guard,
        )
    if manifest is not None:
        profile = report["source_profile"] = manifest["source_profile"]
    if members[CONTRACT_MEMBER] is not None:
        contract = attempt(
            _load_document,
            members[CONTRACT_MEMBER],
            _CONTRACT_SHAPES[profile],
            "invalid_semantic_contract_json",
            guard=guard,
        )

    if manifest is not None:
        bound = [
            (manifest[key], members[name])
            for key, name in (
                ("source", SOURCE_MEMBER),
                ("semantic_contract", CONTRACT_MEMBER),
                ("solver_input", SOLVER_INPUT_MEMBER),
            )
        ]
        checks["bundle_digests_valid"] = all(
            data is not None
            and entry == {"sha256": _sha256(data), "size_bytes": len(data)}
            for entry, data in bound
        )
        if not checks["bundle_digests_valid"]:
            failures.add("bundle_digest_mismatch")

    if members[SOURCE_MEMBER] is not None:
        source = attempt(
            _parse_source, members[SOURCE_MEMBER], profile=profile, guard=guard
        )
        if source is not None:
            expected = attempt(_expected_obligation, source)
            checks["source_profile_valid"] = expected is not None

    if (
        expected is not None
        and manifest is not None
        and contract is not None
        and members[SOLVER_INPUT_MEMBER] is not None
    ):
        if _check_contract_binding(contract, manifest, source, members):
            checks["semantic_contract_binding_valid"] = True
            report["obligation_id"] = contract["obligation_id"]
        else:
            failures.add("semantic_contract_binding_mismatch")

    forms = None
    if members[SOLVER_INPUT_MEMBER] is not None:
        forms = attempt(_parse_solver_input, members[SOLVER_INPUT_MEMBER], guard=guard)
    if forms is not None:
        checks["solver_input_structural_normalization_valid"] = True
        canonical = "".join(f"{_render(form)}\n" for form in forms)
        report["canonical_solver_input_sha256"] = _sha256(canonical.encode("ascii"))
        envelope = attempt(_check_solver_envelope, forms)
        checks["solver_input_contract_valid"] = envelope is not None
        if envelope is not None and expected is not None:
            declarations, assertion = envelope
            declarations_match = declarations == expected[1:-2]
            if not declarations_match:
                failures.add("solver_input_declaration_mismatch")
            declared = {
                form[1]
                for form in declarations
                if len(form) > 1 and type(form[1]) is str
            }
            unbound = attempt(_unbound_symbol, assertion, declared, guard=guard)
            if unbound:
                failures.add("solver_input_unbound_symbol")
            if not resource_exhausted:
                if assertion != expected[-2][1]:
                    failures.add("solver_input_reencoding_mismatch")
                checks["reencoding_exact_match_valid"] = forms == expected

    if not resource_exhausted:
        try:
            guard.check(force=True)
        except _ResourceLimitExceeded:
            failures.add("validator_resource_failure")

    report["failure_reasons"] = [name for name in FAILURE_REASONS if name in failures]
    if not failures and all(checks.values()):
        report["outcome"] = "validated"
    return report


# CLI


def build_semantic_correspondence_recheck_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser()
    parser.add_argument(
        "--bundle",
        required=True,
        help="Semantic correspondence bundle directory.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Report file to write, outside the bundle.",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=DEFAULT_TIMEOUT_MS,
        help=(
            "Wall-clock time limit in milliseconds for validation "
            f"(1..{MAX_TIMEOUT_MS}, default {DEFAULT_TIMEOUT_MS})."
        ),
    )
    parser.add_argument(
        "--memory-mb",
        type=int,
        default=DEFAULT_MEMORY_MB,
        help=(
            "RSS memory-growth limit in MiB for validation "
            f"(1..{MAX_MEMORY_MB}, default {DEFAULT_MEMORY_MB})."
        ),
    )
    return parser


def _output_overlaps_bundle(output: str, bundle: str) -> bool:
    output_real = os.path.realpath(output)
    bundle_real = os.path.realpath(bundle)
    if os.path.commonpath((output_real, bundle_real)) == bundle_real:
        return True
    if not os.path.exists(output):
        return False
    return any(
        os.path.exists(member) and os.path.samefile(member, output)
        for member in (os.path.join(bundle, name) for name in MEMBER_BOUNDS)
    )


def main_semantic_correspondence_recheck(
    args: argparse.Namespace | None = None,
) -> int:
    """Write the report; exit 0 only when the outcome is `validated`."""
    if args is None:
        args = build_semantic_correspondence_recheck_parser().parse_args()
    try:
        if _output_overlaps_bundle(args.output, args.bundle):
            print(
                "semantic-correspondence-recheck: --output must be outside the bundle",
                file=sys.stderr,
            )
            return 1
        timeout_ms = getattr(args, "timeout_ms", DEFAULT_TIMEOUT_MS)
        memory_mb = getattr(args, "memory_mb", DEFAULT_MEMORY_MB)
        _validate_resource_limits(timeout_ms, memory_mb)
        report = evaluate_bundle(
            Path(args.bundle), timeout_ms=timeout_ms, memory_mb=memory_mb
        )
        document = json.dumps(report, indent=2, sort_keys=True) + "\n"
        Path(args.output).write_text(document, encoding="utf-8")
    except (OSError, ValueError):
        print(
            "semantic-correspondence-recheck: could not write the report",
            file=sys.stderr,
        )
        return 1
    return 0 if report["outcome"] == "validated" else 1

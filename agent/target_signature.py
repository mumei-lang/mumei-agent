"""Parse and compare explicit signatures for generated top-level Mumei atoms."""
from __future__ import annotations

import os
import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

_TOKEN = re.compile(
    r'//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\[\s\S]|[^"\\])*(?:"|\Z)|->|\w+|\S'
)
MAX_SIGNATURE_FILE_BYTES = 64 * 1024
_HEADER_ENDS = {
    "", "{", ";", "atom", "trusted", "async", "unverified", "type", "import", "struct",
    "enum", "trait", "impl", "extern", "resource", "effect",
    "requires", "ensures", "body", "effects", "invariant", "decreases", "cover",
    "consume", "resources", "max_unroll", "str_bound", "contract", "semantics",
    "effect_pre", "effect_post",
}


@dataclass(frozen=True)
class TargetSignature:
    name: str
    params: tuple[tuple[str, str], ...]
    return_type: str

    def prompt_constraint(self) -> str:
        params = ", ".join(f"{name}: {type_name}" for name, type_name in self.params)
        return (
            "\n\n# Required target atom signature\n"
            f"`atom {self.name}({params}) -> {self.return_type}`\n"
            "Implement the corresponding requested atom with this exact signature. "
            "It takes precedence over conflicting signatures in the spec, skeleton, or "
            "previous code. Adapt the implementation and contracts to it; do not add a "
            "duplicate or an unrelated atom just to match the signature."
        )


@dataclass(frozen=True)
class SignatureCheckResult:
    expected: TargetSignature
    found: tuple[TargetSignature, ...]
    diffs: dict

    @property
    def matches(self) -> bool:
        return not self.diffs

    def report(self) -> dict:
        return {
            "error": "signature_mismatch",
            "expected": asdict(self.expected),
            "found": [asdict(signature) for signature in self.found],
            "diffs": self.diffs,
        }


class SignatureMismatchError(Exception):
    def __init__(self, result: SignatureCheckResult):
        super().__init__("Generated code does not match the target atom signature")
        self.report = result.report()


def _is_identifier(value: str) -> bool:
    return bool(value) and (value[0].isalpha() or value[0] == "_") and all(
        char.isalnum() or char == "_" for char in value[1:]
    )


def _open_signature_file(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def read_target_signature_file(path: str | Path) -> str:
    with open(path, "rb", opener=_open_signature_file) as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("target signature must be a regular file")
        data = file.read(MAX_SIGNATURE_FILE_BYTES + 1)
    if len(data) > MAX_SIGNATURE_FILE_BYTES:
        raise ValueError("target signature file is too large")
    return data.decode("utf-8")


class _SignatureParser:
    def __init__(self, tokens: list[str], pos: int = 0):
        self.tokens = tokens
        self.pos = pos

    def peek(self) -> str:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ""

    def accept(self, token: str) -> bool:
        if self.peek() != token:
            return False
        self.pos += 1
        return True

    def expect(self, token: str) -> None:
        if not self.accept(token):
            raise ValueError(f"expected {token!r}")

    def identifier(self) -> str:
        name = self.peek()
        if not _is_identifier(name):
            raise ValueError("expected an identifier")
        self.pos += 1
        return name

    def type_ref(self, depth: int = 0, *, parameter_type: bool = True) -> str:
        if depth >= 64:
            raise ValueError("type nesting is too deep")
        if self.accept("["):
            inner = self.type_ref(depth + 1)
            self.expect("]")
            return f"[{inner}]"
        if self.accept("("):
            types = [self.type_ref(depth + 1)]
            self.expect(",")
            types.append(self.type_ref(depth + 1))
            while self.accept(","):
                types.append(self.type_ref(depth + 1))
            self.expect(")")
            return f"({', '.join(types)})"
        name = self.identifier()
        if name == "atom_ref" and parameter_type and self.accept("("):
            params = []
            if not self.accept(")"):
                params.append(self.type_ref(depth + 1))
                while self.accept(","):
                    params.append(self.type_ref(depth + 1))
                self.expect(")")
            result = f"atom_ref({', '.join(params)})"
            if self.accept("->"):
                result += f" -> {self.type_ref(depth + 1)}"
                if self.accept("with"):
                    if self.accept("["):
                        effects = []
                        if not self.accept("]"):
                            effects.append(self.identifier())
                            while self.accept(","):
                                effects.append(self.identifier())
                            self.expect("]")
                        result += f" with [{', '.join(effects)}]"
                    else:
                        result += f" with {self.identifier()}"
            return result
        if self.accept("<"):
            types = [self.type_ref(depth + 1)]
            while self.accept(","):
                types.append(self.type_ref(depth + 1))
            self.expect(">")
            return f"{name}<{', '.join(types)}>"
        return name

    def signature(self) -> TargetSignature:
        name = self.identifier()
        self.expect("(")
        params = []
        seen = set()
        while not self.accept(")"):
            param = self.identifier()
            if param in seen:
                raise ValueError("duplicate parameter name")
            seen.add(param)
            self.expect(":")
            params.append((param, self.type_ref()))
            if not self.accept(","):
                self.expect(")")
                break
        self.expect("->")
        return TargetSignature(name, tuple(params), self.type_ref(parameter_type=False))


def parse_target_signature(raw: str) -> TargetSignature:
    """Parse a standalone atom header, with an optional leading `atom`."""
    parser = _SignatureParser(_TOKEN.findall(raw))
    if parser.tokens[:1] == ["atom"] and parser.tokens[1:2] != ["("]:
        parser.accept("atom")
    signature = parser.signature()
    if parser.peek():
        raise ValueError("unexpected text after the return type")
    return signature


def _mm_atom_headers(mm_code: str) -> list[tuple[str, TargetSignature | None, int | None]]:
    matches = [match for match in _TOKEN.finditer(mm_code) if not match[0].startswith(("//", "/*"))]
    tokens = [match[0] for match in matches]
    headers = []
    nesting = 0
    for pos, token in enumerate(tokens):
        if token in ("{", "(", "["):
            nesting += 1
        elif token in ("}", ")", "]"):
            nesting = max(0, nesting - 1)
        elif token == "atom" and not nesting and pos + 1 < len(tokens):
            parser = _SignatureParser(tokens, pos + 1)
            name = parser.peek()
            if not _is_identifier(name):
                continue
            try:
                signature = parser.signature()
                if parser.peek() not in _HEADER_ENDS:
                    raise ValueError("unexpected text after the return type")
            except ValueError:
                signature = None
            offset = matches[parser.pos].start() if signature and parser.pos < len(matches) else None
            headers.append((name, signature, offset))
    return headers


def extract_mm_atom_signatures(mm_code: str) -> list[TargetSignature]:
    return [signature for _, signature, _ in _mm_atom_headers(mm_code) if signature is not None]


def target_clause_offset(mm_code: str, expected: TargetSignature) -> int | None:
    """Locate the first colon-delimited clause of the given atom header."""
    matches = [(signature, offset) for name, signature, offset in _mm_atom_headers(mm_code) if name == expected.name]
    if len(matches) != 1:
        return None
    signature, offset = matches[0]
    if signature == expected and offset is not None and re.match(
        r"(?:requires|ensures|effects|body)\s*:", mm_code[offset:]
    ):
        return offset
    return None


def check_target_signature(mm_code: str, expected: TargetSignature) -> SignatureCheckResult:
    headers = _mm_atom_headers(mm_code)
    found = tuple(signature for _, signature, _ in headers if signature is not None)
    candidates = [signature for name, signature, _ in headers if name == expected.name]
    diffs = {}
    if not candidates:
        diffs["name"] = {"expected": expected.name, "found": [name for name, _, _ in headers]}
    elif len(candidates) != 1:
        diffs["atom_count"] = {"expected": 1, "found": len(candidates)}
    elif (actual := candidates[0]) is None:
        diffs["header"] = "target atom lacks a supported explicit signature"
    else:
        for key, wanted, got in (
            ("param_count", len(expected.params), len(actual.params)),
            ("param_names", [name for name, _ in expected.params], [name for name, _ in actual.params]),
            ("param_types", [ty for _, ty in expected.params], [ty for _, ty in actual.params]),
            ("return_type", expected.return_type, actual.return_type),
        ):
            if wanted != got:
                diffs[key] = {"expected": wanted, "found": got}
    return SignatureCheckResult(expected, found, diffs)

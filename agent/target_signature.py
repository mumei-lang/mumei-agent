"""Parse and compare explicit signatures for generated top-level Mumei atoms."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TOKEN = re.compile(
    r'//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\[\s\S]|[^"\\])*"|->|[A-Za-z_][A-Za-z0-9_]*|\S'
)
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
        if not _IDENT.fullmatch(name):
            raise ValueError("expected an identifier")
        self.pos += 1
        return name

    def type_ref(self, depth: int = 0) -> str:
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
        return TargetSignature(name, tuple(params), self.type_ref())


def parse_target_signature(raw: str) -> TargetSignature:
    """Parse a standalone atom header, with an optional leading `atom`."""
    parser = _SignatureParser(_TOKEN.findall(raw))
    parser.accept("atom")
    signature = parser.signature()
    if parser.peek():
        raise ValueError("unexpected text after the return type")
    return signature


def _mm_atom_headers(mm_code: str) -> list[tuple[str, TargetSignature | None]]:
    tokens = [token for token in _TOKEN.findall(mm_code) if not token.startswith(("//", "/*"))]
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
            if not _IDENT.fullmatch(name):
                continue
            try:
                signature = parser.signature()
                if parser.peek() not in _HEADER_ENDS:
                    raise ValueError("unexpected text after the return type")
            except ValueError:
                signature = None
            headers.append((name, signature))
    return headers


def extract_mm_atom_signatures(mm_code: str) -> list[TargetSignature]:
    return [signature for _, signature in _mm_atom_headers(mm_code) if signature is not None]


def check_target_signature(mm_code: str, expected: TargetSignature) -> SignatureCheckResult:
    headers = _mm_atom_headers(mm_code)
    found = tuple(signature for _, signature in headers if signature is not None)
    candidates = [signature for name, signature in headers if name == expected.name]
    diffs = {}
    if not candidates:
        diffs["name"] = {"expected": expected.name, "found": [name for name, _ in headers]}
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

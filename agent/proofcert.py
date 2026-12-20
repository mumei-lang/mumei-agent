"""Typed accessors for Mumei proof certificates.

This module mirrors the canonical proof-certificate schema copied from the
``mumei`` repository and keeps the certificate-level vocabularies in one place.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any


class Z3CheckResult(str, Enum):
    UNSAT = "unsat"
    SAT = "sat"
    UNKNOWN = "unknown"
    SKIPPED = "skipped"
    LEAN_VERIFIED = "lean_verified"
    TIMEOUT = "timeout"
    RESOURCE_LIMIT = "resource_limit"
    SPURIOUS_CANDIDATE = "spurious_candidate"


class VerificationStatus(str, Enum):
    VERIFIED = "verified"
    FAILED = "failed"
    SKIPPED = "skipped"
    TRUSTED = "trusted"
    ESCALATION_CANDIDATE = "escalation_candidate"
    UNKNOWN = "unknown"
    UNVERIFIABLE = "unverifiable"


def _maybe_enum(value: object, enum_cls: type[Enum]) -> object:
    if not isinstance(value, str):
        return value
    try:
        return enum_cls(value)
    except ValueError:
        return value


def _mapping(value: object) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, Mapping):
        return dict(value)
    return None


def _string(value: object) -> str | None:
    return value if isinstance(value, str) else None


@dataclass(slots=True)
class AtomCertificate:
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AtomCertificate":
        return cls(raw=data if isinstance(data, dict) else dict(data))

    @classmethod
    def from_path(cls, path: str | Path) -> "AtomCertificate":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise TypeError("atom certificate must be a mapping")
        return cls.from_dict(payload)

    @property
    def name(self) -> str | None:
        return _string(self.raw.get("name"))

    @property
    def z3_check_result(self) -> Z3CheckResult | str | None:
        return _maybe_enum(self.raw.get("z3_check_result"), Z3CheckResult)

    @property
    def status(self) -> VerificationStatus | str | None:
        return _maybe_enum(self.raw.get("status"), VerificationStatus)

    @property
    def body_expr(self) -> str | None:
        return _string(self.raw.get("body_expr"))

    @property
    def requires(self) -> str | None:
        return _string(self.raw.get("requires"))

    @property
    def ensures(self) -> str | None:
        return _string(self.raw.get("ensures"))

    @property
    def content_hash(self) -> str | None:
        return _string(self.raw.get("content_hash"))

    @property
    def proof_hash(self) -> str | None:
        return _string(self.raw.get("proof_hash"))

    @property
    def z3_result_class(self) -> str | None:
        return _string(self.raw.get("z3_result_class"))

    @property
    def escalation_reason(self) -> str | None:
        return _string(self.raw.get("escalation_reason"))

    @property
    def translator_version(self) -> str | None:
        return _string(self.raw.get("translator_version"))

    @property
    def bridge_lemma_hash(self) -> str | None:
        return _string(self.raw.get("bridge_lemma_hash"))

    @property
    def lean_metadata(self) -> dict[str, Any] | None:
        return _mapping(self.raw.get("lean_metadata"))

    @property
    def lean_result_metadata(self) -> dict[str, Any] | None:
        return _mapping(self.raw.get("lean_result_metadata"))


@dataclass(slots=True)
class ProofCertificate:
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProofCertificate":
        return cls(raw=data if isinstance(data, dict) else dict(data))

    @classmethod
    def from_path(cls, path: str | Path) -> "ProofCertificate":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise TypeError("proof certificate must be a mapping")
        return cls.from_dict(payload)

    @property
    def file(self) -> str | None:
        return _string(self.raw.get("file"))

    @property
    def version(self) -> str | None:
        return _string(self.raw.get("version"))

    @property
    def mumei_version(self) -> str | None:
        return _string(self.raw.get("mumei_version"))

    @property
    def z3_version(self) -> str | None:
        return _string(self.raw.get("z3_version"))

    @property
    def certificate_hash(self) -> str | None:
        return _string(self.raw.get("certificate_hash"))

    @property
    def all_verified(self) -> bool | None:
        value = self.raw.get("all_verified")
        return value if isinstance(value, bool) else None

    @property
    def atoms(self) -> list[AtomCertificate]:
        atoms = self.raw.get("atoms")
        if not isinstance(atoms, list):
            return []
        return [
            AtomCertificate.from_dict(atom)
            for atom in atoms
            if isinstance(atom, Mapping)
        ]

    @property
    def candidates(self) -> list[AtomCertificate]:
        candidates = self.raw.get("candidates")
        if not isinstance(candidates, list):
            return []
        return [
            AtomCertificate.from_dict(candidate)
            for candidate in candidates
            if isinstance(candidate, Mapping)
        ]

    @property
    def modules(self) -> dict[str, Any] | None:
        return _mapping(self.raw.get("modules"))

    @property
    def harness_contract(self) -> str | None:
        """Harness contract path/identifier recorded by mumei (P5-A metadata)."""
        return _string(self.raw.get("harness_contract"))

    @property
    def intent_fidelity(self) -> dict[str, Any] | None:
        """Natural-language intent-fidelity metadata (P5-A metadata)."""
        return _mapping(self.raw.get("intent_fidelity"))

    @property
    def artifact_paths(self) -> list[str]:
        """Canonical ``artifact_paths`` the harness should collect or validate."""
        paths = self.raw.get("artifact_paths")
        if not isinstance(paths, list):
            return []
        return [str(path) for path in paths if isinstance(path, str)]

    @property
    def budget_policy_fingerprint(self) -> str | None:
        """Fingerprint of the retry/budget policy used by the harness."""
        return _string(self.raw.get("budget_policy_fingerprint"))

    @property
    def lean_provenance(self) -> dict[str, Any] | None:
        """``lean_provenance`` recorded on bundles produced by mumei."""
        return _mapping(self.raw.get("lean_provenance"))

    def iter_atoms(
        self,
        include_candidates: bool = True,
    ) -> Iterator[AtomCertificate]:
        return iter_atoms(self, include_candidates=include_candidates)


def iter_atoms(
    cert_or_payload: object,
    *,
    include_candidates: bool = True,
) -> Iterator[AtomCertificate]:
    """Yield every atom embedded in a certificate-like payload."""

    visited: set[int] = set()

    def _consume(payload: object) -> Iterator[AtomCertificate]:
        if isinstance(payload, AtomCertificate):
            yield payload
            return
        if isinstance(payload, ProofCertificate):
            payload = payload.raw
        if not isinstance(payload, Mapping):
            return
        payload_id = id(payload)
        if payload_id in visited:
            return
        visited.add(payload_id)

        for item in payload.get("atoms") or []:
            if isinstance(item, Mapping):
                yield AtomCertificate.from_dict(item)
        if include_candidates:
            for item in payload.get("candidates") or []:
                if isinstance(item, Mapping):
                    yield AtomCertificate.from_dict(item)

        modules = payload.get("modules")
        if isinstance(modules, Mapping):
            for module_cert in modules.values():
                yield from _consume(module_cert)

        for key in ("certificate", "report", "proof_certificate"):
            nested = payload.get(key)
            if isinstance(nested, Mapping):
                yield from _consume(nested)

    yield from _consume(cert_or_payload)


EVIDENCE_GENERATION_SCHEMA_V1 = "mumei.evidence-generation/v1"
EVIDENCE_GENERATION_EXACT_V1 = "exact_v1"
EVIDENCE_GENERATION_UNKNOWN = "unknown_generation"
EVIDENCE_GENERATION_UNSUPPORTED = "unsupported_version"
EVIDENCE_GENERATION_MALFORMED = "malformed"

_EVIDENCE_GENERATION_KEYS = {
    "schema",
    "semantic_model",
    "additional_checks",
    "assurance_checks",
    "execution_envelope",
}
_SEMANTIC_MODEL_KEYS = {"integer_encoding", "f64_model"}
_ADDITIONAL_CHECK_KEYS = {"fixed_width_overflow_check"}
_ASSURANCE_CHECK_KEYS = {"vacuity_check"}
_EXECUTION_ENVELOPE_KEYS = {"status", "detail"}


class EvidenceGenerationError(ValueError):
    """Certificate evidence cannot be consumed for semantic-mode-sensitive use."""

    def __init__(self, blocker: dict[str, Any]):
        self.blocker = blocker
        super().__init__(str(blocker.get("detail") or blocker.get("error_code")))


def _semantic_extension_problem(value: object, path: str) -> str | None:
    if not isinstance(value, Mapping):
        return f"{path} must be an object"
    extra = sorted(set(value) - _EVIDENCE_GENERATION_KEYS)
    missing = sorted(_EVIDENCE_GENERATION_KEYS - set(value))
    if extra:
        return f"{path} carries {len(extra)} uninterpretable semantic-bearing extension(s)"
    if missing:
        return f"{path} is missing required evidence-generation field(s): {', '.join(missing)}"
    return None


def _closed_object_problem(
    value: object,
    path: str,
    expected: set[str],
) -> str | None:
    if not isinstance(value, Mapping):
        return f"{path} must be an object"
    extra = sorted(set(value) - expected)
    missing = sorted(expected - set(value))
    if extra:
        return f"{path} carries {len(extra)} uninterpretable semantic-bearing extension(s)"
    if missing:
        return f"{path} is missing required evidence-generation field(s): {', '.join(missing)}"
    return None


def classify_atom_evidence_generation(
    atom: AtomCertificate | Mapping[str, Any],
    atom_index: int | None = None,
) -> dict[str, Any]:
    """Classify one atom's evidence-generation metadata without guessing a mode.

    Missing metadata is ``unknown_generation``. Exact v1 is the only consumable
    schema for semantic-mode-sensitive consumers. Unknown schema versions,
    malformed values, or unknown fields in the closed metadata object are
    explicit failures rather than silently ignored extensions.
    """

    raw = atom.raw if isinstance(atom, AtomCertificate) else atom
    base = {"atom_index": atom_index, "schema": None}
    if "evidence_generation" not in raw:
        return {
            **base,
            "state": EVIDENCE_GENERATION_UNKNOWN,
            "detail": "evidence_generation metadata is absent",
        }
    value = raw.get("evidence_generation")
    if not isinstance(value, Mapping):
        return {
            **base,
            "state": EVIDENCE_GENERATION_MALFORMED,
            "detail": "evidence_generation must be an object",
        }
    schema = value.get("schema")
    if not isinstance(schema, str):
        return {
            **base,
            "state": EVIDENCE_GENERATION_MALFORMED,
            "detail": "evidence_generation.schema is missing or not a string",
        }
    if schema != EVIDENCE_GENERATION_SCHEMA_V1:
        return {
            **base,
            "state": EVIDENCE_GENERATION_UNSUPPORTED,
            "detail": "evidence-generation schema is unsupported",
        }
    base["schema"] = schema
    problem = _semantic_extension_problem(value, "evidence_generation")
    if problem is not None:
        return {**base, "state": EVIDENCE_GENERATION_MALFORMED, "detail": problem}

    semantic = value.get("semantic_model")
    problem = _closed_object_problem(semantic, "evidence_generation.semantic_model", _SEMANTIC_MODEL_KEYS)
    if problem is None:
        assert isinstance(semantic, Mapping)
        if semantic.get("integer_encoding") not in {"int", "bv64"}:
            problem = "semantic_model.integer_encoding is not a supported v1 value"
        elif semantic.get("f64_model") not in {"exact_rational", "ieee754"}:
            problem = "semantic_model.f64_model is not a supported v1 value"
    if problem is not None:
        return {**base, "state": EVIDENCE_GENERATION_MALFORMED, "detail": problem}

    additional = value.get("additional_checks")
    problem = _closed_object_problem(additional, "evidence_generation.additional_checks", _ADDITIONAL_CHECK_KEYS)
    if problem is None:
        assert isinstance(additional, Mapping)
        if not isinstance(additional.get("fixed_width_overflow_check"), bool):
            problem = "additional_checks.fixed_width_overflow_check must be boolean"
    if problem is not None:
        return {**base, "state": EVIDENCE_GENERATION_MALFORMED, "detail": problem}

    assurance = value.get("assurance_checks")
    problem = _closed_object_problem(assurance, "evidence_generation.assurance_checks", _ASSURANCE_CHECK_KEYS)
    if problem is None:
        assert isinstance(assurance, Mapping)
        if not isinstance(assurance.get("vacuity_check"), bool):
            problem = "assurance_checks.vacuity_check must be boolean"
    if problem is not None:
        return {**base, "state": EVIDENCE_GENERATION_MALFORMED, "detail": problem}

    envelope = value.get("execution_envelope")
    problem = _closed_object_problem(envelope, "evidence_generation.execution_envelope", _EXECUTION_ENVELOPE_KEYS)
    if problem is None:
        assert isinstance(envelope, Mapping)
        detail = envelope.get("detail")
        if envelope.get("status") != "deferred":
            problem = "execution_envelope.status must be deferred in v1"
        elif not isinstance(detail, str) or not detail.strip():
            problem = "execution_envelope.detail must be a non-empty string"
    if problem is not None:
        return {**base, "state": EVIDENCE_GENERATION_MALFORMED, "detail": problem}

    assert isinstance(semantic, Mapping)
    legacy_encoding = raw.get("encoding", "int")
    if legacy_encoding not in {"int", "bv64"}:
        return {
            **base,
            "state": EVIDENCE_GENERATION_MALFORMED,
            "detail": "legacy encoding is not a supported v1 value",
        }
    if legacy_encoding != semantic.get("integer_encoding"):
        return {
            **base,
            "state": EVIDENCE_GENERATION_MALFORMED,
            "detail": "legacy encoding disagrees with evidence_generation.semantic_model.integer_encoding",
        }
    return {
        **base,
        "state": EVIDENCE_GENERATION_EXACT_V1,
        "detail": "exact mumei.evidence-generation/v1 metadata",
    }


def assess_evidence_generation(payload: object) -> dict[str, Any]:
    """Aggregate evidence-generation metadata state across certificate atoms."""

    atoms = list(iter_atoms(payload)) if isinstance(payload, (Mapping, ProofCertificate, AtomCertificate)) else []
    rows = [
        classify_atom_evidence_generation(atom, atom_index=index)
        for index, atom in enumerate(atoms)
    ]
    if not rows:
        return {
            "state": EVIDENCE_GENERATION_UNKNOWN,
            "rows": [],
            "detail": "certificate contains no consumable atom evidence-generation metadata",
        }
    for state in (
        EVIDENCE_GENERATION_UNSUPPORTED,
        EVIDENCE_GENERATION_MALFORMED,
        EVIDENCE_GENERATION_UNKNOWN,
    ):
        matches = [row for row in rows if row["state"] == state]
        if matches:
            return {
                "state": state,
                "rows": rows,
                "detail": matches[0]["detail"],
            }
    return {
        "state": EVIDENCE_GENERATION_EXACT_V1,
        "rows": rows,
        "detail": "all certificate atoms carry exact mumei.evidence-generation/v1 metadata",
    }


def semantic_evidence_generation_blocker(
    payload: object,
    *,
    consumer: str,
) -> dict[str, Any] | None:
    """Return a fail-closed blocker for semantic-mode-sensitive consumption.

    ``None`` means every atom carries exact v1 metadata. Unknown-generation
    certificates are never promoted to a default mode; freshness/integrity-only
    callers should not use this gate because they do not consume semantic
    strength.
    """

    assessment = assess_evidence_generation(payload)
    state = assessment["state"]
    if state == EVIDENCE_GENERATION_EXACT_V1:
        return None
    error_codes = {
        EVIDENCE_GENERATION_UNKNOWN: "unknown_generation_evidence",
        EVIDENCE_GENERATION_UNSUPPORTED: "unsupported_evidence_generation_schema",
        EVIDENCE_GENERATION_MALFORMED: "malformed_evidence_generation",
    }
    offending = [
        row
        for row in assessment["rows"]
        if row["state"] != EVIDENCE_GENERATION_EXACT_V1
    ][:8]
    return {
        "error_code": error_codes[state],
        "evidence_generation_state": state,
        "detail": (
            f"{consumer}: certificate evidence generation is {state}; "
            "semantic-mode-sensitive consumption requires exact "
            f"{EVIDENCE_GENERATION_SCHEMA_V1} metadata and never assumes default mode"
        ),
        "assessment_detail": assessment["detail"],
        "atoms": offending,
    }


def require_semantic_evidence_generation(payload: object, *, consumer: str) -> None:
    """Raise unless *payload* is exact-v1 semantic evidence for every atom."""

    blocker = semantic_evidence_generation_blocker(payload, consumer=consumer)
    if blocker is not None:
        raise EvidenceGenerationError(blocker)


def artifact_paths_of(payload: object) -> list[str]:
    """Collect declared ``artifact_paths`` from a certificate or bundle payload.

    Walks the same nesting as :func:`iter_atoms` — the top-level certificate
    plus ``modules`` entries and ``certificate`` / ``report`` /
    ``proof_certificate`` wrappers — and returns each declared
    ``artifact_paths`` entry exactly once, in declaration order.
    """

    visited: set[int] = set()
    seen: set[str] = set()
    collected: list[str] = []

    def _consume(value: object) -> None:
        if isinstance(value, ProofCertificate):
            value = value.raw
        if not isinstance(value, Mapping):
            return
        value_id = id(value)
        if value_id in visited:
            return
        visited.add(value_id)

        paths = value.get("artifact_paths")
        if isinstance(paths, list):
            for path in paths:
                if isinstance(path, str) and path not in seen:
                    seen.add(path)
                    collected.append(path)

        modules = value.get("modules")
        if isinstance(modules, Mapping):
            for module_cert in modules.values():
                _consume(module_cert)
        for key in ("certificate", "report", "proof_certificate"):
            _consume(value.get(key))

    _consume(payload)
    return collected


def validate_artifact_paths(
    paths: object,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Check each declared artifact path exists, per the harness contract.

    ``paths`` is the canonical ``artifact_paths`` list. Relative entries are
    resolved against ``base_dir`` (default: the current directory). The
    result preserves declaration order; each row is ``{"path": p, "exists":
    bool, "resolved": str}`` so consumers can collect or compare per-module
    certificates and bundles without new artifact keys.
    """

    root = Path(base_dir) if base_dir is not None else Path.cwd()
    rows: list[dict[str, Any]] = []
    if not isinstance(paths, list):
        return rows
    for entry in paths:
        if not isinstance(entry, str):
            continue
        candidate = Path(entry)
        resolved = candidate if candidate.is_absolute() else root / candidate
        rows.append(
            {
                "path": entry,
                "exists": resolved.exists(),
                "resolved": str(resolved),
            }
        )
    return rows


__all__ = [
    "EVIDENCE_GENERATION_SCHEMA_V1",
    "EVIDENCE_GENERATION_EXACT_V1",
    "EVIDENCE_GENERATION_UNKNOWN",
    "EVIDENCE_GENERATION_UNSUPPORTED",
    "EVIDENCE_GENERATION_MALFORMED",
    "AtomCertificate",
    "EvidenceGenerationError",
    "ProofCertificate",
    "VerificationStatus",
    "Z3CheckResult",
    "artifact_paths_of",
    "assess_evidence_generation",
    "classify_atom_evidence_generation",
    "iter_atoms",
    "require_semantic_evidence_generation",
    "semantic_evidence_generation_blocker",
    "validate_artifact_paths",
]

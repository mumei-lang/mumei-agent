"""Typed evidence acceptance permits and authority for mumei-agent (#2073).

Mirrors mumei-core's `AcceptancePath` vocabulary (`mumei-core/src/proof_cert/authority.rs`)
so agent-side consumers cannot silently promote saved representation/producer
descriptors or cached certificates into fresh verification credit.

`EvidenceAcceptancePermit` and `EvidenceAcceptanceAuthority` are sealed with a
module-private sentinel (`_SEAL`) so code outside this module cannot forge a
permit by direct dataclass instantiation.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class AcceptancePath(str, Enum):
    """Per-atom acceptance path vocabulary aligned with mumei-core."""

    FRESH_Z3 = "fresh_z3"
    FRESH_LEAN = "fresh_lean"
    PROJECT_CACHE = "project_cache"
    PROOF_STORE = "proof_store"
    IMPORT = "import"
    TRUSTED = "trusted"
    ASSUMED = "assumed"
    NOT_ACCEPTED = "not_accepted"

    @property
    def is_reuse(self) -> bool:
        return self in (
            AcceptancePath.PROJECT_CACHE,
            AcceptancePath.PROOF_STORE,
            AcceptancePath.IMPORT,
        )

    @property
    def is_fresh_proof(self) -> bool:
        return self in (AcceptancePath.FRESH_Z3, AcceptancePath.FRESH_LEAN)


class EvidenceAuthorityError(ValueError):
    """Raised when evidence acceptance violates authority or reuse policy."""


@dataclass(frozen=True)
class AgentReusePolicy:
    """Explicit reuse policy governing what prior evidence the agent may accept."""

    allow_project_cache: bool = False
    allow_proof_store: bool = False
    allow_import: bool = False
    allow_lean_reuse: bool = False

    @classmethod
    def no_reuse(cls) -> AgentReusePolicy:
        return cls(
            allow_project_cache=False,
            allow_proof_store=False,
            allow_import=False,
            allow_lean_reuse=False,
        )

    @classmethod
    def allow_all(cls) -> AgentReusePolicy:
        return cls(
            allow_project_cache=True,
            allow_proof_store=True,
            allow_import=True,
            allow_lean_reuse=True,
        )

    def allows(self, path: AcceptancePath, *, is_lean_verified: bool = False) -> bool:
        if path is AcceptancePath.PROJECT_CACHE:
            return self.allow_project_cache
        if path is AcceptancePath.PROOF_STORE:
            return self.allow_proof_store
        if path is AcceptancePath.IMPORT:
            return self.allow_import and (not is_lean_verified or self.allow_lean_reuse)
        return True


# Module-private sentinel preventing direct external construction of permits/authority.
_SEAL = object()

_VALID_STATUS_Z3_PAIRS: dict[str, frozenset[str]] = {
    "verified": frozenset({"unsat", "lean_verified"}),
    "trusted": frozenset({"skipped"}),
    "failed": frozenset(
        {"sat", "spurious_candidate", "timeout", "resource_limit", "unknown", "skipped"}
    ),
    "skipped": frozenset({"skipped"}),
    "escalation_candidate": frozenset(
        {"skipped", "unknown", "timeout", "resource_limit", "unsat", "sat", "spurious_candidate"}
    ),
    "unknown": frozenset({"unknown", "timeout", "resource_limit"}),
    "unverifiable": frozenset({"skipped", "unknown"}),
}


@dataclass(frozen=True)
class EvidenceAcceptancePermit:
    """Sealed typed capability witnessing an audited atom acceptance path."""

    atom_name: str
    path: AcceptancePath
    z3_check_result: str
    status: str
    reused_from_store: bool
    verification_reuse: str | None
    _seal: object = None

    def __post_init__(self) -> None:
        if self._seal is not _SEAL:
            raise EvidenceAuthorityError(
                "EvidenceAcceptancePermit cannot be constructed directly; "
                "use EvidenceAcceptanceAuthority"
            )


def _derive_expected_path(atom: dict[str, Any]) -> AcceptancePath:
    name = atom.get("name", "<unknown>")
    status = atom.get("status")
    z3_result = atom.get("z3_check_result")
    raw_reused = atom.get("reused_from_store", False)
    if type(raw_reused) is not bool:
        raise EvidenceAuthorityError(
            f"atom '{name}': reused_from_store must be a boolean"
        )
    reused_from_store = raw_reused
    verification_reuse = atom.get("verification_reuse")
    raw_assumed = atom.get("assumed_clauses")
    if raw_assumed is None:
        assumed_clauses: list[Any] = []
    elif type(raw_assumed) is list:
        assumed_clauses = raw_assumed
    else:
        raise EvidenceAuthorityError(
            f"atom '{name}': assumed_clauses must be a list"
        )

    if reused_from_store and verification_reuse is not None:
        raise EvidenceAuthorityError(
            f"atom '{atom.get('name', '<unknown>')}': "
            "reused_from_store and verification_reuse cannot both be set"
        )
    if reused_from_store:
        return AcceptancePath.PROOF_STORE
    if verification_reuse == "project_cache":
        return AcceptancePath.PROJECT_CACHE
    if verification_reuse == "import":
        return AcceptancePath.IMPORT
    if verification_reuse is not None:
        raise EvidenceAuthorityError(
            f"atom '{atom.get('name', '<unknown>')}': "
            f"unknown verification_reuse '{verification_reuse}'"
        )
    if status == "trusted":
        return AcceptancePath.TRUSTED
    if status == "verified":
        if assumed_clauses:
            return AcceptancePath.ASSUMED
        if z3_result == "lean_verified":
            return AcceptancePath.FRESH_LEAN
        if z3_result == "unsat":
            return AcceptancePath.FRESH_Z3
    return AcceptancePath.NOT_ACCEPTED


class EvidenceAcceptanceAuthority:
    """Narrow authority enforcing ReusePolicy over loaded certificates & descriptors."""

    def __init__(self, policy: AgentReusePolicy, *, _seal: object = None) -> None:
        if _seal is not _SEAL:
            raise EvidenceAuthorityError(
                "EvidenceAcceptanceAuthority cannot be constructed directly; "
                "use EvidenceAcceptanceAuthority.for_policy(policy)"
            )
        if not isinstance(policy, AgentReusePolicy):
            raise EvidenceAuthorityError("policy must be an AgentReusePolicy")
        self._policy = policy

    @classmethod
    def for_policy(cls, policy: AgentReusePolicy) -> EvidenceAcceptanceAuthority:
        return cls(policy, _seal=_SEAL)

    @property
    def policy(self) -> AgentReusePolicy:
        return self._policy

    def permit_from_certificate_atom(
        self, atom: dict[str, Any]
    ) -> EvidenceAcceptancePermit:
        if type(atom) is not dict:
            raise EvidenceAuthorityError("certificate atom entry must be a JSON object")
        name = atom.get("name")
        if type(name) is not str or not name:
            raise EvidenceAuthorityError("certificate atom entry missing non-empty name")
        status = atom.get("status")
        z3_result = atom.get("z3_check_result")
        if type(status) is not str or type(z3_result) is not str:
            raise EvidenceAuthorityError(
                f"atom '{name}': status and z3_check_result must be strings"
            )
        allowed_z3 = _VALID_STATUS_Z3_PAIRS.get(status)
        normalized_z3 = "timeout" if z3_result.startswith("timeout:") else z3_result
        if allowed_z3 is None or normalized_z3 not in allowed_z3:
            raise EvidenceAuthorityError(
                f"atom '{name}': invalid verdict pair ({z3_result}, {status})"
            )

        expected_path = _derive_expected_path(atom)
        declared_raw = atom.get("acceptance_path")
        if declared_raw is not None:
            try:
                declared_path = AcceptancePath(declared_raw)
            except ValueError as exc:
                raise EvidenceAuthorityError(
                    f"atom '{name}': unknown acceptance_path '{declared_raw}'"
                ) from exc
            if declared_path is not expected_path:
                raise EvidenceAuthorityError(
                    f"atom '{name}': acceptance_path '{declared_path.value}' "
                    f"disagrees with derived path '{expected_path.value}'"
                )

        is_lean = z3_result == "lean_verified"
        if not self._policy.allows(expected_path, is_lean_verified=is_lean):
            raise EvidenceAuthorityError(
                f"atom '{name}': reuse via '{expected_path.value}' is disallowed by policy"
            )

        return EvidenceAcceptancePermit(
            atom_name=name,
            path=expected_path,
            z3_check_result=z3_result,
            status=status,
            reused_from_store=bool(atom.get("reused_from_store", False)),
            verification_reuse=atom.get("verification_reuse"),
            _seal=_SEAL,
        )

    def evaluate_certificate(
        self, cert: dict[str, Any]
    ) -> dict[str, EvidenceAcceptancePermit]:
        if type(cert) is not dict or type(cert.get("atoms")) is not list:
            raise EvidenceAuthorityError("certificate must be a JSON object with an atoms list")
        permits: dict[str, EvidenceAcceptancePermit] = {}
        for atom in cert["atoms"]:
            permit = self.permit_from_certificate_atom(atom)
            if permit.atom_name in permits:
                raise EvidenceAuthorityError(
                    f"duplicate atom '{permit.atom_name}' in certificate"
                )
            permits[permit.atom_name] = permit
        return permits

    def permit_from_producer_descriptor(
        self, descriptor: dict[str, Any], *, atom_name: str
    ) -> EvidenceAcceptancePermit:
        """Convert a producer-identity descriptor without promoting it to proof credit.

        A `mumei.evidence-producer-identity/v1` match only checks declared
        provenance fields; it never discharges claim truth or freshness, so it
        always produces `AcceptancePath.NOT_ACCEPTED`.
        """
        if (
            type(descriptor) is not dict
            or descriptor.get("schema_version") != "mumei.evidence-producer-identity/v1"
            or descriptor.get("identity") not in ("match", "mismatch")
        ):
            raise EvidenceAuthorityError(
                "descriptor must be a valid mumei.evidence-producer-identity/v1 object"
            )
        if type(atom_name) is not str or not atom_name:
            raise EvidenceAuthorityError("atom_name must be a non-empty string")
        return EvidenceAcceptancePermit(
            atom_name=atom_name,
            path=AcceptancePath.NOT_ACCEPTED,
            z3_check_result="skipped",
            status="skipped",
            reused_from_store=False,
            verification_reuse=None,
            _seal=_SEAL,
        )

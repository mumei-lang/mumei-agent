from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from agent.proofcert import (
    ProofCertificate,
    VerificationStatus,
    Z3CheckResult,
    iter_atoms,
    validate_artifact_paths,
)
from tests.test_lean_bridge_e2e import ABS_SATURATING_BODY, LEAN_PROOF_ATOM


def _schema_path() -> Path:
    return Path(__file__).resolve().parents[1] / "schema" / "proof-cert.schema.json"


def _schema() -> dict:
    return json.loads(_schema_path().read_text(encoding="utf-8"))


def _representative_certificate() -> dict:
    cert = {
        "version": "p0-b-test",
        "timestamp": "2024-01-01T00:00:00Z",
        "z3_version": "4.12.2",
        "file": "std/math/abs.mm",
        "mumei_version": "test-fixture",
        "all_verified": True,
        "atoms": [
            {
                "name": LEAN_PROOF_ATOM,
                "z3_check_result": Z3CheckResult.LEAN_VERIFIED.value,
                "status": VerificationStatus.VERIFIED.value,
                "content_hash": "fixture-abs-saturating",
                "requires": "true",
                "ensures": "result >= 0",
                "body_expr": ABS_SATURATING_BODY,
                "z3_result_class": "unknown",
            }
        ],
    }
    return cert


def test_enum_values_match_vendored_schema() -> None:
    schema = _schema()

    assert [member.value for member in Z3CheckResult] == schema["$defs"][
        "z3CheckResult"
    ]["enum"]
    assert [member.value for member in VerificationStatus] == schema["$defs"][
        "verificationStatus"
    ]["enum"]


def test_from_dict_round_trips_raw() -> None:
    payload = _representative_certificate()
    cert = ProofCertificate.from_dict(payload)

    assert cert.raw == payload
    assert cert.file == "std/math/abs.mm"
    assert cert.atoms[0].name == LEAN_PROOF_ATOM
    assert cert.atoms[0].z3_check_result == Z3CheckResult.LEAN_VERIFIED
    assert cert.atoms[0].status == VerificationStatus.VERIFIED


def test_iter_atoms_flattens_atoms_candidates_and_modules() -> None:
    payload = {
        "atoms": [{"name": "root_atom", "z3_check_result": "unknown"}],
        "candidates": [{"name": "root_candidate", "z3_check_result": "unknown"}],
        "modules": {
            "std/foo.mm": {
                "atoms": [{"name": "module_atom", "z3_check_result": "unknown"}],
                "modules": {
                    "std/bar.mm": {
                        "candidates": [
                            {"name": "nested_candidate", "z3_check_result": "unknown"}
                        ]
                    }
                },
            }
        },
    }

    names = [atom.name for atom in iter_atoms(payload)]
    atom_only_names = [atom.name for atom in iter_atoms(payload, include_candidates=False)]
    cert = ProofCertificate.from_dict(payload)
    cert_names = [atom.name for atom in cert.iter_atoms()]
    cert_atom_only_names = [
        atom.name for atom in cert.iter_atoms(include_candidates=False)
    ]

    assert names == [
        "root_atom",
        "root_candidate",
        "module_atom",
        "nested_candidate",
    ]
    assert atom_only_names == ["root_atom", "module_atom"]
    assert cert_names == names
    assert cert_atom_only_names == atom_only_names


def test_representative_certificate_validates_against_schema() -> None:
    schema = _schema()
    cert = _representative_certificate()

    Draft202012Validator(schema).validate(cert)

    top_level_keys = set(cert)
    schema_top_level_keys = set(schema.get("properties", {}))
    assert top_level_keys <= schema_top_level_keys

    atom_keys = set(cert["atoms"][0])
    schema_atom_keys = set(schema["$defs"]["atomCertificate"]["properties"])
    assert atom_keys <= schema_atom_keys


def test_evidence_generation_exact_v1_is_accepted_for_semantic_consumption() -> None:
    from agent.proofcert import assess_evidence_generation
    from tests.evidence_generation_fixtures import (
        evidence_generation_v1,
        synthesize_exact_v1_evidence_certificate,
    )

    payload = synthesize_exact_v1_evidence_certificate(
        {"atoms": [{"name": "ok", "z3_check_result": "unsat"}]}
    )

    assessment = assess_evidence_generation(payload)

    assert assessment["state"] == "exact_v1"
    assert assessment["rows"][0]["schema"] == evidence_generation_v1()["schema"]


def test_legacy_certificate_is_unknown_generation_never_default_mode() -> None:
    from agent.proofcert import (
        assess_evidence_generation,
        semantic_evidence_generation_blocker,
    )

    payload = {"atoms": [{"name": "legacy", "z3_check_result": "unsat"}]}

    assessment = assess_evidence_generation(payload)
    blocker = semantic_evidence_generation_blocker(payload, consumer="test consumer")

    assert assessment["state"] == "unknown_generation"
    assert blocker is not None
    assert blocker["error_code"] == "unknown_generation_evidence"
    assert "default mode" in blocker["detail"]
    assert "assumes default mode" in blocker["detail"]
    assert assessment["rows"][0]["state"] != "exact_v1"


def test_unknown_evidence_generation_schema_is_explicitly_unsupported() -> None:
    from agent.proofcert import assess_evidence_generation, semantic_evidence_generation_blocker
    from tests.evidence_generation_fixtures import evidence_generation_v1

    metadata = evidence_generation_v1()
    metadata["schema"] = "mumei.evidence-generation/v2"
    payload = {
        "atoms": [
            {
                "name": "future",
                "z3_check_result": "unsat",
                "evidence_generation": metadata,
            }
        ]
    }

    assessment = assess_evidence_generation(payload)
    blocker = semantic_evidence_generation_blocker(payload, consumer="test consumer")

    assert assessment["state"] == "unsupported_version"
    assert blocker is not None
    assert blocker["error_code"] == "unsupported_evidence_generation_schema"


def test_uninterpretable_evidence_generation_extension_fails_closed() -> None:
    from agent.proofcert import assess_evidence_generation
    from tests.evidence_generation_fixtures import evidence_generation_v1

    metadata = evidence_generation_v1()
    metadata["semantic_mode_extension"] = {"unexpected": True}
    payload = {
        "atoms": [
            {
                "name": "extended",
                "z3_check_result": "unsat",
                "evidence_generation": metadata,
            }
        ]
    }

    assessment = assess_evidence_generation(payload)

    assert assessment["state"] == "malformed"
    assert "uninterpretable semantic-bearing extension" in assessment["detail"]




def test_evidence_generation_blocker_never_echoes_untrusted_schema_extension_or_atom_name() -> None:
    from agent.proofcert import semantic_evidence_generation_blocker
    from tests.evidence_generation_fixtures import evidence_generation_v1

    attacker_schema = "mumei.evidence-generation/v2-attacker-controlled-output"
    attacker_extension = "attacker_controlled_extension_output"
    attacker_atom = "attacker-controlled-atom-name-output"
    metadata = evidence_generation_v1()
    metadata["schema"] = attacker_schema
    payload = {
        "atoms": [
            {
                "name": attacker_atom,
                "z3_check_result": "unsat",
                "evidence_generation": metadata,
            }
        ]
    }

    blocker = semantic_evidence_generation_blocker(payload, consumer="test consumer")

    assert blocker is not None
    rendered = json.dumps(blocker, ensure_ascii=False)
    assert attacker_schema not in rendered
    assert attacker_atom not in rendered
    assert blocker["atoms"][0]["atom_index"] == 0

    metadata = evidence_generation_v1()
    metadata[attacker_extension] = {"unexpected": True}
    payload["atoms"][0]["evidence_generation"] = metadata
    blocker = semantic_evidence_generation_blocker(payload, consumer="test consumer")

    assert blocker is not None
    rendered = json.dumps(blocker, ensure_ascii=False)
    assert attacker_extension not in rendered
    assert attacker_atom not in rendered


def test_mixed_exact_and_legacy_atoms_do_not_become_exact_evidence() -> None:
    from agent.proofcert import assess_evidence_generation
    from tests.evidence_generation_fixtures import evidence_generation_v1

    payload = {
        "atoms": [
            {
                "name": "exact",
                "z3_check_result": "unsat",
                "evidence_generation": evidence_generation_v1(),
            },
            {"name": "legacy", "z3_check_result": "unsat"},
        ]
    }

    assert assess_evidence_generation(payload)["state"] == "unknown_generation"


def test_integrity_only_accessors_accept_legacy_certificate() -> None:
    payload = {
        "version": "legacy-cert",
        "file": "legacy.mm",
        "artifact_paths": ["legacy.mm", "legacy.proof.json"],
        "atoms": [{"name": "legacy", "z3_check_result": "unsat"}],
    }

    cert = ProofCertificate.from_dict(payload)

    assert cert.file == "legacy.mm"
    assert cert.artifact_paths == ["legacy.mm", "legacy.proof.json"]
    rows = validate_artifact_paths(payload["artifact_paths"], base_dir=Path.cwd())
    assert [row["path"] for row in rows] == payload["artifact_paths"]


def test_exact_v1_metadata_matches_vendored_closed_schema() -> None:
    from tests.evidence_generation_fixtures import evidence_generation_v1

    schema = _schema()
    cert = _representative_certificate()
    cert["mumei_version"] = "synthetic-evidence-generation-v1-fixture"
    cert["atoms"][0]["evidence_generation"] = evidence_generation_v1()

    Draft202012Validator(schema).validate(cert)

    malformed = json.loads(json.dumps(cert))
    malformed["atoms"][0]["evidence_generation"]["semantic_mode_extension"] = True
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(malformed)


def test_legacy_certificate_without_metadata_remains_schema_valid() -> None:
    Draft202012Validator(_schema()).validate(_representative_certificate())


def test_bv64_metadata_conflicts_with_implicit_legacy_int_encoding() -> None:
    from agent.proofcert import classify_atom_evidence_generation
    from tests.evidence_generation_fixtures import evidence_generation_v1

    atom = _representative_certificate()["atoms"][0]
    atom.pop("encoding", None)
    atom["evidence_generation"] = evidence_generation_v1(integer_encoding="bv64")

    assert classify_atom_evidence_generation(atom)["state"] == "malformed"


def test_explicit_unknown_legacy_encoding_is_malformed() -> None:
    from agent.proofcert import classify_atom_evidence_generation
    from tests.evidence_generation_fixtures import evidence_generation_v1

    atom = _representative_certificate()["atoms"][0]
    atom["encoding"] = "int128"
    atom["evidence_generation"] = evidence_generation_v1()

    assert classify_atom_evidence_generation(atom)["state"] == "malformed"


def test_unknown_schema_is_classified_before_v1_shape_interpretation() -> None:
    from agent.proofcert import classify_atom_evidence_generation

    atom = {
        "name": "future",
        "evidence_generation": {
            "schema": "mumei.evidence-generation/v2",
            "future_semantic_model": {"integer_encoding": "int128"},
        },
    }

    row = classify_atom_evidence_generation(atom)

    assert row["state"] == "unsupported_version"
    assert row["schema"] is None


@pytest.mark.parametrize(
    ("mutation", "detail_fragment"),
    (
        (lambda m: m.pop("semantic_model"), "missing required"),
        (lambda m: m["semantic_model"].update(future_width_model=True), "semantic_model"),
        (lambda m: m["semantic_model"].update(integer_encoding="int128"), "integer_encoding"),
        (lambda m: m["semantic_model"].update(f64_model="approximate"), "f64_model"),
        (lambda m: m["additional_checks"].update(fixed_width_overflow_check="yes"), "fixed_width_overflow_check"),
        (lambda m: m["assurance_checks"].update(vacuity_check="yes"), "vacuity_check"),
        (lambda m: m["execution_envelope"].update(status="checked"), "execution_envelope.status"),
        (lambda m: m["execution_envelope"].update(detail=""), "execution_envelope.detail"),
    ),
    ids=(
        "missing-required-field",
        "nested-extension",
        "bad-integer-encoding",
        "bad-f64-model",
        "bad-additional-check-type",
        "bad-assurance-check-type",
        "bad-execution-envelope-status",
        "empty-execution-envelope-detail",
    ),
)
def test_malformed_exact_v1_shapes_fail_closed(mutation, detail_fragment: str) -> None:
    from agent.proofcert import classify_atom_evidence_generation
    from tests.evidence_generation_fixtures import evidence_generation_v1

    metadata = evidence_generation_v1()
    mutation(metadata)
    row = classify_atom_evidence_generation(
        {"name": "malformed", "evidence_generation": metadata}
    )

    assert row["state"] == "malformed"
    assert detail_fragment in row["detail"]

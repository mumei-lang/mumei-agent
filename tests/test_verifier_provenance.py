"""Epistemic typing of verifier provenance (#1598)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from agent.verifier_provenance import (
    INFERENCE_BASIS,
    INFERENCE_CEILING,
    TYPING_SCHEMA,
    resolve_verifier_provenance,
    validate_verifier_provenance,
)


def _valid() -> dict:
    return resolve_verifier_provenance(None)


class TestEpistemicStructure:
    def test_no_binary_is_honest_not_established(self):
        prov = resolve_verifier_provenance(None)
        assert validate_verifier_provenance(prov) == []
        assert prov["established"]["mumei_bin_present"] is False
        assert prov["established"]["mumei_bin_sha256"].startswith("not_established")
        assert prov["inferred"]["mumei_source_commit"].startswith("not_established")
        assert prov["inferred"]["mumei_source_commit_basis"] == "not_established"

    def test_established_and_inferred_tiers_separated(self):
        prov = _valid()
        assert set(prov) == {"epistemic_typing", "established", "inferred"}
        assert "mumei_source_commit" not in prov["established"]
        assert "mumei_bin_sha256" not in prov["inferred"]

    def test_real_binary_split(self, tmp_path):
        binary = tmp_path / "mumei"
        binary.write_bytes(b"binary-bytes")
        prov = resolve_verifier_provenance(str(binary))
        assert validate_verifier_provenance(prov) == []
        assert prov["established"]["mumei_bin_sha256"] == hashlib.sha256(b"binary-bytes").hexdigest()
        assert prov["established"]["mumei_bin_present"] is True


class TestInferenceNeverTrustRoot:
    def test_repo_shaped_copied_binary_stays_inferred(self, tmp_path):
        """A copied binary inside a repository-shaped directory must not gain
        verified provenance — the commit is labeled inferred or not_established."""
        # build a repo-shaped directory three levels above the binary
        repo = tmp_path / "repo-shaped"
        (repo / "target" / "debug").mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        binary = repo / "target" / "debug" / "mumei"
        binary.write_bytes(b"copied-binary-not-built-here")
        prov = resolve_verifier_provenance(str(binary))
        assert validate_verifier_provenance(prov) == []
        # the binary digest is a strong fact about the copied bytes...
        assert prov["established"]["mumei_bin_sha256"] == hashlib.sha256(b"copied-binary-not-built-here").hexdigest()
        # ...but the source commit, when resolvable, is ONLY ever inference
        if not str(prov["inferred"]["mumei_source_commit"]).startswith("not_established"):
            assert prov["inferred"]["mumei_source_commit_basis"] == INFERENCE_BASIS
        # and never an established fact
        assert "mumei_source_commit" not in prov["established"]

    def test_missing_git_metadata_is_not_established(self, tmp_path):
        binary = tmp_path / "mumei"
        binary.write_bytes(b"x")
        prov = resolve_verifier_provenance(str(binary))
        assert validate_verifier_provenance(prov) == []
        assert str(prov["inferred"]["mumei_source_commit"]).startswith("not_established")
        assert prov["inferred"]["mumei_source_commit_basis"] == "not_established"

    def test_unreadable_binary_honest_absence(self, tmp_path):
        prov = resolve_verifier_provenance(str(tmp_path / "does-not-exist"))
        assert validate_verifier_provenance(prov) == []
        assert prov["established"]["mumei_bin_present"] is False
        assert "unreadable" in prov["established"]["mumei_bin_sha256"] or "no verifier binary" in prov["established"]["mumei_bin_sha256"]


class TestFailClosedValidation:
    def test_negative_upgraded_basis_label_rejected(self):
        prov = _valid()
        prov["inferred"]["mumei_source_commit"] = "a" * 40
        prov["inferred"]["mumei_source_commit_basis"] = "verified"
        problems = validate_verifier_provenance(prov)
        assert problems
        assert any("trust root" in p or "upgraded" in p for p in problems)

    def test_negative_commit_without_basis_rejected(self):
        prov = _valid()
        prov["inferred"]["mumei_source_commit"] = "a" * 40
        prov["inferred"]["mumei_source_commit_basis"] = "not_established"
        problems = validate_verifier_provenance(prov)
        assert any("trust root" in p for p in problems)

    def test_negative_basis_correct_with_commit_accepted(self):
        prov = _valid()
        prov["inferred"]["mumei_source_commit"] = "a" * 40
        prov["inferred"]["mumei_source_commit_basis"] = INFERENCE_BASIS
        assert validate_verifier_provenance(prov) == []

    def test_negative_stripped_epistemic_typing_rejected(self):
        prov = _valid()
        del prov["epistemic_typing"]
        assert validate_verifier_provenance(prov)
        prov2 = _valid()
        prov2["epistemic_typing"] = "mumei-agent.verifier-provenance/v1"
        assert validate_verifier_provenance(prov2)

    def test_negative_flat_legacy_shape_rejected(self):
        legacy = {
            "mumei_bin_present": True,
            "mumei_bin_sha256": "a" * 64,
            "mumei_bin_resolved_path": "/x",
            "mumei_source_commit": "b" * 40,
        }
        problems = validate_verifier_provenance(legacy)
        assert problems
        assert any("epistemic_typing" in p or "established" in p for p in problems)

    def test_negative_weakened_inference_ceiling_rejected(self):
        prov = _valid()
        prov["inferred"]["inference_ceiling"] = "trustworthy source metadata"
        assert validate_verifier_provenance(prov)

    def test_negative_missing_inferred_block_rejected(self):
        prov = _valid()
        del prov["inferred"]
        assert validate_verifier_provenance(prov)
        prov2 = _valid()
        del prov2["established"]
        assert validate_verifier_provenance(prov2)

    def test_negative_missing_inferred_keys_rejected(self):
        for key in ("mumei_source_commit", "mumei_source_commit_basis", "inference_ceiling"):
            prov = _valid()
            del prov["inferred"][key]
            assert validate_verifier_provenance(prov), key

    def test_negative_bool_strictness(self):
        prov = _valid()
        prov["established"]["mumei_bin_present"] = "true"
        assert validate_verifier_provenance(prov)

    def test_negative_non_hex_sha_rejected(self):
        prov = _valid()
        prov["established"]["mumei_bin_sha256"] = "zz" * 32
        assert validate_verifier_provenance(prov)

    def test_negative_upgraded_extra_keys_rejected(self):
        prov = _valid()
        prov["inferred"]["build_attestation"] = "verified"
        assert validate_verifier_provenance(prov)

    def test_pinned_texts_stable(self):
        assert TYPING_SCHEMA == "mumei-agent.verifier-provenance/v2"
        assert "never a verified trust root" in INFERENCE_CEILING
        assert INFERENCE_BASIS == "inferred_from_binary_path_layout"

"""Validator tests for intent-traceability/v0 — fail-closed, attack-shaped."""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.intent_traceability import TRACEABILITY_SCHEMA, validate_intent_traceability


def golden():
    return {
        "schema": TRACEABILITY_SCHEMA,
        "clauses": [
            {"clause_id": "C1", "source_reference": "spec.md#c1"},
            {"clause_id": "C2", "source_reference": "spec.md#c2"},
        ],
        "requirements": [
            {
                "requirement_id": "R1",
                "disposition": "formalized",
                "provenance": {
                    "source_reference": "requirements.md#r1",
                    "extraction_class": "human_authored",
                    "human_approval": {"state": "approved", "external_reference": "review:gh/123"},
                },
                "clause_links": ["C1", "C2"],
                "implementation_evidence": {"atoms": ["atom_a"]},
            },
            {
                "requirement_id": "R2",
                "disposition": "unformalized",
                "provenance": {
                    "source_reference": "requirements.md#r2",
                    "extraction_class": "machine_extracted",
                },
                "clause_links": [],
                "unformalized_remainder": "performance envelope not yet specified",
            },
        ],
        "validation_evidence": {
            "consistency": {"status": "established", "basis": "artifact_internal_check", "reference": "run:verify/1"},
            "non_vacuity": {"status": "established", "basis": "artifact_internal_check", "reference": "run:verify/1"},
            "reachability": {"status": "not_established", "basis": "artifact_internal_check"},
            "traceability": {"status": "established", "basis": "artifact_internal_check", "reference": "this-artifact"},
            "adequacy": {"status": "established", "basis": "human_or_domain_approval", "reference": "review:gh/123"},
        },
        "boundary": "linkage bookkeeping only — never correctness or adequacy",
    }


def validate(doc):
    return validate_intent_traceability(doc)


class TestGoldenPath:
    def test_golden_validates(self):
        r = validate(golden())
        assert r["valid"] is True, r["problems"]
        assert r["problems"] == []

    def test_golden_summary_shape(self):
        r = validate(golden())
        s = r["summary"]
        assert s["requirements_total"] == 2
        assert s["unformalized_remainder_ids"] == ["R2"]
        assert s["unformalized_remainder_count"] == 1

    def test_absent_approval_is_not_a_problem(self):
        doc = golden()
        del doc["requirements"][0]["provenance"]["human_approval"]
        r = validate(doc)
        assert r["valid"] is True, r["problems"]


class TestMalformedShapes:
    def test_non_dict_document(self):
        assert validate([1, 2])["valid"] is False
        assert validate("x")["valid"] is False
        assert validate(None)["valid"] is False

    def test_schema_drift(self):
        for bad in ["v1", "mumei-agent.intent-traceability/v1", None, 42]:
            doc = golden()
            doc["schema"] = bad
            r = validate(doc)
            assert r["valid"] is False
            assert any("schema" in p for p in r["problems"])

    def test_requirements_not_a_list(self):
        doc = golden()
        doc["requirements"] = {"R1": {}}
        assert validate(doc)["valid"] is False

    def test_row_not_an_object(self):
        doc = golden()
        doc["requirements"] = ["R1"]
        assert validate(doc)["valid"] is False

    def test_clauses_not_a_list(self):
        doc = golden()
        doc["clauses"] = "nope"
        assert validate(doc)["valid"] is False

    def test_unknown_document_keys_fail(self):
        doc = golden()
        doc["metadata"] = {}
        assert validate(doc)["valid"] is False

    def test_unknown_row_keys_fail(self):
        doc = golden()
        doc["requirements"][0]["notes"] = "x"
        assert validate(doc)["valid"] is False

    def test_unknown_provenance_keys_fail(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["confidence"] = "high"
        assert validate(doc)["valid"] is False


class TestIdSpace:
    def test_duplicate_requirement_ids(self):
        doc = golden()
        doc["requirements"].append(copy.deepcopy(doc["requirements"][0]))
        r = validate(doc)
        assert r["valid"] is False
        assert any("duplicate requirement id" in p for p in r["problems"])

    def test_duplicate_clause_ids(self):
        doc = golden()
        doc["clauses"].append({"clause_id": "C1", "source_reference": "spec.md#x"})
        r = validate(doc)
        assert r["valid"] is False
        assert any("duplicate clause id" in p for p in r["problems"])

    def test_empty_requirement_id(self):
        doc = golden()
        doc["requirements"][0]["requirement_id"] = ""
        assert validate(doc)["valid"] is False

    def test_missing_clause_id(self):
        doc = golden()
        del doc["clauses"][0]["clause_id"]
        assert validate(doc)["valid"] is False


class TestClauseLinks:
    def test_dangling_link_is_problem(self):
        doc = golden()
        doc["requirements"][0]["clause_links"] = ["C9"]
        r = validate(doc)
        assert r["valid"] is False
        assert any("dangling clause link" in p for p in r["problems"])

    def test_formalized_without_links(self):
        doc = golden()
        doc["requirements"][0]["clause_links"] = []
        r = validate(doc)
        assert r["valid"] is False
        assert any("formalized without any clause link" in p for p in r["problems"])

    def test_formalized_with_dangling_links_double_problem(self):
        doc = golden()
        doc["requirements"][0]["clause_links"] = ["C9"]
        r = validate(doc)
        assert any("formalized with dangling" in p for p in r["problems"])

    def test_non_string_link_is_dangling(self):
        doc = golden()
        doc["requirements"][0]["clause_links"] = [42]
        assert validate(doc)["valid"] is False

    def test_links_missing_entirely(self):
        doc = golden()
        del doc["requirements"][0]["clause_links"]
        assert validate(doc)["valid"] is False

    def test_unformalized_row_needs_no_links(self):
        # R2 in the golden fixture is unformalized with empty links — valid
        assert validate(golden())["valid"] is True


class TestHiddenApprovalChannels:
    def test_row_level_approval_shaped_key(self):
        for key in ["approved", "approval_status", "human_approved", "signoff", "lgtm"]:
            doc = golden()
            doc["requirements"][0][key] = True
            r = validate(doc)
            assert r["valid"] is False, key
            assert any("hidden approval-shaped" in p for p in r["problems"]), key

    def test_document_level_approval_key(self):
        doc = golden()
        doc["approval"] = True
        r = validate(doc)
        assert r["valid"] is False
        assert any("hidden approval-shaped document key" in p for p in r["problems"])

    def test_provenance_level_approval_key(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["approved_by"] = "human"
        assert validate(doc)["valid"] is False

    def test_partial_approval_shape_fails(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["human_approval"] = {"state": "approved"}
        r = validate(doc)
        assert r["valid"] is False
        assert any("exactly" in p for p in r["problems"])

    def test_approval_without_reference_fails(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["human_approval"] = {"state": "approved", "external_reference": ""}
        r = validate(doc)
        assert r["valid"] is False
        assert any("externally referenceable" in p for p in r["problems"])

    def test_approval_unknown_state_fails(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["human_approval"] = {"state": "lgtm", "external_reference": "x"}
        assert validate(doc)["valid"] is False

    def test_approval_not_a_dict_fails(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["human_approval"] = True
        assert validate(doc)["valid"] is False

    def test_rejected_approval_is_valid_shape(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["human_approval"] = {"state": "rejected", "external_reference": "review:gh/9"}
        assert validate(doc)["valid"] is True


class TestEnums:
    def test_unknown_disposition(self):
        for bad in ["approved", "verified", "done", "", None, 42]:
            doc = golden()
            doc["requirements"][0]["disposition"] = bad
            assert validate(doc)["valid"] is False, bad

    def test_unknown_extraction_class(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["extraction_class"] = "llm_verified"
        assert validate(doc)["valid"] is False

    def test_unknown_evidence_status(self):
        doc = golden()
        doc["validation_evidence"]["consistency"]["status"] = "proven"
        assert validate(doc)["valid"] is False

    def test_unknown_evidence_basis(self):
        doc = golden()
        doc["validation_evidence"]["consistency"]["basis"] = "z3_magic"
        assert validate(doc)["valid"] is False

    def test_unknown_evidence_class_key(self):
        doc = golden()
        doc["validation_evidence"]["soundness"] = {"status": "established", "basis": "artifact_internal_check", "reference": "x"}
        assert validate(doc)["valid"] is False


class TestEmptyCoverageHonesty:
    def test_empty_requirements_not_established(self):
        doc = golden()
        doc["requirements"] = []
        r = validate(doc)
        assert r["summary"]["coverage"] == "not_established"
        assert r["summary"]["requirements_total"] == 0

    def test_missing_requirements_not_established(self):
        doc = golden()
        del doc["requirements"]
        r = validate(doc)
        assert r["valid"] is False
        assert r["summary"]["coverage"] == "not_established"

    def test_never_zero_coverage_success(self):
        r = validate(golden())
        assert "never" in r["summary"]["coverage_meaning"]


class TestUnformalizedRemainder:
    def test_unformalized_without_remainder_fails(self):
        doc = golden()
        doc["requirements"][1]["unformalized_remainder"] = ""
        r = validate(doc)
        assert r["valid"] is False
        assert any("unformalized without visible remainder" in p for p in r["problems"])

    def test_unformalized_remainder_ids_visible(self):
        doc = golden()
        doc["requirements"][0]["disposition"] = "unformalized"
        doc["requirements"][0]["unformalized_remainder"] = "partial"
        doc["requirements"][0]["clause_links"] = []
        r = validate(doc)
        assert r["summary"]["unformalized_remainder_ids"] == ["R1", "R2"]

    def test_rejected_needs_no_remainder(self):
        doc = golden()
        doc["requirements"][1]["disposition"] = "rejected"
        del doc["requirements"][1]["unformalized_remainder"]
        assert validate(doc)["valid"] is True


class TestValidationEvidence:
    def test_missing_class_fails(self):
        doc = golden()
        del doc["validation_evidence"]["reachability"]
        r = validate(doc)
        assert r["valid"] is False
        assert any("reachability" in p and "missing" in p for p in r["problems"])

    def test_missing_validation_evidence_entirely(self):
        doc = golden()
        del doc["validation_evidence"]
        assert validate(doc)["valid"] is False

    def test_adequacy_artifact_internal_establishment_rejected(self):
        doc = golden()
        doc["validation_evidence"]["adequacy"] = {
            "status": "established",
            "basis": "artifact_internal_check",
            "reference": "run:verify/1",
        }
        r = validate(doc)
        assert r["valid"] is False
        assert any("adequacy is never mathematically established" in p for p in r["problems"])

    def test_adequacy_external_reference_allowed(self):
        doc = golden()
        doc["validation_evidence"]["adequacy"] = {
            "status": "established",
            "basis": "external_evidence_reference",
            "reference": "external:audit/7",
        }
        assert validate(doc)["valid"] is True

    def test_established_without_reference_fails(self):
        doc = golden()
        doc["validation_evidence"]["consistency"] = {"status": "established", "basis": "artifact_internal_check"}
        assert validate(doc)["valid"] is False

    def test_not_established_needs_no_reference(self):
        doc = golden()
        doc["validation_evidence"]["consistency"] = {"status": "not_established", "basis": "artifact_internal_check"}
        assert validate(doc)["valid"] is True

    def test_evidence_entry_not_a_dict(self):
        doc = golden()
        doc["validation_evidence"]["consistency"] = "ok"
        assert validate(doc)["valid"] is False

    def test_evidence_extra_keys_fail(self):
        doc = golden()
        doc["validation_evidence"]["consistency"]["confidence"] = 0.9
        assert validate(doc)["valid"] is False


class TestSelfReviewPasses:
    def test_approval_shaped_key_inside_implementation_evidence(self):
        for key in ["approved", "signoff_by", "lgtm"]:
            doc = golden()
            doc["requirements"][0]["implementation_evidence"] = {key: True}
            r = validate(doc)
            assert r["valid"] is False, key
            assert any("implementation_evidence" in p and "hidden approval-shaped" in p for p in r["problems"]), key

    def test_clean_implementation_evidence_passes(self):
        assert validate(golden())["valid"] is True

    def test_duplicate_clause_links_fail(self):
        doc = golden()
        doc["requirements"][0]["clause_links"] = ["C1", "C1"]
        r = validate(doc)
        assert r["valid"] is False
        assert any("duplicate clause links" in p for p in r["problems"])

    def test_implementation_evidence_non_dict_fails(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = "done"
        assert validate(doc)["valid"] is False

    def test_dangling_duplicate_links_no_crash(self):
        doc = golden()
        doc["requirements"][0]["clause_links"] = ["C9", "C9"]
        r = validate(doc)
        assert r["valid"] is False
        # both problems visible, no exception
        assert any("duplicate clause links" in p for p in r["problems"])
        assert any("dangling" in p for p in r["problems"])


class TestNeverRaises:
    def test_non_string_keys_mixed_types_no_crash(self):
        doc = golden()
        doc[42] = "x"
        doc["zzz"] = 1
        r = validate(doc)
        assert r["valid"] is False
        assert any("unknown document key" in p for p in r["problems"])

    def test_non_string_row_keys_no_crash(self):
        doc = golden()
        doc["requirements"][0][7] = 1
        doc["requirements"][0]["aaa"] = 2
        assert validate(doc)["valid"] is False

    def test_non_string_provenance_keys_no_crash(self):
        doc = golden()
        doc["requirements"][0]["provenance"][True] = 1
        doc["requirements"][0]["provenance"]["zz"] = 2
        assert validate(doc)["valid"] is False

    def test_non_string_clause_keys_no_crash(self):
        doc = golden()
        doc["clauses"][0][3.5] = 1
        doc["clauses"][0]["z"] = 2
        assert validate(doc)["valid"] is False

    def test_non_string_evidence_class_keys_no_crash(self):
        doc = golden()
        doc["validation_evidence"][9] = {}
        assert validate(doc)["valid"] is False

    def test_adversarial_scalars(self):
        for bad in [0, 0.0, b"bytes", frozenset(), (1, 2)]:
            assert validate(bad)["valid"] is False

    def test_report_schema_pinned(self):
        r = validate(golden())
        assert r["schema"] == "mumei-agent.intent-traceability-validation/v0"
        assert isinstance(r["valid"], bool)
        assert isinstance(r["problems"], list)


class TestRecursiveApprovalScan:
    def test_nested_object_approval_key(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = {"outer": {"approved": True}}
        r = validate(doc)
        assert r["valid"] is False
        assert any("hidden approval-shaped" in p for p in r["problems"])

    def test_deeply_nested_approval_key(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = {"a": {"b": {"c": {"d": [{"signoff": "x"}]}}}}
        assert validate(doc)["valid"] is False

    def test_approval_key_inside_list_members(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = {"runs": [{"id": 1}, {"lgtm": True}]}
        assert validate(doc)["valid"] is False

    def test_non_string_keys_in_nested_no_crash(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = {42: {True: {"approval": 1}}, "fine": [b"x", {3.5: None}]}
        r = validate(doc)
        assert r["valid"] is False  # caught the deep approval key, no exception

    def test_clean_nested_evidence_passes(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = {"runs": [{"id": 1, "atoms": ["a"]}], "depth": {"x": [1, 2]}}
        assert validate(doc)["valid"] is True


class TestDepthCapHonesty:
    def _deeply_nested(self, depth: int, leaf_key: str = "approved") -> dict:
        node = {leaf_key: True}
        for _ in range(depth):
            node = {"x": node}
        return node

    def test_depth_beyond_cap_is_fail_closed_not_silent(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = self._deeply_nested(70)
        r = validate(doc)
        assert r["valid"] is False
        assert any("scan depth bound" in p for p in r["problems"])

    def test_depth_within_cap_scans_key(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = self._deeply_nested(30)
        r = validate(doc)
        assert r["valid"] is False
        assert any("hidden approval-shaped" in p for p in r["problems"])

    def test_depth_cap_without_approval_key_still_fails(self):
        # even with NO approval-shaped key anywhere, unscanned depth is a
        # problem — the scan cannot vouch for what it did not reach
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = self._deeply_nested(70, leaf_key="benign")
        r = validate(doc)
        assert r["valid"] is False
        assert any("scan depth bound" in p for p in r["problems"])

    def test_deeply_nested_no_crash(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = self._deeply_nested(500, leaf_key="benign")
        validate(doc)  # must not raise


class TestExternalReferenceShape:
    """mumei-agent#1615: approval external_reference must be URI-shaped —
    reference-shape validation only, never proof the event exists."""

    def _with_ref(self, ref):
        doc = golden()
        doc["requirements"][0]["provenance"]["human_approval"] = {
            "state": "approved", "external_reference": ref}
        return validate_intent_traceability(doc)

    def test_https_reference_validates(self):
        r = self._with_ref("https://github.com/mumei-lang/mumei-agent/issues/99#issuecomment-1")
        assert not any("URI-shaped" in p for p in r["problems"])

    def test_custom_scheme_reference_validates(self):
        r = self._with_ref("review:gh/99")
        assert not any("URI-shaped" in p for p in r["problems"])

    def test_bare_word_fails_closed(self):
        r = self._with_ref("yes")
        assert any("URI-shaped" in p for p in r["problems"])
        assert not r["valid"]

    def test_schemeless_colon_fails(self):
        r = self._with_ref("://x")
        assert any("URI-shaped" in p for p in r["problems"])

    def test_whitespace_bearing_fails(self):
        r = self._with_ref("https://github.com/x y")
        assert any("URI-shaped" in p for p in r["problems"])

    def test_empty_netloc_http_fails(self):
        r = self._with_ref("https://")
        assert any("URI-shaped" in p for p in r["problems"])

    def test_missing_slashes_http_fails(self):
        r = self._with_ref("https:github.com/x")
        assert any("URI-shaped" in p for p in r["problems"])

    def test_empty_custom_path_fails(self):
        r = self._with_ref("review:")
        assert any("URI-shaped" in p for p in r["problems"])

    def test_uppercase_scheme_fails(self):
        # conservative lowercase scheme characters only
        r = self._with_ref("HTTPS://github.com/x")
        assert any("URI-shaped" in p for p in r["problems"])

    def test_absent_approval_remains_valid_nonapproval(self):
        r = validate_intent_traceability(golden())
        assert not any("approval" in p.lower() for p in r["problems"] if "URI" in p)

    def test_malformed_approval_never_raises(self):
        doc = golden()
        doc["requirements"][0]["provenance"]["human_approval"] = {"state": "approved", "external_reference": 42}
        r = validate_intent_traceability(doc)
        assert isinstance(r["problems"], list)

    def test_hidden_approval_at_depth_still_fail_closed(self):
        doc = golden()
        doc["requirements"][0]["implementation_evidence"] = {"a": {"b": {"approved": True}}}
        r = validate_intent_traceability(doc)
        assert any("approved" in p for p in r["problems"])

"""Validator tests for spec-refinement/v0 — fail-closed, attack-shaped."""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.spec_refinement import REFINEMENT_SCHEMA, validate_spec_refinement


def golden_strengthening():
    return {
        "schema": REFINEMENT_SCHEMA,
        "refinement_id": "ref-0001",
        "prior_spec": {"artifact_id": "spec-a", "digest": "sha256:aaa"},
        "revised_spec": {"artifact_id": "spec-b", "digest": "sha256:bbb"},
        "trigger": {"classification": "counterexample", "reference": "run:z3/42"},
        "disposition": "strengthening",
        "rationale": "counterexample showed the precondition admitted zero divisors",
        "evidence": [
            {"evidence_id": "ev-1", "reference": "run:z3/42", "payload": {"cex": {"x": 0}}},
        ],
        "impact": [
            {"target_id": "R1", "target_kind": "requirement", "effect": "strengthened"},
        ],
        "approval": {"state": "approved", "external_reference": "review:gh/99"},
        "boundary": "shape honesty only — never correctness of the refinement",
    }


def golden_clarification():
    doc = golden_strengthening()
    doc["trigger"] = {"classification": "contradiction", "reference": "analysis:2026-12-01"}
    doc["disposition"] = "clarification"
    del doc["approval"]
    return doc


def validate(doc):
    return validate_spec_refinement(doc)


class TestGoldenPaths:
    def test_strengthening_validates(self):
        r = validate(golden_strengthening())
        assert r["valid"] is True, r["problems"]

    def test_clarification_without_approval_validates(self):
        r = validate(golden_clarification())
        assert r["valid"] is True, r["problems"]

    def test_summary_honest_for_positive(self):
        r = validate(golden_strengthening())
        assert r["summary"]["weakening_declared"] is False
        assert r["summary"]["unapproved_weakening"] is False
        assert r["summary"]["evidence_coverage"] == "partially_observable"
        assert r["summary"]["impact_coverage"] == "partially_observable"


class TestWeakeningVisibility:
    def test_unapproved_weakening_visible_not_silent(self):
        doc = golden_strengthening()
        doc["disposition"] = "weakening"
        del doc["approval"]
        r = validate(doc)
        # visible in the machine-readable summary — absence never approval
        assert r["summary"]["weakening_declared"] is True
        assert r["summary"]["unapproved_weakening"] is True

    def test_approved_weakening_not_flagged_unapproved(self):
        doc = golden_strengthening()
        doc["disposition"] = "weakening"
        r = validate(doc)
        assert r["summary"]["unapproved_weakening"] is False

    def test_rejected_approval_weakening_is_unapproved(self):
        doc = golden_strengthening()
        doc["disposition"] = "weakening"
        doc["approval"] = {"state": "rejected", "external_reference": "review:gh/5"}
        assert validate(doc)["summary"]["unapproved_weakening"] is True

    def test_weakened_impact_targets_listed(self):
        doc = golden_strengthening()
        doc["impact"] = [
            {"target_id": "R1", "target_kind": "requirement", "effect": "weakened"},
            {"target_id": "C2", "target_kind": "clause", "effect": "weakened"},
            {"target_id": "R3", "target_kind": "requirement", "effect": "strengthened"},
        ]
        r = validate(doc)
        assert r["summary"]["weakened_impact_targets"] == ["C2", "R1"]


class TestBindings:
    def test_identical_bindings_rejected(self):
        doc = golden_strengthening()
        doc["revised_spec"] = dict(doc["prior_spec"])
        r = validate(doc)
        assert r["valid"] is False
        assert any("artifact_id" in p or "no-op" in p for p in r["problems"])

    def test_missing_prior_binding(self):
        doc = golden_strengthening()
        del doc["prior_spec"]
        assert validate(doc)["valid"] is False

    def test_binding_without_id_or_digest(self):
        doc = golden_strengthening()
        doc["prior_spec"] = {}
        r = validate(doc)
        assert r["valid"] is False
        assert any("neither artifact_id nor digest" in p for p in r["problems"])

    def test_binding_id_only_ok(self):
        doc = golden_strengthening()
        doc["prior_spec"] = {"artifact_id": "spec-a"}
        assert validate(doc)["valid"] is True

    def test_binding_digest_only_ok(self):
        doc = golden_strengthening()
        doc["prior_spec"] = {"digest": "sha256:aaa"}
        assert validate(doc)["valid"] is True

    def test_binding_unknown_keys_fail(self):
        doc = golden_strengthening()
        doc["prior_spec"]["url"] = "http://x"
        assert validate(doc)["valid"] is False


class TestTriggerAndDisposition:
    def test_unknown_trigger_class(self):
        for bad in ["bug_found", "regression", "", None, 42]:
            doc = golden_strengthening()
            doc["trigger"]["classification"] = bad
            assert validate(doc)["valid"] is False, bad

    def test_all_trigger_classes_accepted(self):
        for cls in ["counterexample", "contradiction", "vacuity", "missing_assumption", "reachability", "solver_limitation", "external_evidence", "not_established", "other"]:
            doc = golden_strengthening()
            doc["trigger"]["classification"] = cls
            assert validate(doc)["valid"] is True, cls

    def test_trigger_without_reference_fails(self):
        doc = golden_strengthening()
        doc["trigger"]["reference"] = ""
        assert validate(doc)["valid"] is False

    def test_trigger_missing_fails(self):
        doc = golden_strengthening()
        del doc["trigger"]
        assert validate(doc)["valid"] is False

    def test_unknown_disposition(self):
        for bad in ["improvement", "fix", "", None]:
            doc = golden_strengthening()
            doc["disposition"] = bad
            assert validate(doc)["valid"] is False, bad

    def test_all_dispositions_accepted(self):
        for disp in ["strengthening", "weakening", "narrowing", "broadening", "clarification", "correction", "mixed", "unknown"]:
            doc = golden_strengthening()
            doc["disposition"] = disp
            assert validate(doc)["valid"] is True, disp

    def test_missing_rationale_fails(self):
        doc = golden_strengthening()
        doc["rationale"] = "  "
        assert validate(doc)["valid"] is False


class TestApproval:
    def test_absent_approval_not_a_problem(self):
        doc = golden_strengthening()
        del doc["approval"]
        assert validate(doc)["valid"] is True

    def test_partial_approval_shape_fails(self):
        doc = golden_strengthening()
        doc["approval"] = {"state": "approved"}
        assert validate(doc)["valid"] is False

    def test_approval_without_reference_fails(self):
        doc = golden_strengthening()
        doc["approval"] = {"state": "approved", "external_reference": " "}
        r = validate(doc)
        assert r["valid"] is False
        assert any("externally referenceable" in p for p in r["problems"])

    def test_hidden_approval_document_key(self):
        doc = golden_strengthening()
        doc["approved_by"] = "someone"
        r = validate(doc)
        assert r["valid"] is False
        assert any("hidden approval-shaped" in p for p in r["problems"])


class TestEvidence:
    def test_dangling_evidence_reference(self):
        doc = golden_strengthening()
        doc["evidence"][0]["reference"] = ""
        r = validate(doc)
        assert r["valid"] is False
        assert any("dangling evidence reference" in p for p in r["problems"])

    def test_duplicate_evidence_ids(self):
        doc = golden_strengthening()
        doc["evidence"].append(copy.deepcopy(doc["evidence"][0]))
        r = validate(doc)
        assert r["valid"] is False
        assert any("duplicate evidence id" in p for p in r["problems"])

    def test_hidden_approval_nested_in_payload(self):
        doc = golden_strengthening()
        doc["evidence"][0]["payload"] = {"outer": {"deep": [{"signoff": True}]}}
        r = validate(doc)
        assert r["valid"] is False
        assert any("hidden approval-shaped" in p for p in r["problems"])

    def test_payload_depth_cap_fail_closed(self):
        node = {"approved": True}
        for _ in range(70):
            node = {"x": node}
        doc = golden_strengthening()
        doc["evidence"][0]["payload"] = node
        r = validate(doc)
        assert r["valid"] is False
        assert any("scan depth bound" in p for p in r["problems"])

    def test_empty_evidence_not_established(self):
        doc = golden_strengthening()
        doc["evidence"] = []
        r = validate(doc)
        assert r["summary"]["evidence_coverage"] == "not_established"

    def test_missing_evidence_is_problem(self):
        doc = golden_strengthening()
        del doc["evidence"]
        r = validate(doc)
        assert r["valid"] is False
        assert r["summary"]["evidence_coverage"] == "not_established"


class TestImpact:
    def test_empty_impact_not_established(self):
        doc = golden_strengthening()
        doc["impact"] = []
        r = validate(doc)
        assert r["summary"]["impact_coverage"] == "not_established"

    def test_unknown_effect(self):
        doc = golden_strengthening()
        doc["impact"][0]["effect"] = "improved"
        assert validate(doc)["valid"] is False

    def test_unknown_target_kind(self):
        doc = golden_strengthening()
        doc["impact"][0]["target_kind"] = "atom"
        assert validate(doc)["valid"] is False

    def test_missing_target_id(self):
        doc = golden_strengthening()
        doc["impact"][0]["target_id"] = ""
        assert validate(doc)["valid"] is False


class TestMalformedNeverRaises:
    def test_non_dict_document(self):
        for bad in [[], "x", None, 42]:
            assert validate(bad)["valid"] is False

    def test_schema_drift(self):
        doc = golden_strengthening()
        doc["schema"] = "mumei-agent.spec-refinement/v1"
        assert validate(doc)["valid"] is False

    def test_mixed_type_keys_no_crash(self):
        doc = golden_strengthening()
        doc[42] = "x"
        doc["zzz"] = 1
        doc["evidence"][0][7] = True
        r = validate(doc)
        assert r["valid"] is False
        assert any("unknown" in p for p in r["problems"])

    def test_report_shape(self):
        r = validate(golden_strengthening())
        assert r["schema"] == "mumei-agent.spec-refinement-validation/v0"
        assert isinstance(r["problems"], list)
        assert "never" in r["summary"]["coverage_meaning"]

    def test_missing_refinement_id(self):
        doc = golden_strengthening()
        doc["refinement_id"] = ""
        assert validate(doc)["valid"] is False


class TestSelfReviewPasses:
    def test_approval_key_inside_trigger_detail(self):
        doc = golden_strengthening()
        doc["trigger"]["detail"] = {"note": "x", "approved": True}
        r = validate(doc)
        assert r["valid"] is False
        assert any("hidden approval-shaped" in p for p in r["problems"])

    def test_approval_key_nested_in_impact_detail(self):
        doc = golden_strengthening()
        doc["impact"][0]["detail"] = {"nested": {"signoff": 1}}
        assert validate(doc)["valid"] is False

    def test_string_details_pass(self):
        doc = golden_strengthening()
        doc["trigger"]["detail"] = "free text is fine"
        doc["impact"][0]["detail"] = "also fine"
        assert validate(doc)["valid"] is True

    def test_contradictory_duplicate_impact_targets(self):
        doc = golden_strengthening()
        doc["impact"] = [
            {"target_id": "R1", "target_kind": "requirement", "effect": "weakened"},
            {"target_id": "R1", "target_kind": "requirement", "effect": "strengthened"},
        ]
        r = validate(doc)
        assert r["valid"] is False
        assert any("duplicate impact entries" in p for p in r["problems"])

    def test_same_id_different_kind_not_duplicate(self):
        doc = golden_strengthening()
        doc["impact"] = [
            {"target_id": "R1", "target_kind": "requirement", "effect": "strengthened"},
            {"target_id": "R1", "target_kind": "clause", "effect": "clarified"},
        ]
        assert validate(doc)["valid"] is True

    def test_exact_duplicate_impact_also_caught(self):
        doc = golden_strengthening()
        doc["impact"].append(dict(doc["impact"][0]))
        assert validate(doc)["valid"] is False


class TestBlockingFixes:
    def test_object_boundary_rejected(self):
        doc = golden_strengthening()
        doc["boundary"] = {"nested": {"signoff": "x"}}
        r = validate(doc)
        assert r["valid"] is False
        assert any("boundary" in p and "not a string" in p for p in r["problems"])

    def test_missing_or_empty_boundary_rejected(self):
        for bad in [None, "", "   ", 42, ["text"]]:
            doc = golden_strengthening()
            if bad is None:
                del doc["boundary"]
            else:
                doc["boundary"] = bad
            assert validate(doc)["valid"] is False, repr(bad)

    def test_impact_weakening_not_maskable_by_disposition(self):
        doc = golden_strengthening()
        doc["disposition"] = "clarification"
        doc["impact"] = [{"target_id": "R1", "target_kind": "requirement", "effect": "weakened"}]
        del doc["approval"]
        r = validate(doc)
        # weakening must be visible even when the disposition claims clarification
        assert r["summary"]["weakening_declared"] is True
        assert r["summary"]["unapproved_weakening"] is True
        assert r["summary"]["weakened_impact_targets"] == ["R1"]

    def test_impact_weakening_with_approval_not_unapproved(self):
        doc = golden_strengthening()
        doc["disposition"] = "clarification"
        doc["impact"] = [{"target_id": "R1", "target_kind": "requirement", "effect": "weakened"}]
        r = validate(doc)
        assert r["summary"]["weakening_declared"] is True
        assert r["summary"]["unapproved_weakening"] is False

    def test_no_weakening_anywhere_stays_false(self):
        r = validate(golden_clarification())
        assert r["summary"]["weakening_declared"] is False
        assert r["summary"]["unapproved_weakening"] is False

    def test_boundary_nested_approval_object_never_scanned_but_rejected(self):
        # the fix is rejection, not scanning — free-form objects never enter
        doc = golden_strengthening()
        doc["boundary"] = {"approval": {"state": "approved"}}
        assert validate(doc)["valid"] is False


class TestBindingIdentityOverlap:
    def test_same_id_digest_added_evasion_fails(self):
        doc = golden_strengthening()
        doc["prior_spec"] = {"artifact_id": "a"}
        doc["revised_spec"] = {"artifact_id": "a", "digest": "sha256:ddd"}
        r = validate(doc)
        assert r["valid"] is False
        assert any("share one artifact_id" in p for p in r["problems"])

    def test_same_digest_id_added_evasion_fails(self):
        doc = golden_strengthening()
        doc["prior_spec"] = {"digest": "sha256:d"}
        doc["revised_spec"] = {"artifact_id": "x", "digest": "sha256:d"}
        r = validate(doc)
        assert r["valid"] is False
        assert any("identical bytes are a no-op" in p for p in r["problems"])

    def test_same_id_different_digest_is_contradictory(self):
        doc = golden_strengthening()
        doc["prior_spec"] = {"artifact_id": "a", "digest": "sha256:1"}
        doc["revised_spec"] = {"artifact_id": "a", "digest": "sha256:2"}
        r = validate(doc)
        assert r["valid"] is False
        assert any("contradictory binding" in p or "share one artifact_id" in p for p in r["problems"])

    def test_distinct_id_and_digest_valid(self):
        assert validate(golden_strengthening())["valid"] is True

    def test_id_only_vs_digest_only_distinct_valid(self):
        doc = golden_strengthening()
        doc["prior_spec"] = {"artifact_id": "a"}
        doc["revised_spec"] = {"digest": "sha256:z"}
        assert validate(doc)["valid"] is True


class TestExternalReferenceShape:
    def _with_ref(self, ref):
        doc = golden_strengthening()
        doc["approval"] = {"state": "approved", "external_reference": ref}
        return validate(doc)

    def test_yes_rejected(self):
        assert self._with_ref("yes")["valid"] is False

    def test_schemeless_netloc_rejected(self):
        assert self._with_ref("://x")["valid"] is False

    def test_whitespace_inside_rejected(self):
        assert self._with_ref("https://ex ample.com/x")["valid"] is False

    def test_https_without_netloc_rejected(self):
        assert self._with_ref("https://")["valid"] is False
        assert self._with_ref("https:")["valid"] is False

    def test_custom_scheme_empty_path_rejected(self):
        assert self._with_ref("review:")["valid"] is False

    def test_custom_scheme_valid(self):
        assert self._with_ref("review:gh/99")["valid"] is True

    def test_https_with_netloc_valid(self):
        assert self._with_ref("https://github.com/o/r/pull/1")["valid"] is True

    def test_numeric_scheme_rejected(self):
        assert self._with_ref("1bad:x")["valid"] is False

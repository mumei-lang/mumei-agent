"""Vocabulary audit regression tests — forbidden verdict vocabulary must never be reintroduced."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import audit_vocabulary  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestAuditScript:
    def test_audit_passes_on_repository(self) -> None:
        report = audit_vocabulary.audit()
        assert report["status"] == "pass", report["problems"]

    def test_non_vacuous_never_unguarded_in_source(self) -> None:
        report = audit_vocabulary.audit()
        assert report["inventory"]["unguarded_source_occurrences"] == []
        assert report["inventory"]["unguarded_artifact_values"] == []

    def test_cli_emits_machine_readable_inventory(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "audit_vocabulary.py"), "--json"],
            capture_output=True, text=True,
        )
        assert proc.returncode == 0
        report = json.loads(proc.stdout)
        assert report["schema"] == "mumei-agent.vocabulary-audit/v0"
        assert report["inventory"]["artifact_files_scanned"] > 0

    def test_unguarded_injected_token_would_fail(self, tmp_path) -> None:
        probe = tmp_path / "probe.py"
        probe.write_text('outcome = "non_vacuous"\n')
        findings = audit_vocabulary.scan_source(probe)
        assert any(f["classification"] == "UNGUARDED" for f in findings)

    def test_prohibition_mentions_allowlisted(self, tmp_path) -> None:
        probe = tmp_path / "probe.py"
        probe.write_text('# `non_vacuous` is not part of this vocabulary and never will be.\n')
        findings = audit_vocabulary.scan_source(probe)
        assert findings and all(f["classification"] == "prohibition_mention" for f in findings)

    def test_artifact_value_injection_detected(self) -> None:
        out: list = []
        audit_vocabulary.scan_artifact_values({"outcome": "non_vacuous"}, "test", out)
        assert out and out[0]["classification"] == "UNGUARDED_VALUE"

    def test_negated_prose_in_ceiling_fields_not_flagged(self) -> None:
        out: list = []
        audit_vocabulary.scan_artifact_values(
            {"ceiling": "never non_vacuous — internal-consistency evidence only"}, "test", out)
        assert not out


class TestCeilingEnforcement:
    def test_validation_artifact_validator_requires_ceiling(self) -> None:
        from agent.spec_validation import validate_spec_validation_artifact
        artifact = {
            "schema": "mumei-agent.spec-validation/v1",
            "spec_source": {"kind": "mm", "extraction_provenance": "none"},
            "atoms": [],
            "adequacy": {"status": "not_checkable"},
            "extraction_limitations": [],
            "summary": {"atoms": 0},
        }
        problems = validate_spec_validation_artifact(artifact)
        assert any("interpretation_ceiling" in p for p in problems)

    def test_validation_artifact_with_ceiling_passes_validator(self) -> None:
        from agent.spec_validation import INTERPRETATION_CEILING, validate_spec_validation_artifact
        artifact = {
            "schema": "mumei-agent.spec-validation/v1",
            "spec_source": {"kind": "mm", "extraction_provenance": "none"},
            "atoms": [],
            "adequacy": {"status": "not_checkable"},
            "interpretation_ceiling": INTERPRETATION_CEILING,
            "extraction_limitations": [],
            "summary": {"atoms": 0},
        }
        problems = validate_spec_validation_artifact(artifact)
        assert not any("interpretation_ceiling" in p for p in problems)

    def test_weakened_ceiling_fails_closed(self) -> None:
        from agent.spec_validation import validate_spec_validation_artifact
        artifact = {
            "schema": "mumei-agent.spec-validation/v1",
            "spec_source": {"kind": "mm", "extraction_provenance": "none"},
            "atoms": [],
            "adequacy": {"status": "not_checkable"},
            "interpretation_ceiling": "this spec is valid and correct",
            "extraction_limitations": [],
            "summary": {"atoms": 0},
        }
        problems = validate_spec_validation_artifact(artifact)
        assert any("interpretation_ceiling" in p for p in problems)

    def test_new_validation_artifacts_carry_ceiling(self, tmp_path) -> None:
        from agent.spec_validation import INTERPRETATION_CEILING, validate_mm_spec
        spec = tmp_path / "probe.mm"
        spec.write_text("atom double(x: i64) -> i64\n    requires: x >= 0;\n    ensures: result == x + x;\n    body: x + x;\n")
        artifact = validate_mm_spec(str(spec), solver=False)
        assert artifact.get("interpretation_ceiling") == INTERPRETATION_CEILING
        assert "never" in artifact["interpretation_ceiling"]

    def test_frozen_legacy_artifacts_inventoried_not_rewritten(self) -> None:
        report = audit_vocabulary.audit()
        # the frozen measurement snapshot keeps its generation-time schema; the audit inventories
        # it explicitly rather than rewriting digest-chained evidence
        assert report["inventory"]["legacy_pre_ceiling_frozen_artifacts"] >= 0
        assert report["inventory"]["ceiling_missing_artifacts"] == []

class TestGuardedTokenInventory:
    def test_no_ambiguous_occurrences(self) -> None:
        report = audit_vocabulary.audit()
        assert report["inventory"]["ambiguous_occurrences"] == []

    def test_scan_is_recursive_over_nested_modules(self) -> None:
        report = audit_vocabulary.audit()
        # non-recursive scanning would see 190; nested artifact-producing modules included
        assert report["inventory"]["source_files_scanned"] > 190
        assert "recursive" in report["inventory"]["scan_scope"]

    def test_artifact_guarded_histogram_machine_checked(self) -> None:
        report = audit_vocabulary.audit()
        hist = report["inventory"]["artifact_guarded_histogram"]
        # per-check internal-consistency statuses dominate; no correctness/approval/ adoption values
        assert hist.get("value:valid", 0) > 0
        for forbidden_surface in ("value:correct", "value:approved", "value:adoption", "value:sound", "key:correctness"):
            assert forbidden_surface not in hist

    def test_ambiguous_classification_fails_audit(self) -> None:
        # a token occurrence matching no reviewed rule is ambiguous, never silently passed
        classification, reason = audit_vocabulary.classify_guarded("sound", 'outcome = "sound"')
        assert classification == "ambiguous"

    def test_known_safe_classification_examples(self) -> None:
        # exact allowlist contexts classify; drifted contexts do not ride through
        cls, _ = audit_vocabulary.classify_guarded("adequacy", '"adequacy": _adequacy_block("none"),')
        assert cls == "explicit_not_checkable_block"
        cls2, _ = audit_vocabulary.classify_guarded("adequacy", '"adequacy": _adequacy_block(x)')
        assert cls2 == "ambiguous"


class TestTautologyResistance:
    def test_positive_looking_verified_claim_is_ambiguous(self) -> None:
        cls, _ = audit_vocabulary.classify_guarded("verified", 'claim = "verified"  # proof of correctness')
        assert cls == "ambiguous"

    def test_positive_adequacy_comment_is_ambiguous(self) -> None:
        cls, _ = audit_vocabulary.classify_guarded("adequacy", '# "adequacy" is established by the solver')
        assert cls == "ambiguous"

    def test_plain_comment_without_negation_not_auto_allowed(self) -> None:
        cls, _ = audit_vocabulary.classify_guarded("valid", '# "valid" means the spec is correct here')
        assert cls == "ambiguous"

    def test_token_in_pattern_does_not_self_match(self) -> None:
        # a bare occurrence of any guarded token in an unreviewed line can never classify safe
        for tok in ("verified", "valid", "adequacy", "vacuity", "review"):
            cls, _ = audit_vocabulary.classify_guarded(tok, f'result = "{tok}"')
            assert cls == "ambiguous", tok

    def test_bare_prohibited_claim_line_without_context_is_ambiguous(self) -> None:
        # the allowlist keys pin the full commented line — a bare `"adoption",`
        # or `"correctness",` anywhere else can never ride the prohibition context
        cls, _ = audit_vocabulary.classify_guarded("adoption", '"adoption",')
        assert cls == "ambiguous"
        cls2, _ = audit_vocabulary.classify_guarded("correctness", '"correctness",')
        assert cls2 == "ambiguous"

    def test_code_line_negation_fallback_abolished(self) -> None:
        # code lines never ride a negation fallback — exact review is
        # required even for genuinely negated reading positions (#1612);
        # only pure comment prose negation classifies without the allowlist
        cls, _ = audit_vocabulary.classify_guarded("vacuous", 'if "vacuous" not in emitted_statuses:')
        assert cls == "ambiguous"
        cls2, _ = audit_vocabulary.classify_guarded("vacuous", '# "vacuous" is never a positive verdict here')
        assert cls2 == "negated_or_ceiling"

    def test_allowlist_has_no_tautological_keys(self) -> None:
        # every allowlist entry is an exact normalized line — no regex metacharacter patterns
        for key in audit_vocabulary.REVIEWED_ALLOWLIST:
            assert "|" in key
            assert not key.endswith("|")


class TestNegationFallbackHardening:
    """mumei-agent#1610: the negation fallback must never be a smuggling
    channel — comments never neutralize code occurrences, substring
    collisions never count as negation, key-position claims need exact review."""

    def _cls(self, token, line):
        import sys
        from pathlib import Path as P
        sys.path.insert(0, str(P(__file__).resolve().parents[1] / "scripts"))
        import audit_vocabulary as av
        return av.classify_guarded(token, line)[0]

    def test_attack_nested_conditional_production_fails(self):
        assert self._cls("correct", 'outcome = ("correct" if not errors else "failed")') == "ambiguous"

    def test_attack_container_return_production_fails(self):
        assert self._cls("correct", 'return ["correct" if not errors else "failed"]') == "ambiguous"

    def test_attack_print_emission_fails(self):
        assert self._cls("correct", 'print("correct") if not errors else None') == "ambiguous"

    def test_attack_call_argument_production_fails(self):
        assert self._cls("correct", 'outcome = str("correct") if not errors else "failed"') == "ambiguous"

    def test_attack_never_comment_neutralization_fails(self):
        line = '"correctness": "established",  # never asserted by this pipeline'
        assert self._cls("correctness", line) == "ambiguous"

    def test_attack_nevertheless_substring_fails(self):
        line = '"correctness": "strong",  # nevertheless we ship it'
        assert self._cls("correctness", line) == "ambiguous"

    def test_attack_caps_marker_in_comment_fails(self):
        line = '"correctness": "established"  # NEVER mind'
        assert self._cls("correctness", line) == "ambiguous"

    def test_bare_positive_key_position_ambiguous(self):
        assert self._cls("correctness", '"correctness": "established",') == "ambiguous"

    def test_key_position_never_falls_back(self):
        # even with a genuine in-code negation word, a key-position claim
        # surface never rides the fallback — the negation cannot scope over
        # the produced value
        line = '"correctness": compute() if not skip else None'
        assert self._cls("correctness", line) == "ambiguous"

    def test_genuine_negated_comment_line_passes(self):
        line = '# "correctness" is never established by iteration evidence'
        assert self._cls("correctness", line) == "negated_or_ceiling"

    def test_negated_code_string_still_needs_exact_review(self):
        # even a sentence-string in code is a producing surface — prose
        # negation inside a produced string never substitutes for review
        line = 'note = "correctness cannot be asserted here"'
        assert self._cls("correctness", line) == "ambiguous"

    def test_exact_allowlist_hit_passes(self):
        line = '"correctness",  # prohibited claim — never assertable by iteration evidence'
        assert self._cls("correctness", line) == "prohibited_claims_list"

    def test_comment_without_negation_is_ambiguous(self):
        assert self._cls("correctness", '# correctness of the extraction') == "ambiguous"

    def test_negation_marker_word_boundary(self):
        import sys
        from pathlib import Path as P
        sys.path.insert(0, str(P(__file__).resolve().parents[1] / "scripts"))
        import audit_vocabulary as av
        assert av._word_boundary_marker_present("this is never a claim") is True
        assert av._word_boundary_marker_present("nevertheless we ship") is False

    def test_comment_stripper_preserves_hash_in_strings(self):
        import sys
        from pathlib import Path as P
        sys.path.insert(0, str(P(__file__).resolve().parents[1] / "scripts"))
        import audit_vocabulary as av
        assert "#" in av._strip_comment('x = "a#b"')
        assert av._strip_comment('x = 1  # trailing').strip() == "x = 1"

    def test_attack_value_producing_assignment_fails(self):
        line = 'outcome = "correctness" if not broken else "unknown"'
        assert self._cls("correctness", line) == "ambiguous"

    def test_attack_value_producing_assignment_correct_fails(self):
        line = 'verdict = "correct" if not errors else "failed"'
        assert self._cls("correct", line) == "ambiguous"

    def test_attack_return_position_fails(self):
        line = 'return "correct" if not validated else "unknown"'
        assert self._cls("correct", line) == "ambiguous"

    def test_attack_incidental_assert_negation_fails(self):
        line = 'result = "correct"; assert not disabled'
        assert self._cls("correct", line) == "ambiguous"

    def test_attack_unrelated_literal_negation_fails(self):
        line = 'x = "correct"; note = "never give up"'
        assert self._cls("correct", line) == "ambiguous"

    def test_attack_dict_value_position_fails(self):
        line = 'entry = {"status": "correct", "note": "never wrong"}'
        assert self._cls("correct", line) == "ambiguous"

    def test_code_lines_never_fall_back_even_reading_positions(self):
        # #1612 review round 2: nested/output positions made positional
        # analysis unenumerable, so the code-line fallback is abolished —
        # even membership-reading occurrences require exact review
        assert self._cls("correct", 'if "correct" not in emitted_statuses:') == "ambiguous"
        assert self._cls("correct", 'if not result.get("correct"):') == "ambiguous"

    def test_comparison_position_without_negation_needs_review(self):
        # a bare comparison read carries no negation scope — the fallback
        # never applied even before hardening; unreviewed occurrences are
        # ambiguous by design
        assert self._cls("correct", 'if verdict != "correct":') == "ambiguous"
        assert self._cls("correct", 'if verdict != "correct":  # never final') == "ambiguous"

    def test_enumeration_vocabulary_needs_exact_review_too(self):
        line = 'STATUSES = ("valid", "warning", "invalid", "unknown")'
        assert self._cls("valid", line) == "ambiguous"

    def test_repo_audit_passes_post_hardening(self):
        import subprocess
        from pathlib import Path as P
        root = P(__file__).resolve().parents[1]
        r = subprocess.run(
            [sys.executable, "scripts/audit_vocabulary.py"], cwd=root,
            capture_output=True, text=True)
        assert r.returncode == 0, r.stdout[-300:] + r.stderr[-300:]

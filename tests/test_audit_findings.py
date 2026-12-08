"""Contract tests for audit finding metadata and file-level triage."""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from agent.audit_models import AuditDirectoryResult, AuditResult
from agent.audit_reporting import _aggregate_directory_fixed_keys, _finalize_audit_result, _format_result
from agent.audit_sarif import audit_exit_code, sarif_document


def _result(**overrides):
    values = {
        "success": True,
        "source_file": "src/example.py",
        "language": "python",
        "spec_extracted": True,
    }
    values.update(overrides)
    return AuditResult(**values)


def _finalize(**overrides):
    result = _result(**overrides)
    return _finalize_audit_result(result)


def test_code_findings_expose_verification_basis_and_confidence() -> None:
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=[
            "body-port: withdraw — status=refuted counterexample {'x': 1}",
            "native-replay: transfer violates contract",
            "Python hardcoded credential constant `ADMIN_TOKEN` is stored directly in source",
            "Go function `tokenMatches` uses non-constant-time credential comparison that may expose a timing side channel",
            "checksum mismatch",
        ],
    )

    rows = {row["message"]: row for row in result.findings}
    assert rows["body-port: withdraw — status=refuted counterexample {'x': 1}"]["verification_basis"] == "body-port"
    assert rows["body-port: withdraw — status=refuted counterexample {'x': 1}"]["confidence"] == "medium"
    assert rows["native-replay: transfer violates contract"]["verification_basis"] == "native-replay"
    assert rows["native-replay: transfer violates contract"]["confidence"] == "high"
    hardcoded = rows["Python hardcoded credential constant `ADMIN_TOKEN` is stored directly in source"]
    assert hardcoded["verification_basis"] == "deterministic-static-analysis"
    assert hardcoded["confidence"] == "high"
    timing = rows["Go function `tokenMatches` uses non-constant-time credential comparison that may expose a timing side channel"]
    assert timing["verification_basis"] == "deterministic-static-analysis"
    assert timing["confidence"] == "high"
    assert rows["checksum mismatch"]["verification_basis"] == "deterministic-static-analysis"
    assert rows["checksum mismatch"]["confidence"] == "medium"
    assert all(row["category"] == "code" for row in rows.values())
    assert all(row["triage_bucket"] == "code_review" for row in rows.values())
    assert len({row["fingerprint"] for row in rows.values()}) == 5


def test_spec_and_operational_findings_have_separate_categories() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=[
            "vacuity: requires is unreachable",
            "encoding-gap: bitwise operation unsupported",
            "malformed-extraction: generated spec is invalid",
        ],
        cross_validation_gaps=["requires clause is not reflected in code"],
        trusted_atoms=[{"atom": "withdraw", "line": 7}],
        errors=["mumei verify timed out"],
    )

    by_message = {row["message"]: row for row in result.findings}
    assert by_message["vacuity: requires is unreachable"]["category"] == "spec"
    assert by_message["vacuity: requires is unreachable"]["verification_basis"] == "z3-spec-health"
    assert by_message["encoding-gap: bitwise operation unsupported"]["category"] == "model_limitation"
    assert by_message["encoding-gap: bitwise operation unsupported"]["triage_bucket"] == "model_limitation"
    assert by_message["malformed-extraction: generated spec is invalid"]["category"] == "error"
    assert by_message["malformed-extraction: generated spec is invalid"]["triage_bucket"] == "operational"
    assert by_message["requires clause is not reflected in code"]["verification_basis"] == "cross-validation"
    trusted = by_message["trusted atom bypasses Z3 verification: withdraw"]
    assert trusted["category"] == "advisory"
    assert trusted["line"] == 7
    assert by_message["mumei verify timed out"]["category"] == "error"


def test_file_triage_reflects_verdict_without_replacing_fixed_keys() -> None:
    refuted = _finalize(verification_status="refuted", verification_violations=["counterexample"])
    verified = _finalize(verification_status="verified")
    timeout = _finalize(verification_status="unverifiable", errors=["mumei verify timed out"])

    assert refuted.triage["refuted"] == ["src/example.py"]
    assert verified.triage["verified"] == ["src/example.py"]
    assert timeout.triage["unverifiable"]["timeout"] == ["src/example.py"]
    assert timeout.triage["counts"]["unverifiable_by_cause"]["timeout"] == 1
    assert timeout.verification_status == "unverifiable"
    assert timeout.next_steps


def test_directory_aggregation_builds_findings_and_triage() -> None:
    refuted = _finalize(
        source_file="bad.py",
        verification_status="refuted",
        verification_violations=["counterexample"],
    )
    verified = _finalize(source_file="good.py", verification_status="verified")
    gap = _finalize(
        source_file="wide.py",
        verification_status="unverifiable",
        spec_health_issues=["encoding-gap: unsupported shift"],
    )
    directory = AuditDirectoryResult(
        success=False,
        source_dir="src",
        language="python",
        file_results=[refuted, verified, gap],
        total_files=3,
    )
    _aggregate_directory_fixed_keys(directory)

    assert directory.triage["refuted"] == ["bad.py"]
    assert directory.triage["verified"] == ["good.py"]
    assert directory.triage["unverifiable"]["encoding_gap"] == ["wide.py"]
    assert directory.triage["counts"] == {
        "refuted": 1,
        "verified": 1,
        "unverifiable": 1,
        "unverifiable_by_cause": {
            "skipped_rate_limited": 0,
            "timeout": 0,
            "encoding_gap": 1,
            "no_function_declarations": 0,
            "other": 0,
        },
    }
    assert {row["source_file"] for row in directory.findings} >= {"bad.py", "wide.py"}
    serialized = asdict(directory)
    assert serialized["findings"]
    assert serialized["triage"]["schema"] == "mumei.audit-triage/v1"


def test_rate_limit_category_wins_over_timeout() -> None:
    noisy = _finalize(
        verification_status="unverifiable",
        errors=["error code: 429 rate limit; mumei verify timed out"],
    )
    assert noisy.triage["unverifiable"]["skipped_rate_limited"] == ["src/example.py"]
    assert noisy.triage["unverifiable"]["timeout"] == []


def test_lowering_failure_uses_encoding_gap_triage() -> None:
    noisy = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["spec_lowering_failed: unsupported expression"],
    )
    assert noisy.triage["unverifiable"]["encoding_gap"] == ["src/example.py"]


def test_directory_report_surfaces_triage_counts() -> None:
    from agent.audit_reporting import _build_directory_report

    refuted = _finalize(verification_status="refuted", verification_violations=["counterexample"])
    directory = AuditDirectoryResult(
        success=False,
        source_dir="src",
        language="python",
        file_results=[refuted],
        total_files=1,
        files_with_issues=1,
    )
    _aggregate_directory_fixed_keys(directory)
    assert "triage: refuted=1, verified=0, unverifiable=0" in _build_directory_report(directory)

def test_fingerprint_uses_checkout_relative_source_key(tmp_path, monkeypatch) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    absolute = _finalize(
        source_file=str(checkout / "src" / "example.py"),
        verification_violations=["counterexample"],
    )
    relative = _finalize(
        source_file="src/example.py",
        verification_violations=["counterexample"],
    )
    assert absolute.findings[0]["fingerprint"] == relative.findings[0]["fingerprint"]


def test_findings_redact_machine_local_paths(tmp_path: Path) -> None:
    source = tmp_path / "src" / "missing.py"
    result = _finalize(errors=[f"failed to read source file: {source}"], source_file=str(source))

    assert str(source) not in result.findings[0]["message"]
    assert "<path>" in result.findings[0]["message"]


def test_directory_findings_redact_machine_local_paths(tmp_path: Path) -> None:
    directory = AuditDirectoryResult(
        success=False,
        source_dir=str(tmp_path),
        language="mixed",
        errors=[f"no supported source-code files found in directory: {tmp_path}"],
    )
    _aggregate_directory_fixed_keys(directory)

    assert str(tmp_path) not in directory.findings[0]["message"]
    assert "<path>" in directory.findings[0]["message"]


def test_directory_trusted_atom_source_is_anchored_to_audit_root() -> None:
    directory = AuditDirectoryResult(
        success=True,
        source_dir="src",
        language="mixed",
        trusted_atoms=[{"file": "specs/payment.mm", "atom": "withdraw", "line": 3}],
    )
    _aggregate_directory_fixed_keys(directory)

    assert directory.findings[0]["source_file"] == "src/specs/payment.mm"


def test_z3_counter_example_spelling_is_classified_as_z3() -> None:
    result = _finalize(verification_violations=["Z3 Counter-example: {'x': 0}"])

    assert result.findings[0]["verification_basis"] == "z3"
    assert result.findings[0]["confidence"] == "high"


def test_spec_rate_limit_text_is_not_operational_rate_limit() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["missing requirement: rate limits apply to every endpoint"],
    )

    assert result.triage["unverifiable"]["skipped_rate_limited"] == []
    assert result.triage["unverifiable"]["other"] == ["src/example.py"]


def test_fingerprint_stable_when_invoked_from_checkout_subdirectory(tmp_path: Path, monkeypatch) -> None:
    checkout = tmp_path / "checkout"
    nested = checkout / "tools" / "ci"
    nested.mkdir(parents=True)
    (checkout / ".git").mkdir()
    monkeypatch.chdir(nested)
    from agent.audit_findings import _stable_source_key

    assert _stable_source_key("../../src/example.py") == "src/example.py"
    assert _stable_source_key(str(checkout / "src" / "example.py")) == "src/example.py"


def test_directory_input_validation_error_has_findings_and_triage(tmp_path: Path) -> None:
    from agent.audit import AuditPipeline
    from agent.config import AgentConfig

    result = AuditPipeline(config=AgentConfig()).audit_directory(str(tmp_path), "c++")

    assert result.errors
    assert result.findings[0]["category"] == "error"
    assert result.triage["schema"] == "mumei.audit-triage/v1"

def test_stable_source_key_distinguishes_nested_submodule_paths(tmp_path: Path, monkeypatch) -> None:
    checkout = tmp_path / "checkout"
    submodule = checkout / "vendor" / "lib"
    submodule.mkdir(parents=True)
    (checkout / ".git").mkdir()
    (submodule / ".git").mkdir()
    monkeypatch.chdir(checkout)
    from agent.audit_findings import _stable_source_key

    assert _stable_source_key("specs/payment.mm") == "specs/payment.mm"
    assert _stable_source_key("vendor/lib/specs/payment.mm") == "vendor/lib/specs/payment.mm"


def test_unchecked_call_findings_are_high_confidence() -> None:
    result = _finalize(
        success=False,
        verification_status="unverifiable",
        verification_violations=[
            "Solidity function `payFee` discards the success flag of a low-level value call",
            "Solidity function `getReward` discards the boolean return of an ERC20-like token transfer",
            "checksum mismatch",
        ],
    )

    rows = {row["message"]: row for row in result.findings}
    assert rows["Solidity function `payFee` discards the success flag of a low-level value call"]["confidence"] == "high"
    assert rows["Solidity function `getReward` discards the boolean return of an ERC20-like token transfer"]["confidence"] == "high"
    assert rows["checksum mismatch"]["confidence"] == "medium"


def test_unchecked_call_confidence_rejects_wrapped_diagnostics() -> None:
    result = _finalize(
        success=False,
        verification_status="unverifiable",
        verification_violations=[
            "z3 diagnostic: Solidity function `payFee` discards the success flag of a low-level value call",
        ],
    )

    assert result.findings[0]["confidence"] == "medium"


def test_insecure_randomness_confidence_projection_is_exact_and_selective() -> None:
    result = _finalize(
        success=False,
        verification_status="unverifiable",
        verification_violations=[
            "Python function `make_share_token` generates credential material with direct weak randomness at line 25",
            "Go function `loginHandler` generates credential material from a timestamp at line 34",
            "Solidity function `drawWinner` derives random winner selection from predictable block entropy at line 6",
            "TypeScript function `generateCode` generates a lookup capability with direct weak randomness at line 36",
        ],
    )

    rows = {row["message"]: row for row in result.findings}
    assert rows["Python function `make_share_token` generates credential material with direct weak randomness at line 25"]["confidence"] == "high"
    assert rows["Go function `loginHandler` generates credential material from a timestamp at line 34"]["confidence"] == "high"
    assert rows["Solidity function `drawWinner` derives random winner selection from predictable block entropy at line 6"]["confidence"] == "high"
    assert rows["TypeScript function `generateCode` generates a lookup capability with direct weak randomness at line 36"]["confidence"] == "medium"


def test_insecure_randomness_confidence_rejects_wrapped_diagnostics() -> None:
    result = _finalize(
        success=False,
        verification_status="unverifiable",
        verification_violations=[
            "z3 diagnostic: Python function `make_share_token` generates credential material with direct weak randomness at line 25",
        ],
    )

    assert result.findings[0]["confidence"] == "medium"


# --- evidence tier projection ---------------------------------------------


def _tier_rows(result, message_column="message"):
    return {row[message_column]: row for row in result.findings}


def test_every_finding_row_carries_a_valid_evidence_tier() -> None:
    from agent.audit_findings import EVIDENCE_TIERS

    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
        spec_health_issues=["weak spec"],
        cross_validation_gaps=["gap"],
        errors=["timeout"],
        trusted_atoms=[{"atom": "a", "line": 1}],
    )

    assert result.findings
    assert all(row["evidence_tier"] in EVIDENCE_TIERS for row in result.findings)


def test_solver_backed_violations_tier_verified_in_deterministic_lane() -> None:
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=[
            "counterexample {'x': 1}",
            "body-port: withdraw — status=refuted counterexample {'x': 1}",
            "status=failed for function f",
        ],
        spec_extraction_llm=False,
    )

    assert all(
        row["evidence_tier"] == "verified_defect_evidence" for row in result.findings
    )


def test_solver_backed_violations_tier_llm_hypothesis_when_extraction_used_llm() -> None:
    """The negative control that matters most: in the LLM lane a z3/body-port
    refutation is solver-confirmed evidence about an unverified model of the
    code — it must never surface as verified defect evidence."""
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=[
            "counterexample {'x': 1}",
            "body-port: withdraw — status=refuted counterexample {'x': 1}",
        ],
        spec_extraction_llm=True,
    )

    tiers = {row["evidence_tier"] for row in result.findings}
    assert tiers == {"llm_hypothesis"}
    assert not any(
        row["evidence_tier"] == "verified_defect_evidence" for row in result.findings
    )


def test_source_direct_evidence_stays_verified_even_in_llm_lane() -> None:
    """Deterministic static analysis and native replay never pass through an
    extracted model, so LLM extraction does not downgrade them."""
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=[
            "native-replay: transfer violates contract",
            "Python hardcoded credential constant `ADMIN_TOKEN` is stored directly in source",
            "Go function `loginHandler` generates credential material from a timestamp at line 34",
        ],
        spec_extraction_llm=True,
    )

    assert all(
        row["evidence_tier"] == "verified_defect_evidence" for row in result.findings
    )


def test_mixed_llm_lane_tiers_solver_notice_variants_without_downgrading_source_evidence() -> None:
    tiers = {
        "native-replay: transfer violates contract": "verified_defect_evidence",
        "MUMEI VERIFY FAILED": "llm_hypothesis",
        "  mumei verify failed \t": "llm_hypothesis",
        "\tmumei  verify failed : status=unknown, failed=1": "llm_hypothesis",
        "Z3 Counter-example: balance=0": "llm_hypothesis",
    }
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=list(tiers),
        spec_extraction_llm=True,
    )

    assert {row["message"]: row["evidence_tier"] for row in result.findings} == tiers
    assert {
        row["message"]["text"]: row["properties"]["mumei:evidence_tier"]
        for row in sarif_document(result)["runs"][0]["results"]
    } == tiers
    assert audit_exit_code(result) == 1


def test_tool_startup_failure_in_violations_channel_tiers_as_environment() -> None:
    result = _finalize(
        success=False,
        verification_status="unverifiable",
        verification_violations=[
            "mumei verify failed to start: mumei executable 'mumei' not found",
        ],
        spec_extraction_llm=True,
    )

    assert result.findings[0]["evidence_tier"] == "environment"
    assert result.findings[0]["verification_basis"] == "operational"


def test_spec_channel_tier_mapping_is_exact() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=[
            "malformed-extraction: atom x missing ensures",
            "encoding-gap: forall() requires exactly one binder",
            "ensures clause is weaker than the docstring intent",
        ],
        cross_validation_gaps=["spec claims logging but the code shows no logging call"],
    )

    rows = result.findings
    by_message = {row["message"]: row for row in rows}
    assert (
        by_message["malformed-extraction: atom x missing ensures"]["evidence_tier"]
        == "environment"
    )
    assert (
        by_message["encoding-gap: forall() requires exactly one binder"]["evidence_tier"]
        == "unsupported_extraction"
    )
    assert (
        by_message["ensures clause is weaker than the docstring intent"]["evidence_tier"]
        == "spec_quality"
    )
    assert (
        by_message["spec claims logging but the code shows no logging call"]["evidence_tier"]
        == "spec_quality"
    )


def test_trusted_atom_advisory_tiers_as_spec_quality_not_coverage() -> None:
    result = _finalize(
        verification_status="verified",
        trusted_atoms=[{"atom": "fastpow", "line": 12}],
    )

    row = result.findings[0]
    assert row["evidence_tier"] == "spec_quality"
    assert row["evidence_tier"] != "unsupported_extraction"


def test_operational_errors_tier_as_environment() -> None:
    result = _finalize(
        success=False,
        verification_status="unverifiable",
        errors=["mumei executable 'mumei' not found: install mumei"],
    )

    assert result.findings[0]["evidence_tier"] == "environment"


def test_finding_summary_aggregates_all_six_tiers_with_zeros() -> None:
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
        spec_health_issues=["encoding-gap: unsupported clause"],
        errors=["timeout"],
    )

    by_tier = result.finding_summary["by_tier"]
    assert by_tier["verified_defect_evidence"] == 1
    assert by_tier["unsupported_extraction"] == 1
    assert by_tier["environment"] == 1
    assert by_tier["llm_hypothesis"] == 0
    assert by_tier["spec_quality"] == 0
    assert by_tier["spec_refinement_candidate"] == 0
    assert sum(by_tier.values()) == len(result.findings)


def test_llm_lane_summary_counts_hypotheses_separately_from_verified() -> None:
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=[
            "counterexample {'x': 1}",
            "native-replay: transfer violates contract",
        ],
        spec_extraction_llm=True,
    )

    by_tier = result.finding_summary["by_tier"]
    assert by_tier["llm_hypothesis"] == 1
    assert by_tier["verified_defect_evidence"] == 1


def test_evidence_tier_does_not_change_fingerprints() -> None:
    """Tier classification is additive metadata: reclassifying the same
    finding (e.g. same message audited in either lane) must not disturb
    baseline suppression, which keys on fingerprints."""
    deterministic = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
        spec_extraction_llm=False,
    )
    llm_lane = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
        spec_extraction_llm=True,
    )

    assert (
        deterministic.findings[0]["fingerprint"] == llm_lane.findings[0]["fingerprint"]
    )
    assert (
        deterministic.findings[0]["evidence_tier"]
        != llm_lane.findings[0]["evidence_tier"]
    )



def test_nonzero_precondition_wording_does_not_change_fingerprints() -> None:
    legacy = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=[
            "Python function `f` can divide by `y` without a non-zero contract (Z3 counterexample: y=0)"
        ],
    )
    current = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=[
            "Python function `f` can divide by `y` without an enforced non-zero precondition (Z3 counterexample: y=0)"
        ],
    )

    assert legacy.findings[0]["message"] != current.findings[0]["message"]
    assert legacy.findings[0]["fingerprint"] == current.findings[0]["fingerprint"]


def test_nonzero_spec_wording_does_not_change_fingerprints() -> None:
    legacy = _finalize(
        cross_validation_gaps=["spec precondition assumed, not enforced, by `sharePrice`"],
    )
    current = _finalize(
        cross_validation_gaps=["spec non-zero precondition assumed, not enforced, by `sharePrice`"],
    )

    assert legacy.findings[0]["message"] != current.findings[0]["message"]
    assert legacy.findings[0]["fingerprint"] == current.findings[0]["fingerprint"]

def test_canonical_audit_keys_are_unchanged_by_tiering() -> None:
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
    )
    serialized = asdict(result)

    for key in (
        "spec_health_issues",
        "verification_violations",
        "verification_status",
        "cross_validation_gaps",
        "next_steps",
        "migration_hints",
        "healed_files",
        "heal_errors",
    ):
        assert key in serialized


def test_directory_findings_keep_file_level_llm_provenance() -> None:
    """Directory aggregation refingerprints rows but must not reclassify
    them: the tier decided at file finalize time survives."""
    from agent.audit_findings import build_directory_findings

    llm_file = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
        spec_extraction_llm=True,
    )
    det_file = _finalize(
        success=False,
        source_file="src/other.py",
        verification_status="refuted",
        verification_violations=["counterexample {'y': 2}"],
        spec_extraction_llm=False,
    )
    directory = AuditDirectoryResult(
        success=False,
        source_dir="src",
        language="python",
        file_results=[llm_file, det_file],
    )

    rows = build_directory_findings(directory)
    tiers = sorted(row["evidence_tier"] for row in rows)
    assert tiers == ["llm_hypothesis", "verified_defect_evidence"]


def test_human_report_includes_evidence_tier_summary() -> None:
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
        spec_health_issues=["encoding-gap: unsupported clause"],
    )

    assert "evidence_tiers:" in result.report
    assert "verified_defect_evidence=1" in result.report
    assert "unsupported_extraction=1" in result.report


def test_mutation_survivors_are_captured_as_structured_evidence() -> None:
    message = (
        "vacuous or near-vacuous specification: Verification Error: Specification is vacuous: "
        "surviving mutants [constant:0->1@0, constant:50->1@3]; tested 4, killed 1, unanalyzable 2."
    )
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=[message],
    )

    assert result.mutation_evidence is not None
    assert len(result.mutation_evidence) == 1
    evidence = result.mutation_evidence[0]
    assert evidence["schema"] == "mumei-agent.mutation-evidence/v0"
    assert evidence["source_message"] == message
    assert evidence["mutants_tested"] == 4
    assert evidence["mutants_killed"] == 1
    assert evidence["mutants_unanalyzable"] == 2
    assert evidence["surviving_mutants"] == [
        {"token": "constant:0->1@0", "operator": "constant", "before": "0", "after": "1", "site": 0},
        {"token": "constant:50->1@3", "operator": "constant", "before": "50", "after": "1", "site": 3},
    ]
    assert evidence["unparsed_survivor_tokens"] == []
    assert "never proof" in evidence["interpretation_ceiling"]

    candidate = [
        row for row in result.findings
        if row["evidence_tier"] == "spec_refinement_candidate"
    ][0]
    assert candidate["mutation_evidence"] == evidence
    assert "structured mutation evidence" not in candidate["message"]


def test_mutation_evidence_absent_key_is_omitted_from_json_projection() -> None:
    result = _finalize(verification_status="unverifiable")
    assert result.mutation_evidence is None
    assert "mutation_evidence" in asdict(result)
    assert "mutation_evidence" not in json.loads(_format_result(result, "json"))


def test_directory_json_omits_absent_mutation_key_recursively() -> None:
    file_result = _finalize(verification_status="unverifiable")
    directory = AuditDirectoryResult(
        success=True,
        source_dir="src",
        language="python",
        file_results=[file_result],
    )

    payload = json.loads(_format_result(directory, "json"))

    assert "mutation_evidence" not in payload
    assert "mutation_evidence" not in payload["file_results"][0]

    present_file = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["surviving mutants [constant:0->1@0]; tested 1, killed 0, unanalyzable 0"],
    )
    directory.file_results = [present_file]
    payload = json.loads(_format_result(directory, "json"))
    assert payload["file_results"][0]["mutation_evidence"][0]["mutants_tested"] == 1


def test_mutation_evidence_handles_none_empty_and_unparsed_tokens() -> None:
    messages = [
        "surviving mutants [none]; tested 3, killed 3, unanalyzable 0",
        "surviving mutants [operator-without-shape]; tested 2, killed 0, unanalyzable 1",
    ]
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=messages,
    )

    assert result.mutation_evidence is not None
    assert result.mutation_evidence[0]["surviving_mutants"] == []
    assert result.mutation_evidence[0]["unparsed_survivor_tokens"] == []
    assert result.mutation_evidence[1]["surviving_mutants"] == []
    assert result.mutation_evidence[1]["unparsed_survivor_tokens"] == ["operator-without-shape"]


def test_unparseable_vacuity_text_does_not_create_mutation_evidence() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["vacuity: postcondition mutation survived"],
    )

    assert result.mutation_evidence is None
    assert any(
        row["evidence_tier"] == "spec_refinement_candidate"
        for row in result.findings
    )


def test_mutation_evidence_never_erases_original_spec_health_finding() -> None:
    message = "surviving mutants [constant:0->1@0]; tested 1, killed 0, unanalyzable 0"
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=[message],
    )

    assert message in result.spec_health_issues
    spec_rows = [row for row in result.findings if row["category"] == "spec" and row["message"] == message]
    assert len(spec_rows) == 1
    assert result.finding_counts["spec"] == 1


def test_vacuity_signal_emits_spec_refinement_candidate_row() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["vacuity: postcondition mutation survived"],
    )

    candidates = [
        row for row in result.findings
        if row["evidence_tier"] == "spec_refinement_candidate"
    ]
    assert len(candidates) == 1
    row = candidates[0]
    assert row["verification_basis"] == "refinement-vacuity"
    assert row["severity"] == "info"
    assert row["triage_bucket"] == "spec_review"
    assert "resolve_vacuity" in row["message"]
    assert "never proof" in row["message"]
    assert result.finding_summary["by_tier"]["spec_refinement_candidate"] == 1


def test_counterexample_emits_human_decision_candidate_without_erasing_defect_row() -> None:
    result = _finalize(
        success=False,
        verification_status="refuted",
        verification_violations=["counterexample {'x': 1}"],
        counterexample_values=[
            {"function_name": "withdraw", "counterexample": {"x": 1}},
            {"function_name": "withdraw", "counterexample": {"x": 2}},
        ],
    )

    candidates = [
        row for row in result.findings
        if row["evidence_tier"] == "spec_refinement_candidate"
    ]
    assert len(candidates) == 1
    assert candidates[0]["verification_basis"] == "refinement-counterexample"
    assert "human_decision_required" in candidates[0]["message"]
    assert "does not distinguish implementation defect from specification defect" in candidates[0]["message"]
    assert any(row["category"] == "code" for row in result.findings)


def test_non_vacuity_spec_issue_does_not_emit_refinement_candidate() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["ensures clause is weaker than the docstring intent"],
    )

    assert not [
        row for row in result.findings
        if row["evidence_tier"] == "spec_refinement_candidate"
    ]


def test_mutation_structured_field_does_not_change_candidate_fingerprint() -> None:
    message = "surviving mutants [constant:0->1@0]; tested 1, killed 0, unanalyzable 0"
    with_mutation = _finalize(
        verification_status="unverifiable",
        spec_health_issues=[message],
    )
    baseline = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["vacuity: postcondition mutation survived"],
    )
    row = next(row for row in with_mutation.findings if row["evidence_tier"] == "spec_refinement_candidate")
    baseline_row = next(row for row in baseline.findings if row["evidence_tier"] == "spec_refinement_candidate")
    assert "mutation_evidence" in row
    assert "mutation_evidence" not in baseline_row
    assert row["fingerprint"] != baseline_row["fingerprint"]  # different source text, control sanity


def test_mutation_candidate_row_passes_tier_validation_with_structured_payload() -> None:
    from agent.audit_tier_validation import validate_finding_row

    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=["surviving mutants [constant:0->1@0]; tested 1, killed 0, unanalyzable 0"],
    )
    row = next(row for row in result.findings if row["evidence_tier"] == "spec_refinement_candidate")
    assert validate_finding_row(row) == []


def test_mutation_negative_values_and_multiple_sites_parse_without_inventing_semantics() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=[
            "surviving mutants [constant:-1->0@2, comparison:>=->>@4]; tested 5, killed 2, unanalyzable 1"
        ],
    )

    assert result.mutation_evidence is not None
    assert result.mutation_evidence[0]["surviving_mutants"][0] == {
        "token": "constant:-1->0@2",
        "operator": "constant",
        "before": "-1",
        "after": "0",
        "site": 2,
    }
    assert result.mutation_evidence[0]["surviving_mutants"][1]["operator"] == "comparison"
    assert result.mutation_evidence[0]["surviving_mutants"][1]["before"] == ">="


def test_multiple_mutation_messages_keep_independent_count_entries() -> None:
    result = _finalize(
        verification_status="unverifiable",
        spec_health_issues=[
            "surviving mutants [constant:0->1@0]; tested 1, killed 0, unanalyzable 0",
            "surviving mutants [constant:2->3@1]; tested 2, killed 1, unanalyzable 1",
        ],
    )

    assert result.mutation_evidence is not None
    assert len(result.mutation_evidence) == 2
    assert [entry["mutants_tested"] for entry in result.mutation_evidence] == [1, 2]
    assert [entry["mutants_killed"] for entry in result.mutation_evidence] == [0, 1]

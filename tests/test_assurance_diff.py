import json
from copy import deepcopy

import pytest

from agent.assurance_diff import (
    diff_assurance_reports,
    format_assurance_diff,
    format_assurance_diff_markdown,
)
from agent.audit_models import AuditDirectoryResult, AuditResult
from agent.audit_reporting import _aggregate_directory_fixed_keys, _finalize_audit_result, _generate_directory_next_steps
from agent.spec_ambiguity import SpecAmbiguity


def test_regression_and_improvement_compare_recorded_refutation_sources():
    baseline = {
        "source_file": "ledger.py",
        "verification_status": "refuted",
        "function_verification": {"deposit": "refuted", "balance": "unverifiable"},
        "verification_violations": ["deposit witness"],
        "body_ports": [{"function": "deposit", "outcome": "refuted"}],
        "native_replays": [{"function": "transfer", "verdict": "violates", "input": {"x": 1}}],
        "status_counts": {"unknown": 3},
    }
    head = deepcopy(baseline)
    head["function_verification"] = {"withdraw": "refuted"}
    head["verification_violations"] = ["withdraw witness"]
    head["body_ports"] = [{"function": "withdraw", "outcome": "refuted"}]
    head["native_replays"].append({"function": "transfer", "verdict": "violates", "input": {"x": 2}})
    head["status_counts"] = {"unknown": 1}
    before, after = deepcopy(baseline), deepcopy(head)

    diff = diff_assurance_reports(baseline, head)

    assert (baseline, head) == (before, after)
    refutations = diff["refutations"]
    assert {row["source"] for row in refutations["introduced"]} == {
        "verification_violations", "function_verification", "body_ports", "native_replays",
    }
    assert {row["subject"] for row in refutations["resolved"]} == {"deposit", "deposit witness"}
    assert {row["source"] for row in refutations["persisting"]} == {"verification_status", "native_replays"}
    assert next(row for row in refutations["introduced"] if row["source"] == "native_replays")["input"] == {"x": 2}
    assert diff["status_counts"]["unverifiable"]["delta"] == -1
    assert diff["status_counts"]["unknown"]["delta"] == -2
    markdown = format_assurance_diff_markdown(diff)
    assert "withdraw witness" in markdown and "deposit witness" in markdown
    assert "ledger.py" in markdown


def test_all_non_established_states_remain_visible_in_both_formats():
    head = {
        "verification_status": "unknown",
        "status": "unverifiable",
        "epistemic_status": "stale",
        "function_verification": {"withdraw": "unchecked", "deposit": "unverifiable"},
        "verification_violations": [{"status": "unknown", "message": "solver gave no answer"}],
        "triage": {"unverifiable": {"timeout": ["a.py", "b.py"]}},
        "body_ports": [{"function": "withdraw", "outcome": "unsupported"}],
        "native_replays": [{"function": "deposit", "verdict": "unsupported"}],
        "diagnostics": [{"atom": "withdraw", "failure_type": "unchecked"}],
        "structured_feedback": {"failure_triage": {"category": "unsupported_fragment", "outcome_class": "unknown"}},
        "finding_summary": {"by_tier": {"llm_hypothesis": 2}, "not_established_files": 2},
        "status_counts": {"unchecked": 4, "stale": 1},
    }

    diff = diff_assurance_reports({}, head)
    assert diff["refutations"] == {"introduced": [], "resolved": [], "persisting": []}
    assert diff["unconfirmed_refutations"]["introduced"] == []
    assert diff["status_counts"]["unverifiable"]["by_source"]["triage.unverifiable"]["head"] == 2
    assert diff["status_counts"]["unverifiable"]["by_source"]["status"]["head"] == 1
    assert diff["status_counts"]["unsupported"]["by_source"]["body_ports"]["head"] == 1
    assert diff["status_counts"]["unsupported"]["by_source"]["native_replays"]["head"] == 1
    assert diff["status_counts"]["unsupported"]["by_source"]["feedback"]["head"] == 1
    assert diff["status_counts"]["unknown"]["by_source"]["verification_violations"]["head"] == 1
    assert diff["status_counts"]["unchecked"]["by_source"]["status_counts"]["head"] == 4
    assert diff["status_counts"]["llm_hypothesis"]["head"] == 2
    markdown = format_assurance_diff({}, head)
    for state, counts in diff["status_counts"].items():
        assert counts["baseline"] == 0 and counts["head"] > 0
        assert f"`{state}`: 0 → {counts['head']} (+{counts['head']})" in markdown
    assert json.loads(format_assurance_diff({}, head, "json", lang="ja")) == diff


def test_real_hypothesis_only_audit_does_not_introduce_defect_evidence():
    head = _finalize_audit_result(AuditResult(
        success=True, source_file="balance.py", language="python", spec_extracted=True,
        spec_extraction_llm=True, verification_status="refuted",
        function_verification={"withdraw": "refuted"},
        verification_violations=["withdraw postcondition counterexample"],
    ))
    diff = diff_assurance_reports({}, head)

    assert diff["refutations"]["introduced"] == []
    assert {row["source"] for row in diff["unconfirmed_refutations"]["introduced"]} == {
        "verification_violations", "function_verification", "verification_status",
    }
    assert diff["status_counts"]["llm_hypothesis"]["head"] == 1
    markdown = format_assurance_diff_markdown(diff)
    assert "Unconfirmed refutation signals (not defect evidence)" in markdown
    assert "withdraw postcondition counterexample" in markdown


def test_blocked_atoms_and_inconclusive_ports_increase_not_established_counts():
    head = {
        "function_verification": {"deposit": "blocked"},
        "body_ports": [{"function": "withdraw", "outcome": "inconclusive"}],
    }
    diff = diff_assurance_reports({}, head)
    assert diff["status_counts"]["unchecked"]["by_source"]["function_verification"]["delta"] == 1
    assert diff["status_counts"]["unknown"]["by_source"]["body_ports"]["delta"] == 1
    assert diff["refutations"]["introduced"] == []
    markdown = format_assurance_diff_markdown(diff)
    assert "`unchecked`: 0 → 1 (+1)" in markdown
    assert "`unknown`: 0 → 1 (+1)" in markdown


def test_native_witness_remains_distinct_from_a_model_hypothesis_in_the_same_file():
    head = {
        "source_file": "balance.py",
        "spec_extraction_llm": True,
        "verification_status": "refuted",
        "verification_violations": ["transfer counterexample"],
        "function_verification": {"withdraw": "refuted", "transfer": "refuted"},
        "native_replays": [{"function": "withdraw", "verdict": "violates", "input": {"x": 0}}],
    }
    diff = diff_assurance_reports({}, head)
    assert {row["subject"] for row in diff["refutations"]["introduced"]} == {"withdraw", "refuted"}
    assert {row["subject"] for row in diff["unconfirmed_refutations"]["introduced"]} == {
        "transfer", "transfer counterexample",
    }


def test_only_native_replays_of_port_witnesses_withdraw_body_port_refutations():
    before = {"body_ports": [
        {"function": name, "outcome": "refuted"}
        for name in ("legacy", "marked", "unrelated", "reproduced")
    ]}
    after = deepcopy(before)
    after["body_ports"][1]["native_replay"] = "not_reproduced"
    after["native_replays"] = [
        {"function": "legacy", "source": "body_port", "verdict": "meets"},
        {"function": "unrelated", "source": "boundary", "verdict": "meets"},
        {"function": "reproduced", "source": "body_port", "verdict": "meets"},
        {"function": "reproduced", "source": "body_port", "verdict": "violates"},
    ]

    changes = diff_assurance_reports(before, after)["refutations"]
    assert {row["subject"] for row in changes["resolved"]} == {"legacy", "marked"}
    assert {row["subject"] for row in changes["persisting"]} == {"unrelated", "reproduced"}
    assert [row["source"] for row in changes["introduced"]] == ["native_replays"]


@pytest.mark.parametrize("state", ["unknown", "unsupported", "stale", "unchecked", "llm_hypothesis"])
def test_conflicting_refutation_label_never_promotes_a_limitation(state):
    head = {
        "audit": {"verification_violations": ["scoped claim"]},
        "verification_status": "refuted",
        "epistemic_status": state,
        "verification_violations": [{"message": "scoped claim", "status": "refuted", "evidence_tier": state}],
        "body_ports": [{"function": "deposit", "outcome": "refuted", "epistemic_status": state}],
    }
    diff = diff_assurance_reports({}, head)

    assert not diff["refutations"]["introduced"]
    assert len(diff["unconfirmed_refutations"]["introduced"]) == 3
    assert diff["status_counts"][state]["head"] > 0


def _file(name, **fields):
    return {"source_file": name, "spec_extraction_llm": False, **fields}


def test_extraction_lanes_show_per_file_changes_even_with_successful_lanes():
    baseline = {"source_dir": "/base/src", "file_results": [
        _file("/base/src/a.py"), _file("/base/src/b.py"), _file("/base/src/c.py"),
    ]}
    head = {"audit": {"source_dir": "/head/src", "file_results": [
        _file("/head/src/c.py"),
        _file("/head/src/a.py", spec_extraction_llm=True),
        _file("/head/src/b.py", spec_extracted=False),
        {"source_file": "/head/src/d.py"},
    ]}}
    extraction = diff_assurance_reports(baseline, head)["extraction"]
    assert (extraction["baseline"], extraction["head"]) == ("deterministic", "mixed")
    assert extraction["file_changes"] == [
        {"file": "a.py", "baseline": "deterministic", "head": "llm_influenced"},
        {"file": "b.py", "baseline": "deterministic", "head": "failed"},
        {"file": "d.py", "baseline": None, "head": "unrecorded"},
    ]
    assert {key: value["delta"] for key, value in extraction["file_counts"].items()} == {
        "deterministic": -2, "llm_influenced": 1, "failed": 1, "unrecorded": 1, "mixed": 0,
    }
    assert "b.py: `deterministic` → `failed`" in format_assurance_diff(baseline, head)


def test_failed_extraction_without_a_filename_is_not_unrecorded():
    diff = diff_assurance_reports({}, {"extraction_status": "failed", "spec_extraction_llm": True})
    assert (diff["extraction"]["baseline"], diff["extraction"]["head"]) == ("unrecorded", "failed")
    assert diff["extraction"]["file_changes"] == []


def test_same_single_file_refutations_persist_across_absolute_checkout_paths(tmp_path):
    def report(checkout):
        source = str(tmp_path / checkout / "src" / "ledger.py")
        return {
            "source_file": source,
            "verification_status": "refuted",
            "verification_violations": ["deposit counterexample"],
            "native_replays": [{"source_file": source, "function": "deposit", "verdict": "violates"}],
        }

    diff = diff_assurance_reports(report("base"), report("head"))
    refutations = diff["refutations"]
    assert refutations["introduced"] == refutations["resolved"] == []
    assert {row["source"] for row in refutations["persisting"]} == {
        "verification_violations", "native_replays", "verification_status",
    }
    assert {row["file"] for row in refutations["persisting"]} == {"ledger.py"}
    assert diff["extraction"]["file_changes"] == []


def test_real_directory_rollups_do_not_duplicate_file_rows_or_lose_mixed_evidence():
    files = [
        _finalize_audit_result(AuditResult(
            success=True, source_file=f"/src/{name}.py", language="python", spec_extracted=True,
            spec_extraction_llm=llm, verification_status="refuted",
            function_verification={"withdraw": "refuted", "deposit": "unverifiable"},
            verification_violations=["same counterexample"],
        ))
        for name, llm in (("a", False), ("b", True))
    ]
    directory = AuditDirectoryResult(success=True, source_dir="/src", language="python", file_results=files)
    _aggregate_directory_fixed_keys(directory)
    diff = diff_assurance_reports({}, directory)
    rows = diff["refutations"]["introduced"]
    signals = diff["unconfirmed_refutations"]["introduced"]
    assert [row["file"] for row in rows if row["source"] == "verification_violations"] == ["a.py"]
    assert [row["file"] for row in signals if row["source"] == "verification_violations"] == ["b.py"]
    assert diff["status_counts"]["llm_hypothesis"]["head"] == 1
    assert diff["status_counts"]["unverifiable"]["by_source"]["function_verification"]["head"] == 2


def test_summary_counts_combine_distinct_files_without_adding_directory_rollup_again():
    head = {
        "status_counts": {"unknown": 5},
        "file_results": [
            _file("a.py", status_counts={"unknown": 2}),
            _file("b.py", status_counts={"unknown": 3, "stale": 2}),
            _file("c.py", status_counts={"stale": 1}),
        ],
    }
    diff = diff_assurance_reports({}, head)
    assert diff["status_counts"]["unknown"]["head"] == 5
    assert diff["status_counts"]["stale"]["head"] == 3


def test_review_flags_route_and_count_new_resolved_and_persisting_observations():
    triage = {
        "category": "underspecified_intent", "outcome_class": "unknown",
        "weakening_warning": True, "requires_human_review": True,
        "repair_candidates": [{"kind": "postcondition_weakening_review", "validation": "validated"}],
    }
    baseline = {"file_results": [
        _file("a.py", manual_review_required=True),
        _file("b.py", repair_candidate_metrics={"contract_weakening_candidates": 1, "human_review_routed": 1}),
    ]}
    head = {"file_results": [
        _file("b.py", repair_candidate_metrics={"contract_weakening_candidates": 3}, manual_review_required=True),
        _file("c.py", structured_feedback={"atom": "withdraw", "failure_triage": triage},
              triage_summary={"failure_triage_summary": [triage]}),
    ]}
    flags = diff_assurance_reports(baseline, head)["review_flags"]

    assert flags["contract_weakening_candidates"] == {
        "baseline": 1, "head": 4, "delta": 3, "introduced": 3, "resolved": 0, "persisting": 1,
    }
    assert flags["human_review_routed"] == {
        "baseline": 2, "head": 2, "delta": 0, "introduced": 1, "resolved": 1, "persisting": 1,
    }
    assert flags["weakening_warning"]["introduced"] == 1
    assert flags["requires_human_review"]["introduced"] == 1
    assert "human_review_routed`: 2 → 2 (introduced: 1, resolved: 1, persisting: 1)" in format_assurance_diff(
        baseline, head,
    )


def test_live_audit_next_steps_route_underspecified_intent_to_review_once_per_file():
    ambiguity = SpecAmbiguity(
        classification="underspecified_intent", subject="deposit.requires",
        evidence="stated but trivial", clarification="state the lower bound",
    )
    file = _finalize_audit_result(
        AuditResult(success=True, source_file="src/ledger.py", language="python", spec_extracted=True),
        [ambiguity],
    )
    directory = AuditDirectoryResult(success=True, source_dir="src", language="python", file_results=[file])
    directory.next_steps = _generate_directory_next_steps(directory)

    for report in (file, directory, {"next_steps": directory.next_steps}):
        flags = diff_assurance_reports({}, report)["review_flags"]
        assert flags["human_review_routed"]["introduced"] == 1
        assert flags["requires_human_review"]["introduced"] == 1
        assert flags["weakening_warning"]["head"] == 0


@pytest.mark.parametrize("report", [{}, {"source_file": "a.py", "verification_status": "verified"}])
def test_unchanged_report_always_has_trusted_boundary(report):
    diff = diff_assurance_reports(report, report)
    assert diff["scope_boundary"]["whole_host_function_proof"] is False
    assert not diff["refutations"]["introduced"]
    assert not diff["refutations"]["resolved"]
    assert all(counts["delta"] == 0 for counts in diff["status_counts"].values())
    assert not diff["extraction"]["file_changes"]
    en = format_assurance_diff(report, report, lang="en")
    ja = format_assurance_diff(report, report, lang="ja")
    assert "Trusted/empty-body boundary" in en and "not whole-host-function proof" in en
    assert "trusted/empty-body境界" in ja and "host関数全体の証明ではありません" in ja
    assert "`llm_hypothesis`: 0 → 0 (+0)" in en
    assert "## PR保証差分" in format_assurance_diff(report, {**report, "summary": "監査"})
    assert "## PR保証差分" in format_assurance_diff({"summary": "監査"}, report)


def test_markdown_does_not_render_untrusted_violation_text_as_markup():
    markdown = format_assurance_diff({}, {"verification_violations": ["<img src=x>\n# Heading [link](url)"]})
    assert "&lt;img src=x&gt; # Heading" in markdown
    assert "\n# Heading" not in markdown
    assert "[link](url)" not in markdown


def test_failure_messages_redact_checkout_paths_in_both_formats():
    binary = "/checkout/private/tools/mumei"
    head = {"verification_violations": [f"mumei verify failed to start: no such file: '{binary}'"]}

    output = format_assurance_diff({}, head, "json")
    assert binary not in output
    signal, = json.loads(output)["unconfirmed_refutations"]["introduced"]
    assert signal["subject"] == "mumei verify failed to start: no such file: '<path>'"
    markdown = format_assurance_diff({}, head)
    assert binary not in markdown
    assert "&lt;path&gt;" in markdown


def test_invalid_inputs_fail_explicitly():
    with pytest.raises(TypeError, match="dataclass or dict"):
        diff_assurance_reports([], {})
    with pytest.raises(ValueError, match="markdown.*json"):
        format_assurance_diff({}, {}, "yaml")

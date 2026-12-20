import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import verifier_fault_campaign as campaign

CLI = Path(campaign.__file__)
AGENT_DOMAINS = (
    "result_classification", "cache_dependency", "certificate_io", "escalation_classification",
)
ALL_DOMAINS = ("hir_to_smt", *AGENT_DOMAINS)


@pytest.fixture
def fixtures():
    return json.loads(campaign.DEFAULT_FIXTURES.read_text(encoding="utf-8"))


@pytest.fixture
def reports(fixtures):
    return [*fixtures["sample_reports"], campaign.run_campaign(fixtures["agent"])]


def run_cli(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(CLI), *args], cwd=cwd, capture_output=True, text=True, check=False,
    )


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def remove_counterexample(agent_fixtures):
    fixture = agent_fixtures["result_classification"]
    fixture["controls"] = [control for control in fixture["controls"] if control["observation"] != "counterexample"]


def results_for(report, domain):
    return [result for result in report["results"] if result["domain"] == domain]


def refresh_counts(report):
    report["summary"] = {
        "overall": campaign.counts(report["results"]),
        "per_domain": {domain: campaign.counts(results_for(report, domain)) for domain in report["domains"]},
    }


@pytest.mark.parametrize("domain", AGENT_DOMAINS)
def test_agent_detects_every_bundled_fault(fixtures, domain):
    report = campaign.run_campaign(fixtures["agent"])
    assert report["repo"] == "mumei-agent" and report["schema_version"] == "1.0"
    assert report["domains"] == list(AGENT_DOMAINS)
    assert report["baseline"][domain]["passed"] is True
    assert report["baseline"][domain]["control_count"] >= 2
    assert report["baseline"][domain]["mismatched_controls"] == []
    results = results_for(report, domain)
    assert len(results) >= 2
    assert all(result["outcome"] == "detected" and result["details"]["mismatched_controls"] for result in results)


def test_agent_undetected_when_fixture_does_not_exercise_fault(fixtures):
    remove_counterexample(fixtures["agent"])
    report = campaign.run_campaign(fixtures["agent"])
    first, second = results_for(report, "result_classification")
    assert first["outcome"] == "undetected"
    assert first["reason"] == first["details"]["undetected_reason"]
    assert first["reason"] and first["details"]["mismatched_controls"] == []
    assert second["outcome"] == "detected"


def test_agent_omission_has_reason(fixtures):
    fixtures["agent"]["certificate_io"]["faults"][0]["omitted_reason"] = "disabled in this fixture"
    first, second = results_for(campaign.run_campaign(fixtures["agent"]), "certificate_io")
    assert first["outcome"] == "omitted"
    assert first["reason"] == first["details"]["omitted_reason"] == "disabled in this fixture"
    assert second["outcome"] == "detected"


def test_agent_unknown_fault_is_incomplete(fixtures):
    fixtures["agent"]["escalation_classification"]["faults"][0]["fault_id"] = "unknown_fault"
    first, second = results_for(campaign.run_campaign(fixtures["agent"]), "escalation_classification")
    assert first["outcome"] == "incomplete"
    assert first["reason"] == first["details"]["error"] == "unknown synthetic fault"
    assert second["outcome"] == "detected"


@pytest.mark.parametrize("value", [None, [], 42, " "])
def test_agent_rejects_malformed_cache_dependency_controls(fixtures, value):
    domain = "cache_dependency"
    positive_control = fixtures["agent"][domain]["controls"][0]
    positive_control["stored"]["source_revision"] = value
    positive_control["requested"]["source_revision"] = value
    report = campaign.run_campaign(fixtures["agent"])
    assert report["baseline"][domain]["passed"] is False
    assert {result["outcome"] for result in results_for(report, domain)} == {"incomplete"}


@pytest.mark.parametrize("failure_at", [None, "drop_label"], ids=["baseline", "probe"])
def test_adapter_exception_never_leaks(fixtures, monkeypatch, capsys, failure_at, tmp_path):
    sentinel = "FAKE_SECRET_SENTINEL"
    exception_type = type(sentinel, (RuntimeError,), {})
    domain = "certificate_io"
    adapter, supported = campaign.ADAPTERS[domain]

    def failing_adapter(control, fault):
        if fault == failure_at:
            raise exception_type(sentinel)
        return adapter(control, fault)

    monkeypatch.setitem(campaign.ADAPTERS, domain, (failing_adapter, supported))
    report = campaign.run_campaign(fixtures["agent"])
    output = tmp_path / "report.json"
    assert campaign.main(["--mode", "agent", "--output", str(output), "--fail-on-incomplete"]) == 1
    captured = capsys.readouterr()
    assert sentinel not in captured.out
    assert sentinel not in captured.err
    assert sentinel not in json.dumps(report)
    assert sentinel not in output.read_text(encoding="utf-8")
    first, second = results_for(report, domain)
    assert first["outcome"] == "incomplete"
    if failure_at is None:
        assert report["baseline"][domain]["error"] == "baseline evaluation failed"
        assert second["outcome"] == "incomplete"
    else:
        assert first["details"]["error"] == "fault evaluation failed"
        assert second["outcome"] == "detected"
    assert all(result["outcome"] == "detected" for result in results_for(report, "result_classification"))


@pytest.mark.parametrize("baseline_case", ["empty", "constant", "wrong", "invalid"])
def test_bad_agent_baseline_prevents_all_domain_probes(fixtures, baseline_case):
    fixture = fixtures["agent"]["result_classification"]
    fixture["faults"][0]["omitted_reason"] = "cannot hide a broken baseline"
    if baseline_case == "empty":
        fixture["controls"] = []
    elif baseline_case == "constant":
        for control in fixture["controls"]:
            control["expected"] = "passed"
    elif baseline_case == "wrong":
        fixture["controls"][1]["expected"] = "passed"
    else:
        fixture["controls"][1]["observation"] = []
    report = campaign.run_campaign(fixtures["agent"])
    baseline = report["baseline"]["result_classification"]
    assert baseline["passed"] is False and baseline["error"]
    results = results_for(report, "result_classification")
    assert {result["outcome"] for result in results} == {"incomplete"}
    assert all(result["details"]["error"] for result in results)


def test_aggregate_three_repositories_recomputes_all_counts(reports):
    summary = campaign.aggregate_reports(reports)
    assert summary["schema_version"] == "1.0"
    assert summary["repos"] == ["mumei", "mumei-lean", "mumei-agent"]
    assert summary["acceptance"] == {
        "passed": True, "covered_domains": list(ALL_DOMAINS), "missing_domains": [],
        "missing_repos": [], "incomplete_repos": [],
    }
    assert summary["overall"] == {"detected": 25, "undetected": 0, "omitted": 0, "incomplete": 0, "total": 25}
    assert {name: counts["total"] for name, counts in summary["per_repo"].items()} == {
        "mumei": 10, "mumei-lean": 7, "mumei-agent": 8,
    }
    assert {name: counts["total"] for name, counts in summary["per_domain"].items()} == {
        "hir_to_smt": 2, "result_classification": 6, "cache_dependency": 4,
        "certificate_io": 6, "escalation_classification": 7,
    }


@pytest.mark.parametrize("outcome", ["undetected", "omitted", "incomplete", "missing"])
def test_aggregate_requires_detection_or_reason_for_every_domain(reports, outcome):
    producer = reports[0]
    if outcome == "missing":
        producer["domains"].remove("hir_to_smt")
        producer["baseline"].pop("hir_to_smt")
        producer["results"] = [result for result in producer["results"] if result["domain"] != "hir_to_smt"]
    else:
        for result in results_for(producer, "hir_to_smt"):
            reason = "synthetic diagnostic"
            details = {
                "undetected": {"undetected_reason": reason, "mismatched_controls": []},
                "omitted": {"omitted_reason": reason},
                "incomplete": {"error": reason},
            }[outcome]
            result.update(outcome=outcome, reason=reason, details=details)
    refresh_counts(producer)
    summary = campaign.aggregate_reports(reports)
    acceptance = summary["acceptance"]
    assert acceptance["passed"] is (outcome == "undetected")
    assert acceptance["missing_domains"] == ([] if outcome == "undetected" else ["hir_to_smt"])
    assert acceptance["incomplete_repos"] == (["mumei"] if outcome == "incomplete" else [])


def test_aggregate_fails_on_incomplete_even_if_other_reports_cover_domain(reports):
    result = results_for(reports[2], "certificate_io")[0]
    result.update(outcome="incomplete", reason="unavailable", details={"error": "unavailable"})
    refresh_counts(reports[2])
    summary = campaign.aggregate_reports(reports)
    assert summary["acceptance"]["missing_domains"] == []
    assert summary["acceptance"]["incomplete_repos"] == ["mumei-agent"]
    assert summary["acceptance"]["passed"] is False


def test_aggregate_reports_missing_repos_even_when_all_domains_are_covered(reports):
    summary = campaign.aggregate_reports(reports[:2])
    assert summary["acceptance"]["missing_domains"] == []
    assert summary["acceptance"]["missing_repos"] == ["mumei-agent"]
    assert summary["acceptance"]["passed"] is False


@pytest.mark.parametrize("details", [{"mismatched_controls": []}, {"mismatched_controls": [], "undetected_reason": " "}])
def test_aggregate_rejects_undetected_without_reason(reports, details):
    reports[0]["results"][0].update(outcome="undetected", reason="known reason", details=details)
    refresh_counts(reports[0])
    with pytest.raises(ValueError, match="report (result details|outcome reason)"):
        campaign.aggregate_reports(reports)


@pytest.mark.parametrize(
    "malformation", ["version", "repo", "counts", "bool_count", "domain", "duplicate_domain", "duplicate_repo",
                     "missing_baseline", "failed_baseline", "duplicate_fault", "bad_indices", "extra_field"],
)
def test_aggregate_rejects_malformed_reports(reports, malformation):
    report = reports[0]
    if malformation == "version":
        report["schema_version"] = "2.0"
    elif malformation == "repo":
        report["repo"] = "unknown"
    elif malformation == "counts":
        report["summary"]["overall"]["total"] += 1
    elif malformation == "bool_count":
        report["summary"]["overall"]["undetected"] = False
    elif malformation == "domain":
        report["domains"].append([])
    elif malformation == "duplicate_domain":
        report["domains"].append(report["domains"][0])
    elif malformation == "duplicate_repo":
        reports.append(report)
    elif malformation == "missing_baseline":
        report["baseline"].clear()
    elif malformation == "failed_baseline":
        report["baseline"]["hir_to_smt"] = {"passed": False, "error": "failed"}
    elif malformation == "duplicate_fault":
        report["results"].append(report["results"][0])
        refresh_counts(report)
    elif malformation == "bad_indices":
        report["results"][0]["details"]["mismatched_controls"] = [900]
    else:
        report["unexpected"] = True
    with pytest.raises(ValueError):
        campaign.aggregate_reports(reports)


def test_cli_both_writes_deterministic_report(tmp_path):
    args = ("--mode", "both", "--fail-on-undetected", "--fail-on-incomplete")
    first = run_cli(*args, cwd=tmp_path)
    output = tmp_path / "artifacts" / "report.json"
    second = run_cli(*args, "--output", output)
    assert first.returncode == second.returncode == 0, (first.stderr, second.stderr)
    assert second.stdout == ""
    assert output.read_bytes() == first.stdout.encode("utf-8")
    payload = json.loads(first.stdout)
    assert payload["agent"]["repo"] == "mumei-agent"
    assert payload["aggregate"]["acceptance"]["passed"] is True


def test_cli_aggregates_explicit_reports_deterministically(tmp_path, reports):
    paths = [write_json(tmp_path / f"report-{index}.json", report) for index, report in enumerate(reports)]
    first = run_cli("--mode", "aggregate", "--reports", *paths)
    second = run_cli("--mode", "aggregate", "--reports", *reversed(paths))
    both = run_cli("--mode", "both", "--reports", *paths[:2])
    assert first.returncode == second.returncode == both.returncode == 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == json.loads(both.stdout)["aggregate"]


def test_cli_incomplete_aggregation_writes_diagnostic_and_fails_without_flags(tmp_path, fixtures):
    fixtures["agent"]["certificate_io"]["controls"] = []
    path = write_json(tmp_path / "fixtures.json", fixtures)
    output = tmp_path / "report.json"
    result = run_cli("--mode", "both", "--fixtures", path, "--output", output)
    assert result.returncode == 1, result.stderr
    summary = json.loads(output.read_text(encoding="utf-8"))["aggregate"]
    assert summary["acceptance"]["incomplete_repos"] == ["mumei-agent"]
    assert summary["overall"]["incomplete"] == 2


@pytest.mark.parametrize("outcome", ["undetected", "incomplete", "omitted"])
@pytest.mark.parametrize("flag", ["--fail-on-undetected", "--fail-on-incomplete", None])
def test_cli_agent_exit_policy(tmp_path, fixtures, outcome, flag):
    if outcome == "undetected":
        remove_counterexample(fixtures["agent"])
    elif outcome == "incomplete":
        fixtures["agent"]["certificate_io"]["faults"][0]["fault_id"] = "unknown_fault"
    else:
        fixtures["agent"]["certificate_io"]["faults"][0]["omitted_reason"] = "disabled"
    path = write_json(tmp_path / "fixtures.json", fixtures)
    result = run_cli("--mode", "agent", "--fixtures", path, *([flag] if flag else []))
    assert result.returncode == int(flag == f"--fail-on-{outcome}"), result.stderr
    assert json.loads(result.stdout)["summary"]["overall"][outcome] == 1


@pytest.mark.parametrize("source", ["{}", '{"agent":{}}', '{"agent":{}, "agent":{}}', '{"agent":NaN}',
                                    '{"agent":1e999}', "not-json"])
def test_cli_rejects_malformed_fixtures(tmp_path, source):
    path = tmp_path / "fixtures.json"
    path.write_text(source, encoding="utf-8")
    result = run_cli("--mode", "agent", "--fixtures", path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "error:" in result.stderr


def test_cli_rejects_malformed_report_without_echoing_raw_values(tmp_path, reports):
    sentinel = "FAKE_SECRET_SENTINEL"
    reports[0]["repo"] = sentinel
    path = write_json(tmp_path / "report.json", reports[0])
    result = run_cli("--mode", "aggregate", "--reports", path)
    assert result.returncode == 2 and result.stdout == ""
    assert "unknown campaign report repository" in result.stderr
    assert sentinel not in result.stderr


def test_cli_requires_reports_in_aggregate_mode():
    result = run_cli("--mode", "aggregate")
    assert result.returncode == 2
    assert "--mode aggregate requires --reports" in result.stderr

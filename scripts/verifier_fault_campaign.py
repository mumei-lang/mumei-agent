"""Run synthetic agent fault probes and aggregate isolated repository reports."""

from __future__ import annotations

import argparse
import io
import json
import math
import sys
from pathlib import Path

DEFAULT_FIXTURES = (
    Path(__file__).resolve().parents[1]
    / "tests/fixtures/verifier_fault_campaign/campaign_fixtures.json"
)
OUTCOMES = ("detected", "undetected", "omitted", "incomplete")
SCHEMA_VERSION = "1.0"
AGENT_REPO = "mumei-agent"
REPOS = ("mumei", "mumei-lean", AGENT_REPO)
DOMAINS = (
    "hir_to_smt",
    "result_classification",
    "cache_dependency",
    "certificate_io",
    "escalation_classification",
)


def classify_result(control, fault):
    labels = {"holds": "passed", "counterexample": "failed", "no_answer": "unresolved"}
    if fault == "counterexample_label":
        labels["counterexample"] = "unresolved"
    if fault == "unresolved_label":
        labels["no_answer"] = "failed"
    return labels[control["observation"]]


def match_dependencies(control, fault):
    dimensions = ("source_revision", "profile")
    ignored = {"ignore_revision": "source_revision", "ignore_profile": "profile"}
    stored, requested = control["stored"], control["requested"]
    if not all(nonblank(dependencies[key]) for dependencies in (stored, requested) for key in dimensions):
        raise ValueError("invalid synthetic cache dependency")
    return all(
        stored[key] == requested[key]
        for key in dimensions
        if key != ignored.get(fault)
    )


def roundtrip_certificate(control, fault):
    buffer = io.StringIO()
    record = {key: control[key] for key in ("fixture_id", "label")}
    if not all(isinstance(value, str) and value.strip() for value in record.values()):
        raise ValueError("malformed synthetic certificate record")
    if fault == "drop_label":
        del record["label"]
    json.dump(record, buffer)
    buffer.seek(0)
    decoded = json.load(buffer)
    if fault == "rewrite_fixture_id":
        decoded["fixture_id"] = "different-synthetic-id"
    return decoded


def classify_escalation(control, fault):
    labels = {"finished": "not_needed", "pending": "retry", "outside_fragment": "unavailable"}
    if fault == "pending_label":
        labels["pending"] = "unavailable"
    if fault == "outside_fragment_label":
        labels["outside_fragment"] = "not_needed"
    return labels[control["observation"]]


ADAPTERS = {
    "result_classification": (classify_result, {"counterexample_label", "unresolved_label"}),
    "cache_dependency": (match_dependencies, {"ignore_revision", "ignore_profile"}),
    "certificate_io": (roundtrip_certificate, {"drop_label", "rewrite_fixture_id"}),
    "escalation_classification": (
        classify_escalation,
        {"pending_label", "outside_fragment_label"},
    ),
}


def mismatches(adapter, controls, fault=None):
    mismatched = []
    for index, control in enumerate(controls):
        expected = control["expected"]
        observed = adapter(control, fault)
        if type(observed) is not type(expected) or observed != expected:
            mismatched.append(index)
    return mismatched


def check_baseline(adapter, controls):
    if not isinstance(controls, list) or len(controls) < 2:
        return {"passed": False, "error": "baseline requires at least two controls"}
    try:
        expected = [control["expected"] for control in controls]
        if all(value == expected[0] for value in expected):
            return {"passed": False, "error": "baseline requires distinct expected results"}
        differences = mismatches(adapter, controls)
    except Exception:
        return {"passed": False, "error": "baseline evaluation failed"}
    result = {
        "passed": not differences,
        "control_count": len(controls),
        "mismatched_controls": differences,
    }
    if differences:
        result["error"] = "clean adapter disagreed with fixture expectations"
    return result


def probe(domain, case, controls, baseline):
    adapter, supported = ADAPTERS[domain]
    result = {
        "fault_id": case["fault_id"],
        "domain": domain,
        "description": case["description"],
        "details": {},
    }
    if not baseline["passed"]:
        outcome, reason_key, reason = "incomplete", "error", "clean baseline did not pass"
    elif "omitted_reason" in case:
        outcome, reason_key, reason = "omitted", "omitted_reason", case["omitted_reason"]
    elif case["fault_id"] not in supported:
        outcome, reason_key, reason = "incomplete", "error", "unknown synthetic fault"
    else:
        try:
            differences = mismatches(adapter, controls, case["fault_id"])
        except Exception:
            outcome, reason_key = "incomplete", "error"
            reason = "fault evaluation failed"
        else:
            result["details"]["mismatched_controls"] = differences
            if differences:
                outcome, reason_key, reason = "detected", None, "fault changed a control result"
            else:
                outcome, reason_key = "undetected", "undetected_reason"
                reason = "fault did not change any control result"
    if reason_key:
        result["details"][reason_key] = reason
    return dict(result, outcome=outcome, reason=reason)


def read_domain(fixtures, domain):
    if not isinstance(fixtures, dict) or not isinstance(fixtures.get(domain), dict):
        raise ValueError(f"missing fixture domain: {domain}")
    fixture = fixtures[domain]
    faults = fixture.get("faults")
    if not isinstance(faults, list) or not faults:
        raise ValueError(f"no fixture faults for domain: {domain}")
    seen = set()
    for case in faults:
        if not isinstance(case, dict):
            raise ValueError(f"invalid fault entry for domain: {domain}")
        required = ("fault_id", "description")
        if "omitted_reason" in case:
            required += ("omitted_reason",)
        for key in required:
            if not isinstance(case.get(key), str) or not case[key].strip():
                raise ValueError(f"missing or invalid {key} for domain: {domain}")
        if case["fault_id"] in seen:
            raise ValueError(f"duplicate fault ID for domain: {domain}")
        seen.add(case["fault_id"])
    return fixture.get("controls"), faults


def counts(results):
    totals = dict.fromkeys(OUTCOMES, 0)
    for result in results:
        totals[result["outcome"]] += 1
    return dict(totals, total=len(results))


def run_campaign(fixtures):
    if not isinstance(fixtures, dict) or fixtures.keys() != ADAPTERS.keys():
        raise ValueError("agent fixtures must contain exactly the known agent domains")
    baseline, per_domain, results = {}, {}, []
    for domain in ADAPTERS:
        controls, faults = read_domain(fixtures, domain)
        baseline[domain] = check_baseline(ADAPTERS[domain][0], controls)
        probes = [probe(domain, case, controls, baseline[domain]) for case in faults]
        per_domain[domain] = counts(probes)
        results.extend(probes)
    return {
        "schema_version": SCHEMA_VERSION,
        "repo": AGENT_REPO,
        "domains": list(ADAPTERS),
        "baseline": baseline,
        "summary": {"overall": counts(results), "per_domain": per_domain},
        "results": results,
    }


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate fixture key")
        result[key] = value
    return result


def reject_nonfinite_json(_constant):
    raise ValueError("non-finite fixture value")


def finite_json_float(raw):
    value = float(raw)
    if not math.isfinite(value):
        reject_nonfinite_json(raw)
    return value


def load_json(path, kind):
    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=unique_json_object,
            parse_constant=reject_nonfinite_json,
            parse_float=finite_json_float,
        )
    except (OSError, ValueError, RecursionError):
        raise ValueError(f"could not read {kind} as strict UTF-8 JSON") from None


def require(condition, message):
    if not condition:
        raise ValueError(message)


def has_keys(value, keys):
    return isinstance(value, dict) and value.keys() == keys


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def valid_indices(indices, count):
    return (
        isinstance(indices, list)
        and all(type(index) is int and 0 <= index < count for index in indices)
        and indices == sorted(set(indices))
    )


def validate_baseline(baseline):
    require(isinstance(baseline, dict) and type(baseline.get("passed")) is bool,
            "invalid report baseline")
    if not baseline["passed"]:
        require(nonblank(baseline.get("error")), "failed baseline needs an error")
        if baseline.keys() == {"passed", "error"}:
            return
    fields = {"passed", "control_count", "mismatched_controls"}
    if not baseline["passed"]:
        fields.add("error")
    count = baseline.get("control_count")
    differences = baseline.get("mismatched_controls")
    require(
        baseline.keys() == fields and type(count) is int and count >= 2
        and valid_indices(differences, count) and baseline["passed"] == (not differences),
        "invalid report baseline controls",
    )


def validate_totals(totals, expected):
    require(
        has_keys(totals, expected.keys())
        and all(type(total) is int and total == expected[key] for key, total in totals.items()),
        "report counts disagree with results",
    )


def validate_report(report):
    require(has_keys(report, {"schema_version", "repo", "domains", "baseline", "summary", "results"}),
            "invalid campaign report fields")
    require(report["schema_version"] == SCHEMA_VERSION, "unsupported campaign report schema version")
    require(report["repo"] in REPOS, "unknown campaign report repository")

    domains = report["domains"]
    require(isinstance(domains, list) and domains and all(domain in DOMAINS for domain in domains),
            "report must select known campaign domains")
    require(len(set(domains)) == len(domains), "duplicate report domain")
    baseline = report["baseline"]
    require(has_keys(baseline, set(domains)), "report baseline domains do not match")
    for status in baseline.values():
        validate_baseline(status)

    results = report["results"]
    require(isinstance(results, list), "invalid campaign report results")
    groups = {domain: [] for domain in domains}
    seen = set()
    for result in results:
        require(has_keys(result, {"fault_id", "domain", "description", "outcome", "reason", "details"}),
                "invalid report result fields")
        domain, outcome = result["domain"], result["outcome"]
        require(isinstance(domain, str) and domain in groups and outcome in OUTCOMES,
                "invalid report result domain or outcome")
        require(all(nonblank(result[key]) for key in ("fault_id", "description", "reason")),
                "report result needs an ID, description, and reason")
        key = (domain, result["fault_id"])
        require(key not in seen, "duplicate report fault ID in domain")
        seen.add(key)
        require(baseline[domain]["passed"] or outcome == "incomplete",
                "a failed report baseline requires incomplete results")

        details = result["details"]
        fields = {
            "detected": {"mismatched_controls"}, "undetected": {"mismatched_controls", "undetected_reason"},
            "omitted": {"omitted_reason"}, "incomplete": {"error"},
        }[outcome]
        require(has_keys(details, fields), "invalid report result details")
        if outcome in ("detected", "undetected"):
            indices = details["mismatched_controls"]
            require(valid_indices(indices, baseline[domain]["control_count"])
                    and bool(indices) == (outcome == "detected"), "invalid report result controls")
        if outcome != "detected":
            reason_key = {"undetected": "undetected_reason", "omitted": "omitted_reason", "incomplete": "error"}[outcome]
            require(nonblank(details[reason_key]) and details[reason_key] == result["reason"],
                    "missing or inconsistent report outcome reason")
        groups[domain].append(result)

    require(all(groups.values()), "report must contain results for every listed domain")
    summary = report["summary"]
    require(has_keys(summary, {"overall", "per_domain"}) and has_keys(summary["per_domain"], set(domains)),
            "report summary domains do not match")
    validate_totals(summary["overall"], counts(results))
    for domain, group in groups.items():
        validate_totals(summary["per_domain"][domain], counts(group))


def aggregate_reports(reports):
    by_repo = {}
    for report in reports:
        validate_report(report)
        repo = report["repo"]
        require(repo not in by_repo, "duplicate campaign report repository")
        by_repo[repo] = report
    repos = [repo for repo in REPOS if repo in by_repo]
    per_repo = {repo: counts(by_repo[repo]["results"]) for repo in repos}
    results = [result for repo in repos for result in by_repo[repo]["results"]]
    per_domain = {domain: counts([result for result in results if result["domain"] == domain])
                  for domain in DOMAINS}
    # Undetected results have already been validated to carry a non-blank reason.
    covered = [domain for domain, totals in per_domain.items() if totals["detected"] or totals["undetected"]]
    missing_domains = [domain for domain in DOMAINS if domain not in covered]
    missing_repos = [repo for repo in REPOS if repo not in by_repo]
    incomplete_repos = [repo for repo in repos if per_repo[repo]["incomplete"]]
    return {
        "schema_version": SCHEMA_VERSION,
        "repos": repos,
        "overall": counts(results),
        "per_repo": per_repo,
        "per_domain": per_domain,
        "acceptance": {
            "passed": not (missing_domains or missing_repos or incomplete_repos),
            "covered_domains": covered,
            "missing_domains": missing_domains,
            "missing_repos": missing_repos,
            "incomplete_repos": incomplete_repos,
        },
    }


def run_mode(args):
    agent_report = None
    if args.mode != "aggregate":
        fixtures = load_json(args.fixtures, "fixtures")
        require(isinstance(fixtures, dict) and "agent" in fixtures and fixtures.keys() <= {"agent", "sample_reports"},
                "invalid campaign fixture sections")
        agent_report = run_campaign(fixtures["agent"])
        if args.mode == "agent":
            return agent_report, agent_report["summary"]["overall"], any(
                not status["passed"] for status in agent_report["baseline"].values()
            )

    if args.reports:
        reports = [load_json(path, "campaign report") for path in args.reports]
    else:
        reports = fixtures.get("sample_reports")
        require(isinstance(reports, list), "missing fixture sample reports")
    if agent_report is not None:
        reports = [*reports, agent_report]
    aggregate = aggregate_reports(reports)
    output = aggregate if agent_report is None else {"agent": agent_report, "aggregate": aggregate}
    return output, aggregate["overall"], not aggregate["acceptance"]["passed"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("agent", "aggregate", "both"), default="both")
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--reports", type=Path, nargs="+", help="Local reports; in both mode replaces the bundled samples.")
    parser.add_argument("--output", type=Path, help="Write JSON to this path instead of stdout.")
    parser.add_argument("--fail-on-undetected", action="store_true")
    parser.add_argument("--fail-on-incomplete", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "aggregate" and not args.reports:
        parser.error("--mode aggregate requires --reports")
    if args.mode == "agent" and args.reports:
        parser.error("--reports is only valid in aggregate or both mode")
    try:
        report, summary, failed = run_mode(args)
    except ValueError as exc:
        parser.error(str(exc))
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
        except OSError:
            parser.error("could not write campaign report")
    else:
        sys.stdout.write(rendered)

    return int(
        failed
        or (args.fail_on_undetected and summary["undetected"] > 0)
        or (args.fail_on_incomplete and summary["incomplete"] > 0)
    )


if __name__ == "__main__":
    raise SystemExit(main())

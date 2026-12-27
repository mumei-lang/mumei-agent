"""Compare recorded assurance evidence without changing the input reports."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from html import escape
from pathlib import PurePosixPath
from typing import Literal

from agent.audit_findings import _redact_message, _stable_source_key, _violation_tier
from agent.audit_reporting import _underspecified_subject_count
from agent.failure_triage import triage_summary
from agent.report_formatter_core import (
    ReportLang,
    _dict_list,
    _entry_tiers,
    _file_extraction_lane,
    _object_list,
    _payload,
    _resolve_lang,
    _source_payload,
)

_STATES = ("unknown", "unsupported", "unverifiable", "stale", "unchecked", "llm_hypothesis")
_STATE_ALIASES = {
    "blocked": "unchecked",
    "inconclusive": "unknown",
    "unsupported_fragment": "unsupported",
    "unsupported_extraction": "unsupported",
}
_STATUS_FIELDS = (
    "status", "verification_status", "epistemic_status", "evidence_tier",
    "outcome", "outcome_class", "verdict", "category", "failure_type",
)
_FILE_LANES = ("deterministic", "llm_influenced", "failed", "unrecorded")
_LANE_NAMES = dict(zip((False, True, "failed", None), _FILE_LANES))
_REVIEW_FIELDS = (
    "contract_weakening_candidates", "human_review_routed", "weakening_warning", "requires_human_review",
)
_BOUNDARY = {
    "en": (
        "Trusted/empty-body boundary: the default extracted-contract check uses trusted atoms with empty "
        "bodies; it does not verify host bodies. Body ports and native replays provide bounded evidence, "
        "not whole-host-function proof. Unchanged or removed findings do not establish proof."
    ),
    "ja": (
        "trusted/empty-body境界: 既定の抽出契約チェックは空bodyのtrusted atomを使うため、host本体を検証しません。"
        "body-portとnative replayは範囲限定の証拠であり、host関数全体の証明ではありません。"
        "指摘が不変または消失しても、証明は成立しません。"
    ),
}


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _count(value: object) -> int:
    return max(value, 0) if type(value) is int else 0


def _file_name(value: object, root: str) -> str:
    if not value:
        return ""
    path = PurePosixPath(str(value).replace("\\", "/"))
    if root and path.is_relative_to(root):
        return path.relative_to(root).as_posix()
    return path.as_posix()


def _single_file_name(source: str) -> str:
    path = PurePosixPath(source)
    if not path.is_absolute():
        return source
    relative = PurePosixPath(_stable_source_key(source))
    return path.name if relative.is_absolute() else relative.as_posix()


def _state(value: object) -> str | None:
    if isinstance(value, str):
        state = _STATE_ALIASES.get(value, value)
        if state in _STATES:
            return state
    return None


def _row_states(value: object) -> set[str]:
    row = _mapping(value)
    return {
        state for item in (value, *(row.get(key) for key in _STATUS_FIELDS))
        if (state := _state(item)) is not None
    }


def _feedback(holder: dict) -> list[dict]:
    entries: list[dict] = []
    for key in ("diagnostics", "structured_feedback", "atom_feedback"):
        for row in _dict_list(holder.get(key)):
            if row not in entries:
                entries.append(row)
    return entries


def _has_review_steps(holder: dict) -> bool:
    return any(_underspecified_subject_count(step) for step in _dict_list(holder.get("next_steps")))


def _review_counts(holder: dict, feedback: list[dict], *, include_next_steps: bool) -> dict[str, int]:
    summary = _mapping(holder.get("triage_summary"))
    containers = [holder, summary]
    for item in (holder, summary):
        containers.extend(_dict_list(item.get("manual_review_required")))
    triages = _dict_list(holder.get("failure_triage_summary"))
    for item in containers:
        triages.extend(_dict_list(item.get("failure_triage")))
        if item is not holder:
            triages.extend(_dict_list(item.get("failure_triage_summary")))
    unique = []
    for triage in triages:
        if triage not in unique:
            unique.append(triage)
    feedback_triages = [triage for row in feedback for triage in _dict_list(row.get("failure_triage"))]
    derived = triage_summary({
        "structured_feedback": [
            {"failure_triage": item}
            for item in feedback_triages + [item for item in unique if item not in feedback_triages]
        ],
    })
    metrics = [_mapping(item.get("repair_candidate_metrics")) for item in (*containers, derived)]
    review_step = include_next_steps and _has_review_steps(holder)
    flags = (*containers, *feedback, *triages, *feedback_triages, *metrics)
    return {
        "contract_weakening_candidates": max(_count(item.get("contract_weakening_candidates")) for item in metrics),
        "human_review_routed": max(
            *(_count(item.get("human_review_routed")) for item in metrics),
            int(any(item.get("manual_review_required") for item in (*containers, derived))),
            int(review_step),
        ),
        "weakening_warning": int(any(item.get("weakening_warning") is True for item in flags)),
        "requires_human_review": int(review_step or any(item.get("requires_human_review") is True for item in flags)),
    }


def _snapshot(payload: dict) -> dict:
    audit = _source_payload(payload)
    roots = (audit, payload) if audit else (payload,)
    root = str(audit.get("source_dir") or payload.get("source_dir") or "").replace("\\", "/")
    source_path = _file_name(audit.get("source_file") or payload.get("source_file"), root)
    file_contexts = [
        (
            _file_name(row.get("source_file") or row.get("file") or row.get("path"), root) or f"file_{index}",
            row,
        )
        for holder in roots
        for index, row in enumerate(_dict_list(holder.get("file_results")))
    ]
    directory = bool(root or file_contexts)
    source = source_path if directory else _single_file_name(source_path)

    def location_name(value: object) -> str:
        location = _file_name(value, root)
        return source if location == source_path else location

    contexts = [(source, holder) for holder in roots] + file_contexts
    file_lanes: dict[str, set[str]] = defaultdict(set)
    for file, row in file_contexts:
        file_lanes[file].add(_LANE_NAMES[_file_extraction_lane(row)])
    lanes = {file: "failed" if "failed" in values else _overall_lane(values) for file, values in file_lanes.items()}
    direct_lanes = {_LANE_NAMES[_file_extraction_lane(holder)] for holder in roots}
    if "failed" in direct_lanes:
        direct_lanes = {"failed"}
    if not file_contexts and source:
        lanes[source] = _overall_lane(direct_lanes)
    lane = _overall_lane(set(lanes.values()) if file_contexts else direct_lanes)

    findings: dict[str, list[dict]] = defaultdict(list)
    port_replay_verdicts: dict[tuple[str, str], set] = defaultdict(set)
    for file, holder in contexts:
        for row in _dict_list(holder.get("findings")):
            location = location_name(row.get("source_file")) or file
            findings[location].append(row)
        for replay in _dict_list(holder.get("native_replays")):
            if replay.get("source") == "body_port" and isinstance(replay.get("function"), str):
                location = location_name(replay.get("source_file") or replay.get("file")) or file
                port_replay_verdicts[location, replay["function"]].add(replay.get("verdict"))
    seen: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    reported: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    refutations: set[tuple[str, str, str, str]] = set()
    unconfirmed: set[tuple[str, str, str, str]] = set()
    restricted: set[tuple[str, str, str, str]] = set()
    projections: set[tuple[str, str, str]] = set()
    reviews: dict[str, Counter] = defaultdict(Counter)
    file_review_steps = any(_has_review_steps(row) for _, row in file_contexts)

    def observe(channel: str, value: object, identity: tuple) -> None:
        for state in _row_states(value):
            seen[channel][state].add(identity)

    def record(channel: str, file: str, subject: str, *, case: str = "", limited: bool = False) -> None:
        target = unconfirmed if limited else refutations
        target.add((channel, file, subject, case))

    for file, holder in contexts:
        local_lane = lanes.get(file, lane)
        feedback = _feedback(holder)
        reviews[file] |= Counter(_review_counts(
            holder, feedback, include_next_steps=bool(file) or not file_review_steps,
        ))
        for field in ("status", "verification_status", "epistemic_status", "failure_type"):
            observe(field, holder.get(field), (file,))
        if holder.get("verification_status") == "refuted":
            projections.add(("verification_status", file, "refuted"))

        for name, value in _mapping(holder.get("function_verification")).items():
            nested = isinstance(value, dict) and (
                (directory and not file) or not _row_states(value) and value.get("status") != "refuted"
            )
            entries = value.items() if nested else [(str(name), value)]
            location = location_name(name) if nested else file
            for function, status in entries:
                observe("function_verification", status, (location, function))
                if status == "refuted" or _mapping(status).get("status") == "refuted":
                    projections.add(("function_verification", location, str(function)))

        for channel in ("verification_violations", "body_ports", "native_replays"):
            for item in _object_list(holder.get(channel)):
                row = _mapping(item)
                location = location_name(row.get("source_file") or row.get("file")) or file
                message = row.get("message") or (item if isinstance(item, str) else "")
                if directory and not location and isinstance(message, str):
                    prefix, _, rest = message.partition(": ")
                    if prefix in lanes or prefix in findings:
                        location, message = prefix, rest
                subject = _redact_message(
                    str(row.get("function") or row.get("atom") or row.get("function_name") or message), [location],
                )
                case = json.dumps(row["input"], sort_keys=True) if channel == "native_replays" and "input" in row else ""
                identity = (location, subject, case)
                status_value = message if isinstance(item, str) else row
                observe(channel, status_value, identity)
                row_lane = lanes.get(location, local_lane)
                uncertain = bool(_row_states(status_value))
                if uncertain:
                    restricted.add((channel, *identity))
                if channel == "verification_violations" and (message or subject):
                    candidates = findings[location] if location else [
                        finding for rows in findings.values() for finding in rows
                    ]
                    tiers = set(_entry_tiers(message, candidates))
                    if isinstance(row.get("evidence_tier"), str):
                        tiers.add(row["evidence_tier"])
                    classified = bool(tiers)
                    if not tiers and not uncertain:
                        tiers.add(_violation_tier(str(message), row_lane in {"llm_influenced", "mixed"}))
                    for tier in tiers:
                        observe("findings", tier, (location, message))
                    non_refutation = row.get("status") or row.get("verification_status") or row.get("outcome")
                    if non_refutation == "refuted" or (non_refutation is None and not uncertain):
                        record(channel, location, subject, limited=(
                            uncertain or tiers != {"verified_defect_evidence"} or
                            (row_lane == "failed" and not classified)
                        ))
                elif channel == "body_ports" and row.get("outcome") == "refuted":
                    if (
                        row.get("native_replay") == "not_reproduced"
                        or port_replay_verdicts.get((location, row.get("function"))) == {"meets"}
                    ):
                        continue
                    limited = uncertain or row_lane in {"llm_influenced", "mixed", "failed"}
                    if row_lane == "llm_influenced":
                        observe(channel, "llm_hypothesis", identity)
                    record(channel, location, subject, limited=limited)
                elif channel == "native_replays" and row.get("verdict") == "violates":
                    record(channel, location, subject, case=case, limited=uncertain)

        for row in _dict_list(holder.get("findings")):
            location = location_name(row.get("source_file")) or file
            observe("findings", row, (location, row.get("message") or row.get("fingerprint")))
        for row in feedback + [item for item in _object_list(holder.get("diagnostics")) if isinstance(item, str)]:
            identity = (file, json.dumps(row, sort_keys=True))
            observe("feedback", row, identity)
            for triage in _dict_list(_mapping(row).get("failure_triage")):
                observe("feedback", triage, identity)

        triage_summary_fields = _mapping(holder.get("triage_summary"))
        for triage in (
            _dict_list(holder.get("failure_triage")) + _dict_list(holder.get("failure_triage_summary"))
            + _dict_list(triage_summary_fields.get("failure_triage_summary"))
        ):
            observe("failure_triage", triage, (file, json.dumps(triage, sort_keys=True)))
        unverifiable = _mapping(holder.get("triage")).get("unverifiable")
        entries = [item for group in unverifiable.values() for item in _object_list(group)] if isinstance(
            unverifiable, dict
        ) else _object_list(unverifiable)
        for item in entries:
            observe("triage.unverifiable", "unverifiable", (location_name(item) or file,))
        summary = _mapping(holder.get("finding_summary"))
        for channel, counts in (
            ("findings", _mapping(summary.get("by_tier"))),
            ("findings", summary),
            ("status_counts", _mapping(holder.get("status_counts"))),
            ("triage.unverifiable", {"unverifiable": max(
                _count(unverifiable), _count(summary.get("not_established_files"))
            )}),
        ):
            for key, count in counts.items():
                if state := _state(key):
                    values = reported[channel][state]
                    values[file] = max(values[file], _count(count))

    def reported_count(channel: str, state: str) -> int:
        counts = reported[channel][state]
        return max(counts[""], sum(count for file, count in counts.items() if file))

    unconfirmed.update(refutations & restricted)
    refutations.difference_update(unconfirmed)
    evidence = set(refutations)
    limited_evidence = set(unconfirmed)
    for channel, file, subject in projections:
        row_lane = lanes.get(file, lane)
        scoped = {(kind, name) for kind, location, name, _ in evidence if not file or file == location}
        if channel == "function_verification":
            supported = any(name == subject for _, name in scoped)
            conflict = any((file, subject) in seen[channel][state] for state in _STATES)
        else:
            supported = bool(scoped)
            conflict = any(
                (file,) in seen[key][state]
                for key in ("status", "epistemic_status", "failure_type", channel)
                for state in _STATES
            )
        limited_signals = any(not file or file == location for _, location, _, _ in limited_evidence)
        limited_findings = any(
            any(not file or file == identity[0] for key in ("findings", "verification_violations")
                for identity in seen[key][state])
            or (reported["findings"][state][file] if file else reported_count("findings", state))
            for state in _STATES
        )
        limited = conflict or (not supported and (
            row_lane in {"llm_influenced", "mixed", "failed"} or limited_signals or limited_findings
        ))
        record(channel, file, _redact_message(subject, [file]), limited=limited)

    channels = sorted(seen.keys() | reported.keys())
    states = {
        state: {channel: count for channel in channels if (count := max(
            len(seen[channel][state]), reported_count(channel, state)
        ))}
        for state in _STATES
    }
    return {
        "refutations": refutations,
        "unconfirmed_refutations": unconfirmed,
        "states": states,
        "lane": lane,
        "files": lanes,
        "reviews": reviews,
    }


def _overall_lane(lanes: set[str]) -> str:
    if "mixed" in lanes or {"deterministic", "llm_influenced"} <= lanes:
        return "mixed"
    for lane in ("llm_influenced", "deterministic"):
        if lane in lanes:
            return lane
    return "failed" if "failed" in lanes else "unrecorded"


def _delta(baseline: int, head: int) -> dict[str, int]:
    return {"baseline": baseline, "head": head, "delta": head - baseline}


def _refutation_diff(baseline: set[tuple], head: set[tuple]) -> dict:
    return {
        label: [
            {"source": source, "file": file or None, "subject": subject, **({"input": json.loads(case)} if case else {})}
            for source, file, subject, case in sorted(rows)
        ]
        for label, rows in (
            ("introduced", head - baseline), ("resolved", baseline - head), ("persisting", head & baseline)
        )
    }


def diff_assurance_reports(baseline: object, head: object) -> dict[str, object]:
    """Return a JSON-ready comparison of two report dicts or dataclass instances.

    State totals count recorded observations across evidence sources, not unique
    functions or defects. Refutations are compared within their recorded source.
    """
    before, after = _snapshot(_payload(baseline)), _snapshot(_payload(head))
    files_before, files_after = before["files"], after["files"]
    counts_before, counts_after = Counter(files_before.values()), Counter(files_after.values())
    reviews_before, reviews_after = before["reviews"], after["reviews"]
    flags = {}
    for flag in _REVIEW_FIELDS:
        rows = [(reviews_before.get(file, {}).get(flag, 0), reviews_after.get(file, {}).get(flag, 0))
                for file in sorted(reviews_before.keys() | reviews_after.keys())]
        flags[flag] = {
            **_delta(sum(old for old, _ in rows), sum(new for _, new in rows)),
            "introduced": sum(max(new - old, 0) for old, new in rows),
            "resolved": sum(max(old - new, 0) for old, new in rows),
            "persisting": sum(min(old, new) for old, new in rows),
        }
    return {
        "schema": "mumei-agent.assurance-diff/v1",
        "scope_boundary": {"whole_host_function_proof": False, "statement": dict(_BOUNDARY)},
        "refutations": _refutation_diff(before["refutations"], after["refutations"]),
        "unconfirmed_refutations": _refutation_diff(before["unconfirmed_refutations"], after["unconfirmed_refutations"]),
        "status_counts": {
            state: {
                **_delta(sum(before["states"][state].values()), sum(after["states"][state].values())),
                "by_source": {
                    channel: _delta(before["states"][state].get(channel, 0), after["states"][state].get(channel, 0))
                    for channel in sorted(before["states"][state].keys() | after["states"][state].keys())
                },
            }
            for state in _STATES
        },
        "extraction": {
            "baseline": before["lane"],
            "head": after["lane"],
            "file_counts": {lane: _delta(counts_before[lane], counts_after[lane]) for lane in (*_FILE_LANES, "mixed")},
            "file_changes": [
                {"file": file, "baseline": files_before.get(file), "head": files_after.get(file)}
                for file in sorted(files_before.keys() | files_after.keys())
                if files_before.get(file) != files_after.get(file)
            ],
        },
        "review_flags": flags,
    }


def _md(value: object) -> str:
    text = escape(str(value)).replace("\n", " ").replace("\r", " ")
    return "".join("\\" + char if char in "\\`*_[]!|" else char for char in text)


def format_assurance_diff_markdown(diff: dict, lang: Literal["en", "ja"] = "en") -> str:
    """Render the recorded diff without upgrading inconclusive evidence."""
    ja = lang == "ja"
    boundary = diff["scope_boundary"]["statement"][lang]
    lines = [
        "## PR保証差分" if ja else "## PR assurance diff",
        "", boundary, "",
        "### 反証の記録" if ja else "### Recorded refutations",
    ]
    labels = {"introduced": "新規", "resolved": "解消", "persisting": "継続"}
    for section in ("refutations", "unconfirmed_refutations"):
        if section == "unconfirmed_refutations":
            lines += ["", "### 未確認の反証シグナル（欠陥証拠ではない）" if ja
                      else "### Unconfirmed refutation signals (not defect evidence)"]
        for change, rows in diff[section].items():
            lines.append(f"- {labels[change] if ja else change}: **{len(rows)}**")
            if change != "persisting":
                for row in rows:
                    file = f"{_md(row['file'])}: " if row["file"] else ""
                    case = f" ({_md(row['input'])})" if "input" in row else ""
                    lines.append(f"  - {file}{_md(row['subject'])}{case} (`{row['source']}`)")

    lines += ["", "### 未確立の証拠（記録件数）" if ja else "### Not-established evidence (recorded observations)"]
    for state, counts in diff["status_counts"].items():
        lines.append(f"- `{state}`: {counts['baseline']} → {counts['head']} ({counts['delta']:+d})")
        if not counts["delta"]:
            for source, source_counts in counts["by_source"].items():
                if source_counts["delta"]:
                    lines.append(
                        f"  - `{source}`: {source_counts['baseline']} → {source_counts['head']} "
                        f"({source_counts['delta']:+d})"
                    )
    lines.append(
        "`llm_hypothesis` は未検証の仮説で、報告のみです。"
        if ja else "`llm_hypothesis` is an unverified hypothesis, for reporting only."
    )
    extraction = diff["extraction"]
    lines += [
        "", "### 抽出レーン" if ja else "### Extraction lanes",
        f"- `{extraction['baseline']}` → `{extraction['head']}`",
    ]
    for lane, counts in extraction["file_counts"].items():
        lines.append(f"- `{lane}`: {counts['baseline']} → {counts['head']} ({counts['delta']:+d})")
    for row in extraction["file_changes"]:
        lines.append(f"  - {_md(row['file'])}: `{row['baseline'] or '—'}` → `{row['head'] or '—'}`")

    lines += ["", "### 契約弱体化と人手レビュー" if ja else "### Contract weakening and human review"]
    changes = ("introduced", "resolved", "persisting")
    for flag, counts in diff["review_flags"].items():
        details = ", ".join(f"{labels[key] if ja else key}: {counts[key]}" for key in changes)
        lines.append(f"- `{flag}`: {counts['baseline']} → {counts['head']} ({details})")
    return "\n".join(lines)


def format_assurance_diff(
    baseline: object, head: object, fmt: Literal["markdown", "json"] = "markdown", lang: ReportLang = "auto",
) -> str:
    """Format the assurance diff as Markdown or JSON."""
    if fmt not in {"markdown", "json"}:
        raise ValueError("fmt must be 'markdown' or 'json'")
    before, after = _payload(baseline), _payload(head)
    diff = diff_assurance_reports(before, after)
    if fmt == "json":
        return json.dumps(diff, ensure_ascii=False, indent=2)
    return format_assurance_diff_markdown(diff, _resolve_lang({"baseline": before, "head": after}, lang))

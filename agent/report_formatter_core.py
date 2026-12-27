"""Report formatting core helpers."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, is_dataclass
import json
import re
from typing import Literal

ReportFormat = Literal["human", "json", "markdown"]
ReportLang = Literal["auto", "en", "ja"]

_JA_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")


def _format_markdown(payload: dict[str, object], lang: Literal["en", "ja"]) -> str:
    title = _title(payload, lang)
    labels = _labels(lang)
    lines = [f"## {title}", ""]
    lines.extend(_status_lines(payload, lang))
    role_lines = _scan_and_fix_role_lines(payload, lang)
    if role_lines:
        lines.append("")
        lines.extend(role_lines)
    scope_lines = _audit_scope_lines(payload, lang)
    if scope_lines:
        lines.append("")
        lines.extend(scope_lines)
    lines.append("")
    lines.append(f"### {labels['next_steps']} (V1-E-1)")
    lines.extend(_next_step_lines(payload, lang))
    lines.append("")
    lines.append(f"### {labels['human_review_entrypoints']}")
    lines.extend(_human_review_entrypoint_lines(payload, lang))
    lane_lines = _evidence_lane_lines(payload, lang)
    if lane_lines:
        lines.append("")
        lines.append(f"### {labels['evidence_lanes']}")
        lines.extend(lane_lines)
    findings = _finding_lines(payload, lang)
    lines.append("")
    lines.append(f"### {labels['findings']}")
    lines.extend(findings)
    fixes = _copy_paste_fix_lines(payload, lang)
    if fixes:
        lines.append("")
        lines.append(f"### {labels['copy_paste_fixes']}")
        lines.extend(fixes)
    warnings = _warning_lines(payload, lang)
    if warnings:
        lines.append("")
        lines.append(f"### {labels['warnings']}")
        lines.extend(warnings)
    return "\n".join(lines).rstrip()


def _payload(result: object) -> dict[str, object]:
    if is_dataclass(result) and not isinstance(result, type):
        value = asdict(result)
        return {str(key): item for key, item in value.items()}
    if isinstance(result, dict):
        return {str(key): item for key, item in result.items()}
    raise TypeError("result must be a dataclass or dict")


def _queue_payload(queue: object) -> dict[str, object]:
    if isinstance(queue, dict):
        return {str(key): value for key, value in queue.items()}
    payload = _payload(queue)
    data = payload.get("data")
    if isinstance(data, dict):
        return {str(key): item for key, item in data.items()}
    return payload


def _resolve_lang(payload: dict[str, object], lang: ReportLang) -> Literal["en", "ja"]:
    if lang in {"en", "ja"}:
        return lang
    return "ja" if _contains_japanese(payload) else "en"


def _contains_japanese(value: object) -> bool:
    if isinstance(value, str):
        return bool(_JA_RE.search(value))
    if isinstance(value, dict):
        return any(_contains_japanese(item) for item in value.values())
    if isinstance(value, list | tuple | set):
        return any(_contains_japanese(item) for item in value)
    return False


def _labels(lang: Literal["en", "ja"]) -> dict[str, str]:
    if lang == "ja":
        return {
            "status": "ステータス",
            "passed": "合格",
            "needs_review": "要レビュー",
            "code": "コード",
            "spec": "仕様",
            "language": "言語",
            "next_steps": "次の手順",
            "human_review_entrypoints": "人手レビュー入口",
            "findings": "検出事項",
            "copy_paste_fixes": "コピペ可能な修正提案",
            "warnings": "警告",
            "evidence_lanes": "証拠レーン分離",
            "summary": "概要",
            "contradiction": "矛盾",
            "counterexample": "反例",
            "drift": "ドリフト",
            "evidence": "根拠",
            "fix": "修正提案",
        }
    return {
        "status": "Status",
        "passed": "Passed",
        "needs_review": "Needs review",
        "code": "Code",
        "spec": "Spec",
        "language": "Language",
        "next_steps": "next_steps",
        "human_review_entrypoints": "Human review entrypoints",
        "findings": "Findings",
        "copy_paste_fixes": "Copy-pasteable fix suggestions",
        "warnings": "Warnings",
        "evidence_lanes": "Evidence lane separation",
        "summary": "Summary",
        "contradiction": "Contradiction",
        "counterexample": "Counterexample",
        "drift": "Drift",
        "evidence": "Evidence",
        "fix": "Fix suggestion",
    }


def _title(payload: dict[str, object], lang: Literal["en", "ja"]) -> str:
    kind = _kind(payload)
    titles = {
        "ja": {
            "scan_and_fix": "scan_and_fix レポート",
            "audit_directory": "No-.mm ディレクトリ監査レポート",
            "audit": "No-.mm 監査レポート",
            "conformance": "Conformance 検証レポート",
            "traceability": "双方向トレーサビリティレポート",
            "nl": "自然言語仕様検証レポート",
            "drift": "コード→仕様ドリフトレポート",
            "alignment": "仕様→コード適合レポート",
            "generic": "Mumei レポート",
        },
        "en": {
            "scan_and_fix": "scan_and_fix Report",
            "audit_directory": "No-.mm Directory Audit Report",
            "audit": "No-.mm Audit Report",
            "conformance": "Conformance Verification Report",
            "traceability": "Bidirectional Traceability Report",
            "nl": "Natural-Language Spec Validation Report",
            "drift": "Code-to-Spec Drift Report",
            "alignment": "Spec-to-Code Alignment Report",
            "generic": "Mumei Report",
        },
    }
    return titles[lang][kind]


def _kind(payload: dict[str, object]) -> str:
    if "audit" in payload and "contract_terms" in payload:
        return "scan_and_fix"
    if "file_results" in payload and "source_dir" in payload:
        return "audit_directory"
    if "source_file" in payload and "verification_violations" in payload:
        return "audit"
    if "conformance" in payload and "drift" in payload and "drift_score" in payload:
        return "traceability"
    if "unimplemented_conditions" in payload and "hidden_specifications" in payload:
        return "conformance"
    if "inferred_atoms" in payload and "contradictions" in payload:
        return "nl"
    if "drift_issues" in payload:
        return "drift"
    if "missing_constraints" in payload or "divergences" in payload:
        return "alignment"
    return "generic"


def _has_audit_payload(payload: dict[str, object]) -> bool:
    return bool(
        _source_payload(payload)
        or payload.get("source_file")
        or payload.get("source_dir")
        or payload.get("verification_status")
    )


def _audit_file_result_items(payload: dict[str, object]) -> list[tuple[str, dict[str, object]]]:
    merged: dict[str, dict[str, object]] = {}
    for holder_index, holder in enumerate((payload, _source_payload(payload))):
        for index, file_result in enumerate(_dict_list(holder.get("file_results"))):
            label = str(
                file_result.get("source_file")
                or file_result.get("file")
                or file_result.get("path")
                or f"file_{holder_index}_{index}"
            )
            existing = merged.get(label)
            if existing is None or (
                not isinstance(existing.get("spec_extraction_llm"), bool)
                and isinstance(file_result.get("spec_extraction_llm"), bool)
            ):
                merged[label] = file_result
    return list(merged.items())


def _audit_nested_list(payload: dict[str, object], key: str) -> list[dict[str, object]]:
    entries: list[tuple[object, dict[str, object]]] = []
    for holder in (payload, _source_payload(payload)):
        for row in _dict_list(holder.get(key)):
            entries.append((None, row))
    for label, file_result in _audit_file_result_items(payload):
        for row in _dict_list(file_result.get(key)):
            entries.append((label, row))

    deduped: list[dict[str, object]] = []
    seen: set[tuple[object, str]] = set()
    for file_label, row in entries:
        embedded_label = row.get("file") or row.get("source_file")
        context = embedded_label if embedded_label is not None else file_label
        marker = (context, json.dumps(row, sort_keys=True, default=str))
        if marker in seen:
            continue
        seen.add(marker)
        deduped.append(row)
    return deduped


def _file_extraction_lane(file_result: dict[str, object]) -> bool | Literal["failed"] | None:
    if file_result.get("spec_extracted") is False or file_result.get("extraction_status") == "failed":
        return "failed"
    value = file_result.get("spec_extraction_llm")
    return value if isinstance(value, bool) else None


def _audit_extraction_lane(payload: dict[str, object]) -> tuple[bool | str | None, str]:
    file_items = _audit_file_result_items(payload)
    if file_items:
        counts = Counter(_file_extraction_lane(file_result) for _, file_result in file_items)
        llm = counts[True]
        deterministic = counts[False]
        failed = counts["failed"]
        missing = counts[None]
        if llm and deterministic:
            key: bool | str | None = "mixed"
        elif llm:
            key = True
        elif deterministic:
            key = False
        elif failed and not missing:
            key = "failed"
        else:
            key = None
        detail = ""
        if len(file_items) > 1 or missing:
            detail = f"LLM-influenced={llm}, deterministic={deterministic}, unrecorded={missing}"
            if failed:
                detail += f", failed={failed}"
        return key, detail

    direct_values: set[bool] = set()
    for holder in (payload, _source_payload(payload)):
        value = _file_extraction_lane(holder)
        if value == "failed":
            return "failed", ""
        if isinstance(value, bool):
            direct_values.add(value)
    if not direct_values:
        return None, ""
    if len(direct_values) > 1:
        return "mixed", "LLM-influenced=1, deterministic=1, unrecorded=0"
    return next(iter(direct_values)), ""


def _field_effectiveness_counts(field_report: dict[str, object]) -> str:
    summary = field_report.get("summary")
    classification = summary.get("classification") if isinstance(summary, dict) else None
    if isinstance(classification, dict):
        return ", ".join(
            f"{name}={count}"
            for name, count in sorted(classification.items())
            if type(count) is int and count
        ) or "no classified rows"
    rows = field_report.get("rows")
    return _count_strings(
        [str(row.get("classification", "unknown")) for row in _dict_list(rows)],
        ["discriminating", "vacuous_or_weak", "overstrict", "non_discriminating", "unsupported", "inconclusive"],
    )


def _is_standalone_field_effectiveness(payload: dict[str, object]) -> bool:
    return _field_effectiveness_report(payload) is not None and not _has_audit_payload(payload)


def _audit_function_verification(payload: dict[str, object]) -> dict[str, str]:
    for holder in (payload, _source_payload(payload)):
        value = holder.get("function_verification")
        if isinstance(value, dict):
            flat = {
                str(name): str(status)
                for name, status in value.items()
                if isinstance(status, str)
            }
            if flat:
                return flat
            nested: dict[str, str] = {}
            for label, mapping in value.items():
                if not isinstance(mapping, dict):
                    continue
                for name, status in mapping.items():
                    if isinstance(status, str):
                        nested[f"{label}:{name}"] = status
            if nested:
                return nested
    merged: dict[str, str] = {}
    for label, file_result in _audit_file_result_items(payload):
        value = file_result.get("function_verification")
        if isinstance(value, dict):
            for name, status in value.items():
                if isinstance(status, str):
                    merged[f"{label}:{name}"] = status
    return merged


def _field_effectiveness_report(payload: dict[str, object]) -> dict[str, object] | None:
    nested = payload.get("field_effectiveness")
    if isinstance(nested, dict) and nested.get("schema") == "mumei-agent.field-effectiveness/v1":
        return nested
    if payload.get("schema") == "mumei-agent.field-effectiveness/v1":
        return payload
    nested_audit = _source_payload(payload).get("field_effectiveness")
    if isinstance(nested_audit, dict) and nested_audit.get("schema") == "mumei-agent.field-effectiveness/v1":
        return nested_audit
    return None


def _count_strings(values: list[str], preferred: list[str]) -> str:
    counts = Counter(values)
    parts = [f"{name}={counts[name]}" for name in preferred if counts.get(name)]
    parts.extend(
        f"{name}={count}"
        for name, count in sorted(counts.items())
        if name not in preferred
    )
    return ", ".join(parts) if parts else "none"


def _audit_scope_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    kind = _kind(payload)
    field_report = _field_effectiveness_report(payload)
    if kind not in {"audit", "audit_directory", "scan_and_fix"} and field_report is None:
        return []
    has_audit_payload = _has_audit_payload(payload)
    if kind == "scan_and_fix" and not has_audit_payload and field_report is None:
        return []

    if lang == "ja":
        heading = "### 監査証拠の範囲"
        verdict_scopes = {
            "verified": "記録された監査レーンで欠陥証拠は確立しませんでした。host関数全体の検証ではありません",
            "refuted": "欠陥証拠はこのレポートに示すレーンとevidence tierの範囲に限定されます",
            "no_runtime_atoms": "検証対象のruntime atomがなかったため、検出なしは証明ではありません",
            "unverifiable": "証拠が不完全または未対応です。証明でも反例証拠でもありません",
        }
        extraction_labels = {
            True: "LLM-influenced（model fidelityは未検証）",
            False: "deterministic（決定論的抽出レーン）",
            "failed": "抽出失敗",
            None: "未記録",
        }
        mixed_extraction_label = "mixed（LLM-influenced/deterministic混在）"
        function_projection_label = "関数ごとの統合監査プロジェクション"
        function_projection_note = "最終監査ステータスであり、host本体の証明ではありません"
        field_heading = "### field effectivenessの証拠範囲"
        trusted_boundary = (
            "trusted/empty-body境界: 既定の抽出契約チェックは空bodyのtrusted atomを使うため、"
            "そのレーンではhost本体を検証しません"
        )
        host_boundary = (
            "host/projection対応: 意味同値は未検証です。body-port/native replayは範囲限定の証拠であり、"
            "全体の同値証明ではありません"
        )
        no_body_port = "optional body-port evidence: 記録なし"
        unverifiable_note = "欠陥証拠ではなく未確立の原因です"
        field_note = "frozen paired projection上の測定であり、host言語意味論の証明ではありません"
    else:
        heading = "### Audit evidence scope"
        verdict_scopes = {
            "verified": "no defect evidence was established under the recorded audit lanes; this is not whole-host-function verification",
            "refuted": "defect evidence is limited to the lanes and evidence tiers shown in this report",
            "no_runtime_atoms": "no runtime atoms were available to verify; absence of findings is not proof",
            "unverifiable": "evidence is incomplete or unsupported; this is neither proof nor counterexample evidence",
        }
        extraction_labels = {
            True: "LLM-influenced (model fidelity unverified)",
            False: "deterministic extraction lane",
            "failed": "extraction failed",
            None: "unrecorded",
        }
        mixed_extraction_label = "mixed LLM-influenced/deterministic lanes"
        function_projection_label = "per-function combined audit projection"
        function_projection_note = "final audit status, not host-body proof"
        field_heading = "### Field effectiveness evidence scope"
        trusted_boundary = (
            "trusted/empty-body boundary: the default extracted-contract check uses trusted atoms with empty bodies, "
            "so that lane does not verify host bodies"
        )
        host_boundary = (
            "host/projection correspondence: semantic equivalence remains unchecked; body-port/native-replay rows are "
            "bounded evidence, never whole-body equivalence proof"
        )
        no_body_port = "optional body-port evidence: none recorded"
        unverifiable_note = "causes of not-established evidence, not defect evidence"
        field_note = "a measurement on frozen paired projections, not proof of host-language semantics"

    if _is_standalone_field_effectiveness(payload):
        counts = _field_effectiveness_counts(field_report) if field_report is not None else "none"
        return [field_heading, f"- field effectiveness: `{counts}` — {field_note}"]

    status = payload.get("verification_status")
    if status is None:
        status = _source_payload(payload).get("verification_status")
    status = str(status or "unverifiable")
    lines = [
        heading,
        f"- audit verdict scope (`{status}`): {verdict_scopes.get(status, verdict_scopes['unverifiable'])}",
    ]

    extraction_key, extraction_detail = _audit_extraction_lane(payload)
    extraction_label = (
        mixed_extraction_label if extraction_key == "mixed" else extraction_labels[extraction_key]
    )
    extraction_line = f"- extraction lane: `{extraction_label}`"
    if extraction_detail:
        extraction_line += f" ({extraction_detail})"
    lines.append(extraction_line)

    triage = payload.get("triage")
    if not isinstance(triage, dict):
        triage = _source_payload(payload).get("triage")
    unverifiable = triage.get("unverifiable") if isinstance(triage, dict) else None
    if isinstance(unverifiable, dict):
        cause_counts = [
            f"{cause}={len(files)}"
            for cause, files in sorted(unverifiable.items())
            if isinstance(files, list) and files
        ]
        if cause_counts:
            lines.append(
                f"- unverifiable causes: `{', '.join(cause_counts)}` ({unverifiable_note})"
            )
    finding_summary = payload.get("finding_summary")
    if not isinstance(finding_summary, dict):
        finding_summary = _source_payload(payload).get("finding_summary")
    not_established = (
        finding_summary.get("not_established_files") if isinstance(finding_summary, dict) else None
    )
    if type(not_established) is int and not_established:
        lines.append(f"- not-established files: `{not_established}` ({unverifiable_note})")
    lines.append(f"- {trusted_boundary}")

    function_statuses = _audit_function_verification(payload)
    if function_statuses:
        counts = _count_strings(
            list(function_statuses.values()),
            ["verified", "refuted", "unverifiable", "blocked"],
        )
        lines.append(f"- {function_projection_label}: `{counts}` ({function_projection_note})")

    body_ports = _audit_nested_list(payload, "body_ports")
    if body_ports:
        outcomes = _count_strings(
            [str(port.get("outcome", "unknown")) for port in body_ports],
            ["proven", "refuted", "inconclusive", "not_ported"],
        )
        lines.append(
            f"- optional body-port evidence: `{outcomes}` "
            "(ported-translation evidence, not direct host proof)"
        )
    else:
        lines.append(f"- {no_body_port}")

    native_replays = _audit_nested_list(payload, "native_replays")
    if native_replays:
        verdicts = _count_strings(
            [str(replay.get("verdict", "unknown")) for replay in native_replays],
            ["violates", "meets", "outside_requires", "raised", "inconclusive", "unsupported", "unexpressible"],
        )
        lines.append(f"- native replay evidence: `{verdicts}` (bounded input executions)")
    lines.append(f"- {host_boundary}")

    trusted_atoms = _audit_nested_list(payload, "trusted_atoms")
    if trusted_atoms:
        lines.append(
            f"- trusted atom declarations: `{len(trusted_atoms)}` explicit proof-hole boundary/boundaries"
        )

    if field_report is not None:
        counts = _field_effectiveness_counts(field_report)
        lines.append(f"- field effectiveness: `{counts}` — {field_note}")
    return lines


def _status_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    labels = _labels(lang)
    success = _payload_success(payload)
    status = labels["passed"] if success else labels["needs_review"]
    if (
        success
        and _kind(payload) in {"audit", "audit_directory", "scan_and_fix"}
        and _has_audit_payload(payload)
    ):
        qualifier = "記録された監査範囲内" if lang == "ja" else "within recorded audit scope"
        lines = [f"- {labels['status']}: **{labels['passed']}** ({qualifier})"]
    else:
        lines = [f"- {labels['status']}: **{status}**"]
    source_payload = _source_payload(payload)
    for label_key, keys in (
        ("code", ("code_path", "source_file")),
        ("spec", ("spec_path",)),
        ("language", ("language",)),
    ):
        for key in keys:
            value = payload.get(key) or source_payload.get(key)
            if value:
                lines.append(f"- {labels[label_key]}: `{value}`")
                break
    source_dir = payload.get("source_dir") or source_payload.get("source_dir")
    if source_dir:
        lines.append(f"- Source: `{source_dir}`")
    if "contradiction_type" in payload and payload.get("contradiction_type"):
        lines.append(f"- contradiction_type: `{payload['contradiction_type']}`")
    if "verification_status" in payload or "verification_status" in source_payload:
        verification_status = payload.get("verification_status")
        if verification_status is None:
            verification_status = source_payload.get("verification_status")
        lines.append(f"- verification_status: `{verification_status or 'unverifiable'}`")
    # scan_and_fix nests the audit result under "audit".
    finding_counts = payload.get("finding_counts") or source_payload.get("finding_counts")
    if isinstance(finding_counts, dict) and finding_counts:
        counts = ", ".join(f"{key}={value}" for key, value in finding_counts.items())
        lines.append(f"- finding_counts: `{counts}`")
    lines.extend(_evidence_tier_status_lines(payload, lang))
    for holder in (payload, source_payload):
        if "files_with_spec_diagnostics" in holder:
            lines.append(
                f"- files_with_spec_diagnostics: `{holder['files_with_spec_diagnostics']}`"
            )
            break
    summary = payload.get("summary")
    if summary and not _is_standalone_field_effectiveness(payload):
        lines.append(f"- Summary: {_inline_value(summary)}")
    return lines


def _scan_and_fix_role_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    if _kind(payload) != "scan_and_fix":
        return []
    if lang == "ja":
        heading = "### scan_and_fix の役割分担"
        labels = {
            "audit": "既存コード監査と no-.mm migration/heal の入口",
            "spec_alignment": "spec→code の差分検出",
            "conformance_verification": "traceability と `next_steps` 起点の human review",
            "emits": "emits",
        }
    else:
        heading = "### scan_and_fix role split"
        labels = {
            "audit": "existing-code audit and no-.mm migration/heal entrypoint",
            "spec_alignment": "spec-to-code gap detection",
            "conformance_verification": "traceability plus `next_steps`-first human review",
            "emits": "emits",
        }
    audit_terms = (
        "`spec_health_issues`, `verification_violations`, `cross_validation_gaps`, "
        "`next_steps`, `migration_hints`, `healed_files`, `heal_errors`, "
        "`trusted_atoms`"
    )
    lines = [heading]
    audit_status = _component_status(payload.get("audit"), lang)
    alignment_status = _component_status(payload.get("spec_alignment"), lang)
    conformance_status = _component_status(payload.get("conformance_verification"), lang)
    lines.append(
        f"- `audit`: {audit_status} — {labels['audit']}; "
        f"{labels['emits']} {audit_terms}."
    )
    lines.append(
        f"- `spec_alignment`: {alignment_status} — {labels['spec_alignment']}."
    )
    lines.append(
        f"- `conformance_verification`: {conformance_status} — "
        f"{labels['conformance_verification']}."
    )
    return lines


def _component_status(value: object, lang: Literal["en", "ja"]) -> str:
    if not isinstance(value, dict):
        return "未実行" if lang == "ja" else "not requested"
    labels = _labels(lang)
    if "success" not in value:
        return labels["needs_review"]
    return labels["passed"] if bool(value["success"]) else labels["needs_review"]


def _payload_success(payload: dict[str, object]) -> bool:
    if "success" in payload:
        return bool(payload["success"])
    if _is_standalone_field_effectiveness(payload):
        field_report = _field_effectiveness_report(payload)
        if field_report is not None and "passed" in field_report:
            return bool(field_report["passed"])
    nested_successes: list[bool] = []
    for key in ("audit", "spec_alignment", "conformance_verification"):
        value = payload.get(key)
        if isinstance(value, dict) and "success" in value:
            nested_successes.append(bool(value["success"]))
    return all(nested_successes) if nested_successes else False


def _source_payload(payload: dict[str, object]) -> dict[str, object]:
    audit = payload.get("audit")
    if isinstance(audit, dict):
        return {str(key): value for key, value in audit.items()}
    return {}


def _next_step_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    steps = _collect_next_steps(payload)
    if not steps:
        return ["- []"]
    lines: list[str] = []
    for index, step in enumerate(steps, start=1):
        priority = _priority(step)
        action = str(step.get("action", "")).strip()
        command = str(step.get("command", "")).strip()
        suffix = "human review first" if lang == "en" else "人手レビュー優先"
        lines.append(f"{index}. {_importance_badge(priority, lang)} {action or suffix}")
        if command:
            lines.extend(_fenced_block(command, "bash", indent="   "))
        fix = str(step.get("fix_suggestion", step.get("suggested_action", ""))).strip()
        if fix:
            lines.extend(_fenced_block(fix, "text", indent="   "))
    return lines


def _collect_next_steps(payload: dict[str, object]) -> list[dict[str, object]]:
    steps = _dict_list(payload.get("next_steps"))
    if _kind(payload) == "scan_and_fix":
        for key in ("audit", "spec_alignment", "conformance_verification"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                steps.extend(_dict_list(nested.get("next_steps")))
        return _dedupe_steps(steps)
    if steps:
        return steps
    audit = payload.get("audit")
    if isinstance(audit, dict):
        return _dict_list(audit.get("next_steps"))
    conformance = payload.get("conformance_verification")
    if isinstance(conformance, dict):
        return _dict_list(conformance.get("next_steps"))
    spec_alignment = payload.get("spec_alignment")
    if isinstance(spec_alignment, dict):
        return _dict_list(spec_alignment.get("next_steps"))
    return []


def _human_review_entrypoint_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    labels = {
        "ja": {
            "intro": "- `next_steps` が human review の最初の入口です。",
            "gaps": "- `cross_validation_gaps`: ",
            "drift": "- `drift_issues`: ",
            "violations": "- `verification_violations`: ",
        },
        "en": {
            "intro": "- `next_steps` is the first human-review entrypoint.",
            "gaps": "- `cross_validation_gaps`: ",
            "drift": "- `drift_issues`: ",
            "violations": "- `verification_violations`: ",
        },
    }[lang]
    lines = [labels["intro"]]
    rows = _finding_rows(payload)
    entries = [
        (
            "cross_validation_gaps",
            labels["gaps"],
            _tier_tagged_values(_string_list(payload.get("cross_validation_gaps"))[:3], rows, lang),
        ),
        ("drift_issues", labels["drift"], _object_list(payload.get("drift_issues"))),
        (
            "verification_violations",
            labels["violations"],
            _tier_tagged_values(_object_list(payload.get("verification_violations"))[:3], rows, lang),
        ),
    ]
    audit = payload.get("audit")
    if isinstance(audit, dict):
        audit_rows = _own_finding_rows(audit)
        entries.extend(
            [
                (
                    "audit.cross_validation_gaps",
                    labels["gaps"],
                    _tier_tagged_values(_string_list(audit.get("cross_validation_gaps"))[:3], audit_rows, lang),
                ),
                (
                    "audit.verification_violations",
                    labels["violations"],
                    _tier_tagged_values(_object_list(audit.get("verification_violations"))[:3], audit_rows, lang),
                ),
            ]
        )
    for nested_key in ("spec_alignment", "conformance_verification", "conformance", "drift"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            entries.extend(
                [
                    (
                        f"{nested_key}.cross_validation_gaps",
                        labels["gaps"],
                        _string_list(nested.get("cross_validation_gaps")),
                    ),
                    (
                        f"{nested_key}.verification_violations",
                        labels["violations"],
                        _object_list(nested.get("verification_violations")),
                    ),
                ]
            )
    for _key, prefix, values in entries:
        if values:
            lines.append(prefix + _inline_value(values[:3]))
    if len(lines) == 1:
        lines.append("- No review-only gaps were emitted." if lang == "en" else "- レビュー専用のギャップはありません。")
    return lines


_LANE_TIERS = ("verified_defect_evidence", "llm_hypothesis")
# Legacy finding lists whose entries each project to one ``findings`` row, so
# the row's evidence tier can be shown next to the human-readable entry.
_TIER_TAGGED_KEYS = frozenset(
    {"verification_violations", "spec_health_issues", "cross_validation_gaps"}
)
_TIER_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "verified_defect_evidence": "verified defect evidence",
        "llm_hypothesis": "LLM hypothesis, unverified",
        "spec_quality": "spec quality signal",
        "unsupported_extraction": "unsupported extraction",
        "environment": "environment",
        "spec_refinement_candidate": "spec refinement candidate",
    },
    "ja": {
        "verified_defect_evidence": "verified defect evidence（検証済み欠陥証拠）",
        "llm_hypothesis": "LLM hypothesis（未検証の仮説）",
        "spec_quality": "spec quality（仕様品質シグナル）",
        "unsupported_extraction": "unsupported extraction（抽出未対応）",
        "environment": "environment（実行環境）",
        "spec_refinement_candidate": "spec refinement candidate（仕様改善候補）",
    },
}


def _row_tier(row: dict[str, object]) -> str:
    tier = row.get("evidence_tier")
    return tier if isinstance(tier, str) and tier else "unknown"


def _tier_counts(rows: list[dict[str, object]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        tier = _row_tier(row)
        counts[tier] = counts.get(tier, 0) + 1
    return dict(sorted(counts.items()))


def _own_finding_rows(payload: dict[str, object]) -> list[dict[str, object]]:
    rows = payload.get("findings")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _finding_rows(payload: dict[str, object]) -> list[dict[str, object]]:
    rows = _own_finding_rows(payload)
    return rows or _own_finding_rows(_source_payload(payload))


def _tier_label(tier: str, lang: Literal["en", "ja"]) -> str:
    label = _TIER_LABELS[lang].get(tier)
    if label is not None:
        return f"{label} · `{tier}`"
    # Unknown or missing tiers fail closed: shown verbatim, never as verified.
    if lang == "ja":
        return f"未知のtier · `{tier}`"
    return f"unknown tier · `{tier}`"


def _row_matches_entry(row: dict[str, object], entry: str) -> bool:
    message = row.get("message")
    if not isinstance(message, str) or not message:
        return False
    if entry == message:
        return True
    # Directory reports prefix each entry with ``<file label>: ``; require the
    # row's source file to end with that label so equal messages from
    # different files keep their own tiers.
    suffix = f": {message}"
    if not entry.endswith(suffix):
        return False
    label = entry[: -len(suffix)].replace("\\", "/")
    source = str(row.get("source_file") or "").replace("\\", "/")
    return bool(label) and (source == label or source.endswith(f"/{label}"))


def _entry_tiers(entry: object, rows: list[dict[str, object]]) -> list[str]:
    if not rows or not isinstance(entry, str):
        return []
    tiers = {_row_tier(row) for row in rows if _row_matches_entry(row, entry)}
    if not tiers:
        # Row messages are path-redacted against their source file; redact the
        # entry the same way, once per distinct source.
        from agent.audit_findings import _redact_message

        redacted_by_source: dict[str, str] = {}
        for row in rows:
            source = row.get("source_file")
            if not isinstance(source, str) or not source:
                continue
            if source not in redacted_by_source:
                redacted_by_source[source] = _redact_message(entry, [source])
            redacted = redacted_by_source[source]
            if redacted != entry and _row_matches_entry(row, redacted):
                tiers.add(_row_tier(row))
    return sorted(tiers)


def _tier_tag(entry: object, rows: list[dict[str, object]], lang: Literal["en", "ja"]) -> str:
    """Prefix a finding entry with the evidence tier of its ``findings`` row.

    Presentation only: the tier comes from the existing row and is never
    inferred. Entries without a matching row stay untagged; an entry whose
    equal message maps to several tiers shows every tier rather than picking
    one.
    """
    tiers = _entry_tiers(entry, rows)
    if not tiers:
        return ""
    return "[" + " / ".join(_tier_label(tier, lang) for tier in tiers) + "] "


def _tier_tagged_values(
    values: list, rows: list[dict[str, object]], lang: Literal["en", "ja"]
) -> list:
    if not rows:
        return values
    tagged: list = []
    for value in values:
        tag = _tier_tag(value, rows, lang)
        tagged.append(f"{tag}{value}" if tag else value)
    return tagged


def _evidence_tier_status_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    """Show the evidence tiers behind the status block.

    ``verification_status`` alone reads the same for verified defect evidence
    and LLM hypotheses, so the tier counts sit right beside it. Counts come
    from ``finding_summary.by_tier`` when present, otherwise from the rows.
    """
    summary = payload.get("finding_summary")
    if not isinstance(summary, dict):
        summary = _source_payload(payload).get("finding_summary")
    by_tier = summary.get("by_tier") if isinstance(summary, dict) else None
    if isinstance(by_tier, dict) and by_tier:
        counts = {
            str(tier): count for tier, count in sorted(by_tier.items()) if isinstance(count, int)
        }
    else:
        rows = _finding_rows(payload)
        if not rows:
            return []
        counts = _tier_counts(rows)
    verified = counts.get("verified_defect_evidence", 0)
    hypothesis = counts.get("llm_hypothesis", 0)
    shown = [f"verified_defect_evidence={verified}", f"llm_hypothesis={hypothesis}"]
    shown.extend(
        f"{tier}={count}" for tier, count in counts.items() if tier not in _LANE_TIERS and count
    )
    lines = [f"- evidence_tiers: `{', '.join(shown)}`"]
    status = payload.get("verification_status")
    if status is None:
        status = _source_payload(payload).get("verification_status")
    if status != "refuted":
        return lines
    if verified:
        if lang == "ja":
            note = f"`refuted` の根拠: verified defect evidence `{verified}` 件 / LLM hypothesis `{hypothesis}` 件"
        else:
            note = f"`refuted` basis: verified defect evidence `{verified}` / LLM hypothesis `{hypothesis}`"
    elif hypothesis:
        if lang == "ja":
            note = (
                f"`refuted` の根拠は LLM hypothesis `{hypothesis}` 件のみです（verified defect evidence 0件）。"
                "未検証の仮説で、既定ゲートでは report-only です"
            )
        else:
            note = (
                f"`refuted` rests only on LLM hypothesis rows (`{hypothesis}`; verified defect evidence 0): "
                "an unverified hypothesis, report-only under the default gate"
            )
    else:
        if lang == "ja":
            note = "`refuted` を裏付ける verified defect evidence / LLM hypothesis の行はありません"
        else:
            note = "no verified defect evidence or LLM hypothesis row backs `refuted`"
    lines.append(f"- {note}")
    return lines


def _evidence_lane_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    """Separate verified-defect and LLM-hypothesis lanes in human output.

    This is presentation-only separation of the existing additive finding
    rows. It does not change fingerprints, severity, fail-closed policy, or
    evidence semantics; in particular it does not claim a measured false-alarm
    count of zero.
    """
    rows_value = payload.get("findings")
    if not isinstance(rows_value, list) or not rows_value:
        rows_value = _source_payload(payload).get("findings")
    if not isinstance(rows_value, list) or not rows_value:
        return []
    rows = [row for row in rows_value if isinstance(row, dict)]
    if not rows:
        return []
    verified = [row for row in rows if row.get("evidence_tier") == "verified_defect_evidence"]
    hypothesis = [row for row in rows if row.get("evidence_tier") == "llm_hypothesis"]
    other_count = len(rows) - len(verified) - len(hypothesis)
    if lang == "ja":
        verified_label = "verified defect evidence lane（既定CIゲート）"
        hypothesis_label = "LLM hypothesis lane（report-only）"
        boundary = (
            "lane分離は表示のみです。hypothesisを独立verifier-backed evidenceなしに"
            "verifiedへ昇格させず、件数表示はfalse alarm 0の測定主張ではありません"
        )
        other_label = "その他のreview-only evidence"
    else:
        verified_label = "verified defect evidence lane (default CI gate)"
        hypothesis_label = "LLM hypothesis lane (report-only)"
        boundary = (
            "lane separation is presentational only: hypotheses never become verified without "
            "independent verifier-backed evidence, and these counts are not a measured false-alarm-zero claim"
        )
        other_label = "other review-only evidence"
    lines = [
        f"- **{verified_label}**: `{len(verified)}`",
    ]
    lines.extend(
        f"  - `{row.get('fingerprint', '')[:12]}` {_inline_value(row.get('message', ''))}"
        for row in verified[:5]
    )
    if len(verified) > 5:
        lines.append(f"  - … {len(verified) - 5} more")
    lines.append(f"- **{hypothesis_label}**: `{len(hypothesis)}`")
    lines.extend(
        f"  - `{row.get('fingerprint', '')[:12]}` {_inline_value(row.get('message', ''))}"
        for row in hypothesis[:5]
    )
    if len(hypothesis) > 5:
        lines.append(f"  - … {len(hypothesis) - 5} more")
    other_tiers = _tier_counts(
        [row for row in rows if row.get("evidence_tier") not in _LANE_TIERS]
    )
    other_breakdown = ", ".join(f"{tier}={count}" for tier, count in other_tiers.items())
    lines.append(
        f"- {other_label}: `{other_count}`" + (f" — `{other_breakdown}`" if other_breakdown else "")
    )
    lines.append(f"- {boundary}")
    return lines


def _finding_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    items: list[str] = []
    # scan_and_fix copies audit entries to the top level; their rows stay in
    # the nested ``audit`` payload.
    rows = _finding_rows(payload)
    for key in (
        "unimplemented_conditions",
        "hidden_specifications",
        "verification_violations",
        "cross_validation_gaps",
        "spec_health_issues",
        "constraint_violations",
        "missing_constraints",
        "divergences",
        "missing_constraint_issues",
        "extra_behaviors",
        "drift_issues",
        "spec_gaps",
        "implementation_overages",
        "contradictions",
        "ambiguities",
        "overconstraints",
        "migration_hints",
        "healed_files",
        "heal_errors",
        "trusted_atoms",
    ):
        values = _object_list(payload.get(key))
        if values:
            items.append(f"- `{key}`")
            if key in _TIER_TAGGED_KEYS:
                items.extend(
                    f"  - {_tier_tag(value, rows, lang)}{_item_line(value)}" for value in values[:10]
                )
            else:
                items.extend(f"  - {_item_line(value)}" for value in values[:10])
    audit = payload.get("audit")
    if isinstance(audit, dict):
        audit_lines = _finding_lines({str(key): value for key, value in audit.items()}, lang)
        if audit_lines and audit_lines != ["- No findings."] and audit_lines != ["- 検出事項はありません。"]:
            items.append("- `audit`")
            items.extend(f"  {line}" for line in audit_lines)
    for nested_key in ("spec_alignment", "conformance_verification", "conformance", "drift"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            nested_lines = _finding_lines({str(key): value for key, value in nested.items()}, lang)
            if nested_lines and nested_lines != ["- No findings."] and nested_lines != ["- 検出事項はありません。"]:
                items.append(f"- `{nested_key}`")
                items.extend(f"  {line}" for line in nested_lines)
    if not items:
        return ["- No findings." if lang == "en" else "- 検出事項はありません。"]
    return items


def _copy_paste_fix_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    suggestions: list[str] = []
    _collect_fix_suggestions(payload, suggestions)
    if not suggestions:
        return []
    lines: list[str] = []
    for index, suggestion in enumerate(_dedupe(suggestions), start=1):
        lines.append(f"{index}.")
        lines.extend(_fenced_block(suggestion, "text", indent="   "))
    return lines


def _collect_fix_suggestions(value: object, suggestions: list[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"fix_suggestion", "suggested_action"} and item:
                suggestions.append(str(item))
            else:
                _collect_fix_suggestions(item, suggestions)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect_fix_suggestions(item, suggestions)


def _warning_lines(payload: dict[str, object], lang: Literal["en", "ja"]) -> list[str]:
    warnings = [
        *_string_list(payload.get("warnings")),
        *_string_list(payload.get("errors")),
        *_string_list(payload.get("completeness_warnings")),
        *_string_list(payload.get("vacuity_warnings")),
    ]
    return [f"- {warning}" for warning in warnings[:20]]


def _priority(step: dict[str, object]) -> str:
    raw = str(step.get("priority", step.get("severity", "medium"))).strip().lower()
    if raw in {"critical", "blocker"}:
        return "critical"
    if raw in {"high", "error", "important"}:
        return "high"
    if raw in {"low", "info", "warning", "medium"}:
        return raw
    return "medium"


def _importance_badge(priority: str, lang: Literal["en", "ja"]) -> str:
    labels = {
        "critical": ("critical", "最重要"),
        "high": ("high", "重要"),
        "medium": ("medium", "通常"),
        "warning": ("warning", "注意"),
        "low": ("low", "低"),
        "info": ("info", "情報"),
    }
    en_label, ja_label = labels.get(priority, labels["medium"])
    label = ja_label if lang == "ja" else en_label
    return f"**[V1-E-1:{label}]**"


def _fenced_block(text: str, language: str, *, indent: str = "") -> list[str]:
    return [f"{indent}```{language}", *[f"{indent}{line}" for line in text.splitlines()], f"{indent}```"]


def _item_line(value: object) -> str:
    if isinstance(value, dict):
        kind = value.get(
            "kind",
            value.get(
                "status",
                value.get("priority", value.get("severity", "item")),
            ),
        )
        message = value.get("message", value.get("condition", value.get("evidence", value)))
        location = value.get("location", value.get("implementation_symbol", ""))
        if not location and value.get("file"):
            location = str(value["file"])
            if isinstance(value.get("line"), int) and value["line"] > 0:
                location = f"{location}:{value['line']}"
        prefix = f"**{kind}**"
        if location:
            prefix += f" `{location}`"
        return f"{prefix}: {_inline_value(message)}"
    return _inline_value(value)


def _inline_value(value: object) -> str:
    if isinstance(value, str):
        return value.replace("\n", "\\n")
    if isinstance(value, dict | list | tuple):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _string_list(value: object) -> list[str]:
    return [str(item) for item in _object_list(value) if str(item).strip()]


def _object_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, set):
        return list(value)
    return [value]


def _dict_list(value: object) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for item in _object_list(value):
        if is_dataclass(item) and not isinstance(item, type):
            item = asdict(item)
        if isinstance(item, dict):
            items.append({str(key): val for key, val in item.items()})
    return items


def _dedupe_steps(steps: list[dict[str, object]]) -> list[dict[str, object]]:
    seen: set[str] = set()
    deduped: list[dict[str, object]] = []
    for step in steps:
        marker = json.dumps(step, ensure_ascii=False, sort_keys=True, default=str)
        if marker in seen:
            continue
        seen.add(marker)
        deduped.append(step)
    return deduped


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for value in values:
        normalized = value.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        deduped.append(normalized)
    return deduped

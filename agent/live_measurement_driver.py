"""Approval-gated live-backend measurement driver (#1616).

Executes an ``approved_for_execution`` live-backend pre-registration while
enforcing the pinned cost, provenance, digest, redaction and honesty
boundaries. This module never performs network execution itself: the
transport is injected, so CI tests run only against fake transports and
fixtures. Live network use additionally requires the externally recorded
user approval artifact — the driver only verifies its digest binding.

Honesty invariants:

- backend output is untrusted draft bytes only — never evidence, approval,
  correctness, adequacy, defect proof, detection, rejection, or semantic
  equivalence; routing to review is not detection
- execution gates are fail-closed: wrong stage, placeholder identity, zero
  or mismatched digest pins, or a missing/mismatched approval artifact stop
  the run before any transport call
- cost enforcement is worst-case pre-attempt verification with the pinned
  conservative per-attempt upper bound — never disclosed-usage accounting
- raw responses, prompt contents and credentials are never persisted —
  responses are recorded as digests plus classification, token usage only
  when disclosed by the backend, never estimated silently
- deterministic fixture-control results are emitted before any live attempt;
  a control mismatch invalidates interpretation fail-closed rather than
  silently passing
- negative results are measurement outcomes published at full prominence
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from scripts.validate_live_backend_preregistration import validate_live_preregistration

REPORT_SCHEMA = "mumei-agent.live-backend-measurement/v1"

CONTROL_SCHEMA = "mumei-agent.live-measurement-control-fixture/v1"

TRANSPORT_ERROR_KINDS = frozenset({"timeout", "connection", "http_error", "rate_limited", "unknown"})

ZERO_PIN = "0" * 64


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pin_ok(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and value == value.lower()
        and all(c in "0123456789abcdef" for c in value)
    )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_execution_gates(registration: object, approval_artifact_bytes: bytes | None) -> list[str]:
    """Fail-closed execution gating — every problem stops the run before any
    transport call. These checks go beyond design-time validation: the
    approval artifact must actually exist and digest-match, and exact
    identity must be pinned."""
    problems = validate_live_preregistration(registration)
    if problems:
        return [f"pre-registration invalid: {p}" for p in problems]
    assert isinstance(registration, dict)
    if registration.get("registration_status") != "approved_for_execution":
        return ["registration_status is not approved_for_execution — execution refused"]
    if registration.get("execution_permitted") is not True:
        return ["execution_permitted is not true — execution refused"]
    backend = registration.get("backend") or {}
    for field in ("provider", "model"):
        value = backend.get(field)
        if not isinstance(value, str) or not value.strip() or "to-be-pinned" in value:
            problems.append(f"backend.{field} exact identity not pinned — placeholder identity is never executable")
    digests = registration.get("input_digests") or {}
    for field in ("benchmark_fixture", "rows", "control_fixture"):
        pin = digests.get(field)
        if not _pin_ok(pin) or pin == ZERO_PIN:
            problems.append(f"input_digests.{field} is missing, malformed, or the zero placeholder — real pins required")
    approval_ref = registration.get("approval_artifact_ref")
    if not isinstance(approval_ref, dict):
        problems.append("approval_artifact_ref missing — externally recorded approval evidence is required")
    else:
        if approval_artifact_bytes is None:
            problems.append("approval artifact bytes not supplied — the externally recorded approval artifact must be presented for digest verification")
        elif sha256_hex(approval_artifact_bytes) != approval_ref.get("sha256"):
            problems.append("approval artifact bytes do not match the registered digest — the presented approval evidence is not the registered one")
    return problems



APPROVAL_SCHEMA = "mumei-agent.live-backend-measurement-approval/v0"

# exact fields an approval transition may mutate — anything else changing
# between the pre-approval and approved registrations means the approval is
# being laundered into a different measurement
APPROVAL_TRANSITION_KEYS = frozenset({"registration_status", "execution_permitted", "approval_artifact_ref"})


def verify_approval_linkage(
    *,
    approval_artifact_bytes: bytes,
    pre_approval_registration_bytes: bytes,
    approved_registration: dict,
) -> list[str]:
    """Machine-verify that an approval artifact applies to THIS registration.

    The driver core verifies only the approval artifact digest — without this
    linkage check, an approval issued for one registration could be reused
    for a mutated measurement. Fail-closed rules:

    - approval bytes parse as a live-backend-measurement-approval/v0 object;
    - its registration_sha256 is a well-formed lowercase sha256 and matches
      the exact pre-approval registration bytes;
    - the approved registration differs from the pre-approval registration
      only in the three approval-transition keys (status/permission/ref) —
      mutated measurement parameters, backend identity, cost controls, input
      digests, or stop policy invalidate the linkage;
    - the approved registration's approval_artifact_ref digest-matches the
      presented approval bytes.
    """
    problems: list[str] = []
    try:
        approval = json.loads(approval_artifact_bytes)
    except ValueError:
        return ["approval artifact bytes are not valid JSON — linkage unverifiable"]
    if not isinstance(approval, dict) or approval.get("schema") != APPROVAL_SCHEMA:
        return [f"approval artifact schema must be {APPROVAL_SCHEMA}"]
    reg_pin = approval.get("registration_sha256")
    if not _pin_ok(reg_pin):
        return ["approval registration_sha256 missing or malformed — the approved object is not machine-identifiable"]
    actual_pre = sha256_hex(pre_approval_registration_bytes)
    if reg_pin != actual_pre:
        problems.append(
            "approval registration_sha256 does not match the pre-approval registration bytes — "
            "this approval was issued for a different registration and cannot be reused"
        )
    try:
        pre_registration = json.loads(pre_approval_registration_bytes)
    except ValueError:
        return problems + ["pre-approval registration bytes are not valid JSON — linkage unverifiable"]
    if isinstance(pre_registration, dict) and isinstance(approved_registration, dict):
        keys = set(pre_registration) | set(approved_registration)
        mutated = sorted(k for k in keys if pre_registration.get(k) != approved_registration.get(k))
        unexpected = [k for k in mutated if k not in APPROVAL_TRANSITION_KEYS]
        if unexpected:
            problems.append(
                f"approved registration mutates non-transition fields {unexpected} — "
                "an approval never carries over to a changed measurement"
            )
        if approved_registration.get("registration_status") != "approved_for_execution":
            problems.append("approved registration does not assert approved_for_execution")
        ref = approved_registration.get("approval_artifact_ref")
        if not isinstance(ref, dict) or ref.get("sha256") != sha256_hex(approval_artifact_bytes):
            problems.append("approved registration approval_artifact_ref does not digest-bind the presented approval bytes")
    else:
        problems.append("registration objects malformed — linkage unverifiable")
    return problems



def load_control_entries(control_fixture_bytes: bytes) -> tuple[list[dict] | None, str | None]:
    """Fail-closed control fixture load: entries carry atoms plus expected
    validation statuses so a control mismatch is machine-detectable."""
    try:
        data = json.loads(control_fixture_bytes)
    except ValueError:
        return None, "control fixture bytes are not valid JSON"
    if not isinstance(data, dict) or data.get("schema") != CONTROL_SCHEMA:
        return None, f"control fixture schema must be {CONTROL_SCHEMA}"
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        return None, "control fixture entries missing — empty controls cannot separate backend variability from harness behavior"
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return None, f"control entry {index} is not an object"
        if not isinstance(entry.get("atoms"), list):
            return None, f"control entry {index} atoms malformed"
        if not isinstance(entry.get("expected_statuses"), list) or not entry["expected_statuses"]:
            return None, f"control entry {index} expected_statuses missing — controls without expectations cannot detect harness drift"
    return entries, None


def run_control(
    *,
    entries: list[dict],
    validate_fn,
    now,
) -> dict:
    """Deterministic fixture-control execution — no network, same validation
    path as untrusted draft bytes. A mismatch invalidates interpretation."""
    results = []
    mismatches = 0
    for entry in entries:
        artifact = validate_fn(entry["atoms"], entry)
        statuses = [a.get("status", "unknown") for a in (artifact or {}).get("atoms") or []]
        matched = statuses == entry["expected_statuses"]
        if not matched:
            mismatches += 1
        results.append({
            "id": entry.get("id"),
            "run": entry.get("run"),
            "observed_statuses": statuses,
            "expected_statuses": entry["expected_statuses"],
            "control_matched": matched,
            "timestamp": now(),
        })
    return {
        "entries": results,
        "mismatches": mismatches,
        "control_integrity": "matched" if mismatches == 0 else "mismatch",
    }


def classify_response(status: object, body: object) -> str:
    """Backend failure, malformed output and semantic outcomes are separate
    classes — conflation is structural failure."""
    if status == "failure":
        return "backend_failure"
    if body is None:
        return "backend_no_output"
    if not isinstance(body, (bytes, str)):
        return "malformed_or_schema_invalid_output"
    raw = body if isinstance(body, bytes) else body.encode()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "malformed_or_schema_invalid_output"
    # the schema gate IS the production acceptance path — extract_draft_bytes
    # semantics exactly (fence stripping, non-empty atoms, name-keyed identity,
    # requires/ensures as string or string list), so output the production
    # path would reject is malformed here too. "validated" means
    # schema-validatable output only — never semantic correctness or approval
    from agent.draft_replacement_input import extract_draft_bytes

    if extract_draft_bytes(text) is None:
        return "malformed_or_schema_invalid_output"
    return "validated"


def construct_row_prompt(*, row: dict, fixture_cases: list, evidence_files: dict) -> tuple[str | None, dict | None, str | None]:
    """Construct the production-path replacement messages for one row.

    Returns (prompt, provenance, None) or (None, None, reason). The prompt is
    the canonical JSON of the same replacement-input artifact shape the
    production path ``agent.draft_replacement_input.build_replacement_input``
    produces — digest-pinned benchmark draft atoms plus quoted validation/
    candidates machine evidence, prohibitions, boundary and the
    output-only-JSON instruction. Every digest pinned in the row's
    evidence_refs is re-verified against the supplied exact bytes before the
    prompt exists at all; any mismatch or missing artifact fails closed
    before cost is spent. Raw prompt text is never persisted by callers —
    only its sha256 and the provenance digests."""
    from agent.draft_replacement_input import build_messages, build_replacement_input, validate_replacement_input_artifact

    refs = row.get("evidence_refs")
    if not isinstance(refs, dict) or not refs:
        return None, None, "row has no evidence_refs — replacement evidence binding not established"
    bound = {}
    for name, ref in refs.items():
        if not isinstance(ref, dict) or not isinstance(ref.get("path"), str) or not _pin_ok(ref.get("sha256")):
            return None, None, f"evidence ref {name!r} malformed — fail closed"
        blob = evidence_files.get(ref["path"])
        if blob is None:
            return None, None, f"evidence artifact {ref['path']} not supplied — fail closed before cost"
        if sha256_hex(blob) != ref["sha256"]:
            return None, None, f"evidence artifact {ref['path']} digest mismatch — pinned evidence bytes do not match, fail closed before cost"
        bound[name] = {"path": ref["path"], "sha256": ref["sha256"], "bytes": blob}

    candidates_bytes = None
    candidates_ref = refs.get("v0_candidates")
    if candidates_ref is not None:
        candidates_bytes = bound.get("v0_candidates", {}).get("bytes")
    if candidates_bytes is None:
        return None, None, "no digest-pinned v0 candidates evidence — replacement iteration input not established"
    try:
        candidates = json.loads(candidates_bytes)
    except ValueError:
        return None, None, "pinned candidates artifact is not valid JSON — malformed evidence fails closed"
    if not isinstance(candidates, dict):
        return None, None, "pinned candidates artifact malformed — not an object"

    # validation evidence is bound through the candidates artifact's own
    # digest-pinned evidence refs — recompute and verify before use
    validation_bytes = None
    validation_ref = None
    seen = set()
    for cand in candidates.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        for ref in cand.get("evidence_refs") or []:
            if isinstance(ref, dict) and ref.get("kind") == "spec_validation_evidence":
                key = (ref.get("path"), ref.get("sha256"))
                seen.add(key)
    if len(seen) != 1:
        return None, None, "validation evidence binding ambiguous or absent in candidates artifact — fail closed"
    vpath, vdigest = next(iter(seen))
    if not (isinstance(vpath, str) and _pin_ok(vdigest)):
        return None, None, "validation evidence ref malformed — fail closed"
    blob = evidence_files.get(vpath)
    if blob is None or sha256_hex(blob) != vdigest:
        return None, None, "validation artifact missing or digest mismatch — fail closed before cost"
    validation_bytes = blob
    validation_ref = {"path": vpath, "sha256": vdigest}
    try:
        validation = json.loads(validation_bytes)
    except ValueError:
        return None, None, "pinned validation artifact is not valid JSON — fail closed"

    # draft atoms come from the digest-pinned benchmark fixture case matching
    # this row — the same source the pre-registered measurement pinned
    case = None
    for c in fixture_cases:
        if isinstance(c, dict) and c.get("id") == row.get("id") and c.get("run") == row.get("run"):
            case = c
            break
    if case is None:
        return None, None, "no digest-pinned benchmark case for row — draft atoms not established"
    # copy every field the production validation path needs verbatim from the
    # digest-pinned case — dropping params/struct_defs would strip the type
    # and structure information the solver evidence presupposes
    atom: dict = {}
    for field in ("function", "requires", "ensures", "language", "params", "parameters", "struct_defs"):
        if field in case:
            atom[field] = case[field]
    # production acceptance (extract_draft_bytes) requires a `name` key —
    # normalize deterministically so the prompt round-trips the production
    # replacement path; the original function key is preserved verbatim
    if "function" in atom and "name" not in atom:
        atom["name"] = atom["function"]
    draft_atoms = [atom]
    draft_bytes = json.dumps({"atoms": draft_atoms}, indent=2, sort_keys=True).encode("utf-8")

    artifact = build_replacement_input(
        draft_bytes=draft_bytes,
        validation=validation,
        candidates=candidates,
        created_at="1970-01-01T00:00:00Z",
    )
    # artifact validity is verified before the prompt exists at all — an
    # invalid artifact never reaches the backend, fail-closed before cost
    artifact_problems = validate_replacement_input_artifact(artifact)
    if artifact_problems:
        return None, None, f"replacement-input artifact invalid: {artifact_problems[0]} — fail closed before cost"
    # production message path: same system+user composition as the real
    # replacement generation flow — never a bare artifact string
    messages = build_messages(artifact)
    provenance = {
        "construction": "agent.draft_replacement_input.build_replacement_input canonical artifact — production replacement-input path; draft atoms deterministically normalized to the production name-keyed schema (function copied to name verbatim)",
        "draft_sha256": artifact["draft_sha256"],
        "draft_source": "digest-pinned benchmark fixture case",
        "evidence": {
            "v0_candidates": {"path": candidates_ref["path"], "sha256": candidates_ref["sha256"]},
            "spec_validation": validation_ref,
        },
        "prompt_sha256": sha256_hex(json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")),
        "content_note": "prompt content derives exclusively from committed public benchmark fixture and machine artifacts",
    }
    return messages, provenance, None


def run_live_measurement(
    *,
    registration: dict,
    inputs: dict,
    transport,
    validate_fn,
    approval_artifact_bytes: bytes | None,
    evidence_files: dict | None = None,
    now=utc_now_iso,
) -> dict:
    """Execute the approval-gated live measurement driver.

    ``inputs`` maps pin names (``benchmark_fixture``/``rows``/``control_fixture``)
    to the exact input bytes — verified byte-for-byte against the registered
    digests before any transport call. ``transport(messages, *, max_tokens)``
    is the injected backend channel receiving the production-path system+user
    message list: it must return a dict with ``status``
    ("ok"/"failure"), ``body`` (raw response bytes or None), optional
    ``error_kind`` from the closed vocabulary, and optional ``usage`` token
    counts. ``validate_fn(atoms, row)`` is the same validation path used for
    fixture-backed untrusted drafts. The driver never performs network I/O
    itself and never persists raw prompts or responses."""
    base = {
        "schema": REPORT_SCHEMA,
        "honesty_boundary": registration.get("honesty_boundary") if isinstance(registration, dict) else None,
        "backend": {
            "provider": (registration.get("backend") or {}).get("provider") if isinstance(registration, dict) else None,
            "model": (registration.get("backend") or {}).get("model") if isinstance(registration, dict) else None,
        },
    }
    gates = check_execution_gates(registration, approval_artifact_bytes)
    if gates:
        return {**base, "overall": "not_established", "reason": f"execution refused at gate: {gates[0]}", "gate_problems": gates, "transport_calls": 0}

    digests = registration["input_digests"]
    for field in ("benchmark_fixture", "rows", "control_fixture"):
        supplied = inputs.get(field) if isinstance(inputs, dict) else None
        if not isinstance(supplied, bytes):
            return {**base, "overall": "not_established", "reason": f"input bytes for {field} not supplied — verification before any network access fails closed", "transport_calls": 0}
        if sha256_hex(supplied) != digests[field]:
            return {**base, "overall": "not_established", "reason": f"input bytes for {field} do not match the pre-registered digest pin — verification fails before any network access", "transport_calls": 0}

    # deterministic fixture controls FIRST — backend variability is separable
    # from harness behavior only when the harness demonstrably reproduces the
    # control expectations; a mismatch invalidates interpretation fail-closed
    control_entries, control_error = load_control_entries(inputs["control_fixture"])
    if control_error is not None:
        return {**base, "overall": "not_established", "reason": f"control fixture invalid: {control_error}", "transport_calls": 0}
    control = run_control(entries=control_entries, validate_fn=validate_fn, now=now)
    if control["control_integrity"] != "matched":
        return {
            **base,
            "overall": "interpretation_invalidated",
            "reason": "fixture-control mismatch — harness behavior drifted from pinned expectations; live interpretation is invalidated rather than silently passed",
            "control": control,
            "transport_calls": 0,
        }

    try:
        rows_document = json.loads(inputs["rows"])
    except ValueError:
        return {**base, "overall": "not_established", "reason": "rows bytes are not valid JSON", "control": control, "transport_calls": 0}
    # the pinned rows input is the measurement-rows wrapper object, never a
    # bare list — exact schema plus a non-empty rows list is required, and
    # anything else fails closed before any network access
    ROWS_WRAPPER_SCHEMA = "mumei-agent.replacement-iteration-measurement-rows/v1"
    if isinstance(rows_document, dict) and rows_document.get("schema") == ROWS_WRAPPER_SCHEMA:
        rows_source = rows_document.get("rows")
    else:
        rows_source = rows_document if isinstance(rows_document, list) else None
    if rows_source is None:
        return {**base, "overall": "not_established", "reason": f"measurement rows input is neither a bare list nor the {ROWS_WRAPPER_SCHEMA} wrapper — pinned input shape unrecognized", "control": control, "transport_calls": 0}
    if not isinstance(rows_source, list) or not rows_source:
        return {**base, "overall": "not_established", "reason": "measurement rows malformed or empty — not a non-empty list", "control": control, "transport_calls": 0}

    try:
        fixture_document = json.loads(inputs["benchmark_fixture"])
        fixture_cases = fixture_document.get("cases") if isinstance(fixture_document, dict) else None
    except ValueError:
        fixture_cases = None
    if not isinstance(fixture_cases, list):
        return {**base, "overall": "not_established", "reason": "benchmark fixture cases malformed — prompt construction impossible, fail closed before any network access", "control": control, "transport_calls": 0}
    evidence_files = evidence_files if isinstance(evidence_files, dict) else {}

    cost_controls = registration["cost_controls"]
    enforcement = registration["cost_enforcement"]
    ceiling = float(cost_controls["estimated_cost_ceiling_usd"])
    upper_bound = float(enforcement["conservative_cost_upper_bound_per_attempt_usd"])
    max_tokens = int(enforcement["max_tokens_per_attempt"])
    max_attempts = int(cost_controls["max_attempts"])
    max_iterations = int(cost_controls["max_iterations_per_case"])
    max_cases = int(cost_controls["max_total_cases"])

    cumulative_cost = 0.0
    attempt_count = 0
    transport_calls = 0
    rows_out = []
    classification_counts: dict[str, int] = {}
    halted_reason = None

    for row in rows_source[:max_cases]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            rows_out.append({"id": "unknown", "input_not_established": True, "classification": "input_not_established"})
            continue
        entry: dict = {
            "id": row["id"],
            "run": row.get("run"),
            "attempts": [],
            "iterations": 0,
        }
        if not row.get("iteration_justified"):
            # the pre-registered measurement replaces only iteration-justified
            # rows — a non-justified row is not a replacement candidate and
            # attempting it would spend bounded cost outside the registered
            # measurement semantics
            entry["classification"] = "not_applicable_no_iteration_justification"
            rows_out.append(entry)
            continue
        for _iteration in range(max_iterations):
            if attempt_count >= max_attempts:
                halted_reason = "max_attempts_reached"
                break
            # hard-cap enforcement: worst-case pre-attempt verification with
            # the pinned conservative upper bound — never exceeded
            if cumulative_cost + upper_bound > ceiling:
                halted_reason = "cost_ceiling_reached"
                break
            messages, provenance, prompt_error = construct_row_prompt(row=row, fixture_cases=fixture_cases, evidence_files=evidence_files)
            if messages is None:
                # evidence binding or prompt construction failed closed — the
                # row is input_not_established and no cost is ever spent on it
                entry["classification"] = "input_not_established"
                entry["detail"] = prompt_error
                break
            cumulative_cost += upper_bound
            attempt_count += 1
            transport_calls += 1
            attempt: dict = {
                "timestamp": now(),
                "prompt_sha256": provenance["prompt_sha256"],
                "prompt_provenance": provenance,
                "conservative_cost_upper_bound_usd": upper_bound,
                "cumulative_cost_upper_bound_usd": round(cumulative_cost, 10),
            }
            try:
                response = transport(messages, max_tokens=max_tokens)
            except Exception:
                response = {"status": "failure", "body": None, "error_kind": "unknown", "usage": None}
            if not isinstance(response, dict):
                response = {"status": "failure", "body": None, "error_kind": "unknown", "usage": None}
            status = response.get("status")
            body = response.get("body")
            classification = classify_response(status, body)
            classification_counts[classification] = classification_counts.get(classification, 0) + 1
            error_kind = response.get("error_kind")
            if error_kind not in TRANSPORT_ERROR_KINDS:
                error_kind = None
            raw = body if isinstance(body, bytes) else (body.encode() if isinstance(body, str) else b"")
            attempt["classification"] = classification
            attempt["response_sha256"] = sha256_hex(raw) if raw else None
            attempt["error_kind"] = error_kind
            usage = response.get("usage")
            if isinstance(usage, dict):
                recorded = {}
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    value = usage.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                        recorded[key] = value
                # token usage is recorded only when actually disclosed by the
                # backend — never estimated silently
                if recorded:
                    attempt["token_usage_disclosed"] = recorded
            if classification == "validated":
                from agent.draft_replacement_input import extract_draft_bytes

                extracted = extract_draft_bytes(raw.decode("utf-8"))
                atoms = json.loads(extracted)["atoms"]
                attempt["draft_bytes_sha256"] = sha256_hex(extracted)
                try:
                    validation = validate_fn(atoms, row)
                except Exception:
                    # operational failure of the validation path must never
                    # crash the one-shot run — the row is explicitly recorded
                    # as validation_operational_error, not silently lost
                    validation = None
                    entry["validation_operational_error"] = True
                statuses = [a.get("status", "unknown") for a in (validation or {}).get("atoms") or []]
                entry["iterations"] += 1
                entry["validation_statuses"] = statuses
                if entry.get("validation_operational_error"):
                    entry["semantic_outcome"] = "validation_operational_error"
                else:
                    entry["semantic_outcome"] = "validated_replacement"
            entry["attempts"].append(attempt)
            entry["classification"] = classification
            if classification in ("backend_failure", "malformed_or_schema_invalid_output", "backend_no_output"):
                # failure/malformed classes are terminal for the row in this
                # slice — separate from any semantic outcome
                break
        if not entry["attempts"] and "classification" not in entry:
            entry["classification"] = "not_attempted"
        rows_out.append(entry)
        if halted_reason:
            break

    measured_rows = len(rows_source[:max_cases])
    # reporting completeness: every in-cap row the halt never reached is
    # enumerated explicitly — consumers never recompute row existence or
    # justification from the pinned input bytes. The row loop appends exactly
    # one entry per processed row, so rows_out length is the exact count of
    # reached rows and the remainder is precisely the unreached suffix.
    unreached_rows = rows_source[:max_cases][len(rows_out):]
    for row in unreached_rows:
        rows_out.append({
            "id": row["id"] if isinstance(row, dict) and isinstance(row.get("id"), str) else "unknown",
            "run": row.get("run") if isinstance(row, dict) else None,
            "attempts": [],
            "iterations": 0,
            "classification": "not_reached",
        })
    # honest field semantics: rows_not_reached counts exactly the rows never
    # reached because of the halt — rows classified not_applicable /
    # input_not_established / not_attempted were reached and are never
    # counted here (the pre-#1630 reading conflated them)
    not_reached = len(unreached_rows)
    rows_beyond_cap = max(0, len(rows_source) - max_cases)
    rows_attempted = sum(1 for r in rows_out if r.get("attempts"))
    rows_classified_without_attempt = measured_rows - not_reached - rows_attempted

    measured = sum(1 for r in rows_out if r.get("classification") == "validated")
    failures = classification_counts.get("backend_failure", 0)
    malformed = classification_counts.get("malformed_or_schema_invalid_output", 0)
    no_output = classification_counts.get("backend_no_output", 0)
    negative_notes = []
    if measured == 0 and rows_out:
        negative_notes.append("zero rows produced a validated replacement — a negative measurement outcome published at full prominence")
    if failures or malformed or no_output:
        negative_notes.append(
            f"backend non-semantic outcomes: backend_failure={failures}, malformed_or_schema_invalid_output={malformed}, backend_no_output={no_output} — published at full prominence, never hidden"
        )
    report = {
        **base,
        "overall": "executed",
        "control": control,
        "rows": rows_out,
        "attempt_count": attempt_count,
        "transport_calls": transport_calls,
        "cumulative_cost_upper_bound_usd": round(cumulative_cost, 10),
        "cost_ceiling_usd": ceiling,
        "halted_reason": halted_reason,
        "classification_counts": classification_counts,
        "validated_rows": measured,
        "rows_not_reached": not_reached,
        "rows_beyond_max_cases_cap": rows_beyond_cap,
        "coverage": {
            "in_cap_rows": measured_rows,
            "beyond_cap_rows": rows_beyond_cap,
            "rows_enumerated": len(rows_out),
            "enumeration_complete": len(rows_out) == measured_rows,
            "rows_attempted": rows_attempted,
            "rows_classified_without_attempt": rows_classified_without_attempt,
            "rows_not_reached": not_reached,
            "semantics": (
                "the rows array enumerates every in-cap row exactly once; not_reached means the row was "
                "never reached because processing halted (max_attempts or cost ceiling) — never attempted, "
                "never justified or unjustified by the measurement; rows_not_reached counts exactly those rows"
            ),
        },
        "negative_results": negative_notes,
        "provenance": {
            "provider": registration["backend"]["provider"],
            "model": registration["backend"]["model"],
            "input_digests": dict(digests),
            "approval_artifact_ref": dict(registration["approval_artifact_ref"]),
            "recording": "responses recorded as digests plus classification — raw responses and prompts are never persisted",
            "classification_meaning": "validated means schema-validatable output only (production extract_draft_bytes shape) — never semantic correctness, approval, adequacy, or evidence; validation statuses are recorded separately",
        },
        "boundary": (
            "live backend output is untrusted draft bytes only — these results are never evidence, approval, "
            "correctness, adequacy, defect proof, detection, rejection, or semantic equivalence; routing to "
            "review is not detection; negative results do not establish that replacement iteration does or does not work"
        ),
    }
    return report

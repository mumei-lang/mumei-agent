#!/usr/bin/env python3
"""One-shot approval-gated live-backend measurement execution (#1623).

Executes the pre-registered single-step live measurement ONCE, outside CI,
within the approved network/cost envelope. Never run in CI.

Pre-execution verification chain (all fail-closed, before any network use):

1. registration validates clean and is exactly approved_for_execution;
2. approval artifact bytes digest-match the registered approval_artifact_ref;
3. approval linkage: the approval JSON's registration_sha256 matches the
   exact pre-approval registration bytes, and the approved registration
   differs only in the three approval-transition keys — an approval issued
   for a different or mutated registration can never be reused;
4. cost controls in the approval JSON match the registration exactly;
5. every input byte-for-byte digest-verified (driver-enforced);
6. deterministic fixture controls must match before any interpretation.

Redaction: credential values are never printed, logged, or persisted — only
whether a credential is set. Raw prompts and responses are never persisted;
the driver records digests plus classification only. Endpoint URLs are
printed without userinfo/query/fragment.
"""
from __future__ import annotations

import hashlib
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

REGISTRATION = REPO / "docs" / "analysis" / "live-backend-measurement-preregistration.json"
PRE_APPROVAL_REGISTRATION = REPO / "docs" / "approval" / "live-backend-preregistration-exact-identity-pinned.json"
APPROVAL = REPO / "docs" / "approval" / "live-backend-measurement-approval.json"
BENCHMARK = REPO / "tests" / "fixtures" / "spec_validation_benchmark" / "llm_contract_benchmark.json"
ROWS = REPO / "artifacts" / "replacement_measurement" / "measurement_rows.json"
CONTROL = REPO / "artifacts" / "replacement_measurement" / "control_fixture.json"

REPORT_SCHEMA = "mumei-agent.live-backend-measurement-execution/v1"


def _redact_url(url: str) -> str:
    """Endpoint URLs are printed without userinfo, query, or fragment."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def openai_compatible_transport(*, base_url: str, api_key: str, model: str, timeout_s: int = 120):
    """Build the live transport closure. The credential is captured in the
    closure and never appears in any returned object, error string, or log —
    error details are classified into closed vocabulary only."""

    def transport(messages: list, *, max_tokens: int) -> dict:
        body = json.dumps({
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }).encode()
        request = urllib.request.Request(
            base_url.rstrip("/") + "/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            kind = "rate_limited" if exc.code == 429 else "http_error"
            return {"status": "failure", "body": None, "error_kind": kind, "usage": None}
        except (urllib.error.URLError, TimeoutError, OSError):
            return {"status": "failure", "body": None, "error_kind": "connection", "usage": None}
        except ValueError:
            return {"status": "failure", "body": None, "error_kind": "unknown", "usage": None}
        choices = payload.get("choices") if isinstance(payload, dict) else None
        text = None
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                text = message["content"]
        usage = payload.get("usage") if isinstance(payload, dict) else None
        usage_out = None
        if isinstance(usage, dict):
            usage_out = {
                key: usage[key]
                for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                if isinstance(usage.get(key), int)
            } or None
        if text is None:
            return {"status": "ok", "body": None, "usage": usage_out}
        return {"status": "ok", "body": text.encode(), "usage": usage_out}

    return transport


def main() -> int:
    import argparse
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="execution report output path")
    parser.add_argument("--dry-run", action="store_true", help="run all pre-execution verification but stop before any network use")
    args = parser.parse_args()

    from agent.live_measurement_driver import run_live_measurement, sha256_hex, verify_approval_linkage
    from scripts.validate_live_backend_preregistration import validate_live_preregistration

    problems: list[str] = []
    registration_bytes = REGISTRATION.read_bytes()
    registration = json.loads(registration_bytes)
    approval_bytes = APPROVAL.read_bytes()
    pre_approval_bytes = PRE_APPROVAL_REGISTRATION.read_bytes()

    validation_problems = validate_live_preregistration(registration)
    problems.extend(f"registration validation: {p}" for p in validation_problems)

    ref = registration.get("approval_artifact_ref") or {}
    if sha256_hex(approval_bytes) != ref.get("sha256"):
        problems.append("vendored approval bytes do not digest-match the registered approval_artifact_ref")

    linkage_problems = verify_approval_linkage(
        approval_artifact_bytes=approval_bytes,
        pre_approval_registration_bytes=pre_approval_bytes,
        approved_registration=registration,
    )
    problems.extend(f"approval linkage: {p}" for p in linkage_problems)

    # cost envelope correspondence: the approval covers exactly these cost
    # controls — a drifted envelope means the approval does not cover this run
    approval_doc = json.loads(approval_bytes)
    approval_cost = approval_doc.get("cost_limits") or {}
    reg_cost = registration.get("cost_controls") or {}
    reg_enf = registration.get("cost_enforcement") or {}
    cost_pairs = [
        ("estimated_cost_ceiling_usd", reg_cost.get("estimated_cost_ceiling_usd")),
        ("max_attempts", reg_cost.get("max_attempts")),
        ("max_iterations_per_case", reg_cost.get("max_iterations_per_case")),
        ("max_total_cases", reg_cost.get("max_total_cases")),
        ("max_tokens_per_attempt", reg_enf.get("max_tokens_per_attempt")),
        ("conservative_cost_upper_bound_per_attempt_usd", reg_enf.get("conservative_cost_upper_bound_per_attempt_usd")),
    ]
    for key, reg_value in cost_pairs:
        if approval_cost.get(key) != reg_value:
            problems.append(f"approval cost_limits.{key} does not match the registration — the approval does not cover this envelope")

    # backend identity correspondence: approval pins the same provider/model
    approval_backend = approval_doc.get("backend") or {}
    reg_backend = registration.get("backend") or {}
    for key in ("provider", "model"):
        if approval_backend.get(key) != reg_backend.get(key):
            problems.append(f"approval backend.{key} does not match the registration — approval covers a different backend")

    verification_record = {
        "registration_sha256": hashlib.sha256(registration_bytes).hexdigest(),
        "pre_approval_registration_sha256": hashlib.sha256(pre_approval_bytes).hexdigest(),
        "approval_artifact_sha256": hashlib.sha256(approval_bytes).hexdigest(),
        "approval_registration_linkage": "verified" if not linkage_problems else "failed",
        "cost_envelope_correspondence": "verified" if not any("cost_limits" in p for p in problems) else "failed",
        "backend_identity_correspondence": "verified" if not any("backend" in p for p in problems) else "failed",
        "credential_present": bool(os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_API_KEY")),
    }

    if problems:
        report = {
            "schema": REPORT_SCHEMA,
            "overall": "not_established",
            "reason": f"pre-execution verification failed: {problems[0]}",
            "problems": problems,
            "verification": verification_record,
            "executed": False,
        }
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"pre-execution verification failed: {problems[0]}", file=sys.stderr)
        return 1

    if args.dry_run:
        print("pre-execution verification chain clean — dry run stops before any network use")
        print(json.dumps(verification_record, indent=2, sort_keys=True))
        return 0

    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_API_KEY")
    if not api_key:
        print("no API credential available in environment — execution impossible", file=sys.stderr)
        return 1
    # the approval pins provider openai but no endpoint — for this approved
    # run the endpoint is fixed to the provider default; an env override
    # could redirect the prompt to a host outside the approved scope, which
    # is refused rather than silently honored
    if os.environ.get("LLM_BASE_URL"):
        print("LLM_BASE_URL override present — refused: the approved run pins the endpoint to the provider default; unset it to execute", file=sys.stderr)
        return 1
    base_url = "https://api.openai.com/v1"
    print(f"executing pre-registered measurement once — endpoint {_redact_url(base_url)}, credential set: yes")

    inputs = {
        "benchmark_fixture": BENCHMARK.read_bytes(),
        "rows": ROWS.read_bytes(),
        "control_fixture": CONTROL.read_bytes(),
    }

    # evidence artifacts are bound per-row through digest pins inside the
    # pinned rows bytes and the candidates artifacts themselves — supplied
    # exact bytes are re-verified by the driver before any cost is spent;
    # keys cover both the output-relative row refs and the repo-relative
    # validation refs embedded in candidates artifacts
    evidence_files: dict[str, bytes] = {}
    evidence_root = REPO / "artifacts" / "replacement_measurement"
    for sub in ("candidates_v0", "validation_v0"):
        directory = evidence_root / sub
        if directory.is_dir():
            for artifact in sorted(directory.iterdir()):
                blob = artifact.read_bytes()
                evidence_files[f"{sub}/{artifact.name}"] = blob
                evidence_files[f"artifacts/replacement_measurement/{sub}/{artifact.name}"] = blob
    print(f"evidence artifacts loaded for digest verification: {len(evidence_files)} keys")

    def validate_fn(atoms, row):
        from agent.spec_validation import validate_extracted_atoms

        return validate_extracted_atoms(
            atoms,
            extraction_provenance="none",
            source_description=f"live measurement replacement for {row.get('id')}",
            mumei_bin=os.environ.get("MUMEI_BIN"),
            solver=True,
        )

    # execution provenance: measurement semantics are code-dependent, so the
    # input/registration digests alone do not pin reproducibility — record the
    # exact commit and whether the tree was clean (status only, never content)
    import subprocess as _sp

    try:
        commit = _sp.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=REPO).stdout.strip()
    except OSError:
        commit = "not_established"
    try:
        dirty = bool(_sp.run(["git", "status", "--porcelain"], capture_output=True, text=True, cwd=REPO).stdout.strip())
    except OSError:
        dirty = None
    verification_record["execution_provenance"] = {
        "commit_sha": commit,
        "working_tree": "dirty" if dirty else ("clean" if dirty is False else "not_established"),
        "note": "content never recorded — state classification only; measurement semantics depend on the exact code revision",
    }

    # pre-flight provisioning gate: the control fixture exists to separate
    # harness behavior from backend variability — running validation without
    # a resolvable verifier binary corrupts that separation (solver checks
    # degrade to not_checkable/unknown). Refuse before any validation or
    # network use when the binary pin is missing, relative, or unreadable.
    mumei_bin = os.environ.get("MUMEI_BIN")
    if not mumei_bin:
        print("pre-flight refused: MUMEI_BIN unset — a trusted absolute verifier binary path is required so control validation measures the real harness", file=sys.stderr)
        return 1
    bin_path = Path(mumei_bin)
    if not bin_path.is_absolute() or not bin_path.is_file():
        print("pre-flight refused: MUMEI_BIN is not an existing absolute file path — control validation would not measure the real harness", file=sys.stderr)
        return 1

    transport = openai_compatible_transport(base_url=base_url, api_key=api_key, model=reg_backend["model"])
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    measurement = run_live_measurement(
        registration=registration,
        inputs=inputs,
        transport=transport,
        validate_fn=validate_fn,
        approval_artifact_bytes=approval_bytes,
        evidence_files=evidence_files,
    )
    finished = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    report = {
        "schema": REPORT_SCHEMA,
        "executed": measurement.get("transport_calls", 0) > 0,
        "execution_window": {"started_at": started, "finished_at": finished},
        "verification": verification_record,
        "measurement": measurement,
        "boundary": (
            "live backend output is untrusted draft bytes only — this report is never evidence, approval, "
            "correctness, adequacy, defect proof, detection, rejection, or semantic equivalence; negative "
            "and backend-failure outcomes are published at full prominence"
        ),
    }
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"execution report written: {args.output} (overall: {measurement.get('overall')}, transport calls: {measurement.get('transport_calls')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

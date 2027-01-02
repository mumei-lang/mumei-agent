"""Opt-in negative-control feedback for signature-anchored extraction."""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from time import monotonic
from typing import Any

from openai import APITimeoutError

from agent.controls_gate import ControlsGate
from agent.field_effectiveness import _expression
from agent.llm_provider import complete_text
from agent.secret_redaction import redact_secrets
from agent.strategies.spec_health_strategy_helpers import _structured_vacuity_diagnostics
from agent.target_signature import SignatureMismatchError, TargetSignature, check_target_signature, target_clause_offset

DEFAULT_STRENGTHENING_ATTEMPTS = 1
MAX_STRENGTHENING_ATTEMPTS = 3
_COUNTS = ("tested", "killed", "survived", "unanalyzable")
_MUTANT_ID = re.compile(
    r"(?:constant:-?[0-9]{1,20}->(?P<replacement>[01])|(?P<array>array-index):\+1|"
    r"(?P<flip>(?:op|condition)-flip):[A-Za-z]{1,12}->[A-Za-z]{1,12})@(?P<site>[0-9]{1,9})",
    re.ASCII,
)


def _survivor_label(ident: str) -> str | None:
    match = _MUTANT_ID.fullmatch(ident)
    if not match or redact_secrets(ident) != ident:
        return None
    kind = match["array"] or match["flip"] or (
        "constant-to-zero" if match["replacement"] == "0" else "constant-to-one"
    )
    label = f'{kind}@{match["site"]}'
    return label if redact_secrets(label) == label else None


def _probe(mumei: Any, path: Path, atom: str) -> dict:
    try:
        verification = mumei.verify(str(path), extra_args=["--enable-vacuity-check"])
    except (OSError, ValueError):
        verification = None
    report = verification.get("report") if isinstance(verification, dict) else None
    vacuity = {"status": "inconclusive"}
    if isinstance(report, dict):
        diagnostics = _structured_vacuity_diagnostics(report, atom)
        messages = [entry.message.lower() for entry in diagnostics if entry.atom == atom]
        other_atom_vacuity = any(entry.atom != atom for entry in diagnostics)
        if messages or (report.get("outcome_class") == "vacuous" and not other_atom_vacuity):
            reason = "core_reported_vacuity"
            if any("surviving mutants" in message for message in messages):
                reason = "mutants_satisfy_contract"
            elif any("return point is unreachable" in message for message in messages):
                reason = "unreachable_return"
            vacuity = {"status": "vacuous", "reason": reason}
        elif verification.get("success") is True and report.get("outcome_class") == "passed":
            vacuity = {"status": "not_detected"}

    gate = ControlsGate("require").check(mumei, str(path), [atom])
    row = gate.atoms.get(atom)
    mutation = {"status": "unavailable" if gate.unavailable else "inconclusive"}
    if not gate.malformed and row is not None and all(row[key] >= 0 for key in _COUNTS):
        survivors = row["surviving"]
        if len(survivors) == row["survived"] and len(set(survivors)) == len(survivors):
            mutation = {
                "status": row["status"],
                **{key: row[key] for key in _COUNTS},
                "surviving": list(dict.fromkeys(label for ident in survivors if (label := _survivor_label(ident)))),
            }
    if vacuity["status"] == "vacuous" or (mutation.get("killed") == 0 and mutation.get("survived", 0) > 0):
        status = "vacuous_or_weak"
    elif vacuity["status"] == "not_detected" and gate.passed and (
        (mutation["status"] == "discriminating" and mutation["killed"] > 0)
        or (mutation["status"] == "no_mutants" and mutation["tested"] == 0)
    ):
        status = "passed"
    else:
        status = "inconclusive"
    return {"status": status, "vacuity": vacuity, "mutation": mutation}


def _propose_clause(client: Any, model: str, target: TargetSignature, feedback: dict) -> str | None:
    params = ", ".join(f"{name}: {typ}" for name, typ in target.params)
    signature = f"{target.name}({params}) -> {target.return_type}"
    api_key = getattr(client, "api_key", None)
    if redact_secrets(signature, [api_key] if isinstance(api_key, str) else ()) != signature:
        return None
    content = complete_text(client, [
        {"role": "system", "content": (
            'Propose a single scalar postcondition for the target atom. Return JSON {"ensures": "expression"} '
            "using only its parameters and result, or JSON null if the diagnostics do not establish intent. "
            "Do not invent behavior solely to kill a mutant."
        )},
        {"role": "user", "content": json.dumps({
            "target_signature": signature,
            "feedback": feedback,
        })},
    ], model, record_exception=False)
    if not isinstance(content, str) or not content.strip():
        return None
    try:
        proposal = json.loads(content)
        if not isinstance(proposal, dict) or set(proposal) != {"ensures"}:
            return None
        expression = _expression(proposal["ensures"], {"result", *(name for name, _ in target.params)})
        return expression if expression not in {"true", "false"} else None
    except (ValueError, RecursionError):
        return None


def strengthen_extraction(
    client: Any,
    model: str,
    mumei: Any,
    target: TargetSignature,
    code: str,
    verified: bool,
    *,
    max_attempts: int,
) -> tuple[str, dict]:
    """Keep the original artifact unless an additive postcondition passes both probes."""
    if not 1 <= max_attempts <= MAX_STRENGTHENING_ATTEMPTS:
        raise ValueError("invalid strengthening attempt limit")
    initial = final = {
        "status": "not_checked", "vacuity": {"status": "not_checked"}, "mutation": {"status": "not_checked"},
    }
    attempts = 0
    seconds = 0.0
    if code:
        signature = check_target_signature(code, target)
        if not signature.matches:
            raise SignatureMismatchError(signature)
        with tempfile.TemporaryDirectory(prefix="mumei-extract-controls-") as directory:
            path = Path(directory) / "candidate.mm"
            path.write_text(code, encoding="utf-8")
            initial = final = _probe(mumei, path, target.name)
            offset = target_clause_offset(code, target)
            if verified and initial["status"] == "vacuous_or_weak" and offset is not None:
                started = monotonic()
                seen = set()
                for _ in range(max_attempts):
                    attempts += 1
                    try:
                        clause = _propose_clause(client, model, target, initial)
                    except (APITimeoutError, TimeoutError):
                        break
                    if clause is None or clause in seen:
                        continue
                    seen.add(clause)
                    candidate = f"{code[:offset]}ensures: {clause};\n {code[offset:]}"
                    signature = check_target_signature(candidate, target)
                    if not signature.matches:
                        raise SignatureMismatchError(signature)
                    path.write_text(candidate, encoding="utf-8")
                    checked = _probe(mumei, path, target.name)
                    if checked["status"] == "passed":
                        code, final = candidate, checked
                        break
                seconds = monotonic() - started
    return code, {
        "strengthening_attempts": attempts,
        "strengthening_wall_seconds": seconds,
        "initial": initial,
        "final": final,
    }
